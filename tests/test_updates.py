from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path

from fastapi.testclient import TestClient

from sextant_control import selfupdate, updates
from sextant_control.db import utcnow_iso
from sextant_control.server import create_app
from tests.helpers import headers, login


def test_parse_version_ordering():
    assert updates.parse_version("v0.10.0") > updates.parse_version("0.9.9")
    assert updates.parse_version("1.0.0-rc1") == (1, 0, 0, 1)
    assert updates.parse_version("garbage") == (0,)


def test_check_update_github(monkeypatch):
    monkeypatch.setattr(
        updates,
        "_github_release",
        lambda repo: {
            "version": "0.3.0",
            "url": "https://example.test/release",
            "notes": "changes",
            "published_at": "2026-11-09T00:00:00Z",
            "assets": [],
        },
    )
    result = updates.check_update("github:owner/repo", current_version="0.2.0")
    assert result["enabled"] is True
    assert result["latest_version"] == "0.3.0"
    assert result["update_available"] is True
    assert result["error"] == ""


def test_check_update_reports_errors(monkeypatch):
    def boom(_repo):
        raise ValueError("no release")

    monkeypatch.setattr(updates, "_github_release", boom)
    result = updates.check_update("github:owner/repo", current_version="0.2.0")
    assert result["update_available"] is False
    assert "no release" in result["error"]


def test_update_status_endpoint_and_cache(settings, monkeypatch):
    calls = {"n": 0}

    def fake(feed, current_version=updates.__version__):
        calls["n"] += 1
        return {
            "enabled": True,
            "feed": feed,
            "current_version": current_version,
            "latest_version": "9.9.9",
            "update_available": True,
            "url": "https://example.test",
            "notes": "",
            "published_at": "",
            "assets": [],
            "checked_at": "",
            "error": "",
        }

    monkeypatch.setattr(updates, "check_update", fake)
    app = create_app(replace(settings, update_feed="github:owner/repo"))
    with TestClient(app) as client:
        admin = login(client)
        first = client.get("/api/update/status", headers=headers(admin))
        second = client.get("/api/update/status", headers=headers(admin))
        assert first.status_code == 200
        assert first.json()["update_available"] is True
        assert second.status_code == 200
        assert calls["n"] == 1

        forced = client.get("/api/update/status?force=true", headers=headers(admin))
        assert forced.status_code == 200
        assert calls["n"] == 2


def test_list_releases_sorts_and_dedupes(monkeypatch):
    monkeypatch.setattr(
        updates,
        "_github_releases",
        lambda repo, limit=20: [
            {"version": "0.9.0", "url": "", "notes": "", "published_at": "", "assets": []},
            {"version": "0.10.0", "url": "", "notes": "", "published_at": "", "assets": []},
            {"version": "v0.9.0", "url": "", "notes": "", "published_at": "", "assets": []},
        ],
    )
    result = updates.list_releases("github:owner/repo")
    assert [release["version"] for release in result] == ["0.10.0", "0.9.0"]


def _feed_release(version: str) -> dict:
    data = b"wheel"
    return {
        "version": version,
        "url": f"https://example.test/releases/{version}",
        "notes": "",
        "published_at": "",
        "assets": [
            {
                "name": f"sextant-{version}-py3-none-any.whl",
                "url": f"https://example.test/sextant-{version}-py3-none-any.whl",
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
            }
        ],
    }


def test_prepare_agent_releases_endpoint(settings, monkeypatch):
    feed = [_feed_release("0.9.1"), _feed_release("0.9.0")]
    monkeypatch.setattr(updates, "list_releases", lambda feed_url, limit=30: feed)

    def fake_download(url, destination, **kwargs):
        data = b"wheel"
        Path(destination).write_bytes(data)
        return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    monkeypatch.setattr(selfupdate, "download_artifact", fake_download)
    app = create_app(replace(settings, update_feed="github:owner/repo"))
    with TestClient(app) as client:
        admin = login(client)
        # Only the newest feed release is staged; older feed versions are left
        # alone unless the fleet or an active rollout needs them.
        first = client.post("/api/agent-updates/prepare", headers=headers(admin))
        assert first.status_code == 200, first.text
        body = first.json()
        assert [item["version"] for item in body["prepared"]] == ["0.9.1"]
        assert body["versions"] == ["0.9.1"]

        # A stale release in the store gets pruned when nothing needs it.
        old = client.put(
            "/api/store/packages/sextant-agent/releases/0.8.20",
            content=b"old-wheel",
            headers={
                **headers(admin),
                "X-Artifact-Type": "agent-wheel",
                "X-Filename": "sextant-0.8.20-py3-none-any.whl",
            },
        )
        assert old.status_code == 200, old.text
        second = client.post("/api/agent-updates/prepare", headers=headers(admin))
        assert second.status_code == 200, second.text
        assert second.json()["prepared"] == []
        assert second.json()["skipped"] == ["0.9.1"]
        assert [item["version"] for item in second.json()["pruned"]] == ["0.8.20"]
        detail = client.get("/api/store/packages/sextant-agent", headers=headers(admin))
        assert detail.status_code == 200
        versions = [release["version"] for release in detail.json()["releases"]]
        assert versions == ["0.9.1"]

        # A version deployed on the fleet stays available (and is re-staged if
        # the store lost it) so rollbacks keep working.
        now = utcnow_iso()
        with client.app.state.db.transaction() as conn:
            conn.execute(
                "INSERT INTO agents (id, name, hostname, machine_id, os, token_hash, agent_version, profile_id, enrolled_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("agent-deployed", "deployed agent", "deployed.example", "machine-x", "linux", "hash", "0.9.0", "prof_workstation", now),
            )
        third = client.post("/api/agent-updates/prepare", headers=headers(admin))
        assert third.status_code == 200, third.text
        assert [item["version"] for item in third.json()["prepared"]] == ["0.9.0"]
        detail = client.get("/api/store/packages/sextant-agent", headers=headers(admin))
        assert detail.status_code == 200
        versions = [release["version"] for release in detail.json()["releases"]]
        assert sorted(versions) == ["0.9.0", "0.9.1"]

        client.post(
            "/api/users",
            json={"username": "viewer1", "role": "viewer", "password": "viewer password 123"},
            headers=headers(admin),
        )
        viewer = login(client, "viewer1", "viewer password 123")
        denied = client.post("/api/agent-updates/prepare", headers=headers(viewer))
        assert denied.status_code == 403


def test_prepare_agent_releases_requires_feed(settings):
    app = create_app(settings)
    with TestClient(app) as client:
        admin = login(client)
        response = client.post("/api/agent-updates/prepare", headers=headers(admin))
        assert response.status_code == 409


def test_delete_rollout(settings, monkeypatch):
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
        # Prepare the agent release into the store
        client.post("/api/agent-updates/prepare", headers=headers(admin))

        # Create a rollout for the default profile
        rollout = client.post(
            "/api/agent-updates/rollout",
            json={"profile_id": "prof_workstation", "target_version": "0.9.1"},
            headers=headers(admin),
        )
        assert rollout.status_code == 200, rollout.text
        rollout_id = rollout.json()["id"]

        # Delete the rollout
        deleted = client.delete(
            f"/api/agent-updates/rollouts/{rollout_id}",
            headers=headers(admin),
        )
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["deleted"] == rollout_id

        # Verify the rollout is gone
        remaining = client.get(
            "/api/agent-updates/rollouts", headers=headers(admin)
        )
        assert remaining.status_code == 200
        assert remaining.json()["rollouts"] == []

        # Verify deleting a non-existent rollout returns 404
        missing = client.delete(
            "/api/agent-updates/rollouts/does-not-exist",
            headers=headers(admin),
        )
        assert missing.status_code == 404


def test_delete_active_rollout_allowed(settings, monkeypatch, db):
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
        client.post("/api/agent-updates/prepare", headers=headers(admin))

        # Create an agent in the profile so the rollout stays active
        now = utcnow_iso()
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO agents (id, name, hostname, machine_id, os, token_hash, agent_version, profile_id, enrolled_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("agent-test-1", "test-agent", "test-agent.example", "machine-1", "linux", "hash", "0.8.0", "prof_workstation", now),
            )

        rollout = client.post(
            "/api/agent-updates/rollout",
            json={"profile_id": "prof_workstation", "target_version": "0.9.1"},
            headers=headers(admin),
        )
        assert rollout.status_code == 200, rollout.text
        rollout_id = rollout.json()["id"]

        # Active rollouts can be deleted directly; the tracking rows cascade.
        deleted = client.delete(
            f"/api/agent-updates/rollouts/{rollout_id}",
            headers=headers(admin),
        )
        assert deleted.status_code == 200, deleted.text

        missing = client.get(
            f"/api/agent-updates/rollouts/{rollout_id}",
            headers=headers(admin),
        )
        assert missing.status_code == 404


def test_update_status_requires_admin_and_feed(client, admin):
    no_feed = client.get("/api/update/status", headers=headers(admin))
    assert no_feed.status_code == 200
    assert no_feed.json()["enabled"] is False

    client.post(
        "/api/users",
        json={"username": "viewer1", "role": "viewer", "password": "viewer password 123"},
        headers=headers(admin),
    )
    viewer = login(client, "viewer1", "viewer password 123")
    denied = client.get("/api/update/status", headers=headers(viewer))
    assert denied.status_code == 403
