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
from .db import Database, loads, utcnow_iso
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
DEFAULT_TOKEN_TTL_MINUTES = 24 * 60
MAX_TOKEN_TTL_MINUTES = 7 * 24 * 60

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
        cancel_command: Callable[..., dict[str, Any]] | None = None,
    ) -> None:
        self._app = app
        self._dashboard_payload = dashboard_payload
        self._queue_command = queue_command
        self._send_agent_wake = send_agent_wake
        self._notification_to_dict = notification_to_dict
        self._cancel_command = cancel_command

    def database(self):
        return self._app.state.db

    def settings(self):
        return self._app.state.settings

    def store(self):
        return self._app.state.store

    def update_cache(self) -> dict[str, Any]:
        """The app's shared update-check cache (created on first use)."""
        cache = getattr(self._app.state, "update_cache", None)
        if not isinstance(cache, dict):
            cache = {"at": 0.0, "data": None}
            self._app.state.update_cache = cache
        return cache

    def notification_service(self):
        return self._app.state.notifications

    def dashboard_payload(self) -> dict[str, Any]:
        return self._dashboard_payload(self.database(), self.settings())

    def queue_command(
        self,
        agent_id: str,
        kind: str,
        args: dict[str, Any],
        user: dict[str, Any],
        *,
        audit_action: str = "command.created",
        extra_detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._queue_command(
            agent_id,
            kind,
            args,
            user,
            _fake_request(),
            self.database(),
            self.settings(),
            audit_action=audit_action,
            extra_detail=extra_detail,
        )

    def cancel_command(self, command_id: str, user: dict[str, Any]) -> dict[str, Any]:
        if self._cancel_command is None:
            raise RuntimeError("cancel_command is not available on this runtime")
        return self._cancel_command(
            command_id, user, _fake_request(), self.database(), self.settings()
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
            "inspect agents, inspect notifications, docker hosts, and discovery findings, dispatch "
            "commands and wake packets to the fleet, manage agent update rollouts and "
            "control-server releases (status, apply, rollback, agent-release import), and read "
            "command results. Tool calls are audited server-side. "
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
        # The full command surface is available; queue_command enforces the
        # per-kind validation, server policy, and the domain->admin gate.
        return runtime.queue_command(
            agent_id,
            normalized,
            args or {},
            user,
        )

    def _get_command(command_id: str, tail_chars: int) -> dict[str, Any]:
        token = _access_token_from_context()
        user = _require_user(runtime.database(), token)
        del user
        with runtime.database().connection() as conn:
            row = conn.execute(
                "SELECT * FROM commands WHERE id = ?", (command_id.strip(),)
            ).fetchone()
        if row is None:
            raise ToolError("Command not found.")
        limit = max(0, min(65536, int(tail_chars)))
        stdout = str(row["stdout"] or "")
        stderr = str(row["stderr"] or "")

        def _bounded(text: str) -> tuple[str, bool]:
            if limit <= 0 or len(text) <= limit:
                return text, len(text) > limit
            return text[-limit:], True

        stdout_tail, stdout_truncated = _bounded(stdout)
        stderr_tail, stderr_truncated = _bounded(stderr)
        return {
            "command": {
                "id": row["id"],
                "agent_id": row["agent_id"],
                "kind": row["kind"],
                "args": loads(row["args"], {}),
                "status": row["status"],
                "created_by": row["created_by"],
                "created_at": row["created_at"],
                "dispatched_at": row["dispatched_at"] or "",
                "completed_at": row["completed_at"] or "",
                "exit_code": row["exit_code"],
                "error": row["error"] or "",
                "stdout": stdout_tail,
                "stderr": stderr_tail,
                "stdout_truncated": stdout_truncated,
                "stderr_truncated": stderr_truncated,
                "stdout_size": len(stdout),
                "stderr_size": len(stderr),
            }
        }

    def _list_commands(
        agent_id: str,
        status: str,
        query: str,
        limit: int,
        offset: int,
    ) -> dict[str, Any]:
        token = _access_token_from_context()
        user = _require_user(runtime.database(), token)
        del user
        cap = max(1, min(200, int(limit)))
        rows, total = runtime.database().command_history(
            agent_id.strip() or None,
            limit=cap,
            offset=max(0, int(offset)),
            status=status.strip() or None,
            query=query.strip() or None,
        )
        return {
            "commands": [command_to_dict(row, full_output=False) for row in rows],
            "total": total,
            "limit": cap,
            "offset": max(0, int(offset)),
        }

    def _cancel_command(command_id: str) -> dict[str, Any]:
        token = _access_token_from_context()
        user = _require_user(runtime.database(), token)
        _require_operator(user, "cancel_command")
        return runtime.cancel_command(command_id.strip(), user)

    def _retry_command(command_id: str) -> dict[str, Any]:
        token = _access_token_from_context()
        user = _require_user(runtime.database(), token)
        _require_operator(user, "retry_command")
        with runtime.database().connection() as conn:
            row = conn.execute(
                "SELECT * FROM commands WHERE id = ?", (command_id.strip(),)
            ).fetchone()
        if row is None:
            raise ToolError("Command not found.")
        if row["status"] not in {"failed", "cancelled"}:
            raise ToolError("Only failed or cancelled commands can be retried.")
        return runtime.queue_command(
            row["agent_id"],
            row["kind"],
            loads(row["args"], {}),
            user,
            audit_action="command.retried",
            extra_detail={"original_command_id": row["id"]},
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

    # -- rollout helpers ----------------------------------------------------

    def _list_rollouts() -> dict[str, Any]:
        token = _access_token_from_context()
        _require_user(runtime.database(), token)
        return {"rollouts": runtime.database().list_agent_rollouts()}

    def _inspect_rollout(rollout_id: str) -> dict[str, Any]:
        token = _access_token_from_context()
        _require_user(runtime.database(), token)
        rollout = runtime.database().get_agent_rollout(rollout_id.strip())
        if rollout is None:
            raise ToolError("Rollout not found.")
        agents = runtime.database().get_rollout_agents(rollout["id"])
        return {
            **rollout,
            "agents": agents,
            "summary": {
                "total": len(agents),
                "pending": sum(1 for a in agents if a["status"] == "pending"),
                "directed": sum(1 for a in agents if a["status"] == "directed"),
                "succeeded": sum(1 for a in agents if a["status"] == "succeeded"),
                "failed": sum(1 for a in agents if a["status"] == "failed"),
            },
        }

    def _list_update_profiles() -> dict[str, Any]:
        token = _access_token_from_context()
        _require_user(runtime.database(), token)
        database = runtime.database()
        items = []
        for profile in database.list_profiles():
            profile_id = profile["id"]
            with database.connection() as conn:
                row = conn.execute(
                    "SELECT agent_version, COUNT(*) AS n FROM agents WHERE profile_id = ? GROUP BY agent_version ORDER BY n DESC LIMIT 1",
                    (profile_id,),
                ).fetchone()
            items.append(
                {
                    "profile_id": profile_id,
                    "slug": profile["slug"],
                    "name": profile["name"],
                    "is_system": bool(profile["is_system"]),
                    "agent_count": database.count_profile_agents(profile_id),
                    "target_version": database.get_profile_agent_version(profile_id),
                    "deployed_version": row["agent_version"] if row else "",
                }
            )
        return {"profiles": items}

    def _create_rollout(
        profile_id: str,
        target_version: str,
        batch_size: int = 1,
        validation: bool = False,
        validation_seconds: int = 300,
    ) -> dict[str, Any]:
        from . import selfupdate
        from .server import _prepare_agent_releases, _rollout_release, advance_rollout

        token = _access_token_from_context()
        user = _require_user(runtime.database(), token)
        _require_admin(user, "create_rollout")
        database = runtime.database()
        config = runtime.settings()
        profile = database.get_profile_by_id(profile_id.strip())
        if profile is None:
            raise ToolError("Profile not found.")
        version = str(target_version).strip()
        if not version:
            raise ToolError("Target version is required.")
        with database.connection() as conn:
            existing = conn.execute(
                "SELECT id, status FROM agent_rollouts WHERE profile_id = ? AND status IN ('active', 'paused') ORDER BY created_at DESC LIMIT 1",
                (profile["id"],),
            ).fetchone()
        if existing is not None:
            raise ToolError(
                f"A {existing['status']} rollout ({existing['id']}) already exists for "
                "this profile; complete or delete it first."
            )
        if _rollout_release(database, version) is None:
            # The target wheel may not be in the store yet — stage it from the
            # update feed before giving up.
            try:
                _prepare_agent_releases(
                    database,
                    runtime.store(),
                    config,
                    actor=user["username"],
                    versions={version},
                )
            except selfupdate.UpdateError:
                _LOG.debug("could not stage rollout target from feed", exc_info=True)
            if _rollout_release(database, version) is None:
                raise ToolError(
                    "Target version is not available in the agent store, and the "
                    "update feed could not stage it."
                )
        rollout = database.create_agent_rollout(
            profile["id"],
            version,
            batch_size=int(batch_size),
            validation=bool(validation),
            validation_seconds=int(validation_seconds),
        )
        with database.connection() as conn:
            rows = conn.execute(
                "SELECT id FROM agents WHERE profile_id = ?", (profile["id"],)
            ).fetchall()
        position = 0
        for row in rows:
            database.ensure_rollout_agent(rollout["id"], row["id"], position)
            position += 1
        advance_rollout(rollout["id"], database, config)
        database.audit(
            user["username"],
            "agent-update.rollout.create",
            version,
            {
                "profile_id": profile["id"],
                "batch_size": int(batch_size),
                "validation": bool(validation),
                "agent_count": position,
            },
        )
        return database.get_agent_rollout(rollout["id"])

    def _set_rollout_status(rollout_id: str, status: str) -> dict[str, Any]:
        from .server import advance_rollout

        token = _access_token_from_context()
        user = _require_user(runtime.database(), token)
        _require_admin(user, "set_rollout_status")
        database = runtime.database()
        rollout = database.get_agent_rollout(rollout_id.strip())
        if rollout is None:
            raise ToolError("Rollout not found.")
        if rollout["status"] not in ("active", "paused"):
            raise ToolError("Rollout is not active or paused.")
        normalized = str(status).strip().lower()
        if normalized not in ("active", "paused", "completed", "cancelled"):
            raise ToolError(
                "status must be one of active, paused, completed, cancelled "
                "(got %r)" % status
            )
        database.update_agent_rollout_status(
            rollout["id"],
            normalized,
            utcnow_iso() if normalized == "completed" else "",
        )
        database.audit(
            user["username"],
            "agent-update.rollout.status",
            rollout["id"],
            {"status": normalized},
        )
        if normalized == "active":
            # Resume immediately instead of waiting for the next background sweep.
            advance_rollout(rollout["id"], database, runtime.settings())
        result = database.get_agent_rollout(rollout["id"])
        return result if result is not None else {"id": rollout["id"]}

    def _retry_rollout(rollout_id: str) -> dict[str, Any]:
        from .server import advance_rollout

        token = _access_token_from_context()
        user = _require_user(runtime.database(), token)
        _require_admin(user, "retry_rollout")
        database = runtime.database()
        rollout = database.get_agent_rollout(rollout_id.strip())
        if rollout is None:
            raise ToolError("Rollout not found.")
        if rollout["status"] not in ("active", "paused"):
            raise ToolError("Rollout is not active or paused.")
        failed = database.get_rollout_agents_by_status(rollout["id"], "failed")
        for agent_id in failed:
            with database.transaction() as conn:
                conn.execute(
                    "UPDATE agent_rollout_agents SET status = 'pending', directed_at = NULL, completed_at = NULL, last_error = '' WHERE rollout_id = ? AND agent_id = ?",
                    (rollout["id"], agent_id),
                )
        advance_rollout(rollout["id"], database, runtime.settings())
        database.audit(
            user["username"],
            "agent-update.rollout.retry",
            rollout["id"],
            {"failed": len(failed)},
        )
        return database.get_agent_rollout(rollout["id"])

    def _delete_rollout(rollout_id: str) -> dict[str, Any]:
        token = _access_token_from_context()
        user = _require_user(runtime.database(), token)
        _require_admin(user, "delete_rollout")
        database = runtime.database()
        rollout = database.get_agent_rollout(rollout_id.strip())
        if rollout is None:
            raise ToolError("Rollout not found.")
        database.delete_agent_rollout(rollout["id"])
        database.audit(
            user["username"],
            "agent-update.rollout.delete",
            rollout["id"],
            {"profile_id": rollout["profile_id"], "target_version": rollout["target_version"]},
        )
        return {"deleted": rollout["id"]}

    # -- release management helpers ------------------------------------------

    def _update_payload(config: Any, data: dict[str, Any]) -> dict[str, Any]:
        """Decorate a raw feed check the way the admin Updates panel does."""
        from . import selfupdate, updates

        return updates.decorate_status(
            data,
            check_interval_hours=config.update_check_hours,
            state=selfupdate.read_state(config.update_state_path),
            restart_pending=selfupdate.restart_pending(config.update_restart_path),
        )

    def _check_feed(
        config: Any,
        user: dict[str, Any],
        database: Database,
        action: str,
        force: bool,
    ) -> tuple[dict[str, Any], bool]:
        """Check the update feed, sharing the app's TTL cache with the dashboard."""
        from . import updates

        if not config.update_feed:
            return updates.check_update(""), False
        cache = runtime.update_cache()
        now = time.monotonic()
        ttl = config.update_check_hours * 3600
        if force or cache["data"] is None or now - cache["at"] > ttl:
            data = updates.check_update(config.update_feed)
            cache["data"] = data
            cache["at"] = now
            database.audit(
                user["username"],
                action,
                updates.sanitize_feed(config.update_feed),
                {
                    "latest_version": data.get("latest_version", ""),
                    "update_available": bool(data.get("update_available")),
                    "feed_state": data.get("feed_state", ""),
                    "error": updates.sanitize_error(data.get("error", "")),
                },
            )
            return data, True
        return cache["data"], False

    def _server_update_status(force: bool) -> dict[str, Any]:
        token = _access_token_from_context()
        user = _require_user(runtime.database(), token)
        _require_admin(user, "server_update_status")
        config = runtime.settings()
        data, _checked = _check_feed(
            config, user, runtime.database(), "update.check", bool(force)
        )
        return _update_payload(config, data)

    def _server_update_apply(version: str) -> dict[str, Any]:
        from . import selfupdate, updates
        from .server import _publish_agent_wheel

        token = _access_token_from_context()
        user = _require_user(runtime.database(), token)
        _require_admin(user, "server_update_apply")
        database = runtime.database()
        config = runtime.settings()
        store = runtime.store()
        target = str(version or "").strip().lstrip("vV")
        if not target:
            raise ToolError("version is required.")
        if not config.update_feed:
            raise ToolError("No update feed is configured.")
        data, _checked = _check_feed(config, user, database, "update.check", True)
        decorated = _update_payload(config, data)
        if not decorated.get("update_available"):
            raise ToolError("No newer release is available.")
        latest = str(decorated.get("latest_version") or "")
        if updates.parse_version(target) != updates.parse_version(latest):
            raise ToolError(
                f"Target version {target or '(empty)'} is not the latest available "
                f"release ({latest})."
            )
        if updates.parse_version(target) <= updates.parse_version(_PACKAGE_VERSION):
            raise ToolError("That version is already installed.")
        if not decorated.get("apply_available"):
            raise ToolError(
                str(
                    decorated.get("apply_disabled_reason")
                    or "The update cannot be applied."
                )
            )

        def publish_agent_wheel(**kwargs: Any) -> Any:
            if not config.store_enabled:
                return None
            kwargs["wheel_path"] = kwargs.pop("wheel")
            return _publish_agent_wheel(
                database,
                store,
                actor=user["username"],
                **kwargs,
            )

        try:
            result = selfupdate.apply_update(
                decorated,
                version=target,
                release_root=config.update_release_path,
                current_link=config.update_current_path,
                trigger_path=config.update_restart_path,
                state_path=config.update_state_path,
                max_bytes=config.update_download_max_mb * 1024 * 1024,
                publisher=publish_agent_wheel,
            )
        except selfupdate.UpdateError as exc:
            database.audit(
                user["username"],
                "update.apply",
                target,
                {"status": "failed", "error": updates.sanitize_error(exc)},
            )
            raise
        database.audit(
            user["username"],
            "update.apply",
            target,
            {
                "status": result.get("status", ""),
                "previous_version": result.get("previous_version", ""),
                "sha256": result.get("sha256", ""),
                "size": result.get("size", 0),
                "restart_requested": bool(result.get("restart_requested")),
                "agent_release_id": result.get("agent_release_id", ""),
                "agent_publish_error": result.get("agent_publish_error", ""),
            },
        )
        return {
            **result,
            "warning": (
                "The control server restarts to activate the new release; this MCP "
                "session and the dashboard drop briefly. Reconnect after the restart."
            ),
        }

    def _server_update_rollback() -> dict[str, Any]:
        from . import selfupdate, updates

        token = _access_token_from_context()
        user = _require_user(runtime.database(), token)
        _require_admin(user, "server_update_rollback")
        database = runtime.database()
        config = runtime.settings()
        try:
            result = selfupdate.rollback_update(
                release_root=config.update_release_path,
                current_link=config.update_current_path,
                trigger_path=config.update_restart_path,
                state_path=config.update_state_path,
            )
        except selfupdate.UpdateError as exc:
            database.audit(
                user["username"],
                "update.rollback",
                "",
                {"status": "failed", "error": updates.sanitize_error(exc)},
            )
            raise
        database.audit(
            user["username"],
            "update.rollback",
            str(result.get("version") or ""),
            {
                "status": result.get("status", ""),
                "rolled_back_from": result.get("rolled_back_from", ""),
                "restart_requested": bool(result.get("restart_requested")),
            },
        )
        cached = runtime.update_cache().get("data")
        data = cached if isinstance(cached, dict) else updates.check_update("")
        return {**result, "update": _update_payload(config, data)}

    def _import_agent_releases(
        prune: bool,
        versions: list[str] | None,
    ) -> dict[str, Any]:
        from . import selfupdate, updates
        from .server import _prepare_agent_releases

        token = _access_token_from_context()
        user = _require_user(runtime.database(), token)
        _require_admin(user, "import_agent_releases")
        database = runtime.database()
        config = runtime.settings()
        if not config.store_enabled:
            raise ToolError("The package store is disabled.")
        wanted = {str(v).strip() for v in (versions or []) if str(v).strip()}
        try:
            result = _prepare_agent_releases(
                database,
                runtime.store(),
                config,
                actor=user["username"],
                versions=wanted or None,
                prune=bool(prune),
            )
        except selfupdate.UpdateError as exc:
            database.audit(
                user["username"],
                "agent-update.prepare",
                updates.sanitize_feed(config.update_feed),
                {"status": "failed", "error": str(exc)},
            )
            raise
        database.audit(
            user["username"],
            "agent-update.prepare",
            updates.sanitize_feed(config.update_feed),
            {
                "prepared": [item["version"] for item in result["prepared"]],
                "skipped": result["skipped"],
                "failed": result["failed"],
                "pruned": [item["version"] for item in result.get("pruned", [])],
            },
        )
        return result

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
            "Queue a command for an agent and return immediately with the queued command "
            "row (status 'queued'). Kinds: shell (args: command, shell=bash|powershell|cmd, "
            "timeout=5-300s), power (action=shutdown|reboot|cancel, delay), service "
            "(action, name), refresh, docker, discovery, package, managed_configs, domain "
            "(admin only). The agent picks commands up on its next heartbeat (typically "
            "within a minute); poll get_command for the result. Operator access required; "
            "server policy, agent local ceilings, and per-kind gates still apply."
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
        name="get_command",
        title="Get command",
        description=(
            "Return one command's status and bounded output (stdout/stderr tails, default "
            "8 KB each; set tail_chars up to 65536). Poll this after dispatch_command until "
            "the status is terminal (succeeded/failed/cancelled). Any signed-in user."
        ),
        annotations={
            "readOnlyHint": True,
            "idempotentHint": True,
            "destructiveHint": False,
        },
    )
    def get_command(command_id: str, tail_chars: int = 8192) -> dict[str, Any]:
        return _tool_body(_get_command, "get_command")(command_id, tail_chars)

    @mcp_server.tool(
        name="list_commands",
        title="List commands",
        description=(
            "Return command history (newest first), fleet-wide or for one agent, filtered by "
            "status or free-text query. Output is preview-truncated; use get_command for the "
            "full bounded output of one command. Any signed-in user."
        ),
        annotations={
            "readOnlyHint": True,
            "idempotentHint": True,
            "destructiveHint": False,
        },
    )
    def list_commands(
        agent_id: str = "",
        status: str = "",
        query: str = "",
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        return _tool_body(_list_commands, "list_commands")(
            agent_id, status, query, limit, offset
        )

    @mcp_server.tool(
        name="cancel_command",
        title="Cancel command",
        description="Cancel a command that is still queued (not yet dispatched). Operator access required.",
        annotations={
            "readOnlyHint": False,
            "idempotentHint": True,
            "destructiveHint": True,
        },
    )
    def cancel_command(command_id: str) -> dict[str, Any]:
        return _tool_body(_cancel_command, "cancel_command")(command_id)

    @mcp_server.tool(
        name="retry_command",
        title="Retry command",
        description=(
            "Re-queue a failed or cancelled command with its original arguments (creates a "
            "new command). Operator access required."
        ),
        annotations={
            "readOnlyHint": False,
            "idempotentHint": False,
            "destructiveHint": True,
        },
    )
    def retry_command(command_id: str) -> dict[str, Any]:
        return _tool_body(_retry_command, "retry_command")(command_id)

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

    # -- rollout management tools --------------------------------------------

    @mcp_server.tool(
        name="list_rollouts",
        title="List rollouts",
        description="Return all agent update rollouts (newest first). Any signed-in user.",
        annotations={
            "readOnlyHint": True,
            "idempotentHint": True,
            "destructiveHint": False,
        },
    )
    def list_rollouts() -> dict[str, Any]:
        return _tool_body(_list_rollouts, "list_rollouts")()

    @mcp_server.tool(
        name="inspect_rollout",
        title="Inspect rollout",
        description=(
            "Return one rollout with its per-agent progress (status, versions, errors) and a "
            "pending/directed/succeeded/failed summary. Any signed-in user."
        ),
        annotations={
            "readOnlyHint": True,
            "idempotentHint": True,
            "destructiveHint": False,
        },
    )
    def inspect_rollout(rollout_id: str) -> dict[str, Any]:
        return _tool_body(_inspect_rollout, "inspect_rollout")(rollout_id)

    @mcp_server.tool(
        name="list_update_profiles",
        title="List update profiles",
        description=(
            "Return the agent profiles with agent counts, target version, and the most "
            "deployed version — use this to pick a profile for create_rollout. Any signed-in user."
        ),
        annotations={
            "readOnlyHint": True,
            "idempotentHint": True,
            "destructiveHint": False,
        },
    )
    def list_update_profiles() -> dict[str, Any]:
        return _tool_body(_list_update_profiles, "list_update_profiles")()

    @mcp_server.tool(
        name="create_rollout",
        title="Create rollout",
        description=(
            "Create an agent update rollout for one profile: every agent on the profile is "
            "queued and the first batch (batch_size agents) is directed at target_version "
            "immediately. If the target wheel is not in the agent store yet it is staged from "
            "the update feed first. Fails when the profile already has an active or paused "
            "rollout. Admins only."
        ),
        annotations={
            "readOnlyHint": False,
            "idempotentHint": False,
            "destructiveHint": True,
        },
    )
    def create_rollout(
        profile_id: str,
        target_version: str,
        batch_size: int = 1,
        validation: bool = False,
        validation_seconds: int = 300,
    ) -> dict[str, Any]:
        return _tool_body(_create_rollout, "create_rollout")(
            profile_id,
            target_version,
            batch_size,
            validation,
            validation_seconds,
        )

    @mcp_server.tool(
        name="set_rollout_status",
        title="Set rollout status",
        description=(
            "Change an active or paused rollout's status: 'active' resumes a paused rollout "
            "(directing the next batch immediately), 'paused' holds it, 'completed' or "
            "'cancelled' ends it. Agents already directed are unaffected by pausing. "
            "Admins only."
        ),
        annotations={
            "readOnlyHint": False,
            "idempotentHint": False,
            "destructiveHint": True,
        },
    )
    def set_rollout_status(rollout_id: str, status: str) -> dict[str, Any]:
        return _tool_body(_set_rollout_status, "set_rollout_status")(rollout_id, status)

    @mcp_server.tool(
        name="retry_rollout",
        title="Retry rollout",
        description=(
            "Reset all failed agents in an active or paused rollout to pending and advance "
            "it again, so they are re-directed at the target version. Admins only."
        ),
        annotations={
            "readOnlyHint": False,
            "idempotentHint": False,
            "destructiveHint": True,
        },
    )
    def retry_rollout(rollout_id: str) -> dict[str, Any]:
        return _tool_body(_retry_rollout, "retry_rollout")(rollout_id)

    @mcp_server.tool(
        name="delete_rollout",
        title="Delete rollout",
        description="Delete a rollout and its per-agent records (any status). Admins only.",
        annotations={
            "readOnlyHint": False,
            "idempotentHint": True,
            "destructiveHint": True,
        },
    )
    def delete_rollout(rollout_id: str) -> dict[str, Any]:
        return _tool_body(_delete_rollout, "delete_rollout")(rollout_id)

    # -- release management tools --------------------------------------------

    @mcp_server.tool(
        name="server_update_status",
        title="Server update status",
        description=(
            "Return the control server's update status: installed version, latest feed "
            "release, and whether an update or rollback can be applied. Reuses the "
            "dashboard's cached check unless it is stale or force is set. Admins only."
        ),
        annotations={
            "readOnlyHint": True,
            "idempotentHint": True,
            "destructiveHint": False,
        },
    )
    def server_update_status(force: bool = False) -> dict[str, Any]:
        return _tool_body(_server_update_status, "server_update_status")(force)

    @mcp_server.tool(
        name="server_update_apply",
        title="Apply server update",
        description=(
            "Self-update the control server to the latest feed release: stages the new "
            "release, publishes the matching agent wheel to the store, switches the "
            "current release, and requests a service restart. Only the latest feed "
            "release can be applied. WARNING: the server restarts, dropping this MCP "
            "session and the dashboard briefly. Admins only."
        ),
        annotations={
            "readOnlyHint": False,
            "idempotentHint": False,
            "destructiveHint": True,
        },
    )
    def server_update_apply(version: str) -> dict[str, Any]:
        return _tool_body(_server_update_apply, "server_update_apply")(version)

    @mcp_server.tool(
        name="server_update_rollback",
        title="Rollback server update",
        description=(
            "Switch the control server back to the previous recorded release and "
            "request a service restart (the session drops briefly). Fails when no "
            "rollback target is recorded. Admins only."
        ),
        annotations={
            "readOnlyHint": False,
            "idempotentHint": False,
            "destructiveHint": True,
        },
    )
    def server_update_rollback() -> dict[str, Any]:
        return _tool_body(_server_update_rollback, "server_update_rollback")()

    @mcp_server.tool(
        name="import_agent_releases",
        title="Import agent releases",
        description=(
            "Download agent wheels from the update feed into the local package store "
            "(the store rollouts serve from). Pass specific versions to stage only "
            "those; with none, every feed release is staged. prune also trims the "
            "store to deployed/rollout/keep versions. Admins only."
        ),
        annotations={
            "readOnlyHint": False,
            "idempotentHint": True,
            "destructiveHint": False,
        },
    )
    def import_agent_releases(
        prune: bool = True,
        versions: list[str] | None = None,
    ) -> dict[str, Any]:
        return _tool_body(_import_agent_releases, "import_agent_releases")(
            prune, versions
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
