"""Custom package management: store-pinned artifacts applied through the Packages engine."""

from __future__ import annotations


from tests.helpers import headers, enroll_agent, heartbeat, issue_token, sample_metrics


def _create_package_release(client, admin, slug="acme-tool", version="1.0.0", artifact_type="deb", data=b"payload"):
    response = client.post(
        "/api/store/packages",
        json={
            "slug": slug,
            "name": slug,
            "vendor": "Acme",
            "description": "test artifact",
            "kind": "app",
            "platforms": ["linux"],
        },
        headers=headers(admin),
    )
    assert response.status_code == 200, response.text
    upload = client.put(
        f"/api/store/packages/{slug}/releases/{version}",
        content=data,
        headers={
            **headers(admin),
            "X-Artifact-Type": artifact_type,
            "X-Filename": f"{slug}-{version}.{artifact_type}",
            "Content-Type": "application/octet-stream",
        },
    )
    assert upload.status_code == 200, upload.text
    return upload.json()


def _put_custom_rule(client, agent_id, admin, release_id, kind="deb", install_arg=""):
    return client.put(
        f"/api/agents/{agent_id}/packages",
        json=[
            {
                "manager": "custom",
                "package": "acme-tool",
                "desired_state": "present",
                "version_spec": "",
                "kind": kind,
                "artifact_release_id": release_id,
                "install_arg": install_arg,
            }
        ],
        headers=headers(admin),
    )


def _heartbeat_with_inventory(client, agent, admin, release_version, hash="inv1"):
    return heartbeat(
        admin,
        agent,
        sample_metrics(
            packages=[{"manager": "custom", "package": "acme-tool", "version": release_version, "arch": ""}],
            package_inventory_hash=hash,
            package_inventory_full=True,
            package_inventory_mode="full",
        ),
    )


def test_custom_rule_roundtrip_and_drift(client, admin):
    agent = enroll_agent(admin, token=issue_token(admin))
    release = _create_package_release(client, admin, "acme-tool", "1.0.0", artifact_type="deb")

    put = _put_custom_rule(client, agent["agent_id"], admin, release["id"])
    assert put.status_code == 200, put.text
    rules = put.json()["rules"]
    assert rules[0]["manager"] == "custom"
    assert rules[0]["kind"] == "deb"
    assert rules[0]["artifact_release_id"] == release["id"]
    assert rules[0]["version_spec"] == "1.0.0"

    # Same version as the pinned release: nothing to do.
    _heartbeat_with_inventory(client, agent, admin, "1.0.0")
    current = client.get(f"/api/agents/{agent['agent_id']}/packages", headers=headers(admin)).json()
    assert current["drift"] == []

    # Older version: the pinned release should become a drift action.
    _heartbeat_with_inventory(client, agent, admin, "0.9.0", hash="inv2")
    current = client.get(f"/api/agents/{agent['agent_id']}/packages", headers=headers(admin)).json()
    drift = current["drift"]
    assert len(drift) == 1
    action = drift[0]
    assert action["action"] == "install"
    assert action["manager"] == "custom"
    assert action["kind"] == "deb"
    assert action["version"] == "1.0.0"
    assert action["download_url"].startswith("/api/agent/")
    assert action["release_sha256"] == release["sha256"]
    assert action["release_size"] == release["size"]


def test_custom_rule_rejects_yanked_release(client, admin):
    agent = enroll_agent(admin, token=issue_token(admin))
    release = _create_package_release(client, admin, "acme-tool", "1.0.0", artifact_type="deb")
    yank = client.post(
        f"/api/store/releases/{release['id']}/yank?reason=bad",
        headers=headers(admin),
    )
    assert yank.status_code == 200

    put = _put_custom_rule(client, agent["agent_id"], admin, release["id"])
    assert put.status_code == 400
    assert "yanked" in put.text


def test_custom_rule_rejects_kind_mismatch(client, admin):
    agent = enroll_agent(admin, token=issue_token(admin))
    release = _create_package_release(client, admin, "acme-tool", "1.0.0", artifact_type="exe")

    put = _put_custom_rule(client, agent["agent_id"], admin, release["id"], kind="deb")
    assert put.status_code == 400


def test_custom_rule_rejects_latest_and_missing_artifact(client, admin):
    agent = enroll_agent(admin, token=issue_token(admin))

    put = _put_custom_rule(
        client, agent["agent_id"], admin, "rel_doesnotexist0123456789abcd", kind="deb"
    )
    assert put.status_code == 400

    put2 = client.put(
        f"/api/agents/{agent['agent_id']}/packages",
        json=[
            {
                "manager": "custom",
                "package": "acme-tool",
                "desired_state": "present",
                "version_spec": "latest",
                "kind": "deb",
                "artifact_release_id": "rel_doesnotexist0123456789abcd",
            }
        ],
        headers=headers(admin),
    )
    assert put2.status_code == 400
    assert "pinned" in put2.text


def test_custom_sync_queues_install_with_download_url(client, admin):
    agent = enroll_agent(admin, token=issue_token(admin))
    release = _create_package_release(client, admin, "acme-tool", "1.0.0", artifact_type="deb")

    put = _put_custom_rule(client, agent["agent_id"], admin, release["id"])
    assert put.status_code == 200, put.text

    _heartbeat_with_inventory(client, agent, admin, "0.9.0", hash="inv-a")
    sync = client.post(f"/api/agents/{agent['agent_id']}/packages/sync", headers=headers(admin))
    assert sync.status_code == 200, sync.text
    assert sync.json()["queued"] is True
    actions = sync.json()["actions"]
    assert len(actions) == 1
    assert actions[0]["manager"] == "custom"
    assert actions[0]["action"] == "install"
    assert actions[0]["download_url"].startswith("/api/agent/")
    assert actions[0]["release_sha256"] == release["sha256"]


def test_rule_enabled_roundtrip_and_disabled_drift_skipped(client, admin):
    agent = enroll_agent(admin, token=issue_token(admin))
    release = _create_package_release(client, admin, "acme-tool", "1.0.0", artifact_type="deb")

    put = client.put(
        f"/api/agents/{agent['agent_id']}/packages",
        json=[
            {
                "manager": "custom",
                "package": "acme-tool",
                "desired_state": "present",
                "version_spec": "",
                "kind": "deb",
                "artifact_release_id": release["id"],
                "enabled": False,
            }
        ],
        headers=headers(admin),
    )
    assert put.status_code == 200, put.text
    assert put.json()["rules"][0]["enabled"] is False

    _heartbeat_with_inventory(client, agent, admin, "0.9.0", hash="inv-enabled")
    current = client.get(f"/api/agents/{agent['agent_id']}/packages", headers=headers(admin)).json()
    assert current["drift"] == []

    put2 = client.put(
        f"/api/agents/{agent['agent_id']}/packages",
        json=[
            {
                "manager": "custom",
                "package": "acme-tool",
                "desired_state": "present",
                "version_spec": "",
                "kind": "deb",
                "artifact_release_id": release["id"],
                "enabled": True,
            }
        ],
        headers=headers(admin),
    )
    assert put2.status_code == 200, put2.text
    assert put2.json()["rules"][0]["enabled"] is True

    current = client.get(f"/api/agents/{agent['agent_id']}/packages", headers=headers(admin)).json()
    assert len(current["drift"]) == 1


def test_sync_rule_filter_and_validation(client, admin):
    agent = enroll_agent(admin, token=issue_token(admin))
    release = _create_package_release(client, admin, "acme-tool", "1.0.0", artifact_type="deb")

    put = _put_custom_rule(client, agent["agent_id"], admin, release["id"])
    assert put.status_code == 200, put.text

    _heartbeat_with_inventory(client, agent, admin, "0.9.0", hash="inv-sync")

    filtered = client.post(
        f"/api/agents/{agent['agent_id']}/packages/sync?rule=custom|acme-tool",
        headers=headers(admin),
    )
    assert filtered.status_code == 200, filtered.text
    assert filtered.json()["queued"] is True
    assert len(filtered.json()["actions"]) == 1

    other = client.post(
        f"/api/agents/{agent['agent_id']}/packages/sync?rule=apt|acme-tool",
        headers=headers(admin),
    )
    assert other.status_code == 200, other.text
    assert other.json()["queued"] is False

    bad = client.post(
        f"/api/agents/{agent['agent_id']}/packages/sync?rule=plainstring",
        headers=headers(admin),
    )
    assert bad.status_code == 400
    assert "Invalid rule filter" in bad.text
