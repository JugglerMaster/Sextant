"""Managed configs — desired-state text files that the agent forces to match
the server's copy with SHA-256 verification.

This module is the engine the console talks to and the agent relies on. It is
deliberately small and explicit:

* Content is stored as text, hashed at create/update time.
* Path is Unix-style relative (never absolute, no `..`, no symlinks).
* Targeting is `all` / `profile` / `devices`.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

MAX_CONTENT_BYTES = 256 * 1024
MAX_NAME_LENGTH = 120
MAX_DESCRIPTION_LENGTH = 2000
MAX_PATH_LENGTH = 256
MAX_COMPONENT_DEPTH = 8
MAX_DEVICES = 64

PATH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
DEVICES_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,63}$")

VALID_MODES = {"block", "existence", "removal"}
VALID_SCOPES = {"all", "profile", "devices"}


def slugify(value: str) -> str:
    """Lowercase slug with hyphens; empty-ish input raises."""
    slug = re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")
    slug = slug[:120]
    if not slug:
        raise ValueError("slug is required")
    return slug


def validate_path(value: str) -> str:
    """Validate a Unix-style relative path. Raises with a specific reason."""
    path = str(value or "").strip()
    if not path:
        raise ValueError("path is required")
    if len(path) > MAX_PATH_LENGTH:
        raise ValueError("path is too long")
    if path.startswith("/"):
        raise ValueError("path must be relative (no leading /)")
    if any(part == ".." for part in path.split("/")):
        raise ValueError("path must not contain parent components")
    parts = path.split("/")
    if len(parts) > MAX_COMPONENT_DEPTH:
        raise ValueError("path has too many components")
    for part in parts:
        if not PATH_SEGMENT_RE.match(part):
            raise ValueError(f"invalid path component: {part!r}")
    return path


def validate_target_user(value: str) -> str:
    """Empty means 'agent's own user'; otherwise a valid username."""
    user = str(value or "").strip()
    if not user:
        return ""
    if len(user) > 128 or not re.match(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$", user):
        raise ValueError("target_user must be an OS username (letters, digits, . _ -)")
    return user


def validate_mode(value: str) -> str:
    mode = str(value or "").strip().lower()
    if mode not in VALID_MODES:
        raise ValueError("mode must be block, existence, or removal")
    return mode


def validate_scope(value: str) -> str:
    scope = str(value or "").strip().lower() or "all"
    if scope not in VALID_SCOPES:
        raise ValueError("scope must be all, profile, or devices")
    return scope


def validate_name(value: str) -> str:
    name = str(value or "").strip()
    if not name:
        raise ValueError("name is required")
    if len(name) > MAX_NAME_LENGTH:
        raise ValueError("name is too long")
    return name


def validate_description(value: str) -> str:
    description = str(value or "").strip()
    if len(description) > MAX_DESCRIPTION_LENGTH:
        raise ValueError("description is too long")
    return description


def validate_content(value: str) -> str:
    content = str(value or "")
    if len(content.encode("utf-8")) > MAX_CONTENT_BYTES:
        raise ValueError("content exceeds 256 KiB")
    return content


def validate_devices(value: Any, scope: str) -> list[str]:
    """Normalize the device list for a 'devices'-scoped config. Empty list is fine for all/profile."""
    if scope != "devices":
        return []
    if not isinstance(value, list) or not value:
        raise ValueError("devices scope requires a non-empty device list")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or len(item) < 1 or len(item) > 64:
            raise ValueError("each device must be a string (max 64 characters)")
        if not DEVICES_SEGMENT_RE.match(item):
            raise ValueError(f"invalid device id: {item!r}")
        if item not in out:
            out.append(item)
    return out[:MAX_DEVICES]


def normalize_devices_for(scope: str, devices: Any) -> list[str]:
    """Normalize the device list for a config (never smuggles devices into all/profile)."""
    return validate_devices(devices, scope)


def validate_profile_id(value: str, scope: str) -> str:
    """Returns the profile id for profile-scoped configs; empty for others."""
    if scope != "profile":
        return ""
    profile_id = str(value or "").strip()
    if not profile_id:
        raise ValueError("profile scope requires a profile_id")
    if not re.match(r"^prof_[A-Za-z0-9]{8,32}$", profile_id):
        raise ValueError("invalid profile_id")
    return profile_id


def hash_content(content: str) -> tuple[str, int]:
    """SHA-256 (lowercase hex) + byte size (bytes actually on the wire)."""
    data = content.encode("utf-8")
    return hashlib.sha256(data).hexdigest(), len(data)


def config_target_user(config: dict[str, Any]) -> str:
    """The target user the config writes as. Empty means 'agent's own user'."""
    return str(config.get("target_user") or "")


def config_matches_agent(config: dict[str, Any], agent_row: dict[str, Any]) -> bool:
    """Whether a config applies to this agent."""
    if not bool(config.get("enabled", True)):
        return False
    scope = str(config.get("scope") or "all")
    if scope == "all":
        return True
    if scope == "profile":
        profile_id = str(config.get("profile_id") or "")
        return profile_id != "" and str(agent_row.get("profile_id") or "") == profile_id
    if scope == "devices":
        devices = config.get("devices")
        if isinstance(devices, str):
            import json
            try:
                devices = json.loads(devices)
            except Exception:
                devices = []
        if not isinstance(devices, list):
            return False
        return str(agent_row.get("id")) in devices
    return False


# ---- Server-side view/row helpers -------------------------------------------

import json as _json


def load_devices(devices_raw, devices_column_is_json=True):
    """Parse the devices column (JSON text or list) into a list of strings."""
    if isinstance(devices_raw, list):
        return devices_raw
    try:
        value = _json.loads(devices_raw or "[]")
        return [str(item) for item in value] if isinstance(value, list) else []
    except ValueError:
        return []


def managed_config_item(row: object) -> dict:
    """Build the command-args item for one config row."""
    return {
        "slug": str(row["slug"]),
        "path": str(row["path"]),
        "mode": str(row["mode"]),
        "target_user": str(row["target_user"] or ""),
        "sha256": str(row["sha256"]),
        "size": int(row["size"]),
    }


def managed_config_view(row: object, state: dict | None = None) -> dict:
    """Public view for one managed config."""
    devices = load_devices(row["devices"]) if row["devices"] else []
    view = {
        "slug": str(row["slug"]),
        "name": str(row["name"]),
        "description": str(row["description"]),
        "path": str(row["path"]),
        "target_user": str(row["target_user"] or ""),
        "mode": str(row["mode"]),
        "scope": str(row["scope"]),
        "profile_id": str(row["profile_id"] or "") or None,
        "devices": devices,
        "enabled": bool(row["enabled"]),
        "size": int(row["size"]),
        "sha256": str(row["sha256"]),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }
    if state is not None:
        view["state"] = state
    return view


def managed_config_state_view(state: object | None) -> dict | None:
    if state is None:
        return None
    return {
        "status": str(state["status"]),
        "applied_at": str(state["applied_at"] or ""),
        "mode": str(state["mode"]),
        "hash": str(state["hash"] or ""),
        "error": str(state["error"] or ""),
        "detail": str(state["detail"] or ""),
    }


def managed_config_state_for_agent(database: object, slug: str, agent_id: str):
    row = database.get_managed_config_state(agent_id, slug)
    return managed_config_state_view(row)
