"""Managed configs: text-based files stored server-side, hash-checked on agents."""

from __future__ import annotations

import hashlib
import json
import pytest

from sextant_control.managed_configs import (
    hash_content,
    slugify,
    validate_target_user,
    validate_devices,
    validate_name,
    validate_description,
    validate_mode,
    validate_scope,
    validate_path,
    validate_profile_id,
)
from sextant_agent.managed_configs import apply_managed_configs

from tests.helpers import headers, enroll_agent, heartbeat, sample_metrics


# ---- Unit helpers --------------------------------------------------------

def test_validate_path_relative_and_bounded():
    assert validate_path("etc/config/app.conf") == "etc/config/app.conf"
    assert validate_path("a.b/c.d") == "a.b/c.d"
    with pytest.raises(Exception):
        validate_path("/etc/config/app.conf")
    with pytest.raises(Exception):
        validate_path("etc/../passwd")
    with pytest.raises(Exception):
        validate_path("")
    with pytest.raises(Exception):
        validate_path("a/b/c/d/e/f/g/h/i/j")


def test_validate_path_allows_dots_but_not_component_dots():
    assert validate_path("a/b.c/d.e.f") == "a/b.c/d.e.f"
    with pytest.raises(Exception):
        validate_path("images/../evil")


def test_validate_target_user():
    assert validate_target_user("") == ""
    assert validate_target_user("alice") == "alice"
    assert validate_target_user("alice_bob-1.2") == "alice_bob-1.2"
    with pytest.raises(Exception):
        validate_target_user("-bad-name")
    with pytest.raises(Exception):
        validate_target_user("bad name")


def test_validate_devices_shape():
    assert validate_devices(["agent-1", "agent-2"], "devices") == ["agent-1", "agent-2"]
    assert validate_devices([], "all") == []
    with pytest.raises(Exception):
        validate_devices([], "devices")
    with pytest.raises(Exception):
        validate_devices(["bad!"], "devices")


def test_validate_mode_scope_profile_id_name_description():
    assert validate_mode("block") == "block"
    assert validate_mode("removal") == "removal"
    with pytest.raises(Exception):
        validate_mode("bogus")
    assert validate_scope("all") == "all"
    assert validate_scope("devices") == "devices"
    with pytest.raises(Exception):
        validate_scope("everyone")
    assert validate_profile_id("prof_12345abc1", "profile") == "prof_12345abc1"
    assert validate_profile_id("", "all") == ""
    assert validate_profile_id("prof_12345abc1", "all") == ""
    with pytest.raises(Exception):
        validate_profile_id("bogus", "profile")
    with pytest.raises(Exception):
        validate_profile_id("", "profile")
    assert validate_name("App config") == "App config"
    assert validate_description("x" * 2000) == "x" * 2000
    with pytest.raises(Exception):
        validate_name("")


def test_slugify_and_hash():
    assert slugify("App Config") == "app-config"
    assert slugify("My_Config-2") == "my-config-2"
    sha, size = hash_content("hello")
    assert sha == hashlib.sha256(b"hello").hexdigest()
    assert size == 5


# ---- Server end-to-end ----------------------------------------------------

def _create_config(client, admin, **overrides):
    body = {
        "slug": "app-config",
        "name": "App config",
        "description": "test",
        "path": "etc/config/app.conf",
        "target_user": "",
        "mode": "block",
        "scope": "all",
        "profile_id": "",
        "devices": [],
        "content": "# managed\nname = sextant\n",
        "enabled": True,
    }
    body.update(overrides)
    return client.post("/api/managed-configs", json=body, headers=headers(admin))


def test_create_list_get_and_sync_flow(client, admin):
    agent = enroll_agent(admin, hostname="test-box")
    create = _create_config(client, admin)
    assert create.status_code == 200, create.text
    config_row = create.json()
    assert config_row["slug"] == "app-config"
    assert config_row["sha256"]
    assert config_row["size"] > 0

    listed = client.get("/api/managed-configs", headers=headers(admin)).json()["configs"]
    assert any(row["slug"] == "app-config" for row in listed)

    detail = client.get("/api/managed-configs/app-config", headers=headers(admin)).json()
    assert detail["content"] == "# managed\nname = sextant\n"

    sync = client.post(
        f"/api/agents/{agent['agent_id']}/managed-configs/sync",
        headers=headers(admin),
    )
    assert sync.status_code == 200, sync.text
    assert sync.json()["queued"] is True

    beat = heartbeat(admin, agent, sample_metrics())
    managed = [cmd for cmd in beat["commands"] if cmd["kind"] == "managed_configs"]
    assert len(managed) == 1
    command_id = managed[0]["id"]

    agent_id = agent["agent_id"]
    result = client.post(
        f"/api/agent/{agent_id}/commands/{command_id}/result",
        json={
            "status": "succeeded",
            "exit_code": 0,
            "stdout": json.dumps([{"slug": "app-config", "path": "etc/config/app.conf", "mode": "block", "status": "matches", "sha256": config_row["sha256"]}]),
            "stderr": "",
            "error": "",
        },
        headers={"Authorization": f"Bearer {agent['agent_token']}"},
    )
    assert result.status_code == 200, result.text

    per_agent = client.get(
        f"/api/managed-configs?agent_id={agent_id}",
        headers=headers(admin),
    ).json()
    row = per_agent["configs"][0]
    assert row["state"] is not None
    assert row["state"]["status"] == "converged"


def test_config_scoped_by_profile_and_devices(client, admin):
    # Create a custom profile.
    profile = client.post(
        "/api/profiles",
        json={"slug": "managed-profile", "name": "Managed profile", "settings": {"heartbeat_seconds": 45}},
        headers=headers(admin),
    ).json()
    agent = enroll_agent(admin, hostname="test-box", profile=profile["slug"])

    scoped = _create_config(client, admin, slug="scoped-config", scope="profile", profile_id=profile["id"], content="# p\n")
    assert scoped.status_code == 200, scoped.text

    other = enroll_agent(admin, hostname="test-box-2")  # default profile
    sync = client.post(f"/api/agents/{other['agent_id']}/managed-configs/sync", headers=headers(admin))
    assert sync.status_code == 200
    assert sync.json()["queued"] is False

    sync_for = client.post(f"/api/agents/{agent['agent_id']}/managed-configs/sync", headers=headers(admin))
    assert sync_for.status_code == 200
    assert sync_for.json()["queued"] is True

    device_config = _create_config(
        client,
        admin,
        slug="device-config",
        scope="devices",
        devices=[agent["agent_id"]],
        content="# d\n",
    )
    assert device_config.status_code == 200, device_config.text
    sync_device = client.post(f"/api/agents/{agent['agent_id']}/managed-configs/sync", headers=headers(admin))
    assert sync_device.status_code == 200
    assert sync_device.json()["queued"] is True
    sync_other = client.post(f"/api/agents/{other['agent_id']}/managed-configs/sync", headers=headers(admin))
    assert sync_other.json()["queued"] is False


def test_delete_idempotent_and_validation_errors(client, admin):
    create = _create_config(client, admin)
    assert create.status_code == 200
    # Invalid path
    bad = _create_config(client, admin, slug="bad-path", path="/etc/app.conf")
    assert bad.status_code == 400
    # Devices required
    bad_devices = _create_config(client, admin, slug="bad-devices", scope="devices", devices=[])
    assert bad_devices.status_code == 400
    # Duplicate slug
    dup = _create_config(client, admin)
    assert dup.status_code == 409
    # Unknown slug
    not_found = client.get("/api/managed-configs/nope", headers=headers(admin))
    assert not_found.status_code == 404
    # Delete then re-delete
    first = client.delete("/api/managed-configs/app-config", headers=headers(admin))
    assert first.status_code == 200
    second = client.delete("/api/managed-configs/app-config", headers=headers(admin))
    assert second.status_code == 404


def test_content_endpoint_requires_applicable_agent(client, admin):
    agent = enroll_agent(admin, hostname="test-box")
    create = _create_config(client, admin)
    assert create.status_code == 200

    fetched = client.get(
        f"/api/agent/{agent['agent_id']}/managed-configs/app-config/content",
        headers={"Authorization": f"Bearer {agent['agent_token']}"},
    )
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["content"] == "# managed\nname = sextant\n"

    other = enroll_agent(admin, hostname="test-box-2")
    scoped = client.post(
        "/api/managed-configs",
        json={
            "slug": "other-only",
            "name": "other-only",
            "path": "etc/config/other.conf",
            "mode": "block",
            "scope": "devices",
            "devices": [other["agent_id"]],
            "content": "# other\n",
            "enabled": True,
        },
        headers=headers(admin),
    )
    assert scoped.status_code == 200
    denied = client.get(
        f"/api/agent/{agent['agent_id']}/managed-configs/other-only/content",
        headers={"Authorization": f"Bearer {agent['agent_token']}"},
    )
    # Inapplicable config is hidden; the exact words matter only to the inapplicable agent.
    assert denied.status_code == 404


# ---- Agent-side side effects (no tests required for server) ---------------

class _FakeClient:
    def __init__(self, content=None, error=None):
        self.content = content
        self.error = error

    def _request(self, method, path, payload=None, token=None, timeout=None):
        if self.error is not None:
            raise self.error
        return self.content


class _FakeConfig:
    def __init__(self, allow=True):
        self.agent_id = "agt_test"
        self.agent_token = "test-token"
        self.allow_managed_configs = allow


def _content_item(content="# managed\n", path="etc/config/app.conf", mode="block", slug="app-config", target_user=""):
    sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return {"slug": slug, "path": path, "mode": mode, "target_user": target_user, "sha256": sha, "size": len(content.encode("utf-8"))}


def test_agent_block_mode_replaces_and_leaves_matching(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = _FakeConfig()
    item = _content_item("# managed\nname = sextant\n", path="etc/config/app.conf")
    client = _FakeClient({"content": "# managed\nname = sextant\n", "sha256": item["sha256"], "size": item["size"]})
    result = apply_managed_configs(config, client, [item], {"allow_managed_configs": True})
    assert result["status"] == "succeeded"
    assert (tmp_path / "etc/config/app.conf").read_text() == "# managed\nname = sextant\n"

    # Second run: content matches — leave untouched and report matches.
    result = apply_managed_configs(config, client, [item], {"allow_managed_configs": True})
    assert result["status"] == "succeeded"
    stdout = json.loads(result["stdout"])
    assert stdout[0]["status"] == "matches"


def test_agent_block_mode_fails_on_unreadable_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = _FakeConfig()
    (tmp_path / "unreadable.conf").mkdir()
    item = _content_item("# managed\n", path="unreadable.conf")
    client = _FakeClient({"content": "# managed\n", "sha256": item["sha256"], "size": item["size"]})
    result = apply_managed_configs(config, client, [item], {"allow_managed_configs": True})
    assert result["status"] == "failed"
    stdout = json.loads(result["stdout"])
    assert stdout[0]["status"] == "failed"


def test_agent_existence_mode_creates_and_skips(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = _FakeConfig()
    item = _content_item("# e\n", path="missing.conf", mode="existence")
    client = _FakeClient({"content": "# e\n", "sha256": item["sha256"], "size": item["size"]})
    result = apply_managed_configs(config, client, [item], {"allow_managed_configs": True})
    assert result["status"] == "succeeded"
    assert json.loads(result["stdout"])[0]["status"] == "created"

    result = apply_managed_configs(config, client, [item], {"allow_managed_configs": True})
    assert json.loads(result["stdout"])[0]["status"] == "exists"


def test_agent_removal_mode_deletes_and_absent(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = _FakeConfig()
    (tmp_path / "victim.conf").write_text("delete me\n")
    item = _content_item("ignored\n", path="victim.conf", mode="removal")
    client = _FakeClient({"content": "ignored\n", "sha256": item["sha256"], "size": item["size"]})
    result = apply_managed_configs(config, client, [item], {"allow_managed_configs": True})
    assert json.loads(result["stdout"])[0]["status"] == "removed"
    assert not (tmp_path / "victim.conf").exists()

    result = apply_managed_configs(config, client, [item], {"allow_managed_configs": True})
    assert json.loads(result["stdout"])[0]["status"] == "absent"


def test_agent_fetches_and_verifies_content(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = _FakeConfig()
    item = _content_item("# vvvvvv\n", path="missing.conf", mode="block")
    client = _FakeClient({"content": "# vvvvvv", "sha256": "0" * 64, "size": 100})
    result = apply_managed_configs(config, client, [item], {"allow_managed_configs": True})
    assert result["status"] == "failed"
    assert json.loads(result["stdout"])[0]["status"] == "failed"


def test_agent_never_raises_on_bad_policy(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = _FakeConfig(allow=False)
    item = _content_item("x\n", path="x.conf")
    result = apply_managed_configs(config, _FakeClient({"content": "x\n"}), [item], {"allow_managed_configs": True})
    assert result["status"] == "failed"
    assert "disabled" in result["error"]


def test_agent_fetch_failure_is_caught(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = _FakeConfig()
    item = _content_item("x\n", path="x.conf")
    client = _FakeClient(error=RuntimeError("boom"))
    result = apply_managed_configs(config, client, [item], {"allow_managed_configs": True})
    assert result["status"] == "failed"
    assert json.loads(result["stdout"])[0]["error"] == "boom"
