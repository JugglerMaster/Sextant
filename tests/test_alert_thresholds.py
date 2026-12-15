from __future__ import annotations

from pathlib import Path

from sextant_control.config import Settings
from sextant_control.views import DEFAULT_ALERT_THRESHOLDS, _agent_alerts, alert_thresholds


def _from_env(tmp_path: Path, name: str, **overrides: str) -> Settings:
    env = {"SEXTANT_DATA_DIR": str(tmp_path / name)}
    env.update(overrides)
    return Settings.from_env(env)


def test_alert_threshold_env_defaults(tmp_path):
    settings = _from_env(tmp_path, "defaults")
    assert settings.alert_disk_warning_pct == 80
    assert settings.alert_disk_critical_pct == 90
    assert settings.alert_memory_warning_pct == 80
    assert settings.alert_memory_critical_pct == 90


def test_alert_threshold_env_overrides_and_clamping(tmp_path):
    settings = _from_env(
        tmp_path,
        "overrides",
        SEXTANT_ALERT_DISK_WARNING_PCT="95",
        SEXTANT_ALERT_DISK_CRITICAL_PCT="0",
        SEXTANT_ALERT_MEMORY_WARNING_PCT="150",
        SEXTANT_ALERT_MEMORY_CRITICAL_PCT="abc",
    )
    assert settings.alert_disk_warning_pct == 95
    assert settings.alert_disk_critical_pct == 0
    # Out-of-range values clamp into 0..100; unparseable values fall back.
    assert settings.alert_memory_warning_pct == 100
    assert settings.alert_memory_critical_pct == 90


def test_alert_thresholds_mapping(tmp_path):
    settings = _from_env(tmp_path, "map")
    assert alert_thresholds(settings) == {
        "disk_warning": settings.alert_disk_warning_pct,
        "disk_critical": settings.alert_disk_critical_pct,
        "memory_warning": settings.alert_memory_warning_pct,
        "memory_critical": settings.alert_memory_critical_pct,
    }
    assert alert_thresholds(None) == DEFAULT_ALERT_THRESHOLDS


def test_agent_alerts_default_thresholds():
    disks = [{"mount": "/", "percent": 85}]
    assert _agent_alerts(disks, [], [], 0) == [
        {"key": "disk:!2F", "level": "warning", "message": "Disk / is 85% full"}
    ]
    assert _agent_alerts([{"mount": "/", "percent": 95}], [], [], 0)[0]["level"] == "critical"
    assert _agent_alerts([{"mount": "/", "percent": 79}], [], [], 0) == []
    assert _agent_alerts([], [], [], 85)[0]["key"] == "memory"
    assert _agent_alerts([], [], [], 95)[0]["level"] == "critical"
    assert _agent_alerts([], [], [], 70) == []


def test_agent_alerts_custom_thresholds():
    thresholds = {"disk_warning": 95, "disk_critical": 99, "memory_warning": 0, "memory_critical": 0}
    disks = [{"mount": "/", "percent": 96}]
    assert _agent_alerts(disks, [], [], 0, thresholds)[0]["level"] == "warning"
    assert _agent_alerts([{"mount": "/", "percent": 99.5}], [], [], 0, thresholds)[0]["level"] == "critical"
    assert _agent_alerts([{"mount": "/", "percent": 90}], [], [], 0, thresholds) == []
    # Memory thresholds of 0 disable memory alerts entirely.
    assert _agent_alerts([], [], [], 99, thresholds) == []


def test_agent_alerts_zero_disables_levels():
    disabled = {"disk_warning": 0, "disk_critical": 0}
    assert _agent_alerts([{"mount": "/", "percent": 99}], [], [], 0, disabled) == []
    # A disabled level does not leak into the other one.
    partial = {"disk_warning": 0, "disk_critical": 90}
    assert _agent_alerts([{"mount": "/", "percent": 85}], [], [], 0, partial) == []
    assert _agent_alerts([{"mount": "/", "percent": 95}], [], [], 0, partial)[0]["level"] == "critical"
