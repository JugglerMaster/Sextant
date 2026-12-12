from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from sextant_agent import selfupdate
from sextant_agent.config import AgentConfig
from tests.helpers import enroll_agent, headers, issue_token, sample_metrics, heartbeat


def _agent_config() -> AgentConfig:
    return AgentConfig(
        server_url="https://example.test",
        agent_id="agt_test",
        agent_token="token",
        allow_self_update=True,
    )


def _publish_agent_wheel(client, admin, version="9.9.9", data=b"wheel-bytes"):
    package = client.post(
        "/api/store/packages",
        json={"slug": "sextant-agent", "name": "Sextant Agent", "kind": "agent"},
        headers=headers(admin),
    )
    assert package.status_code == 200, package.text
    response = client.put(
        f"/api/store/packages/sextant-agent/releases/{version}",
        content=data,
        headers={
            **headers(admin),
            "X-Artifact-Type": "agent-wheel",
            "X-Filename": f"sextant-{version}-py3-none-any.whl",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_agent_update_endpoint_and_heartbeat(client, admin):
    release = _publish_agent_wheel(client, admin)
    agent = enroll_agent(admin, token=issue_token(admin))

    response = client.get(
        f"/api/agent/{agent['agent_id']}/update?current_version=0.2.0",
        headers={"Authorization": f"Bearer {agent['agent_token']}"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["available"] is True
    assert body["version"] == "9.9.9"
    assert body["sha256"] == release["sha256"]

    current = client.get(
        f"/api/agent/{agent['agent_id']}/update?current_version=9.9.9",
        headers={"Authorization": f"Bearer {agent['agent_token']}"},
    )
    assert current.status_code == 200
    assert current.json()["available"] is False

    beat = heartbeat(admin, agent, sample_metrics(agent_version="0.2.0"))
    assert beat["agent_update"]["available"] is True
    assert beat["agent_update"]["version"] == "9.9.9"


def test_selfupdate_check_uses_client(monkeypatch):
    config = _agent_config()
    monkeypatch.setattr(
        "sextant_agent.selfupdate.AgentClient.get_update",
        lambda self, current: {"available": True, "version": "1.2.3", "current_version": current},
    )
    info = selfupdate.check(config)
    assert info["available"] is True
    assert info["version"] == "1.2.3"


def test_selfupdate_apply_verifies_and_switches(monkeypatch, tmp_path):
    data = b"new-wheel"
    sha = hashlib.sha256(data).hexdigest()
    info = {
        "available": True,
        "version": "1.2.3",
        "sha256": sha,
        "size": len(data),
        "filename": "sextant-1.2.3-py3-none-any.whl",
        "download_url": "/api/agent/agt_test/store/releases/rel_test/download",
    }

    def fake_download(self, path, destination, max_bytes=0):
        Path(destination).write_bytes(data)
        return len(data)

    switched = []
    monkeypatch.setattr("sextant_agent.selfupdate._is_windows", lambda: False)
    monkeypatch.setattr("sextant_agent.selfupdate.AgentClient.download", fake_download)
    monkeypatch.setattr("sextant_agent.selfupdate._stage_venv", lambda version, wheel, install_dir: tmp_path / "venv")
    monkeypatch.setattr("sextant_agent.selfupdate._health_check", lambda venv, cfg: True)
    monkeypatch.setattr("sextant_agent.selfupdate._switch_current", lambda install_dir, version: switched.append(version))
    monkeypatch.setattr("sextant_agent.selfupdate._prune_releases", lambda install_dir: None)

    result = selfupdate.apply_update(
        _agent_config(),
        info,
        install_dir=tmp_path,
        config_path=tmp_path / "config.json",
    )
    assert result["status"] == "switched"
    assert switched == ["1.2.3"]


def test_selfupdate_apply_linux_schedules_restart(monkeypatch, tmp_path):
    data = b"new-wheel"
    sha = hashlib.sha256(data).hexdigest()
    info = {
        "available": True,
        "version": "1.2.3",
        "sha256": sha,
        "size": len(data),
        "filename": "sextant-1.2.3-py3-none-any.whl",
        "download_url": "/api/agent/agt_test/store/releases/rel_test/download",
    }

    def fake_download(self, path, destination, max_bytes=0):
        Path(destination).write_bytes(data)
        return len(data)

    scheduled = []
    monkeypatch.setattr("sextant_agent.selfupdate._is_windows", lambda: False)
    monkeypatch.setattr("sextant_agent.selfupdate.AgentClient.download", fake_download)
    monkeypatch.setattr("sextant_agent.selfupdate._stage_venv", lambda version, wheel, install_dir: tmp_path / "venv")
    monkeypatch.setattr("sextant_agent.selfupdate._health_check", lambda venv, cfg: True)
    monkeypatch.setattr("sextant_agent.selfupdate._switch_current", lambda install_dir, version: None)
    monkeypatch.setattr("sextant_agent.selfupdate._prune_releases", lambda install_dir: None)
    monkeypatch.setattr("sextant_agent.selfupdate._schedule_agent_restart", lambda: scheduled.append(True))

    result = selfupdate.apply_update(
        _agent_config(),
        info,
        install_dir=tmp_path,
        config_path=tmp_path / "config.json",
        restart=True,
    )
    assert result["status"] == "switched"
    assert result["restart_required"] is False
    assert scheduled == [True]

    # Without restart, no scheduling.
    result2 = selfupdate.apply_update(
        _agent_config(),
        info,
        install_dir=tmp_path,
        config_path=tmp_path / "config.json",
        restart=False,
    )
    assert result2["status"] == "switched"
    assert result2["restart_required"] is True
    assert scheduled == [True]
    info = {
        "available": True,
        "version": "1.2.3",
        "sha256": "0" * 64,
        "size": 4,
        "filename": "wheel.whl",
        "download_url": "/download",
    }

    def fake_download(self, path, destination, max_bytes=0):
        Path(destination).write_bytes(b"data")
        return 4

    monkeypatch.setattr("sextant_agent.selfupdate.AgentClient.download", fake_download)
    result = selfupdate.apply_update(
        _agent_config(),
        info,
        install_dir=tmp_path,
        config_path=tmp_path / "config.json",
    )
    assert result["status"] == "failed"
    assert "verification" in result["error"].lower()


def test_selfupdate_rejects_bad_hash(monkeypatch, tmp_path):
    info = {
        "available": True,
        "version": "1.2.3",
        "sha256": "0" * 64,
        "size": 4,
        "filename": "wheel.whl",
        "download_url": "/download",
    }

    def fake_download(self, path, destination, max_bytes=0):
        Path(destination).write_bytes(b"data")
        return 4

    monkeypatch.setattr("sextant_agent.selfupdate.AgentClient.download", fake_download)
    result = selfupdate.apply_update(
        _agent_config(),
        info,
        install_dir=tmp_path,
        config_path=tmp_path / "config.json",
    )
    assert result["status"] == "failed"
    assert "verification" in result["error"].lower()


def test_selfupdate_disabled_locally(tmp_path):
    config = _agent_config()
    config.allow_self_update = False
    result = selfupdate.apply_update(
        config,
        {"available": True, "version": "1.2.3"},
        install_dir=tmp_path,
        config_path=tmp_path / "config.json",
    )
    assert result["status"] == "disabled"


def test_selfupdate_apply_windows_switches_and_restarts(monkeypatch, tmp_path):
    data = b"windows-wheel"
    sha = hashlib.sha256(data).hexdigest()
    info = {
        "available": True,
        "version": "1.2.3",
        "sha256": sha,
        "size": len(data),
        "filename": "sextant-1.2.3-py3-none-any.whl",
        "download_url": "/api/agent/agt_test/store/releases/rel_test/download",
    }

    def fake_download(self, path, destination, max_bytes=0):
        Path(destination).write_bytes(data)
        return len(data)

    switched = []
    restarted = []
    monkeypatch.setattr("sextant_agent.selfupdate._is_windows", lambda: True)
    monkeypatch.setattr("sextant_agent.selfupdate.AgentClient.download", fake_download)
    monkeypatch.setattr("sextant_agent.selfupdate._stage_venv", lambda version, wheel, install_dir: tmp_path / "venv")
    monkeypatch.setattr("sextant_agent.selfupdate._health_check", lambda venv, cfg: True)
    monkeypatch.setattr("sextant_agent.selfupdate._ensure_windows_current", lambda install_dir: tmp_path / "current")
    monkeypatch.setattr("sextant_agent.selfupdate._update_windows_task_action", lambda install_dir: (True, "task ok"))
    monkeypatch.setattr("sextant_agent.selfupdate._switch_current", lambda install_dir, version: switched.append(version))
    monkeypatch.setattr("sextant_agent.selfupdate._prune_releases", lambda install_dir: None)
    monkeypatch.setattr("sextant_agent.selfupdate._schedule_agent_restart", lambda: restarted.append(True))

    result = selfupdate.apply_update(
        _agent_config(),
        info,
        install_dir=tmp_path,
        config_path=tmp_path / "config.json",
        restart=True,
    )

    assert result["status"] == "switched"
    assert result["version"] == "1.2.3"
    assert result["restart_required"] is False
    assert result["task"] == "task ok"
    assert switched == ["1.2.3"]
    assert restarted == [True]


def test_windows_task_action_switches_to_current(monkeypatch, tmp_path):
    xml = """<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
      <Actions><Exec>
        <Command>C:\\ProgramData\\SextantAgent\\venv\\Scripts\\sextant-agent.exe</Command>
        <Arguments>run --config "C:\\ProgramData\\SextantAgent\\config.json" --log-file "C:\\ProgramData\\SextantAgent\\agent.log"</Arguments>
        <WorkingDirectory>C:\\ProgramData\\SextantAgent</WorkingDirectory>
      </Exec></Actions>
    </Task>"""
    calls = []

    def fake_run(args, timeout=300):
        calls.append(args)
        if args[:2] == ["schtasks.exe", "/Query"]:
            return subprocess.CompletedProcess(args, 0, xml, "")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr("sextant_agent.selfupdate._run", fake_run)
    ok, message = selfupdate._update_windows_task_action(tmp_path)

    assert ok is True
    assert "updated" in message.lower()
    change = next(call for call in calls if "/Change" in call)
    run_spec = change[change.index("/TR") + 1]
    assert str(tmp_path / "current" / "Scripts" / "sextant-agent.exe") in run_spec
    assert 'run --config "C:\\ProgramData\\SextantAgent\\config.json"' in run_spec


@pytest.mark.skipif(os.name != "nt", reason="Windows junction integration test")
def test_windows_junction_switch(tmp_path):
    install = tmp_path / "install"
    (install / "venv").mkdir(parents=True)
    (install / "venv" / "marker.txt").write_text("old", encoding="utf-8")
    target = install / "releases" / "1.2.3" / "venv"
    target.mkdir(parents=True)
    (target / "marker.txt").write_text("new", encoding="utf-8")
    try:
        selfupdate._ensure_windows_current(install)
        assert (install / "current" / "marker.txt").read_text(encoding="utf-8") == "old"
        previous = selfupdate._switch_windows_current(install, "1.2.3")
        assert previous is not None
        assert (install / "current" / "marker.txt").read_text(encoding="utf-8") == "new"
        assert (install / "venv" / "marker.txt").read_text(encoding="utf-8") == "old"
        assert not (install / ".previous_version").exists()

        newer = install / "releases" / "1.2.4" / "venv"
        newer.mkdir(parents=True)
        (newer / "marker.txt").write_text("newer", encoding="utf-8")
        selfupdate._switch_windows_current(install, "1.2.4")
        assert (install / "current" / "marker.txt").read_text(encoding="utf-8") == "newer"
        assert (install / ".previous_version").read_text(encoding="utf-8") == "1.2.3"
    finally:
        selfupdate._remove_windows_junction(install / "current")


def test_record_previous_version_tracks_staged_release(tmp_path):
    install = tmp_path / "install"
    previous = install / "releases" / "1.2.3" / "venv"
    previous.mkdir(parents=True)
    selfupdate._record_previous_version(install, previous)
    assert (install / ".previous_version").read_text(encoding="utf-8") == "1.2.3"


def test_record_previous_version_ignores_legacy_and_missing(tmp_path):
    install = tmp_path / "install"
    legacy = install / "venv"
    legacy.mkdir(parents=True)
    selfupdate._record_previous_version(install, legacy)
    selfupdate._record_previous_version(install, None)
    assert not (install / ".previous_version").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink test")
def test_switch_current_records_previous_version(tmp_path):
    install = tmp_path / "install"
    old = install / "releases" / "1.2.3" / "venv"
    old.mkdir(parents=True)
    new = install / "releases" / "1.2.4" / "venv"
    new.mkdir(parents=True)
    current = install / "current"
    current.symlink_to(old, target_is_directory=True)

    selfupdate._switch_current(install, "1.2.4")

    assert current.resolve() == new.resolve()
    assert (install / ".previous_version").read_text(encoding="utf-8") == "1.2.3"


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink test")
def test_switch_current_ignores_legacy_previous(tmp_path):
    install = tmp_path / "install"
    legacy = install / ".venv"
    legacy.mkdir(parents=True)
    (install / "releases" / "1.2.4" / "venv").mkdir(parents=True)
    current = install / "current"
    current.symlink_to(".venv", target_is_directory=True)

    selfupdate._switch_current(install, "1.2.4")

    assert not (install / ".previous_version").exists()




def test_rollback_update_schedules_restart(monkeypatch, tmp_path):
    (tmp_path / ".previous_version").write_text("0.8.0", encoding="utf-8")
    (tmp_path / "releases" / "0.8.0" / "venv").mkdir(parents=True)

    scheduled = []
    monkeypatch.setattr("sextant_agent.selfupdate._is_windows", lambda: False)
    monkeypatch.setattr("sextant_agent.selfupdate._health_check", lambda venv, cfg: True)
    monkeypatch.setattr("sextant_agent.selfupdate._switch_current", lambda install_dir, version: None)
    monkeypatch.setattr("sextant_agent.selfupdate._prune_releases", lambda install_dir: None)
    monkeypatch.setattr("sextant_agent.selfupdate._schedule_agent_restart", lambda: scheduled.append(True))

    result = selfupdate.rollback_update(
        _agent_config(),
        install_dir=tmp_path,
        config_path=tmp_path / "config.json",
        restart=True,
    )
    assert result["status"] == "switched"
    assert result["version"] == "0.8.0"
    assert result["restart_required"] is False
    assert scheduled == [True]

    # Without restart, no scheduling.
    (tmp_path / ".previous_version").write_text("0.8.0", encoding="utf-8")
    (tmp_path / "releases" / "0.8.0" / "venv").mkdir(parents=True, exist_ok=True)
    result2 = selfupdate.rollback_update(
        _agent_config(),
        install_dir=tmp_path,
        config_path=tmp_path / "config.json",
        restart=False,
    )
    assert result2["status"] == "switched"
    assert result2["restart_required"] is True
    assert scheduled == [True]


def test_running_release_version_detects_active_release(tmp_path, monkeypatch):
    install_dir = tmp_path
    staged = install_dir / "releases" / "0.8.22" / "venv" / "Scripts"
    staged.mkdir(parents=True)
    exe = staged / "python.exe"
    exe.write_bytes(b"")
    monkeypatch.setattr("sys.executable", str(exe))
    assert selfupdate._running_release_version(install_dir) == "0.8.22"

    # An interpreter outside the releases tree is not a staged release.
    other = tmp_path / "elsewhere" / "python.exe"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"")
    monkeypatch.setattr("sys.executable", str(other))
    assert selfupdate._running_release_version(install_dir) == ""


def test_prune_releases_keeps_running_release(tmp_path, monkeypatch):
    releases = tmp_path / "releases"
    for index, version in enumerate(["0.0.1", "0.0.2", "0.0.3", "0.0.4", "0.0.5"]):
        venv = releases / version / "venv"
        venv.mkdir(parents=True)
        (venv / "marker").write_text(version, encoding="utf-8")
        os.utime(releases / version, times=(1000 + index, 1000 + index))
    os.symlink(releases / "0.0.5" / "venv", tmp_path / "current")
    running = releases / "0.0.2" / "venv" / "bin" / "python"
    running.parent.mkdir(parents=True)
    running.write_bytes(b"")
    monkeypatch.setattr("sys.executable", str(running))

    selfupdate._prune_releases(tmp_path, keep=3)

    # 0.0.1 is pruned; 0.0.2 survives because the live process runs from it;
    # 0.0.3-0.0.5 are the three newest releases.
    remaining = sorted(path.name for path in releases.iterdir())
    assert remaining == ["0.0.2", "0.0.3", "0.0.4", "0.0.5"]
