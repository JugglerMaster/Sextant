"""Tests for the embedded MCP server (sextant_control.mcp_server) and the /mcp surface."""

from __future__ import annotations

import json

import time

import pytest
from sextant_control import mcp_server
from sextant_control.db import loads, utcnow_iso
from sextant_control.mcp_server import (
    mint_mcp_token,
    verify_mcp_token,
    mcp_access_allowed,
    configure_tests_tool,
    _b64encode,
    _token_key,
)


def _craft_token(secret_key, sub, exp):
    import hashlib
    import hmac
    import json
    import secrets
    body = json.dumps(
        {"sub": sub, "scope": "mcp", "exp": exp, "jti": secrets.token_hex(12)},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    signature = hmac.new(_token_key(secret_key), body, hashlib.sha256).digest()
    return f"{_b64encode(body)}.{_b64encode(signature)}"


from tests.helpers import headers, enroll_agent, login

SECRET = b"test-secret-key-that-is-long-enough"


def test_token_mint_and_verify_roundtrip():
    token, exp = mint_mcp_token(SECRET, "admin", ttl_minutes=5)
    claims = verify_mcp_token(token, SECRET)
    assert claims["sub"] == "admin"
    assert claims["scope"] == "mcp"
    assert claims["exp"] == exp


def test_verify_rejects_tampered_signature():
    token, _exp = mint_mcp_token(SECRET, "admin", ttl_minutes=5)
    bad = "not-a-signature." + token.split(".", 1)[1]
    assert verify_mcp_token(bad, SECRET) is None


def test_verify_rejects_expired_token():
    token = _craft_token(SECRET, "admin", int(time.time()) - 60)
    assert verify_mcp_token(token, SECRET) is None


def test_verify_rejects_wrong_secret():
    token, _exp = mint_mcp_token(SECRET, "admin", ttl_minutes=5)
    assert verify_mcp_token(token, SECRET + b"-other-secret") is None


def test_access_gate_is_off_by_default():
    allowed, reason = mcp_access_allowed(
        mcp_server.Settings(data_dir="/tmp", static_dir="/tmp", secret_key=SECRET),
        {},
    )
    assert allowed is False
    assert reason


def test_access_gate_dashboard_toggle_enables():
    from sextant_control.config import Settings
    allowed, _reason = mcp_access_allowed(
        Settings(data_dir="/tmp", static_dir="/tmp", secret_key=SECRET),
        {"mcp": {"enabled": True}},
    )
    if mcp_server.is_available():
        assert allowed is True
    else:
        # no SDK installed — never allowed
        assert allowed is False


def test_access_gate_env_var_override():
    import os
    from sextant_control.config import Settings
    os.environ["SEXTANT_MCP_ENABLED"] = "true"
    try:
        allowed, _reason = mcp_access_allowed(
            Settings(data_dir="/tmp", static_dir="/tmp", secret_key=SECRET),
            {"mcp": {"enabled": False}},
        )
        if mcp_server.is_available():
            assert allowed is True  # env var wins
        else:
            assert allowed is False
    finally:
        os.environ.pop("SEXTANT_MCP_ENABLED", None)


def test_configure_tests_tool_missing_checkout(tmp_path):
    from sextant_control.config import Settings
    assert configure_tests_tool(Settings(data_dir="/tmp", static_dir="/tmp", secret_key=SECRET))["available"] is False
    assert configure_tests_tool(
        Settings(data_dir="/tmp", static_dir="/tmp", secret_key=SECRET, mcp_test_checkout=str(tmp_path / "nope"))
    )["available"] is False


def test_configure_tests_tool_with_checkout(tmp_path):
    from sextant_control.config import Settings
    (tmp_path / "tests").mkdir()
    out = configure_tests_tool(
        Settings(data_dir="/tmp", static_dir="/tmp", secret_key=SECRET, mcp_test_checkout=str(tmp_path))
    )
    assert out["available"] is True
    assert out["checkout"] == str(tmp_path)


def test_run_tests_reports_failure_for_missing_checkout(tmp_path):
    out = mcp_server.run_tests(tmp_path / "does-not-exist", selector="")
    assert out["available"] is False


def test_run_tests_reports_missing_venv(tmp_path):
    (tmp_path / "tests").mkdir()
    out = mcp_server.run_tests(str(tmp_path), selector="")
    assert out["available"] is False
    assert "checkout venv not found" in out["reason"]


# ─── Integration ─────────────────────────────────────────────────


def _mcp_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }


def _mcp_post(client, method: str, params: dict, token: str):
    return client.post(
        "/mcp/",
        headers=_mcp_headers(token),
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
    )


def test_mcp_handoff_requires_authentication(client):
    response = client.get("/mcp/auth", follow_redirects=False)
    assert response.status_code in (302, 307)


def test_mcp_handoff_page_renders_consent(client, admin, db):
    # enable MCP in the per-test DB
    db.set_system_settings({"mcp": {"enabled": True}}, "system")
    response = client.get("/mcp/auth")
    assert response.status_code == 200
    assert "Allow access and issue token" in response.text
    assert "Allow" in response.text


def test_mcp_handoff_issues_token_and_audits_it(client, admin, db):
    db.set_system_settings({"mcp": {"enabled": True}}, "system")
    # token in header form
    response = client.post(
        "/mcp/auth",
        headers={"x-csrf-token": admin["csrf"]},
        json={"csrf": admin["csrf"]},
    )
    assert response.status_code == 200
    assert "Bearer token issued" in response.text
    token = response.text.split('<span class="token">')[1].split("</span>")[0].strip()
    rows, _total = db.audit_history(limit=50, actor="admin", action="mcp.token_issued")
    assert any(row["action"] == "mcp.token_issued" for row in rows)

    # token is valid for initialize
    r = _mcp_post(client, "initialize", {"protocolVersion": "2025-06-18", "clientInfo": {"name": "t", "version": "1"}}, token)
    assert r.status_code == 200


def test_mcp_tools_require_bearer_token_and_roles(client, admin, db):
    db.set_system_settings({"mcp": {"enabled": True}}, "system")
    response = _mcp_post(
        client,
        "tools/call",
        {"name": "inspect_fleet", "arguments": {}},
        "invalid-token",
    )
    assert response.status_code == 401
    assert "invalid or expired" in response.text.lower()

    response = _mcp_post(
        client,
        "tools/call",
        {"name": "inspect_fleet", "arguments": {}},
        "nonsense-token",
    )
    assert response.status_code == 401
    assert "invalid or expired" in response.text.lower()


def test_mcp_expired_token_gets_actionable_message(client, admin, db):
    db.set_system_settings({"mcp": {"enabled": True}}, "system")
    expired = _craft_token(SECRET, "admin", int(time.time()) - 60)
    response = _mcp_post(
        client,
        "initialize",
        {"protocolVersion": "2025-06-18", "clientInfo": {"name": "t", "version": "1"}},
        expired,
    )
    assert response.status_code == 401
    assert "expired" in response.text.lower()
    assert "/mcp/auth" in response.text


def test_mcp_inspect_fleet_via_tool_call(client, admin, db, monkeypatch):
    monkeypatch.setattr("sextant_control.server.send_magic_packet", lambda *a, **k: 3)
    db.set_system_settings({"mcp": {"enabled": True}}, "system")
    # session 1: issue token
    response = client.post(
        "/mcp/auth",
        headers={"x-csrf-token": admin["csrf"]},
        json={"csrf": admin["csrf"]},
    )
    token = response.text.split('<span class="token">')[1].split("</span>")[0].strip()

    # tools/list
    r = _mcp_post(client, "tools/list", {}, token)
    assert r.status_code == 200
    tools = json.loads(r.text.split("data: ", 1)[1])["result"]["tools"]
    names = [t["name"] for t in tools]
    assert "inspect_fleet" in names
    assert "inspect_agent" in names
    assert "tests_run_suite" in names

    # tools/call
    r = _mcp_post(client, "tools/call", {"name": "inspect_fleet", "arguments": {}}, token)
    assert r.status_code == 200
    assert "stats" in r.text


def test_mcp_agent_inspect_missing_agent_is_graceful(client, admin, db):
    db.set_system_settings({"mcp": {"enabled": True}}, "system")
    response = client.post(
        "/mcp/auth",
        headers={"x-csrf-token": admin["csrf"]},
        json={"csrf": admin["csrf"]},
    )
    token = response.text.split('<span class="token">')[1].split("</span>")[0].strip()

    response = _mcp_post(
        client,
        "tools/call",
        {"name": "inspect_agent", "arguments": {"agent_id": "does-not-exist"}},
        token,
    )
    assert "Agent not found" in response.text
    assert '"isError":true' in response.text


def test_mcp_inspect_agent_events_returns_event_log(client, admin, db, app):
    db.set_system_settings({"mcp": {"enabled": True}}, "system")
    response = client.post(
        "/mcp/auth",
        headers={"x-csrf-token": admin["csrf"]},
        json={"csrf": admin["csrf"]},
    )
    token = response.text.split('<span class="token">')[1].split("</span>")[0].strip()

    agent = enroll_agent(admin)
    agent_id = agent["agent_id"]
    db.record_agent_event(agent_id, "service", "info", "Service started", {"service": "sshd"})
    db.record_agent_event(agent_id, "update", "info", "Self update applied", {"status": "success"})

    r = _mcp_post(
        client,
        "tools/call",
        {"name": "inspect_agent_events", "arguments": {"agent_id": agent_id}},
        token,
    )
    assert r.status_code == 200, r.text
    payload = json.loads(r.text.split("data: ", 1)[1])["result"]
    events = payload["content"][0].get("text") and json.loads(payload["content"][0]["text"])
    titles = [event["title"] for event in (events or {}).get("events", [])]
    assert "Service started" in titles
    assert "Self update applied" in titles

    # Missing agent is a clean tool error, not a crash.
    r = _mcp_post(
        client,
        "tools/call",
        {"name": "inspect_agent_events", "arguments": {"agent_id": "does-not-exist"}},
        token,
    )
    assert "Agent not found" in r.text
    assert '"isError":true' in r.text


def test_mcp_dispatch_forbidden_for_viewer(client, admin, db):
    db.set_system_settings({"mcp": {"enabled": True}}, "system")
    # create a viewer
    viewer_password = "viewer password 123"
    created = client.post(
        "/api/users",
        json={"username": "mcpviewer", "display_name": "Viewer", "role": "viewer", "password": viewer_password},
        headers=headers(admin),
    )
    assert created.status_code == 200

    # viewer login flow — token from /mcp/auth
    from tests.helpers import login as login_helper
    viewer = login_helper(client, "mcpviewer", viewer_password)
    response = client.post(
        "/mcp/auth",
        headers={"x-csrf-token": viewer["csrf"]},
        json={"csrf": viewer["csrf"]},
    )
    assert response.status_code == 200
    token = response.text.split('<span class="token">')[1].split("</span>")[0].strip()

    response = _mcp_post(client, "tools/call", {
        "name": "dispatch_command",
        "arguments": {"agent_id": "some-agent", "kind": "refresh"},
    }, token)
    assert "operator access" in response.text or "forbidden" in response.text.lower()


def test_mcp_handoff_disabled_never_issues_token(client, admin, db):
    db.set_system_settings({"mcp": {"enabled": False}}, "system")
    response = client.post(
        "/mcp/auth",
        headers={"x-csrf-token": admin["csrf"]},
        json={"csrf": admin["csrf"]},
    )
    assert response.status_code == 403
    assert "mcp" in response.text.lower()


def test_mcp_tests_tool_reports_unavailable_without_checkout(client, admin, db):
    db.set_system_settings({"mcp": {"enabled": True}}, "system")
    response = client.post(
        "/mcp/auth",
        headers={"x-csrf-token": admin["csrf"]},
        json={"csrf": admin["csrf"]},
    )
    token = response.text.split('<span class="token">')[1].split("</span>")[0].strip()

    response = _mcp_post(
        client,
        "tools/call",
        {"name": "tests_run_suite", "arguments": {}},
        token,
    )
    assert "No dev checkout configured" in response.text


def test_mcp_disabled_returns_clean_403(client, admin, db):
    db.set_system_settings({"mcp": {"enabled": False}}, "system")
    response = _mcp_post(client, "initialize", {"protocolVersion": "2025-06-18", "clientInfo": {"name": "t", "version": "1"}}, "x")
    assert response.status_code == 403
    assert response.json()["detail"]


def test_mcp_unavailable_sdk_returns_clean_403(client, admin, db, monkeypatch):
    # Simulate the SDK never being installed: the gate must still deny with 403.
    import sextant_control.mcp_server as mcp

    monkeypatch.setattr(mcp, "is_available", lambda: False)
    db.set_system_settings({"mcp": {"enabled": True}}, "system")
    response = _mcp_post(client, "initialize", {"protocolVersion": "2025-06-18", "clientInfo": {"name": "t", "version": "1"}}, "x")
    assert response.status_code == 403


# ─── Persistence of the MCP toggle through the settings pipeline ─────────────


def test_system_settings_serialize_includes_mcp_section(client, admin):
    response = client.get("/api/system/settings", headers=headers(admin))
    assert response.status_code == 200, response.text
    data = response.json()
    assert "mcp" in data
    assert data["mcp"]["sdk_available"] == mcp_server.is_available()
    assert isinstance(data["mcp"]["enabled"], bool)
    assert "tests_available" in data["mcp"]


def test_system_settings_patch_persists_mcp_enabled_toggle(client, admin):
    response = client.patch(
        "/api/system/settings",
        json={"mcp": {"enabled": True}},
        headers=headers(admin),
    )
    assert response.status_code == 200, response.text
    assert response.json()["mcp"]["enabled"] is True

    # GET confirms the persisted value
    response = client.get("/api/system/settings", headers=headers(admin))
    assert response.status_code == 200
    assert response.json()["mcp"]["enabled"] is True

    # PATCH off flips it back
    response = client.patch(
        "/api/system/settings",
        json={"mcp": {"enabled": False}},
        headers=headers(admin),
    )
    assert response.status_code == 200, response.text
    assert response.json()["mcp"]["enabled"] is False


# ─── Command tools ─────────────────────────────────────────────────


def _issue_mcp_token(client, session: dict) -> str:
    response = client.post(
        "/mcp/auth",
        headers={"x-csrf-token": session["csrf"]},
        json={"csrf": session["csrf"]},
    )
    assert response.status_code == 200, response.text
    return response.text.split('<span class="token">')[1].split("</span>")[0].strip()


def _tool_payload(client, token: str, name: str, arguments: dict):
    """Call a tool and return the raw MCP result envelope."""
    response = _mcp_post(client, "tools/call", {"name": name, "arguments": arguments}, token)
    assert response.status_code == 200, response.text
    return json.loads(response.text.split("data: ", 1)[1])["result"]


def _tool_data(client, token: str, name: str, arguments: dict):
    """Call a tool and return the decoded JSON payload (fails on tool errors)."""
    result = _tool_payload(client, token, name, arguments)
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


def _tool_error_text(result) -> str:
    assert result.get("isError"), result
    # Tool errors carry a plain-text message (e.g. "Error executing tool X: ...").
    return str(result["content"][0]["text"]).lower()


def _create_user(client, admin, username: str, role: str, password: str) -> dict:
    from tests.helpers import login as login_helper

    created = client.post(
        "/api/users",
        json={"username": username, "display_name": role.title(), "role": role, "password": password},
        headers=headers(admin),
    )
    assert created.status_code == 200, created.text
    return login_helper(client, username, password)


def test_mcp_dispatch_shell_and_get_command(client, admin, db):
    db.set_system_settings({"mcp": {"enabled": True}}, "system")
    token = _issue_mcp_token(client, admin)
    agent = enroll_agent(admin)

    command = _tool_data(
        client,
        token,
        "dispatch_command",
        {
            "agent_id": agent["agent_id"],
            "kind": "shell",
            "args": {"command": "echo hello", "shell": "bash", "timeout": 30},
        },
    )
    assert command["status"] == "queued"
    command_id = command["id"]

    # Simulate the agent executing the command and reporting the result.
    with db.transaction() as conn:
        conn.execute(
            "UPDATE commands SET status = 'succeeded', exit_code = 0, stdout = ?, completed_at = ?"
            " WHERE id = ?",
            ("hello\n", utcnow_iso(), command_id),
        )

    result = _tool_data(client, token, "get_command", {"command_id": command_id})
    assert result["command"]["status"] == "succeeded"
    assert result["command"]["stdout"] == "hello\n"
    assert result["command"]["stdout_truncated"] is False
    assert result["command"]["stdout_size"] == 6

    # A missing command is a clean tool error.
    result = _tool_payload(client, token, "get_command", {"command_id": "cmd_nope"})
    assert "not found" in _tool_error_text(result)


def test_mcp_get_command_output_is_bounded(client, admin, db):
    db.set_system_settings({"mcp": {"enabled": True}}, "system")
    token = _issue_mcp_token(client, admin)
    agent = enroll_agent(admin)
    command = _tool_data(
        client, token, "dispatch_command", {"agent_id": agent["agent_id"], "kind": "refresh"}
    )
    command_id = command["id"]
    big = "x" * 20000
    with db.transaction() as conn:
        conn.execute(
            "UPDATE commands SET status = 'succeeded', exit_code = 0, stdout = ? WHERE id = ?",
            (big, command_id),
        )

    result = _tool_data(
        client, token, "get_command", {"command_id": command_id, "tail_chars": 100}
    )
    assert result["command"]["stdout"] == big[-100:]
    assert result["command"]["stdout_truncated"] is True
    assert result["command"]["stdout_size"] == 20000

    # The default tail is 8 KB.
    result = _tool_data(client, token, "get_command", {"command_id": command_id})
    assert result["command"]["stdout"] == big[-8192:]
    assert result["command"]["stdout_truncated"] is True


def test_mcp_list_commands_filters(client, admin, db):
    db.set_system_settings({"mcp": {"enabled": True}}, "system")
    token = _issue_mcp_token(client, admin)
    agent = enroll_agent(admin)
    for _ in range(3):
        _tool_data(
            client, token, "dispatch_command", {"agent_id": agent["agent_id"], "kind": "refresh"}
        )

    result = _tool_data(client, token, "list_commands", {"agent_id": agent["agent_id"]})
    assert result["total"] == 3
    assert len(result["commands"]) == 3
    assert all(c["status"] == "queued" for c in result["commands"])

    result = _tool_data(
        client, token, "list_commands", {"agent_id": agent["agent_id"], "status": "running"}
    )
    assert result["total"] == 0

    result = _tool_data(client, token, "list_commands", {"query": "refresh"})
    assert result["total"] == 3

    result = _tool_data(client, token, "list_commands", {"agent_id": "does-not-exist"})
    assert result["total"] == 0


def test_mcp_cancel_queued_command(client, admin, db):
    db.set_system_settings({"mcp": {"enabled": True}}, "system")
    token = _issue_mcp_token(client, admin)
    agent = enroll_agent(admin)
    command = _tool_data(
        client,
        token,
        "dispatch_command",
        {
            "agent_id": agent["agent_id"],
            "kind": "shell",
            "args": {"command": "sleep 60", "shell": "bash"},
        },
    )
    command_id = command["id"]

    cancelled = _tool_data(client, token, "cancel_command", {"command_id": command_id})
    assert cancelled["status"] == "cancelled"
    assert "cancel" in cancelled["error"].lower()

    rows, total = db.audit_history(limit=20, action="command.cancelled")
    assert total == 1
    assert rows[0]["actor"] == "admin"

    # Cancelling again is a clean error.
    result = _tool_payload(client, token, "cancel_command", {"command_id": command_id})
    assert "queued" in _tool_error_text(result)


def test_mcp_retry_command_requeues(client, admin, db):
    db.set_system_settings({"mcp": {"enabled": True}}, "system")
    token = _issue_mcp_token(client, admin)
    agent = enroll_agent(admin)
    command = _tool_data(
        client,
        token,
        "dispatch_command",
        {
            "agent_id": agent["agent_id"],
            "kind": "shell",
            "args": {"command": "echo retry", "shell": "bash"},
        },
    )
    command_id = command["id"]
    with db.transaction() as conn:
        conn.execute(
            "UPDATE commands SET status = 'failed', error = 'boom', completed_at = ? WHERE id = ?",
            (utcnow_iso(), command_id),
        )

    retried = _tool_data(client, token, "retry_command", {"command_id": command_id})
    assert retried["status"] == "queued"
    new_id = retried["id"]
    assert new_id != command_id

    with db.connection() as conn:
        row = conn.execute("SELECT kind, args, created_by FROM commands WHERE id = ?", (new_id,)).fetchone()
    assert row["kind"] == "shell"
    assert loads(row["args"], {})["command"] == "echo retry"

    rows, total = db.audit_history(limit=20, action="command.retried")
    assert total == 1
    assert rows[0]["detail"].find(command_id) >= 0

    # The queued retry cannot itself be retried.
    result = _tool_payload(client, token, "retry_command", {"command_id": new_id})
    assert "failed or cancelled" in _tool_error_text(result)


def test_mcp_command_tools_role_gates(client, admin, db):
    db.set_system_settings({"mcp": {"enabled": True}}, "system")
    agent = enroll_agent(admin)
    admin_token = _issue_mcp_token(client, admin)
    command = _tool_data(
        client, admin_token, "dispatch_command", {"agent_id": agent["agent_id"], "kind": "refresh"}
    )
    command_id = command["id"]

    # Creating a user logs in as that user, which replaces the session cookie.
    reader = _create_user(client, admin, "mcpreader", "viewer", "reader password 123")
    reader_token = _issue_mcp_token(client, reader)

    # Any signed-in user can read commands.
    result = _tool_data(client, reader_token, "get_command", {"command_id": command_id})
    assert result["command"]["id"] == command_id
    result = _tool_data(client, reader_token, "list_commands", {})
    assert result["total"] >= 1

    # Operators are required for cancel/retry.
    for name in ("cancel_command", "retry_command"):
        result = _tool_payload(client, reader_token, name, {"command_id": command_id})
        assert "operator access" in _tool_error_text(result)


def test_mcp_dispatch_domain_requires_admin(client, admin, db):
    db.set_system_settings({"mcp": {"enabled": True}}, "system")
    agent = enroll_agent(admin)
    admin_token = _issue_mcp_token(client, admin)
    arguments = {"agent_id": agent["agent_id"], "kind": "domain", "args": {"action": "status"}}

    # Creating a user logs in as that user, which replaces the session cookie;
    # the admin's MCP token was already minted and stays valid.
    operator = _create_user(client, admin, "mcpnonadmin", "operator", "nonadmin password 1")
    operator_token = _issue_mcp_token(client, operator)

    result = _tool_payload(client, operator_token, "dispatch_command", arguments)
    assert "administrator" in _tool_error_text(result)

    # An admin passes the gate and the command queues.
    command = _tool_data(client, admin_token, "dispatch_command", arguments)
    assert command["status"] == "queued"
    assert command["kind"] == "domain"


# ─── Rollout tools ─────────────────────────────────────────────────


@pytest.fixture()
def feed_mcp(settings, monkeypatch):
    """Feed-stubbed app with MCP enabled; yields ``(client, admin, token)``.

    The TestClient stays open for the whole test so the app's lifespan — and
    the mounted MCP sub-app — is live when tools are called. (A closed
    TestClient still answers REST routes, but /mcp returns 503.)
    """
    import hashlib
    from dataclasses import replace
    from pathlib import Path

    from fastapi.testclient import TestClient

    from sextant_control import selfupdate, updates
    from sextant_control.server import create_app
    from tests.test_agent_rollouts import _feed_release

    feed = [_feed_release("0.9.1")]
    monkeypatch.setattr(updates, "list_releases", lambda feed_url, limit=30: feed)

    def fake_download(url, destination, **kwargs):
        data = b"wheel"
        Path(destination).write_bytes(data)
        return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    monkeypatch.setattr(selfupdate, "download_artifact", fake_download)
    app = create_app(replace(settings, update_feed="github:owner/repo"))
    with TestClient(app) as client:
        admin = login(client)
        client.app.state.db.set_system_settings({"mcp": {"enabled": True}}, "system")
        yield client, admin, _issue_mcp_token(client, admin)


def test_mcp_rollout_tools_full_cycle(feed_mcp):
    from tests.test_agent_rollouts import _enroll

    client, admin, token = feed_mcp
    _enroll(client, admin, count=2)
    db = client.app.state.db

    # Pick a profile.
    profiles = _tool_data(client, token, "list_update_profiles", {})
    workstation = next(
        p for p in profiles["profiles"] if p["profile_id"] == "prof_workstation"
    )
    assert workstation["agent_count"] == 2
    assert workstation["slug"] == "workstation"

    # Create a rollout.
    rollout = _tool_data(
        client,
        token,
        "create_rollout",
        {"profile_id": "prof_workstation", "target_version": "0.9.1", "batch_size": 1},
    )
    assert rollout["status"] == "active"
    assert rollout["target_version"] == "0.9.1"
    assert rollout["batch_size"] == 1
    rollout_id = rollout["id"]

    # A duplicate active rollout for the same profile is rejected.
    result = _tool_payload(
        client,
        token,
        "create_rollout",
        {"profile_id": "prof_workstation", "target_version": "0.9.1"},
    )
    assert "already exists" in _tool_error_text(result)

    detail = _tool_data(client, token, "inspect_rollout", {"rollout_id": rollout_id})
    assert detail["summary"] == {
        "total": 2,
        "pending": 1,
        "directed": 1,
        "succeeded": 0,
        "failed": 0,
    }

    # Pause.
    paused = _tool_data(
        client, token, "set_rollout_status", {"rollout_id": rollout_id, "status": "paused"}
    )
    assert paused["status"] == "paused"

    # Settle the first batch while the rollout is paused.
    with db.transaction() as conn:
        conn.execute(
            "UPDATE agent_rollout_agents SET status = 'succeeded', completed_at = ?"
            " WHERE rollout_id = ? AND position = 0",
            (utcnow_iso(), rollout_id),
        )

    # Resuming directs the next batch immediately.
    resumed = _tool_data(
        client, token, "set_rollout_status", {"rollout_id": rollout_id, "status": "active"}
    )
    assert resumed["status"] == "active"
    detail = _tool_data(client, token, "inspect_rollout", {"rollout_id": rollout_id})
    by_pos = {a["position"]: a for a in detail["agents"]}
    assert by_pos[1]["status"] == "directed"

    # The rollout shows up in the list, then gets deleted.
    listing = _tool_data(client, token, "list_rollouts", {})
    assert any(r["id"] == rollout_id for r in listing["rollouts"])

    deleted = _tool_data(client, token, "delete_rollout", {"rollout_id": rollout_id})
    assert deleted == {"deleted": rollout_id}
    listing = _tool_data(client, token, "list_rollouts", {})
    assert all(r["id"] != rollout_id for r in listing["rollouts"])

    # Missing rollouts are clean errors.
    result = _tool_payload(client, token, "inspect_rollout", {"rollout_id": "rollout_nope"})
    assert "not found" in _tool_error_text(result)


def test_mcp_retry_rollout_resets_failed_agents(feed_mcp):
    from tests.test_agent_rollouts import _enroll

    client, admin, token = feed_mcp
    _enroll(client, admin, count=1)
    db = client.app.state.db

    rollout = _tool_data(
        client,
        token,
        "create_rollout",
        {"profile_id": "prof_workstation", "target_version": "0.9.1"},
    )
    rollout_id = rollout["id"]

    # Simulate the update failing on the agent.
    with db.transaction() as conn:
        conn.execute(
            "UPDATE agent_rollout_agents SET status = 'failed', last_error = 'disk full'"
            " WHERE rollout_id = ?",
            (rollout_id,),
        )

    retried = _tool_data(client, token, "retry_rollout", {"rollout_id": rollout_id})
    assert retried["status"] == "active"
    detail = _tool_data(client, token, "inspect_rollout", {"rollout_id": rollout_id})
    assert detail["summary"]["failed"] == 0
    assert detail["summary"]["directed"] == 1

    rows, total = db.audit_history(limit=20, action="agent-update.rollout.retry")
    assert total == 1


def test_mcp_rollout_tools_require_admin(feed_mcp):
    client, admin, _ = feed_mcp
    operator = _create_user(client, admin, "mcpops", "operator", "mcpops password 1")
    token = _issue_mcp_token(client, operator)

    mutating = (
        ("create_rollout", {"profile_id": "prof_workstation", "target_version": "0.9.1"}),
        ("set_rollout_status", {"rollout_id": "rollout_x", "status": "paused"}),
        ("retry_rollout", {"rollout_id": "rollout_x"}),
        ("delete_rollout", {"rollout_id": "rollout_x"}),
    )
    for name, arguments in mutating:
        result = _tool_payload(client, token, name, arguments)
        assert "admin access" in _tool_error_text(result)

    # Read-only rollout tools are available to any signed-in user.
    _tool_data(client, token, "list_rollouts", {})
    _tool_data(client, token, "list_update_profiles", {})


# ─── Release management tools ──────────────────────────────────────


@pytest.fixture()
def release_mcp(settings, tmp_path, monkeypatch):
    """Feed- and self-update-stubbed app with MCP enabled.

    ``server_update_status``/``apply``/``rollback`` hit the stubbed feed and
    never touch the real release root; ``import_agent_releases`` downloads via
    the stubbed downloader. Yields ``(client, admin, token, calls)`` where
    ``calls`` records what the stubs were asked to do.
    """
    import hashlib
    from dataclasses import replace
    from pathlib import Path

    from fastapi.testclient import TestClient

    from sextant_control import selfupdate, updates
    from sextant_control.server import create_app

    config = replace(
        settings,
        update_feed="github:owner/repo",
        update_release_root=str(tmp_path / "releases"),
        update_current_link=str(tmp_path / "current"),
        update_restart_trigger=str(tmp_path / "restart-request"),
    )

    calls: dict[str, list] = {"applied": [], "rolled_back": [], "checked": 0}

    def fake_check(feed, **kwargs):
        calls["checked"] += 1
        asset = {
            "name": "sextant-9.9.9-py3-none-any.whl",
            "size": 128,
            "url": "https://example.test/sextant-9.9.9.whl",
            "sha256": "a" * 64,
            "arch": "",
            "kind": "wheel",
            "version": "9.9.9",
        }
        return {
            "enabled": True,
            "feed": "github:owner/repo",
            "feed_kind": "github",
            "feed_state": "ok",
            "current_version": "0.5.1",
            "latest_version": "9.9.9",
            "update_available": True,
            "url": "https://example.test/releases",
            "notes": "",
            "published_at": "",
            "assets": [asset],
            "selected_asset": asset,
            "hash_available": True,
            "apply_available": True,
            "apply_disabled_reason": "",
            "checked_at": "2026-12-15T00:00:00Z",
            "error": "",
        }

    monkeypatch.setattr(updates, "check_update", fake_check)

    def fake_apply(info, **kwargs):
        version = str(kwargs.get("version") or info.get("latest_version") or "")
        calls["applied"].append(version)
        return {
            "status": "switched",
            "version": version,
            "previous_version": "0.5.1",
            "sha256": "a" * 64,
            "size": 128,
            "restart_required": True,
            "restarting": True,
            "restart_requested": True,
            "instructions": "Restarting.",
        }

    monkeypatch.setattr(selfupdate, "apply_update", fake_apply)

    def fake_rollback(**kwargs):
        calls["rolled_back"].append(True)
        return {
            "status": "rolled_back",
            "version": "0.5.1",
            "rolled_back_from": "9.9.9",
            "restart_required": True,
            "restarting": True,
            "restart_requested": True,
            "instructions": "Restarting.",
        }

    monkeypatch.setattr(selfupdate, "rollback_update", fake_rollback)

    # import_agent_releases: feed listing + wheel download.
    from tests.test_agent_rollouts import _feed_release

    feed = [_feed_release("0.9.1")]
    monkeypatch.setattr(updates, "list_releases", lambda feed_url, limit=30: feed)

    def fake_download(url, destination, **kwargs):
        data = b"wheel"
        Path(destination).write_bytes(data)
        return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    monkeypatch.setattr(selfupdate, "download_artifact", fake_download)

    app = create_app(config)
    with TestClient(app) as client:
        admin = login(client)
        client.app.state.db.set_system_settings({"mcp": {"enabled": True}}, "system")
        yield client, admin, _issue_mcp_token(client, admin), calls


def test_mcp_server_update_status(release_mcp):
    client, _admin, token, calls = release_mcp
    status = _tool_data(client, token, "server_update_status", {})
    assert status["update_available"] is True
    assert status["latest_version"] == "9.9.9"
    assert status["current_version"] == "0.5.1"
    assert calls["checked"] >= 1

    # A forced re-check hits the feed again.
    before = calls["checked"]
    _tool_data(client, token, "server_update_status", {"force": True})
    assert calls["checked"] > before


def test_mcp_server_update_apply(release_mcp):
    client, admin, token, calls = release_mcp
    db = client.app.state.db

    applied = _tool_data(client, token, "server_update_apply", {"version": "9.9.9"})
    assert applied["restarting"] is True
    assert applied["version"] == "9.9.9"
    assert calls["applied"] == ["9.9.9"]

    rows, total = db.audit_history(limit=20, action="update.apply")
    assert total >= 1
    assert rows[0]["actor"] == admin["user"]["username"]

    # A version that is not the latest feed release is rejected.
    result = _tool_payload(client, token, "server_update_apply", {"version": "8.8.8"})
    assert "not the latest" in _tool_error_text(result)
    assert calls["applied"] == ["9.9.9"]


def test_mcp_server_update_rollback(release_mcp):
    client, _admin, token, calls = release_mcp
    result = _tool_data(client, token, "server_update_rollback", {})
    assert result["status"] == "rolled_back"
    assert result["rolled_back_from"] == "9.9.9"
    assert calls["rolled_back"] == [True]


def test_mcp_import_agent_releases(release_mcp):
    client, _admin, token, _calls = release_mcp
    result = _tool_data(client, token, "import_agent_releases", {"prune": False})
    assert [item["version"] for item in result["prepared"]] == ["0.9.1"]
    assert result["failed"] == []


def test_mcp_release_tools_require_admin(release_mcp):
    client, admin, _token, _calls = release_mcp
    operator = _create_user(client, admin, "mcprelease", "operator", "mcprelease pass 1")
    token = _issue_mcp_token(client, operator)

    for name, arguments in (
        ("server_update_status", {}),
        ("server_update_apply", {"version": "9.9.9"}),
        ("server_update_rollback", {}),
        ("import_agent_releases", {}),
    ):
        result = _tool_payload(client, token, name, arguments)
        assert "admin access" in _tool_error_text(result)
