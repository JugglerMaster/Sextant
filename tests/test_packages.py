from __future__ import annotations

import pytest

from sextant_agent import packages
from sextant_agent.config import AgentConfig
from sextant_agent.executor import execute_command
from tests.helpers import enroll_agent, heartbeat, headers, issue_token, sample_metrics


def _agent() -> AgentConfig:
    return AgentConfig(
        server_url="https://example.test",
        agent_id="agt_test",
        agent_token="token",
        allow_packages=True,
    )


def test_package_command_builders():
    assert packages._command("apt", "install", "nginx", "") == [
        "apt-get",
        "-o",
        "APT::Sandbox::User=root",
        "install",
        "-y",
        "--no-install-recommends",
        "-o",
        "DPkg::Lock::Timeout=60",
        "nginx",
    ]
    assert packages._command("apt", "install", "nginx", "1.24.0-1")[-1] == "nginx=1.24.0-1"
    assert packages._command("dnf", "install", "httpd", "2.4.62")[-1] == "httpd-2.4.62"
    assert packages._command("winget", "install", "7zip.7zip", "")[:3] == ["winget", "install", "--id"]
    assert packages._command("choco", "upgrade", "git", "")[:4] == ["choco", "upgrade", "-y", "--no-progress"]
    with pytest.raises(ValueError):
        packages.normalize_actions([{"manager": "apt", "action": "install", "package": "-bad"}])


def test_package_inventory_parsers(monkeypatch):
    dpkg = type(
        "Result",
        (),
        {
            "returncode": 0,
            "stdout": "nginx\t1.24.0-1\tamd64\npython3\t3.12.3\tamd64\n",
            "stderr": "",
        },
    )()
    winget = type(
        "Result",
        (),
        {
            "returncode": 0,
            "stdout": "Name    Id            Version  Available  Source\n----    --            -------  ---------  ------\n7-Zip   7zip.7zip     24.09               winget\n",
            "stderr": "",
        },
    )()

    def fake_run(args, timeout=60):
        if args[0] == "dpkg-query":
            return dpkg
        if args[0] == "winget":
            return winget
        return None

    monkeypatch.setattr(packages.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(packages, "_run", fake_run)
    inventory = packages.collect_inventory()
    assert {entry["package"] for entry in inventory} == {"nginx", "python3", "7zip.7zip"}
    assert {entry["manager"] for entry in inventory} == {"apt", "winget"}


def test_package_actions_respect_policy(monkeypatch):
    denied = packages.apply_actions(
        [{"manager": "apt", "action": "install", "package": "nginx"}],
        _agent(),
        {"allow_packages": False},
    )
    assert denied["status"] == "failed"
    assert "disabled" in denied["error"]

    calls = []

    def fake_run_capture(args, timeout=300, max_output=200000, env=None):
        calls.append((args, env))
        return {"status": "succeeded", "exit_code": 0, "stdout": "ok", "stderr": "", "error": ""}

    monkeypatch.setattr("sextant_agent.executor.run_capture", fake_run_capture)
    allowed = packages.apply_actions(
        [{"manager": "apt", "action": "install", "package": "nginx"}],
        _agent(),
        {"allow_packages": True},
    )
    assert allowed["status"] == "succeeded"
    assert calls and calls[0][1]["DEBIAN_FRONTEND"] == "noninteractive"


def test_executor_routes_package_commands():
    config = AgentConfig(
        server_url="https://example.test",
        agent_id="agt_test",
        agent_token="token",
        allow_packages=False,
    )
    result = execute_command(
        {"kind": "package", "args": {"actions": [{"manager": "apt", "action": "install", "package": "nginx"}]}},
        config,
        {"allow_packages": True},
    )
    assert result["status"] == "failed"
    assert "disabled" in result["error"]


def test_package_inventory_and_desired_state_api(client, admin):
    agent = enroll_agent(admin, token=issue_token(admin), profile="server")
    agent_id = agent["agent_id"]
    client.patch(
        f"/api/agents/{agent_id}",
        json={"allow_packages": True},
        headers=headers(admin),
    )
    heartbeat(
        admin,
        agent,
        sample_metrics(
            packages=[
                {"manager": "apt", "package": "nginx", "version": "1.24.0-1", "arch": "amd64"},
                {"manager": "apt", "package": "telnet", "version": "0.17-42", "arch": "amd64"},
            ],
            package_managers=[{"name": "apt", "version": "2.7.14"}],
        ),
    )
    packages_response = client.get(f"/api/agents/{agent_id}/packages", headers=headers(admin))
    assert packages_response.status_code == 200
    body = packages_response.json()
    assert body["inventory"][0]["package"] == "nginx"
    assert body["managers"][0]["name"] == "apt"

    rules = client.put(
        f"/api/agents/{agent_id}/packages",
        json=[
            {"manager": "apt", "package": "nginx", "desired_state": "present"},
            {"manager": "apt", "package": "telnet", "desired_state": "absent"},
        ],
        headers=headers(admin),
    )
    assert rules.status_code == 200

    sync = client.post(f"/api/agents/{agent_id}/packages/sync", headers=headers(admin))
    assert sync.status_code == 200, sync.text
    assert sync.json()["queued"] is True
    assert sync.json()["actions"] == [{"manager": "apt", "action": "remove", "package": "telnet"}]

    dispatched = heartbeat(admin, agent)
    assert dispatched["commands"][0]["kind"] == "package"


def test_package_sync_rejects_disabled_policy(client, admin):
    agent = enroll_agent(admin, token=issue_token(admin))
    client.patch(
        f"/api/agents/{agent['agent_id']}",
        json={"allow_packages": False},
        headers=headers(admin),
    )
    client.put(
        f"/api/agents/{agent['agent_id']}/packages",
        json=[{"manager": "apt", "package": "nginx", "desired_state": "present"}],
        headers=headers(admin),
    )
    response = client.post(f"/api/agents/{agent['agent_id']}/packages/sync", headers=headers(admin))
    assert response.status_code == 409
    assert "blocked" in response.text.lower()


# --- Custom package management (artifact-pinned) ---

def _custom() -> dict:
    return {
        "manager": "custom",
        "action": "install",
        "package": "acme-tool",
        "version": "1.0.0",
        "kind": "deb",
        "release_id": "rel_abcdef0123456789",
        "install_arg": "",
        "download_url": "/api/agent/agt_test/store/releases/rel_abcdef0123456789/download",
        "release_sha256": "a" * 64,
        "release_size": 128,
    }


def test_custom_normalize_accepts_pinned_install():
    normalized = packages.normalize_actions([_custom()])
    assert normalized[0]["manager"] == "custom"
    assert normalized[0]["kind"] == "deb"
    assert normalized[0]["release_id"] == "rel_abcdef0123456789"


def test_custom_normalize_rejects_bad_kind_arg_and_release():
    bad = _custom()
    bad["kind"] = "rpm"
    bad["install_arg"] = "bad arg"
    with pytest.raises(ValueError):
        packages.normalize_actions([bad])
    # bad install_arg is rejected regardless of kind
    bad["kind"] = "exe"
    bad["install_arg"] = "/bad;arg"
    with pytest.raises(ValueError):
        packages.normalize_actions([bad])
    # install action requires artifact metadata
    exe = _custom()
    exe["kind"] = "exe"
    exe["download_url"] = ""
    exe["release_sha256"] = ""
    exe["release_size"] = 0
    with pytest.raises(ValueError):
        packages.normalize_actions([exe])
    # exe remove is rejected outright
    exe["action"] = "remove"
    exe["download_url"] = "x"
    exe["release_sha256"] = "a" * 64
    exe["release_size"] = 10
    with pytest.raises(ValueError):
        packages.normalize_actions([exe])


def test_custom_normalize_remove_needs_no_download_for_deb():
    action = _custom()
    action["action"] = "remove"
    action["download_url"] = ""
    action["release_sha256"] = ""
    action["release_size"] = 0
    action["install_arg"] = ""
    normalized = packages.normalize_actions([action])
    assert normalized[0]["action"] == "remove"


def test_custom_install_command_argv_shapes():
    assert packages._custom_install_command("deb", "/tmp/artifact", "/tmp/log", "")[-1] == "/tmp/artifact"
    assert packages._custom_install_command("deb", "/tmp/artifact", "/tmp/log", "")[0] == "apt-get"
    assert packages._custom_install_command("rpm", "/tmp/artifact", "/tmp/log", "")[0] == "dnf"
    assert packages._custom_install_command("rpm", "/tmp/artifact", "/tmp/log", "")[-1] == "/tmp/artifact"
    assert packages._custom_install_command("sh", "/tmp/artifact", "/tmp/log", "") == [
        "/bin/bash", "/tmp/artifact",
    ]
    assert packages._custom_install_command("exe", "C:/a/b.exe", "/tmp/log", "/silent") == [
        "C:/a/b.exe", "/silent",
    ]
    assert packages._custom_install_command("exe", "C:/a/b.exe", "/tmp/log", "") == ["C:/a/b.exe"]
    msi = packages._custom_install_command("msi", "/tmp/artifact", "/tmp/log", "")
    assert msi[0] == "msiexec"
    assert "/i" in msi and "/qn" in msi and "/norestart" in msi
    ps1 = packages._custom_install_command("ps1", "/tmp/artifact", "/tmp/log", "")
    assert ps1[0] == "powershell.exe"
    assert "-File" in ps1


def test_custom_remove_command_argv_shapes():
    assert packages._custom_remove_command("exe", "anything", "acme") is None
    deb = packages._custom_remove_command("deb", "", "acme")
    assert deb[0] == "apt-get" and deb[-1] == "acme"
    rpm = packages._custom_remove_command("rpm", "", "acme")
    assert rpm[0] == "dnf" and rpm[-1] == "acme"
    assert packages._custom_remove_command("sh", "/tmp/a", "acme") == [
        "/bin/bash", "/tmp/a", "--remove",
    ]
    ps1 = packages._custom_remove_command("ps1", "/tmp/a", "acme")
    assert ps1[0] == "powershell.exe" and ps1[-1] == "--remove"
    msi = packages._custom_remove_command("msi", "/tmp/a", "acme")
    assert msi[0] == "msiexec"


def _state_file(monkeypatch, tmp_path):
    path = tmp_path / "custom-packages.json"
    monkeypatch.setattr(packages, "_custom_state_path", lambda: path)
    return path


def test_custom_state_round_trip(monkeypatch, tmp_path):
    path = _state_file(monkeypatch, tmp_path)
    packages._custom_mark_installed("acme-tool", "1.0.0", "rel_abcdef0123456789", "deb")
    packages._custom_mark_installed("beta", "0.1.0", "rel_abcdef0123456789", "rpm")
    state = packages._read_custom_state()
    assert state["acme-tool"]["version"] == "1.0.0"
    rows = packages._custom_inventory_rows()
    assert {row["package"] for row in rows} == {"acme-tool", "beta"}
    packages._custom_mark_removed("acme-tool")
    assert "acme-tool" not in packages._read_custom_state()
    assert {row["package"] for row in packages._custom_inventory_rows()} == {"beta"}
    assert path.exists()


def test_custom_inventory_rows_are_appended_to_inventory(monkeypatch, tmp_path):
    _state_file(monkeypatch, tmp_path)
    packages._custom_mark_installed("acme-tool", "1.0.0", "rel_abcdef0123456789", "deb")
    monkeypatch.setattr(packages.shutil, "which", lambda name: None)
    monkeypatch.setattr(packages, "_run", lambda args, timeout=60: None)
    rows = packages.collect_inventory()
    assert rows[0]["manager"] == "custom"
    assert rows[0]["package"] == "acme-tool"
    assert rows[0]["version"] == "1.0.0"


def test_apply_custom_install_downloads_verifies_and_marks_installed(monkeypatch, tmp_path):
    _state_file(monkeypatch, tmp_path)
    downloaded = tmp_path / "artifact"
    downloaded.write_bytes(b"payload")

    monkeypatch.setattr(
        packages,
        "_custom_download_and_verify",
        lambda action, config, tmp_dir: downloaded,
    )
    monkeypatch.setattr(
        packages,
        "_custom_install_command",
        lambda kind, artifact, log, arg: ["/bin/true"],
    )

    def fake_run_capture(cmd, timeout=300, max_output=200_000, env=None):
        return {"status": "succeeded", "exit_code": 0, "stdout": "ok", "stderr": "", "error": ""}

    monkeypatch.setattr(packages, "run_capture", fake_run_capture, raising=False)
    monkeypatch.setattr("sextant_agent.executor.run_capture", fake_run_capture, raising=False)

    result = packages.apply_actions(
        [_custom()],
        _agent(),
        {"allow_packages": True},
    )
    assert result["status"] == "succeeded"
    state = packages._read_custom_state()
    assert state["acme-tool"]["installed"] is True
    assert state["acme-tool"]["version"] == "1.0.0"
