"""Agent-side managed-config executor.

Fetches the desired file content over the authenticated channel, verifies its
SHA-256 and size, then applies it atomically:

* block      — replace the file if it differs (or is missing).
* existence  — create the file if it is missing; never touches existing ones.
* removal    — delete the file if it exists; no-op when it is already gone.

Every write is staged to a temporary file and renamed into place, so readers
never see a half-written file.
"""

from __future__ import annotations

import hashlib
import json
import os
import pwd
import re
import secrets
import urllib.parse
from pathlib import Path
from typing import Any

MAX_CONTENT_BYTES = 256 * 1024
# Mirrors the server-side validation — the command args were already checked
# before queueing, but the config lives in an untrusted database row in the
# unlikely event the queue payload was altered, so re-check here too.
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,119}$")
MODES = {"block", "existence", "removal"}


def _sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _write_atomic(path: Path, content: str, target_user: str) -> None:
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    tmp = parent / f".sextant-managed-{secrets.token_hex(12)}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        if target_user:
            try:
                info = pwd.getpwnam(target_user)
            except KeyError as exc:
                raise RuntimeError(f"target user {target_user!r} does not exist") from exc
            try:
                os.chown(path, info.pw_uid, info.pw_gid)
            except (OSError, PermissionError) as exc:
                raise RuntimeError(f"cannot chown {path} to {target_user!r}") from exc
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _remove_file(path: Path) -> None:
    path.unlink()


def _apply_config(item: dict[str, Any], content: str) -> dict[str, Any]:
    path = Path(item["path"]).expanduser()
    target_user = str(item.get("target_user") or "")
    expected_sha256 = item["sha256"]
    expected_size = int(item["size"])

    actual_sha256, actual_size = _sha256(content), len(content.encode("utf-8"))
    if actual_sha256 != expected_sha256 or actual_size != expected_size:
        return {
            "slug": item["slug"],
            "path": str(item["path"]),
            "mode": item["mode"],
            "status": "failed",
            "error": "fetched content does not match the declared SHA-256/size",
            "sha256": expected_sha256,
        }

    mode = item["mode"]

    if mode == "removal":
        if path.exists():
            _remove_file(path)
            return {
                "slug": item["slug"],
                "path": str(item["path"]),
                "mode": mode,
                "status": "removed",
                "sha256": expected_sha256,
            }
        return {
            "slug": item["slug"],
            "path": str(item["path"]),
            "mode": mode,
            "status": "absent",
            "sha256": expected_sha256,
        }

    if mode == "existence":
        if path.exists():
            return {
                "slug": item["slug"],
                "path": str(item["path"]),
                "mode": mode,
                "status": "exists",
                "sha256": expected_sha256,
            }
        try:
            _write_atomic(path, content, target_user)
        except Exception as exc:
            return {
                "slug": item["slug"],
                "path": str(item["path"]),
                "mode": mode,
                "status": "failed",
                "error": str(exc)[:1000],
                "sha256": expected_sha256,
            }
        return {
            "slug": item["slug"],
            "path": str(item["path"]),
            "mode": mode,
            "status": "created",
            "sha256": expected_sha256,
        }

    # block
    if path.exists():
        try:
            current_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as exc:
            return {
                "slug": item["slug"],
                "path": str(item["path"]),
                "mode": mode,
                "status": "failed",
                "error": f"cannot read existing file: {exc}",
                "sha256": expected_sha256,
            }
        if current_hash == expected_sha256:
            return {
                "slug": item["slug"],
                "path": str(item["path"]),
                "mode": mode,
                "status": "matches",
                "sha256": expected_sha256,
            }
    try:
        _write_atomic(path, content, target_user)
    except Exception as exc:
        return {
            "slug": item["slug"],
            "path": str(item["path"]),
            "mode": mode,
            "status": "failed",
            "error": str(exc)[:1000],
            "sha256": expected_sha256,
        }
    return {
        "slug": item["slug"],
        "path": str(item["path"]),
        "mode": mode,
        "status": "replaced",
        "sha256": expected_sha256,
    }


def _fetch_content(client: Any, config: Any, slug: str, expected_sha256: str, expected_size: int) -> str:
    agent_id_q = urllib.parse.quote(config.agent_id, safe="")
    slug_q = urllib.parse.quote(slug, safe="")
    path = f"/api/agent/{agent_id_q}/managed-configs/{slug_q}/content"
    response = client._request("GET", path, token=config.agent_token, timeout=30)
    content = response.get("content")
    if not isinstance(content, str):
        raise RuntimeError("content endpoint returned no string content")
    actual_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
    if actual_sha256 != expected_sha256 or len(content.encode("utf-8")) != int(expected_size):
        raise RuntimeError("content failed verification")
    return content


def apply_managed_configs(
    config: Any,
    client: Any,
    raw_configs: Any,
    remote_policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply managed configs. Never raises — always returns a result object."""

    policy = remote_policy if isinstance(remote_policy, dict) else {}
    if not getattr(config, "allow_managed_configs", True) or not bool(policy.get("allow_managed_configs", False)):
        return {
            "status": "failed",
            "exit_code": None,
            "stdout": "",
            "stderr": "",
            "error": "managed configs are disabled by local process or server policy",
        }

    try:
        configs = raw_configs
        if not isinstance(configs, list) or not configs:
            raise ValueError("managed configs are required")
        if len(configs) > 10:
            raise ValueError("at most 10 managed configs are allowed per job")
        normalized = []
        for item in configs:
            if not isinstance(item, dict):
                raise ValueError("each managed config must be an object")
            slug = str(item.get("slug", "")).strip().lower()
            if not SLUG_RE.match(slug):
                raise ValueError("invalid slug")
            mode = str(item.get("mode", "")).strip().lower()
            if mode not in MODES:
                raise ValueError("invalid mode")
            path = str(item.get("path", "")).strip()
            if not path or path.startswith("/") or any(p == ".." for p in path.split("/")):
                raise ValueError("path is required and must be relative")
            sha256 = str(item.get("sha256", "")).strip().lower()
            if not _sha_hex(sha256) or len(sha256) != 64:
                raise ValueError("invalid sha256")
            size = int(item.get("size", 0))
            if size < 1 or size > MAX_CONTENT_BYTES:
                raise ValueError("invalid size")
            normalized.append({
                "slug": slug,
                "path": path,
                "mode": mode,
                "target_user": str(item.get("target_user", "")).strip(),
                "sha256": sha256,
                "size": size,
            })
    except ValueError as exc:
        return {
            "status": "failed",
            "exit_code": None,
            "stdout": "",
            "stderr": "",
            "error": str(exc),
        }

    results: list[dict[str, Any]] = []
    failed = False
    for item in normalized:
        try:
            content = _fetch_content(client, config, item["slug"], item["sha256"], item["size"])
            row = _apply_config(item, content)
            results.append(row)
            if row.get("status") == "failed":
                failed = True
        except Exception as exc:
            failed = True
            results.append({
                "slug": item["slug"],
                "path": item["path"],
                "mode": item["mode"],
                "status": "failed",
                "error": str(exc)[:1000],
                "sha256": item["sha256"],
            })

    stdout = json.dumps(results, ensure_ascii=False)
    return {
        "status": "failed" if failed else "succeeded",
        "exit_code": None if failed else 0,
        "stdout": stdout,
        "stderr": "",
        "error": "managed configs failed" if failed else "",
    }


def _sha_hex(value: str) -> bool:
    return bool(re.match(r"^[0-9a-f]{64}$", value or ""))
