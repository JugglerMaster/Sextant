from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

from .config import Settings
from .db import dumps, loads, parse_iso

SERVICE_NAME_RE = re.compile(r"^[A-Za-z0-9_.@:+][A-Za-z0-9_.@:+ -]{0,254}$")
PACKAGE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._:@-]{0,127}$")
PACKAGE_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._:~-]{0,127}$")
PACKAGE_MANAGERS = {"apt", "dnf", "winget", "choco", "custom"}
PACKAGE_ACTIONS = {"install", "remove", "upgrade"}
CUSTOM_KINDS = {"deb", "rpm", "sh", "exe", "msi", "ps1"}
CUSTOM_INSTALL_ARG_RE = re.compile(r"^[A-Za-z0-9+._:~/-]{1,64}$")
SHELL_VALUES = {"bash", "powershell", "cmd"}
POWER_ACTIONS = {"shutdown", "reboot", "cancel"}
SERVICE_ACTIONS = {"start", "stop", "restart", "enable", "disable", "status"}
ROLE_RANK = {"viewer": 1, "operator": 2, "admin": 3}


def role_at_least(user: dict[str, Any], role: str) -> bool:
    return ROLE_RANK.get(user.get("role", ""), 0) >= ROLE_RANK.get(role, 99)


def validate_command_args(kind: str, args: dict[str, Any]) -> dict[str, Any]:
    if kind == "shell":
        shell = str(args.get("shell", "bash")).lower()
        command = str(args.get("command", ""))
        if shell not in SHELL_VALUES:
            raise ValueError("shell must be bash, powershell, or cmd")
        if not command.strip():
            raise ValueError("command is required")
        if len(command) > 8000:
            raise ValueError("command is too long (max 8000 characters)")
        timeout = int(args.get("timeout", 60))
        if not 5 <= timeout <= 300:
            raise ValueError("timeout must be between 5 and 300 seconds")
        return {"shell": shell, "command": command, "timeout": timeout}

    if kind == "power":
        action = str(args.get("action", "")).lower()
        if action not in POWER_ACTIONS:
            raise ValueError("power action must be shutdown, reboot, or cancel")
        delay = int(args.get("delay", 30))
        if not 0 <= delay <= 600:
            raise ValueError("delay must be between 0 and 600 seconds")
        return {"action": action, "delay": delay}

    if kind == "service":
        action = str(args.get("action", "")).lower()
        name = str(args.get("name", "")).strip()
        if action not in SERVICE_ACTIONS:
            raise ValueError("service action must be start, stop, restart, enable, disable, or status")
        if not SERVICE_NAME_RE.match(name):
            raise ValueError("invalid service name")
        return {"action": action, "name": name}

    if kind == "refresh":
        return {}

    if kind == "managed_configs":
        items = args.get("configs")
        if not isinstance(items, list) or not items:
            raise ValueError("managed configs are required")
        if len(items) > 10:
            raise ValueError("at most 10 managed configs are allowed per job")
        normalized = []
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("each managed config must be an object")
            slug = str(item.get("slug", "")).strip().lower()
            if not re.match(r"^[a-z0-9][a-z0-9-]{0,119}$", slug):
                raise ValueError("invalid slug")
            mode = str(item.get("mode", "")).strip().lower()
            if mode not in {"block", "existence", "removal"}:
                raise ValueError("invalid managed config mode")
            path = str(item.get("path", "")).strip()
            if not path:
                raise ValueError("path is required")
            if path.startswith("/") or any(part == ".." for part in path.split("/")):
                raise ValueError("path must be relative and contain no parent components")
            parts = path.split("/")
            if len(parts) > 8:
                raise ValueError("path has too many components")
            for part in parts:
                if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", part):
                    raise ValueError("invalid path component")
            if len(path) > 256:
                raise ValueError("path is too long")
            target_user = str(item.get("target_user", "")).strip()
            if len(target_user) > 128 or (target_user and not re.match(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$", target_user)):
                raise ValueError("invalid target_user")
            sha256 = str(item.get("sha256", "")).strip().lower()
            if len(sha256) != 64 or not re.match(r"^[0-9a-f]{64}$", sha256):
                raise ValueError("invalid sha256")
            size = int(item.get("size", 0))
            if size < 1 or size > 262_144:
                raise ValueError("invalid size")
            normalized.append(
                {
                    "slug": slug,
                    "path": path,
                    "mode": mode,
                    "target_user": target_user,
                    "sha256": sha256,
                    "size": size,
                }
            )
        return {"configs": normalized}

    if kind == "domain":
        action = str(args.get("action") or "join").strip().lower()
        if action not in {"join", "status", "apply_policy"}:
            raise ValueError("domain action must be join, status, or apply_policy")
        if action == "status":
            return {"action": "status"}
        if action == "apply_policy":
            domain = str(args.get("domain") or "").strip().lower()
            if domain and not re.match(
                r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,253})[A-Za-z0-9]$", domain
            ):
                raise ValueError("invalid domain name")
            policy = args.get("policy")
            if not isinstance(policy, dict):
                raise ValueError("domain login policy must be an object")
            normalized_policy: dict[str, Any] = {}
            for key, default in (
                ("ssh_login", True),
                ("password_authentication", True),
                ("create_home", True),
                ("sudo_domain_admins", True),
                ("short_names", False),
            ):
                value = policy.get(key, default)
                if not isinstance(value, bool):
                    raise ValueError(f"domain login policy {key} must be a boolean")
                normalized_policy[key] = value
            users = policy.get("protected_users", [])
            if isinstance(users, str):
                users = re.split(r"[\s,]+", users)
            if not isinstance(users, (list, tuple)) or len(users) > 32:
                raise ValueError("protected_users must contain at most 32 usernames")
            protected_users: list[str] = []
            for item in users:
                name = str(item or "").strip()
                if not re.match(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$", name):
                    raise ValueError(f"invalid protected local username: {name!r}")
                if name not in protected_users:
                    protected_users.append(name)
            normalized_policy["protected_users"] = protected_users
            return {
                "action": "apply_policy",
                "domain": domain,
                "policy": normalized_policy,
                "timeout": max(30, min(900, int(args.get("timeout", 300)))),
            }
        if str(args.get("password") or ""):
            raise ValueError("Domain passwords are supplied only to the dedicated join endpoint")
        domain = str(args.get("domain") or "").strip()
        if not re.match(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,253})[A-Za-z0-9]$", domain):
            raise ValueError("invalid domain name")
        username = str(args.get("username") or "").strip()
        if not username or len(username) > 255 or any(ord(ch) < 32 for ch in username):
            raise ValueError("invalid domain username")
        ou = str(args.get("ou") or "").strip()
        if len(ou) > 1024 or any(ord(ch) < 32 for ch in ou):
            raise ValueError("invalid OU")
        computer_name = str(args.get("computer_name") or "").strip()
        if computer_name and not re.match(r"^[A-Za-z0-9][A-Za-z0-9-]{0,14}$", computer_name):
            raise ValueError("invalid computer name")
        server = str(args.get("server") or "").strip()
        if server and len(server) > 255:
            raise ValueError("invalid domain controller")
        method = str(args.get("method") or "auto").strip().lower()
        if method not in {"auto", "realm", "adcli"}:
            raise ValueError("domain method must be auto, realm, or adcli")
        return {
            "action": "join",
            "domain": domain,
            "username": username,
            "password": "",
            "ou": ou,
            "computer_name": computer_name,
            "server": server,
            "method": method,
            "install_prerequisites": bool(args.get("install_prerequisites")),
            "flush_dns": bool(args.get("flush_dns", True)),
            "reboot": bool(args.get("reboot")),
            "timeout": max(30, min(900, int(args.get("timeout", 300)))),
        }

    if kind == "docker":
        from .docker_rules import normalize_docker_command_args

        return normalize_docker_command_args(args)

    if kind == "discovery":
        from .discovery import validate_excludes, validate_network

        action = str(args.get("action", "")).strip().lower()
        if action != "discovery.scan":
            raise ValueError("discovery action must be discovery.scan")
        scan_id = str(args.get("scan_id", "")).strip()
        if not re.match(r"^dsc_[A-Za-z0-9]+$", scan_id):
            raise ValueError("invalid discovery scan id")
        scope = args.get("scope")
        if not isinstance(scope, list) or not scope or len(scope) > 16:
            raise ValueError("discovery scope must contain 1-16 CIDRs")
        normalized_scope = [str(validate_network(str(item))) for item in scope]
        methods = args.get("methods")
        if not isinstance(methods, list) or not methods:
            raise ValueError("discovery methods are required")
        normalized_methods = [str(item).strip().lower() for item in methods]
        allowed_methods = {"neigh", "dns", "oui", "ssdp", "tcp"}
        if any(item not in allowed_methods for item in normalized_methods):
            raise ValueError("unsupported discovery method")
        ports = args.get("ports")
        if not isinstance(ports, list) or not ports or len(ports) > 64:
            raise ValueError("discovery ports must contain 1-64 ports")
        normalized_ports: list[int] = []
        for item in ports:
            port = int(item)
            if not 1 <= port <= 65535:
                raise ValueError("discovery ports must be between 1 and 65535")
            if port not in normalized_ports:
                normalized_ports.append(port)
        timeout_ms = int(args.get("timeout_ms", 600))
        if not 100 <= timeout_ms <= 5000:
            raise ValueError("discovery timeout_ms must be between 100 and 5000")
        concurrency = int(args.get("concurrency", 16))
        if not 1 <= concurrency <= 128:
            raise ValueError("discovery concurrency must be between 1 and 128")
        max_hosts = int(args.get("max_hosts", 512))
        if not 1 <= max_hosts <= 4096:
            raise ValueError("discovery max_hosts must be between 1 and 4096")
        budget_seconds = int(args.get("budget_seconds", 120))
        if not 5 <= budget_seconds <= 300:
            raise ValueError("discovery budget_seconds must be between 5 and 300")
        excludes = args.get("exclude") or []
        if not isinstance(excludes, list) or len(excludes) > 32:
            raise ValueError("discovery exclude must contain at most 32 CIDRs")
        normalized_excludes = [str(item) for item in validate_excludes([str(item) for item in excludes])]
        return {
            "action": "discovery.scan",
            "scan_id": scan_id,
            "scope": list(dict.fromkeys(normalized_scope)),
            "methods": list(dict.fromkeys(normalized_methods)),
            "ports": normalized_ports,
            "timeout_ms": timeout_ms,
            "concurrency": concurrency,
            "max_hosts": max_hosts,
            "budget_seconds": budget_seconds,
            "exclude": normalized_excludes,
        }

    if kind == "package":
        actions = args.get("actions")
        if not isinstance(actions, list) or not actions:
            raise ValueError("package actions are required")
        if len(actions) > 25:
            raise ValueError("at most 25 package actions are allowed per job")
        normalized: list[dict[str, str]] = []
        for item in actions:
            if not isinstance(item, dict):
                raise ValueError("each package action must be an object")
            manager = str(item.get("manager", "")).lower()
            action = str(item.get("action", "")).lower()
            package = str(item.get("package", "")).strip()
            version = str(item.get("version") or "").strip()
            if manager not in PACKAGE_MANAGERS:
                raise ValueError("unsupported package manager")
            if action not in PACKAGE_ACTIONS:
                raise ValueError("package action must be install, remove, or upgrade")
            if not PACKAGE_NAME_RE.match(package):
                raise ValueError("invalid package name")
            if version and not PACKAGE_VERSION_RE.match(version):
                raise ValueError("invalid package version")
            item_out = {"manager": manager, "action": action, "package": package, "version": version}
            if manager == "custom":
                install_arg = str(item.get("install_arg") or "").strip()
                if install_arg and not CUSTOM_INSTALL_ARG_RE.match(install_arg):
                    raise ValueError("invalid install_arg")
                item_out["install_arg"] = install_arg
                kind = str(item.get("kind") or "").lower()
                if kind not in CUSTOM_KINDS:
                    raise ValueError("invalid custom kind")
                item_out["kind"] = kind
                release_id = str(item.get("release_id") or "").strip()
                if not re.match(r"^rel_[A-Za-z0-9]{16}$", release_id):
                    raise ValueError("invalid release_id")
                item_out["release_id"] = release_id
                download_url = str(item.get("download_url") or "").strip()
                if not download_url or not re.match(
                    r"^/api/agent/[A-Za-z0-9_-]+/store/releases/rel_[A-Za-z0-9]{16}/download$",
                    download_url,
                ):
                    raise ValueError("invalid download_url")
                item_out["download_url"] = download_url
                release_sha256 = str(item.get("release_sha256") or "").strip().lower()
                if len(release_sha256) != 64:
                    raise ValueError("invalid release_sha256")
                item_out["release_sha256"] = release_sha256
                release_size = int(item.get("release_size") or 0)
                if release_size < 1 or release_size > 4 * 1024 * 1024 * 1024:
                    raise ValueError("invalid release size")
                item_out["release_size"] = release_size
            normalized.append(item_out)
        return {"actions": normalized}

    raise ValueError("unsupported command kind")


def _alert_key_part(value: Any) -> str:
    """Encode a value so an alert key is safe inside a single URL path segment."""
    return quote(str(value), safe="").replace("%", "!")


# Default disk/memory alert thresholds in percent. A threshold of 0 disables
# that level fleet-wide; kept in sync with the SEXTANT_ALERT_* environment
# knobs parsed by Settings.from_env.
DEFAULT_ALERT_THRESHOLDS = {
    "disk_warning": 80,
    "disk_critical": 90,
    "memory_warning": 80,
    "memory_critical": 90,
}


def alert_thresholds(settings: Settings | None = None) -> dict[str, int]:
    """Resolve server settings into the threshold map used by _agent_alerts."""
    if settings is None:
        return dict(DEFAULT_ALERT_THRESHOLDS)
    return {
        "disk_warning": settings.alert_disk_warning_pct,
        "disk_critical": settings.alert_disk_critical_pct,
        "memory_warning": settings.alert_memory_warning_pct,
        "memory_critical": settings.alert_memory_critical_pct,
    }


def _agent_alerts(
    disks: list[dict],
    gpus: list[dict],
    services: list[dict],
    mem_pct: float,
    thresholds: dict[str, int] | None = None,
) -> list[dict]:
    limits = {**DEFAULT_ALERT_THRESHOLDS, **(thresholds or {})}
    disk_warning = max(0, int(limits.get("disk_warning") or 0))
    disk_critical = max(0, int(limits.get("disk_critical") or 0))
    memory_warning = max(0, int(limits.get("memory_warning") or 0))
    memory_critical = max(0, int(limits.get("memory_critical") or 0))
    alerts: list[dict] = []
    for disk in disks:
        mount = disk.get("mount") or "?"
        pct = float(disk.get("percent") or 0)
        key = f"disk:{_alert_key_part(mount)}"
        if disk_critical and pct >= disk_critical:
            alerts.append({"key": key, "level": "critical", "message": f"Disk {mount} is {pct:.0f}% full"})
        elif disk_warning and pct >= disk_warning:
            alerts.append({"key": key, "level": "warning", "message": f"Disk {mount} is {pct:.0f}% full"})
    if memory_critical and mem_pct >= memory_critical:
        alerts.append({"key": "memory", "level": "critical", "message": f"Memory is {mem_pct:.0f}% used"})
    elif memory_warning and mem_pct >= memory_warning:
        alerts.append({"key": "memory", "level": "warning", "message": f"Memory is {mem_pct:.0f}% used"})
    for index, gpu in enumerate(gpus):
        temp = float(gpu.get("temp_c") or 0)
        if temp >= 85:
            alerts.append(
                {
                    "key": f"gpu:{index}",
                    "level": "warning",
                    "message": f"GPU {gpu.get('name') or ''} is {temp:.0f} C",
                }
            )
    for service in services:
        if service.get("watched") and str(service.get("status", "")).lower() not in {"running", "active"}:
            name = service.get("name") or "?"
            alerts.append(
                {
                    "key": f"service:{_alert_key_part(name)}",
                    "level": "critical",
                    "message": f"Monitored service {name} is not running",
                }
            )
    return alerts


def _decorate_alerts(
    alerts: list[dict],
    states: dict[str, Any] | None,
    now: datetime,
    ack_ttl_hours: int = 168,
) -> list[dict]:
    states = states or {}
    ttl = timedelta(hours=max(1, min(8760, int(ack_ttl_hours))))
    decorated: list[dict] = []
    for alert in alerts:
        state = states.get(alert["key"])
        acknowledged_at = state["acknowledged_at"] if state is not None else None
        acknowledged_since = parse_iso(acknowledged_at)
        acknowledged = bool(acknowledged_since and now - acknowledged_since < ttl)
        snoozed_until = state["snoozed_until"] if state is not None else None
        until = parse_iso(snoozed_until)
        snoozed = bool(until is not None and until > now)
        incident_id = state["incident_id"] if state is not None else None
        first_seen_at = state["first_seen_at"] if state is not None else None
        last_seen_at = state["last_seen_at"] if state is not None else None
        decorated.append(
            {
                **alert,
                "incident_id": incident_id or f"incident:{alert['key']}:{first_seen_at or ''}",
                "first_seen_at": first_seen_at,
                "last_seen_at": last_seen_at,
                "acknowledged": acknowledged,
                "acknowledged_at": acknowledged_at,
                "acknowledged_by": state["acknowledged_by"] if state is not None else "",
                "snoozed": snoozed,
                "snoozed_until": snoozed_until if snoozed else None,
            }
        )
    return decorated


def heartbeat_seconds_from_row(row: sqlite3.Row, key: str = "heartbeat_seconds") -> int:
    """Read an agent's negotiated heartbeat cadence, tolerating older rows."""
    try:
        value = row[key]
    except (IndexError, KeyError):
        return 0
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def effective_offline_after_seconds(
    settings: Settings, heartbeat_seconds: int | None = None
) -> int:
    """Return the online window, allowing for the agent's heartbeat cadence.

    Relaxed profiles may only check in every few minutes, so a window shorter
    than the cadence would mark a healthy agent offline between polls. Allow
    one full cadence plus a grace period for jitter and slow requests.
    """
    window = max(1, int(settings.offline_after_seconds))
    try:
        cadence = int(heartbeat_seconds or 0)
    except (TypeError, ValueError):
        cadence = 0
    if cadence > 0:
        window = max(window, cadence + max(30, cadence // 4))
    return window


def agent_to_dict(
    row: sqlite3.Row,
    settings: Settings,
    now: datetime | None = None,
    alert_states: dict[str, Any] | None = None,
) -> dict[str, Any]:
    now = now or datetime.now().astimezone()
    last_seen = parse_iso(row["last_seen"])
    window = effective_offline_after_seconds(settings, heartbeat_seconds_from_row(row))
    online = bool(last_seen and (now - last_seen).total_seconds() <= window)
    disks = loads(row["disks"], [])
    gpus = loads(row["gpus"], [])
    services = loads(row["services"], [])
    startup = loads(row["startup"], [])
    mem_pct = float(row["mem_pct"] or 0)
    alerts = _decorate_alerts(
        _agent_alerts(disks, gpus, services, mem_pct, alert_thresholds(settings)),
        alert_states,
        now,
        settings.alert_ack_ttl_hours,
    )
    active_alerts = [alert for alert in alerts if not alert["acknowledged"] and not alert["snoozed"]]
    watch_services = loads(row["watch_services"], [])
    policy = loads(row["policy"], {})
    if not isinstance(watch_services, list):
        watch_services = []
    if not isinstance(policy, dict):
        policy = {}
    policy = {
        "allow_shell": bool(policy.get("allow_shell", True)),
        "allow_power": bool(policy.get("allow_power", True)),
        "allow_service": bool(policy.get("allow_service", True)),
        "allow_packages": bool(policy.get("allow_packages", True)),
        "allow_docker": bool(policy.get("allow_docker", False)),
        "allow_docker_exec": bool(policy.get("allow_docker_exec", False)),
        "allow_docker_compose": bool(policy.get("allow_docker_compose", False)),
        "allow_docker_prune": bool(policy.get("allow_docker_prune", False)),
        "docker_enabled": bool(policy.get("docker_enabled", False)),
    }
    return {
        "id": row["id"],
        "name": row["name"],
        "hostname": row["hostname"],
        "machine_id": row["machine_id"],
        "os": row["os"],
        "os_version": row["os_version"],
        "arch": row["arch"],
        "ip": row["ip"],
        "mac": row["mac"],
        "agent_version": row["agent_version"],
        "tags": loads(row["tags"], []),
        "notes": row["notes"],
        "watch_services": watch_services,
        "policy": policy,
        "profile_id": row["profile_id"],
        "enrolled_at": row["enrolled_at"],
        "last_seen": row["last_seen"],
        "service_inventory_at": row["service_inventory_at"],
        "online": online,
        "cpu_pct": round(float(row["cpu_pct"] or 0), 1),
        "mem_pct": round(mem_pct, 1),
        "mem_total": int(row["mem_total"] or 0),
        "mem_used": int(row["mem_used"] or 0),
        "uptime_seconds": int(row["uptime_seconds"] or 0),
        "disks": disks,
        "gpus": gpus,
        "services": services,
        "startup": startup,
        "extra": loads(row["extra"], {}),
        "alert_count": len(active_alerts),
        "alerts": alerts,
    }


def telemetry_sample_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    def optional_float(key: str) -> float | None:
        value = row[key]
        return None if value is None else round(float(value), 1)

    service_down = row["service_down"]
    return {
        "at": row["at"],
        "cpu_pct": optional_float("cpu_pct"),
        "mem_pct": optional_float("mem_pct"),
        "disk_max_pct": optional_float("disk_max_pct"),
        "gpu_max_util": optional_float("gpu_max_util"),
        "gpu_max_temp": optional_float("gpu_max_temp"),
        "service_down": None if service_down is None else int(service_down),
    }


def docker_host_to_dict(
    row: sqlite3.Row,
    config: Settings,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    last_seen = parse_iso(row["agent_last_seen"])
    window = effective_offline_after_seconds(
        config, heartbeat_seconds_from_row(row, "agent_heartbeat_seconds")
    )
    online = bool(last_seen and (now - last_seen).total_seconds() <= window)
    inventory_at = parse_iso(row["inventory_at"])
    age_seconds = None
    if inventory_at is not None:
        age_seconds = max(0, int((now - inventory_at).total_seconds()))
    available = bool(row["available"])
    stale = bool(
        not available
        or age_seconds is None
        or age_seconds > config.docker_inventory_stale_seconds
    )
    return {
        "agent_id": row["agent_id"],
        "name": row["agent_name"],
        "hostname": row["agent_hostname"],
        "os": row["agent_os"],
        "online": online,
        "last_seen": row["agent_last_seen"],
        "available": available,
        "reason": row["reason"],
        "engine_version": row["engine_version"],
        "api_version": row["api_version"],
        "compose_version": row["compose_version"],
        "compose_available": bool(row["compose_available"]),
        "rootless": bool(row["rootless"]),
        "storage_driver": row["storage_driver"],
        "cgroup_driver": row["cgroup_driver"],
        "docker_root_dir": row["docker_root_dir"],
        "counts": {
            "containers": int(row["container_count"]),
            "running": int(row["running_count"]),
            "paused": int(row["paused_count"]),
            "stopped": int(row["stopped_count"]),
            "unhealthy": int(row["unhealthy_count"]),
            "images": int(row["image_count"]),
            "volumes": int(row["volume_count"]),
            "networks": int(row["network_count"]),
        },
        "inventory_hash": row["inventory_hash"],
        "inventory_revision": int(row["inventory_revision"]),
        "inventory_at": row["inventory_at"],
        "collected_at": row["collected_at"],
        "heartbeat_at": row["heartbeat_at"],
        "age_seconds": age_seconds,
        "stale": stale,
        "last_error": row["last_error"],
    }


def docker_container_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["container_id"],
        "name": row["name"],
        "image": row["image"],
        "image_id": row["image_id"],
        "command": row["command"],
        "state": row["state"],
        "status": row["status"],
        "health": row["health"],
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "exit_code": row["exit_code"],
        "restart_policy": row["restart_policy"],
        "memory_limit": int(row["memory_limit"]),
        "nano_cpus": int(row["nano_cpus"]),
        "pids_limit": row["pids_limit"],
        "ports": loads(row["ports"], []),
        "labels": loads(row["labels"], {}),
        "mounts": loads(row["mounts"], []),
        "networks": loads(row["networks"], []),
        "compose_project": row["compose_project"],
        "compose_service": row["compose_service"],
        "compose_config_hash": row["compose_config_hash"],
        "updated_at": row["updated_at"],
    }


def docker_image_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["image_id"],
        "repo_tags": loads(row["repo_tags"], []),
        "repo_digests": loads(row["repo_digests"], []),
        "size": int(row["size"]),
        "shared_size": int(row["shared_size"]),
        "containers": int(row["container_count"]),
        "dangling": bool(row["dangling"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def docker_volume_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "name": row["name"],
        "driver": row["driver"],
        "scope": row["scope"],
        "mountpoint": row["mountpoint"],
        "labels": loads(row["labels"], {}),
        "in_use": bool(row["in_use"]),
        "updated_at": row["updated_at"],
    }


def docker_network_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["network_id"],
        "name": row["name"],
        "driver": row["driver"],
        "scope": row["scope"],
        "internal": bool(row["internal"]),
        "attachable": bool(row["attachable"]),
        "labels": loads(row["labels"], {}),
        "container_count": int(row["container_count"]),
        "updated_at": row["updated_at"],
    }


def docker_stack_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "slug": row["slug"],
        "name": row["name"],
        "description": row["description"],
        "current_revision_hash": row["current_revision_hash"],
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "archived_at": row["archived_at"],
        "deployed_host_count": int(row["deployed_host_count"]) if "deployed_host_count" in row.keys() else 0,
        "revision_count": int(row["revision_count"]) if "revision_count" in row.keys() else 0,
    }


def docker_stack_revision_to_dict(
    row: sqlite3.Row,
    *,
    include_files: bool = False,
) -> dict[str, Any]:
    result = {
        "id": row["id"],
        "stack_id": row["stack_id"],
        "revision_hash": row["revision_hash"],
        "message": row["message"],
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "files": loads(row["files"], []),
    }
    if not include_files:
        result["files"] = [
            {"name": item.get("name"), "size": item.get("size")}
            for item in result["files"]
            if isinstance(item, dict)
        ]
    return result


def docker_deployment_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    result = {
        "id": row["id"],
        "stack_id": row["stack_id"],
        "agent_id": row["agent_id"],
        "revision_hash": row["revision_hash"],
        "project_name": row["project_name"],
        "compose_config_hash": row["compose_config_hash"] if "compose_config_hash" in row.keys() else "",
        "action": row["action"],
        "status": row["status"],
        "command_id": row["command_id"],
        "active": bool(row["active"]),
        "pull_before_up": bool(row["pull_before_up"]),
        "remove_volumes": bool(row["remove_volumes"]),
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "error": row["error"],
        "log": row["log"],
    }
    if "stack_name" in row.keys():
        result["stack_name"] = row["stack_name"]
        result["stack_slug"] = row["stack_slug"]
    if "stack_current_revision_hash" in row.keys():
        result["drift"] = bool(
            result["active"]
            and result["revision_hash"]
            and result["revision_hash"] != row["stack_current_revision_hash"]
        )
    if "agent_name" in row.keys():
        result["agent_name"] = row["agent_name"]
    return result


def agent_event_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "agent_id": row["agent_id"],
        "at": row["at"],
        "kind": row["kind"],
        "severity": row["severity"],
        "title": row["title"],
        "detail": loads(row["detail"], {}),
    }


def command_to_dict(row: sqlite3.Row, full_output: bool = True) -> dict[str, Any]:
    stdout = row["stdout"] or ""
    stderr = row["stderr"] or ""
    truncated = False
    if not full_output:
        preview_limit = 4000
        if len(stdout) > preview_limit:
            stdout = stdout[:preview_limit] + "\n…[history preview; fetch the command for full output]"
            truncated = True
        if len(stderr) > preview_limit:
            stderr = stderr[:preview_limit] + "\n…[history preview; fetch the command for full output]"
            truncated = True
    return {
        "id": row["id"],
        "agent_id": row["agent_id"],
        "kind": row["kind"],
        "args": loads(row["args"], {}),
        "status": row["status"],
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "dispatched_at": row["dispatched_at"],
        "completed_at": row["completed_at"],
        "exit_code": row["exit_code"],
        "stdout": stdout,
        "stderr": stderr,
        "error": row["error"],
        "output_truncated": truncated,
    }


def user_to_dict(row: sqlite3.Row, session_count: int | None = None) -> dict[str, Any]:
    result = {
        "id": row["id"],
        "username": row["username"],
        "display_name": row["display_name"],
        "email": row["email"],
        "role": row["role"],
        "source": row["source"],
        "active": bool(row["is_active"]),
        "created_at": row["created_at"],
        "last_login_at": row["last_login_at"],
    }
    if session_count is not None:
        result["session_count"] = session_count
    return result


def session_to_dict(row: sqlite3.Row, current_session: str | None = None) -> dict[str, Any]:
    return {
        "id": row["id"],
        "created_at": row["created_at"],
        "last_seen_at": row["last_seen_at"],
        "expires_at": row["expires_at"],
        "ip": row["ip"],
        "user_agent": row["user_agent"],
        "current": bool(current_session and row["id"] == current_session),
    }


def wake_target_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "mac": row["mac"],
        "ip": row["ip"],
        "broadcast": row["broadcast"],
        "port": row["port"],
        "created_at": row["created_at"],
        "last_woken_at": row["last_woken_at"],
    }


def store_package_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "slug": row["slug"],
        "name": row["name"],
        "vendor": row["vendor"],
        "description": row["description"],
        "kind": row["kind"],
        "platforms": loads(row["platforms"], []),
        "created_at": row["created_at"],
        "archived_at": row["archived_at"],
    }


def store_release_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "package_id": row["package_id"],
        "version": row["version"],
        "artifact_type": row["artifact_type"],
        "filename": row["filename"],
        "size": row["size"],
        "sha256": row["sha256"],
        "channel": row["channel"],
        "min_version": row["min_version"],
        "mandatory": bool(row["mandatory"]),
        "notes_url": row["notes_url"],
        "published_at": row["published_at"],
        "published_by": row["published_by"],
    }


def _json_object(value: Any) -> dict[str, Any]:
    parsed = loads(value, {})
    return parsed if isinstance(parsed, dict) else {}


def discovered_device_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "first_seen": row["first_seen"],
        "last_seen": row["last_seen"],
        "mac": row["mac"],
        "ip": row["ip"],
        "hostname": row["hostname"],
        "vendor": row["vendor"],
        "device_type": row["device_type"],
        "os_guess": row["os_guess"],
        "confidence": round(float(row["confidence"] or 0), 2),
        "source": row["source"],
        "segment": row["segment"],
        "open_ports": loads(row["open_ports"], []),
        "services": _json_object(row["services"]),
        "mdns": _json_object(row["mdns"]),
        "ssdp": _json_object(row["ssdp"]),
        "evidence": _json_object(row["evidence"]),
        "state": row["state"],
        "agent_id": row["agent_id"],
        "wake_target_id": row["wake_target_id"],
        "tags": loads(row["tags"], []),
        "notes": row["notes"],
        "mac_randomized": bool(row["mac_randomized"]),
        "wake_status": row["wake_status"] if "wake_status" in row.keys() else "",
        "wake_verified_at": row["wake_verified_at"] if "wake_verified_at" in row.keys() else None,
        "change_kind": row["change_kind"] if "change_kind" in row.keys() else "",
        "change": _json_object(row["change_detail"])
        if "change_detail" in row.keys()
        else {},
        "changed_at": row["changed_at"] if "changed_at" in row.keys() else None,
        "conflict_detail": _json_object(row["conflict_detail"])
        if "conflict_detail" in row.keys()
        else {},
        "conflict": bool(row["conflict_at"])
        if "conflict_at" in row.keys()
        else False,
    }


def discovery_scan_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "scope": loads(row["scope"], []),
        "methods": loads(row["methods"], []),
        "initiated_by": row["initiated_by"],
        "agent_id": row["agent_id"] if "agent_id" in row.keys() else "",
        "source": row["source"] if "source" in row.keys() else "server",
        "command_id": row["command_id"] if "command_id" in row.keys() else "",
        "status": row["status"],
        "hosts_found": int(row["hosts_found"] or 0),
        "error": row["error"],
        "progress": int(row["progress"] or 0),
        "hosts_scanned": int(row["hosts_scanned"] or 0),
        "cancel_requested": bool(row["cancel_requested"]),
    }


def discovery_event_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "at": row["at"],
        "device_id": row["device_id"],
        "kind": row["kind"],
        "detail": loads(row["detail"], {}),
    }


def bounded_json(value: Any, limit: int = 10_000) -> str:
    encoded = dumps(value)
    if len(encoded) <= limit:
        return encoded
    return dumps({"truncated": True})
