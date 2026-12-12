"""Embedded MCP server for AI-assisted fleet control and testing.

The MCP server is mounted inside the same FastAPI application as ``/mcp`` and
shares the application's session, RBAC, audit and CSRF machinery. It is
opt-in: it is available only when the ``sextant[mcp]`` extra is installed and
the operator has enabled it on the dashboard (Settings -> MCP).

AI clients get a lifetime-bounded bearer token from the ``/mcp/auth``
handoff page, advertise through MCP's ``POST /mcp`` (Streamable HTTP), and
every tool call re-verifies the user's *current* role server-side.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import json
import logging
import os
import shutil
import secrets
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Mapping

try:  # The MCP SDK is an optional extra - import lazily so the package works
    from mcp.server.auth.provider import AccessToken, TokenVerifier
    from mcp.server.mcpserver import MCPServer
    from mcp.server.transport_security import TransportSecuritySettings

    _MCP_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised by production installs
    _MCP_AVAILABLE = False

from . import __version__ as _PACKAGE_VERSION
from .config import Settings
from .db import Database
from .views import (
    agent_event_to_dict,
    agent_to_dict,
    command_to_dict,
    docker_host_to_dict,
    discovered_device_to_dict,
    role_at_least,
)

_LOG = logging.getLogger("sextant.mcp")

TOKEN_PURPOSE = "mcp"
_TOKEN_SECRET_SUFFIX = b"sextant-mcp-bearer:v1"
DEFAULT_TOKEN_TTL_MINUTES = 60
MAX_TOKEN_TTL_MINUTES = 10 * 60

# ---------------------------------------------------------------------------
# Availability
# ---------------------------------------------------------------------------


def is_available() -> bool:
    """Return True if the optional MCP SDK can be imported."""
    return _MCP_AVAILABLE and importlib.util.find_spec("mcp") is not None


def import_error_hint() -> str:
    """Human-readable install hint when the SDK is missing."""
    if importlib.util.find_spec("mcp") is None:
        return (
            "The optional mcp dependency is not installed. Install it with "
            "`pip install sextant[mcp]` (or `pip install mcp`), then restart the server."
        )
    return "The optional mcp dependency could not be imported; check the installation."


# ---------------------------------------------------------------------------
# Bearer token minting / verification
# ---------------------------------------------------------------------------


def _token_key(secret_key: str | bytes) -> bytes:
    key = secret_key.encode("utf-8") if isinstance(secret_key, str) else secret_key
    return key + _TOKEN_SECRET_SUFFIX


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(raw: str) -> bytes:
    pad = "=" * (-len(raw) % 4)
    return base64.urlsafe_b64decode(raw + pad)


def mint_mcp_token(
    secret_key: str,
    username: str,
    *,
    ttl_minutes: int = DEFAULT_TOKEN_TTL_MINUTES,
) -> tuple[str, int]:
    """Mint a bearer token for ``username``.

    Returns ``(token, expires_at_epoch)``. The token is a signed, expiring
    payload -- no table lookup, but expiry and signing-key rotation invalidate it.
    """
    now = int(time.time())
    ttl = max(60, min(int(ttl_minutes or DEFAULT_TOKEN_TTL_MINUTES), MAX_TOKEN_TTL_MINUTES) * 60)
    exp = now + ttl
    body = json.dumps(
        {
            "sub": username,
            "scope": TOKEN_PURPOSE,
            "exp": exp,
            "jti": secrets.token_hex(12),
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    signature = hmac.new(_token_key(secret_key), body, hashlib.sha256).digest()
    return f"{_b64encode(body)}.{_b64encode(signature)}", exp


def verify_mcp_token(token: str, secret_key: str) -> dict[str, Any] | None:
    """Verify a minted MCP bearer token. Returns the payload on success."""
    try:
        body_b64, signature_b64 = token.split(".", 1)
        body = _b64decode(body_b64)
        signature = _b64decode(signature_b64)
        expected = hmac.new(_token_key(secret_key), body, hashlib.sha256).digest()
        if not hmac.compare_digest(expected, signature):
            return None
        payload = json.loads(body)
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("scope") != TOKEN_PURPOSE:
        return None
    if not isinstance(payload.get("sub"), str) or not payload["sub"]:
        return None
    exp = payload.get("exp")
    if not isinstance(exp, int) or exp < int(time.time()):
        return None
    return payload


# Only define the verifier when the SDK is importable: ``server.py`` imports
# this module unconditionally, and a module-level reference to ``TokenVerifier``
# would crash the whole package (and the self-update health check) on hosts
# without the optional ``mcp`` extra.
if _MCP_AVAILABLE:

    class MCPBearerVerifier(TokenVerifier):
        """Verifier implementing the MCP ``TokenVerifier`` protocol."""

        def __init__(self, secret_key: str) -> None:
            self.secret_key = secret_key

        async def verify_token(self, token: str) -> AccessToken | None:
            payload = verify_mcp_token(token, self.secret_key)
            if payload is None:
                return None
            return AccessToken(
                token=token,
                client_id="sextant-mcp",
                scopes=[TOKEN_PURPOSE],
                expires_at=int(payload["exp"]),
                subject=payload["sub"],
                claims={"iss": "sextant"},
            )


# ---------------------------------------------------------------------------
# Authorization (gate)
# ---------------------------------------------------------------------------

_DISABLED_ENV_VALUES = {"0", "false", "off", "no"}
_ENABLED_ENV_VALUES = {"1", "true", "yes", "on"}


def mcp_access_allowed(
    settings: Settings,
    system_values: dict[str, Any] | None,
) -> tuple[bool, str]:
    """Return ``(allowed, reason)`` for whether the MCP server operates."""
    if not is_available():
        return False, import_error_hint()

    env = (os.environ.get("SEXTANT_MCP_ENABLED") or "").strip().lower()
    if env in _DISABLED_ENV_VALUES:
        return False, "Disabled via SEXTANT_MCP_ENABLED; the MCP control surface is shut off."
    if env in _ENABLED_ENV_VALUES:
        return True, ""

    values = system_values if isinstance(system_values, dict) else {}
    mcp_section = values.get("mcp")
    enabled = bool(mcp_section.get("enabled")) if isinstance(mcp_section, dict) else False
    if not enabled:
        return False, "MCP control is disabled. Enable it on the dashboard (Settings -> MCP)."
    return True, ""


# ---------------------------------------------------------------------------
# Test-suite runner
# ---------------------------------------------------------------------------

_TEST_SMOKE_TIMEOUT = 180
_TEST_PYTEST_TIMEOUT = 600


def _tail_lines(text: str, lines: int) -> str:
    parts = text.splitlines()
    if len(parts) <= lines:
        return text
    return "...\n" + "\n".join(parts[-lines:])


def _venv_python(checkout: Path) -> str | None:
    for candidate in (
        checkout / ".venv" / "bin" / "python",
        checkout / ".venv" / "bin" / "python3",
        checkout / ".venv" / "Scripts" / "python.exe",
    ):
        if candidate.is_file():
            try:
                os.stat(candidate)
                return str(candidate)
            except OSError:
                continue
    return None


def _node_jsdom_available(checkout: Path) -> str | None:
    node = shutil.which("node")
    if not node:
        return None
    if (
        (checkout / "ui-tests" / "ui-smoke.js").is_file()
        and (checkout / "ui-tests" / "node_modules" / "jsdom").is_dir()
    ):
        return node
    return None


def run_tests(
    checkout: str | Path,
    selector: str = "",
    include_smoke: bool = True,
) -> dict[str, Any]:
    """Run pytest (and the UI smoke test when reachable) inside the checkout."""
    checkout_path = Path(checkout).expanduser().resolve()

    if not checkout_path.is_dir():
        return {"available": False, "reason": f"checkout {checkout} does not exist"}
    tests_dir = checkout_path / "tests"
    if not tests_dir.is_dir():
        return {"available": False, "reason": "checkout has no tests/ directory"}
    venv_python = _venv_python(checkout_path)
    if not venv_python:
        return {"available": False, "reason": "checkout venv not found (.venv/bin/python)"}

    cmd = [venv_python, "-m", "pytest", "-q", "tests/"]
    if selector.strip():
        cmd.append(selector.strip())

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(checkout_path),
            capture_output=True,
            text=True,
            timeout=_TEST_PYTEST_TIMEOUT,
            check=False,
        )
        returncode = proc.returncode
        output = proc.stdout or ""
        stderr = proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        returncode = None
        output = exc.stdout if isinstance(exc.stdout, str) else ""
        stderr = ""
    except OSError as exc:
        return {
            "available": False,
            "reason": f"could not start pytest: {exc}",
        }

    pytest_result = {
        "exit_code": returncode,
        "output_tail": _tail_lines((output or stderr), 60),
        "passed": returncode == 0 if returncode is not None else False,
    }

    node = _node_jsdom_available(checkout_path)
    if include_smoke and node:
        try:
            proc2 = subprocess.run(
                [node, "ui-smoke.js"],
                cwd=str(checkout_path / "ui-tests"),
                capture_output=True,
                text=True,
                timeout=_TEST_SMOKE_TIMEOUT,
                check=False,
            )
            output2 = proc2.stdout or ""
            stderr2 = proc2.stderr or ""
            smoke_result: dict[str, Any] = {
                "available": True,
                "exit_code": proc2.returncode,
                "output_tail": _tail_lines((output2 or stderr2), 30),
                "passed": proc2.returncode == 0,
            }
        except subprocess.TimeoutExpired:
            smoke_result = {
                "available": True,
                "passed": False,
                "reason": f"ui-smoke timed out after {_TEST_SMOKE_TIMEOUT} seconds",
            }
        except OSError as exc:
            smoke_result = {
                "available": True,
                "passed": False,
                "reason": f"could not start ui-smoke: {exc}",
            }
    elif include_smoke:
        smoke_result = {
            "available": False,
            "reason": "node or ui-tests/ui-smoke.js with jsdom is not available in this checkout",
        }
    else:
        smoke_result = {"available": False, "reason": "ui-smoke disabled"}

    return {
        "available": True,
        "checkout": str(checkout_path),
        "selector": selector.strip(),
        "pytest": pytest_result,
        "smoke": smoke_result,
    }


def configure_tests_tool(settings: Settings) -> dict[str, Any]:
    """Describe what the configured test tool provides (dashboard payload)."""
    checkout = str(getattr(settings, "mcp_test_checkout", "") or "").strip()
    if not checkout:
        return {
            "available": False,
            "reason": "SEXTANT_MCP_TEST_CHECKOUT is not set.",
        }
    path = Path(checkout).expanduser()
    ok = path.is_dir() and (path / "tests").is_dir()
    return {
        "available": ok,
        "checkout": str(path),
        "reason": "" if ok else "checkout does not exist",
    }


# ---------------------------------------------------------------------------
# Fake request (internal helpers expect a Starlette Request)
# ---------------------------------------------------------------------------


class _FakeRequest:
    """Minimal stand-in for Starlette Request."""

    def __init__(self, headers: Mapping[str, str] | None = None) -> None:
        self.headers = dict(headers or {})
        self.client = None
        self.cookies: dict[str, str] = {}
        self.url = None

    def get(self, key: str, default: Any = None) -> Any:
        return self.headers.get(key, default)


def _fake_request() -> _FakeRequest:
    return _FakeRequest()


# ---------------------------------------------------------------------------
# Tool plumbing
# ---------------------------------------------------------------------------


def _detail_of(exc: Exception) -> str:
    detail = getattr(exc, "detail", None)
    if isinstance(detail, str) and detail:
        return detail
    message = str(exc)
    if message:
        return message
    return "Request failed"


class McpRuntime:
    """Runtime context that lazily resolves the live app state.

    The app's state (database, settings, notification service) is swapped by
    the test fixtures, so the runtime re-resolves everything per call from
    ``app.state`` rather than baking objects at build time.
    """

    def __init__(
        self,
        app: Any,
        dashboard_payload: Callable[..., dict[str, Any]],
        queue_command: Callable[..., dict[str, Any]],
        send_agent_wake: Callable[..., dict[str, Any]],
        notification_to_dict: Callable[[sqlite3.Row], dict[str, Any]],
    ) -> None:
        self._app = app
        self._dashboard_payload = dashboard_payload
        self._queue_command = queue_command
        self._send_agent_wake = send_agent_wake
        self._notification_to_dict = notification_to_dict

    def database(self):
        return self._app.state.db

    def settings(self):
        return self._app.state.settings

    def notification_service(self):
        return self._app.state.notifications

    def dashboard_payload(self) -> dict[str, Any]:
        return self._dashboard_payload(self.database(), self.settings())

    def queue_command(
        self, agent_id: str, kind: str, args: dict[str, Any], user: dict[str, Any]
    ) -> dict[str, Any]:
        return self._queue_command(
            agent_id, kind, args, user, _fake_request(), self.database(), self.settings()
        )

    def send_agent_wake(
        self, agent_id: str, payload: Any, user: dict[str, Any]
    ) -> dict[str, Any]:
        return self._send_agent_wake(
            agent_id, payload, user, _fake_request(), self.database(), self.settings()
        )

    def notification_service_status(self) -> dict[str, Any]:
        service = self.notification_service()
        if hasattr(service, "status"):
            try:
                return service.status()
            except Exception:
                return {}
        return {}

    def notification_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        return self._notification_to_dict(row)


# ---------------------------------------------------------------------------
# Factory - the MCP server itself
# ---------------------------------------------------------------------------


def _access_token_from_context() -> Any:
    """Fetch the MCP access token from the auth context."""
    try:
        from mcp.server.auth.middleware.auth_context import get_access_token

        return get_access_token()
    except ImportError:
        return None


def _require_user(database: Database, access_token: Any) -> dict[str, Any]:
    """Resolve the bearer token to an active user row (dict)."""
    from mcp.server.mcpserver.exceptions import ToolError

    if access_token is None or not access_token.subject:
        raise ToolError(
            "No authenticated user on this request; sign in via the MCP handoff page.",
        )
    username = str(access_token.subject)
    row = database.get_user_by_name(username)
    if row is None or not row["is_active"]:
        raise ToolError(
            "No active user found for this token.",
        )
    return {
        "id": row["id"],
        "username": row["username"],
        "display_name": row["display_name"] or row["username"],
        "role": row["role"],
    }


def _require_operator(user: dict[str, Any], tool_name: str) -> None:
    from mcp.server.mcpserver.exceptions import ToolError

    if not role_at_least(user, "operator"):
        raise ToolError(
            f"{tool_name} requires operator access (your role: {user.get('role') or 'unknown'}).",
        )


def _require_admin(user: dict[str, Any], tool_name: str) -> None:
    from mcp.server.mcpserver.exceptions import ToolError

    if not role_at_least(user, "admin"):
        raise ToolError(
            f"{tool_name} requires admin access (your role: {user.get('role') or 'unknown'}).",
        )


def _tool_body(
    fn: Callable[..., dict[str, Any]],
    tool_name: str,
) -> Callable[..., dict[str, Any]]:
    """Wrap a tool body so failures become clean MCP tool errors."""

    def wrapped(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            from mcp.server.mcpserver.exceptions import ToolError

            if isinstance(exc, ToolError):
                raise
            raise ToolError(_detail_of(exc)) from exc

    wrapped.__name__ = fn.__name__
    return wrapped


def build_mcp_server(runtime: McpRuntime) -> tuple[Any, Any]:
    """Build the MCP server (and its Starlette mount target).

    Returns ``(session_manager, sub_app)``. Only call this when
    :func:`is_available` is True; otherwise the caller must skip mounting.
    """
    if not _MCP_AVAILABLE:
        raise RuntimeError("mcp is not installed")

    from mcp.server.auth.settings import AuthSettings
    from mcp.server.mcpserver.exceptions import ToolError

    public_url = str(getattr(runtime.settings(), "public_url", "") or "").strip().rstrip("/")
    base_url = public_url or "http://localhost"
    issuer_url = base_url + "/mcp/auth"
    resource_server_url = base_url + "/mcp"

    auth_settings = AuthSettings(
        issuer_url=issuer_url,
        resource_server_url=resource_server_url,
        validate_token_resource=False,
    )

    mcp_server = MCPServer(
        name="sextant",
        title="Sextant",
        description="AI-assisted fleet control and testing for Sextant",
        instructions=(
            "You are an operator for the Sextant fleet console. Use the tools to inspect fleet state, "
            "inspect agents, inspect notifications, docker hosts, and discovery findings, and dispatch "
            "commands and wake packets to the fleet. Tool calls are audited server-side. "
            "Never invent information the tools do not provide."
        ),
        version=_PACKAGE_VERSION,
        token_verifier=MCPBearerVerifier(runtime.settings().secret_key),
        auth=auth_settings,
    )

    # -- helpers ----------------------------------------------------------------

    def _inspect_agent(agent_id: str) -> dict[str, Any]:
        from datetime import datetime, timezone

        with runtime.database().transaction() as conn:
            row = conn.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
        if row is None:
            raise ToolError("Agent not found.")
        now = datetime.now(timezone.utc)
        agent_dict = agent_to_dict(row, runtime.settings(), now=now)
        rows, _total = runtime.database().command_history(agent_id, limit=10)
        return {
            "agent": agent_dict,
            "commands": [
                command_to_dict(command, full_output=False) for command in rows
            ],
        }

    def _docker_host_detail(agent_id: str) -> dict[str, Any]:
        row = runtime.database().get_docker_host(agent_id)
        if row is None:
            raise ToolError("Docker host not found.")
        return {"host": docker_host_to_dict(row, runtime.settings())}

    def _inspect_discovery(limit: int, state: str, no_agent: bool) -> dict[str, Any]:
        summary = runtime.database().discovery_summary()
        rows, total = runtime.database().list_discovered_devices(
            state=state.strip() or None,
            limit=max(1, min(500, int(limit))),
            no_agent=no_agent,
        )
        conflict_ids = set(summary.get("conflict_device_ids") or [])
        devices = []
        for row in rows:
            device = discovered_device_to_dict(row)
            device["identity_conflict"] = device["id"] in conflict_ids
            device["conflict"] = bool(device["conflict"]) or device["identity_conflict"]
            devices.append(device)
        return {
            "summary": summary,
            "devices": devices,
            "total": total,
            "limit": max(1, min(500, int(limit))),
        }

    def _inspect_notifications(limit: int) -> dict[str, Any]:
        token = _access_token_from_context()
        user = _require_user(runtime.database(), token)
        _require_admin(user, "inspect_notifications")
        rows = runtime.database().list_notifications(limit)
        return {
            "status": runtime.notification_service_status(),
            "notifications": [
                runtime.notification_to_dict(row) for row in rows
            ],
        }

    def _dispatch_command(
        agent_id: str,
        kind: str,
        args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        token = _access_token_from_context()
        user = _require_user(runtime.database(), token)
        _require_operator(user, "dispatch_command")
        normalized = str(kind).strip().lower()
        if normalized not in {"refresh", "service"}:
            raise ToolError(
                "kind must be one of refresh, service (got %r)" % normalized,
            )
        return runtime.queue_command(
            agent_id,
            normalized,
            args or {},
            user,
        )

    def _dispatch_wol(
        agent_id: str,
        broadcast: str,
        packets: int,
        port: int,
    ) -> dict[str, Any]:
        from .models import AgentWakeIn

        token = _access_token_from_context()
        user = _require_user(runtime.database(), token)
        _require_operator(user, "dispatch_wol")
        return runtime.send_agent_wake(
            agent_id,
            AgentWakeIn(broadcast=broadcast, port=port, packets=packets),
            user,
        )

    def _tests_run_suite(selector: str, include_smoke: bool) -> dict[str, Any]:
        token = _access_token_from_context()
        user = _require_user(runtime.database(), token)
        _require_operator(user, "tests_run_suite")
        checkout = str(getattr(runtime.settings(), "mcp_test_checkout", "") or "").strip()
        if not checkout:
            return {
                "available": False,
                "reason": "No dev checkout configured. Set SEXTANT_MCP_TEST_CHECKOUT.",
            }
        return run_tests(checkout, selector=selector, include_smoke=include_smoke)

    # -- tools ---------------------------------------------------------------------

    @mcp_server.tool(
        name="inspect_fleet",
        title="Inspect fleet",
        description="Return the dashboard snapshot: counts, agent states, and recent activity.",
        annotations={
            "readOnlyHint": True,
            "idempotentHint": True,
            "destructiveHint": False,
        },
    )
    def inspect_fleet() -> dict[str, Any]:
        return _tool_body(
            lambda: runtime.dashboard_payload(),
            "inspect_fleet",
        )()

    @mcp_server.tool(
        name="inspect_agent",
        title="Inspect agent",
        description="Return the detailed status and recent commands for a single agent.",
        annotations={
            "readOnlyHint": True,
            "idempotentHint": True,
            "destructiveHint": False,
        },
    )
    def inspect_agent(agent_id: str) -> dict[str, Any]:
        def body():
            token = _access_token_from_context()
            _require_user(runtime.database(), token)
            return _inspect_agent(agent_id)

        return _tool_body(body, "inspect_agent")()

    @mcp_server.tool(
        name="inspect_agent_events",
        title="Inspect agent events",
        description=(
            "Return the recent state-change event log for one agent: alerts raised/cleared, "
            "service changes, version changes, and update results. Any authenticated user."
        ),
        annotations={
            "readOnlyHint": True,
            "idempotentHint": True,
            "destructiveHint": False,
        },
    )
    def inspect_agent_events(agent_id: str, hours: int = 24, limit: int = 50) -> dict[str, Any]:
        def body():
            token = _access_token_from_context()
            _require_user(runtime.database(), token)
            with runtime.database().connection() as conn:
                row = conn.execute("SELECT id FROM agents WHERE id = ?", (agent_id,)).fetchone()
            if row is None:
                raise ToolError("Agent not found.")
            window = max(1, min(720, int(hours)))
            cap = max(1, min(200, int(limit)))
            rows = runtime.database().list_agent_events(agent_id, window, cap)
            return {
                "agent_id": agent_id,
                "hours": window,
                "events": [agent_event_to_dict(item) for item in rows],
            }

        return _tool_body(body, "inspect_agent_events")()

    @mcp_server.tool(
        name="inspect_notifications",
        title="Inspect notifications",
        description="Return notification service status and the recent delivery log. Admins only.",
        annotations={
            "readOnlyHint": True,
            "idempotentHint": True,
            "destructiveHint": False,
        },
    )
    def inspect_notifications(limit: int = 20) -> dict[str, Any]:
        return _tool_body(_inspect_notifications, "inspect_notifications")(limit)

    @mcp_server.tool(
        name="inspect_docker",
        title="Inspect docker hosts",
        description="Return all host inventory (or one host's detail).",
        annotations={
            "readOnlyHint": True,
            "idempotentHint": True,
            "destructiveHint": False,
        },
    )
    def inspect_docker(agent_id: str = "") -> dict[str, Any]:
        def body():
            token = _access_token_from_context()
            _require_user(runtime.database(), token)
            if not runtime.settings().docker_enabled:
                raise ToolError("Docker management is disabled.")
            if agent_id:
                return _docker_host_detail(agent_id)
            rows = runtime.database().list_docker_hosts()
            return {
                "hosts": [docker_host_to_dict(row, runtime.settings()) for row in rows],
                "count": len(rows),
            }

        return _tool_body(body, "inspect_docker")()

    @mcp_server.tool(
        name="inspect_discovery",
        title="Inspect discovery",
        description="Return the discovery summary and devices (filtered).",
        annotations={
            "readOnlyHint": True,
            "idempotentHint": True,
            "destructiveHint": False,
        },
    )
    def inspect_discovery(
        limit: int = 20,
        state: str = "",
        no_agent: bool = False,
    ) -> dict[str, Any]:
        def body():
            token = _access_token_from_context()
            _require_user(runtime.database(), token)
            return _inspect_discovery(limit, state, no_agent)

        return _tool_body(body, "inspect_discovery")()

    @mcp_server.tool(
        name="dispatch_command",
        title="Dispatch command",
        description=(
            "Dispatch a command to an agent. Only non-destructive kinds are allowed "
            "(refresh, service). Destructive kinds (shell, power, docker, domain, package, "
            "managed configs) are not available through this tool. Operator access required."
        ),
        annotations={
            "readOnlyHint": False,
            "idempotentHint": False,
            "destructiveHint": True,
        },
    )
    def dispatch_command(
        agent_id: str,
        kind: str,
        args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return _tool_body(_dispatch_command, "dispatch_command")(
            agent_id, kind, args
        )

    @mcp_server.tool(
        name="dispatch_wol",
        title="Dispatch wake packet",
        description="Send a Wake-on-LAN packet to an agent. Operator access required.",
        annotations={
            "readOnlyHint": False,
            "idempotentHint": False,
            "destructiveHint": True,
        },
    )
    def dispatch_wol(
        agent_id: str,
        broadcast: str = "255.255.255.255",
        packets: int = 3,
        port: int = 9,
    ) -> dict[str, Any]:
        return _tool_body(_dispatch_wol, "dispatch_wol")(
            agent_id, broadcast, packets, port
        )

    @mcp_server.tool(
        name="tests_run_suite",
        title="Run test suite",
        description=(
            "Run pytest (and the UI smoke test when available in the configured checkout) "
            "inside the dev checkout. Operator access required."
        ),
        annotations={
            "readOnlyHint": False,
            "idempotentHint": False,
            "destructiveHint": False,
        },
    )
    def tests_run_suite(
        selector: str = "",
        include_smoke: bool = True,
    ) -> dict[str, Any]:
        return _tool_body(_tests_run_suite, "tests_run_suite")(
            selector, include_smoke
        )

    sub_app = mcp_server.streamable_http_app(
        streamable_http_path="/",
        json_response=False,
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False,
        ),
    )
    return (
        mcp_server.session_manager,
        sub_app,
    )


# Alias for readability in server.py
build_mcp_app = build_mcp_server
