"""Tests for the embedded MCP server (sextant_control.mcp_server) and the /mcp surface."""

from __future__ import annotations

import json

import time
from sextant_control import mcp_server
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


from tests.helpers import headers, enroll_agent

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

    response = _mcp_post(
        client,
        "tools/call",
        {"name": "inspect_fleet", "arguments": {}},
        "nonsense-token",
    )
    assert response.status_code == 401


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
