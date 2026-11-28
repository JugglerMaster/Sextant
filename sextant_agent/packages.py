from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import AgentConfig, default_config_path


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

PACKAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._:@-]{0,127}$")
VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._:~-]{0,127}$")
MANAGERS = {"apt", "dnf", "winget", "choco", "custom"}
ACTIONS = {"install", "remove", "upgrade"}
MAX_ACTIONS = 25

CUSTOM_KINDS = {"deb", "rpm", "sh", "exe", "msi", "ps1"}
CUSTOM_INSTALL_ARG_RE = re.compile(r"^[A-Za-z0-9+._:~/-]{1,64}$")
CUSTOM_STATE_FILE_NAME = "custom-packages.json"
CUSTOM_MAX_ARTIFACT_BYTES = 200 * 1024 * 1024


def _run(args: list[str], timeout: int = 60) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def detect_managers() -> list[dict[str, str]]:
    detected: list[dict[str, str]] = []
    checks = [
        ("apt", "dpkg-query", ["--version"]),
        ("dnf", "dnf", ["--version"]),
        ("winget", "winget", ["--version"]),
        ("choco", "choco", ["--version"]),
    ]
    for name, binary, version_args in checks:
        exe = shutil.which(binary)
        if not exe:
            continue
        result = _run([exe, *version_args], timeout=10)
        version = ""
        if result and result.stdout:
            version = result.stdout.splitlines()[0].strip()[:128]
        detected.append({"name": name, "version": version})
    return detected


def _custom_state_path() -> Path:
    try:
        base = default_config_path().parent
    except Exception:
        base = Path.home() / ".config" / "sextant-agent"
    return base / CUSTOM_STATE_FILE_NAME


def _read_custom_state() -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(_custom_state_path().read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                str(key): value for key, value in data.items() if isinstance(value, dict)
            }
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _write_custom_state(state: dict[str, dict[str, Any]]) -> None:
    path = _custom_state_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        pass


def _custom_mark_installed(package: str, version: str, release_id: str, kind: str) -> None:
    state = _read_custom_state()
    state[package] = {
        "installed": True,
        "version": version,
        "release_id": release_id,
        "kind": kind,
        "updated_at": _now_iso(),
    }
    _write_custom_state(state)


def _custom_inventory_rows() -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for package, info in _read_custom_state().items():
        if not info.get("installed"):
            continue
        rows.append(
            {
                "manager": "custom",
                "package": package,
                "version": str(info.get("version", "")),
                "arch": "",
                "source": "",
                "last_seen": str(info.get("updated_at", "")),
            }
        )
    return rows


def _custom_mark_removed(package: str) -> None:
    state = _read_custom_state()
    state.pop(package, None)
    _write_custom_state(state)


def _custom_download_and_verify(action: dict[str, Any], config: AgentConfig, tmp_dir: Path) -> Path:
    """Download the pinned artifact and verify its SHA-256 before installing."""
    from .client import AgentClient

    url = str(action.get("download_url") or "")
    expected_sha = str(action.get("release_sha256") or "").strip().lower()
    expected_size = int(action.get("release_size") or 0)
    if not url or not expected_sha:
        raise RuntimeError("custom action is missing artifact metadata")
    client = AgentClient(config)
    target = tmp_dir / "artifact"
    try:
        downloaded = client.download(
            url,
            str(target),
            max_bytes=min(expected_size + 1024, CUSTOM_MAX_ARTIFACT_BYTES),
        )
    except Exception as exc:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        raise RuntimeError(f"Could not download the artifact: {exc}") from exc
    if downloaded != expected_size:
        raise RuntimeError("Downloaded artifact size does not match the expected size.")
    digest = hashlib.sha256()
    with target.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    if digest.hexdigest() != expected_sha:
        raise RuntimeError("SHA-256 does not match the pinned artifact.")
    return target


def _execute_custom(action: dict[str, Any], config: AgentConfig, env: dict[str, str]) -> dict[str, Any]:
    kind = str(action.get("kind") or "").lower()
    package = str(action.get("package") or "")
    version = str(action.get("version") or "")
    release_id = str(action.get("release_id") or "")
    install_arg = str(action.get("install_arg") or "")
    action_word = str(action.get("action") or "").lower()
    needs_artifact = action_word == "install" or kind in {"sh", "ps1", "msi"}
    logging_parts: list[str] = []
    tmp_dir = Path(tempfile.mkdtemp(prefix=".sextant-custom-"))
    try:
        artifact: Path | None = None
        if needs_artifact:
            try:
                artifact = _custom_download_and_verify(action, config, tmp_dir)
            except RuntimeError as exc:
                return {
                    "status": "failed",
                    "exit_code": None,
                    "stdout": "",
                    "stderr": "",
                    "error": str(exc),
                }
        if action_word == "install":
            cmd = _custom_install_command(kind, str(artifact), str(tmp_dir / "install.log"), install_arg)
        else:
            if kind == "exe":
                return {
                    "status": "failed",
                    "exit_code": None,
                    "stdout": "",
                    "stderr": "",
                    "error": "exe removal is not supported; use the vendor's uninstaller.",
                }
            cmd = _custom_remove_command(kind, str(artifact) if artifact else "", package)
        if cmd is None:
            return {
                "status": "failed",
                "exit_code": None,
                "stdout": "",
                "stderr": "",
                "error": "unsupported command",
            }
        from .executor import run_capture

        result = run_capture(
            cmd,
            timeout=300,
            max_output=min(config.max_output_bytes, 200_000),
            env=env,
        )
        if result["status"] == "succeeded":
            if action_word == "install":
                _custom_mark_installed(package, version, release_id, kind)
            else:
                _custom_mark_removed(package)
        elif result.get("error"):
            logging_parts.append(result["error"])
        output = f"[{kind}] {action_word} {package}"
        return {
            "status": result["status"],
            "exit_code": result.get("exit_code"),
            "stdout": output + ("\n" + result["stdout"] if result.get("stdout") else ""),
            "stderr": result.get("stderr", ""),
            "error": result.get("error", ""),
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _parse_winget(output: str) -> list[dict[str, str]]:
    packages: list[dict[str, str]] = []
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(("name ", "---", "no installed package")):
            continue
        parts = [part.strip() for part in re.split(r"\s{2,}", stripped) if part.strip()]
        if len(parts) < 3:
            continue
        package_id = parts[1]
        if not PACKAGE_RE.match(package_id):
            continue
        packages.append(
            {
                "manager": "winget",
                "package": package_id[:128],
                "version": parts[2][:128],
                "arch": "",
                "source": parts[4][:128] if len(parts) > 4 else "",
            }
        )
    return packages


def _custom_install_command(kind: str, artifact: str, log: str, install_arg: str) -> list[str] | None:
    if kind == "deb":
        return ["apt-get", "-o", "APT::Sandbox::User=root", "install", "-y", "--no-install-recommends", "-o", "DPkg::Lock::Timeout=60", artifact]
    if kind == "rpm":
        return ["dnf", "install", "-y", artifact]
    if kind == "sh":
        return ["/bin/bash", artifact]
    if kind == "exe":
        cmd = [artifact]
        if install_arg:
            cmd.append(install_arg)
        return cmd
    if kind == "msi":
        return ["msiexec", "/i", artifact, "/qn", "/norestart", "/L*v", log]
    if kind == "ps1":
        return ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", artifact]
    return None


def _custom_remove_command(kind: str, artifact: str, package: str) -> list[str] | None:
    if kind == "deb":
        return [
            "apt-get",
            "-o",
            "APT::Sandbox::User=root",
            "remove",
            "-y",
            "-o",
            "DPkg::Lock::Timeout=60",
            package,
        ]
    if kind == "rpm":
        return ["dnf", "remove", "-y", package]
    if kind == "sh":
        return ["/bin/bash", artifact, "--remove"]
    if kind == "exe":
        return None
    if kind == "msi":
        return ["msiexec", "/x", artifact, "/qn", "/norestart"]
    if kind == "ps1":
        return ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", artifact, "--remove"]
    return None


def collect_inventory(limit: int = 5000) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    if shutil.which("dpkg-query"):
        result = _run(
            ["dpkg-query", "-W", "-f=${Package}\t${Version}\t${Architecture}\n"],
            timeout=30,
        )
        if result and result.stdout:
            for line in result.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) < 2:
                    continue
                package = parts[0].strip()
                if not package or package.endswith((":amd64", ":arm64")):
                    continue
                entries.append(
                    {
                        "manager": "apt",
                        "package": package[:128],
                        "version": parts[1].strip()[:128],
                        "arch": (parts[2].strip() if len(parts) > 2 else "")[:32],
                        "source": "",
                    }
                )
    if shutil.which("winget"):
        result = _run(
            ["winget", "list", "--accept-source-agreements", "--disable-interactivity"],
            timeout=60,
        )
        if result and result.stdout:
            entries.extend(_parse_winget(result.stdout))
    entries.extend(_custom_inventory_rows())
    return entries[:limit]


def _command(manager: str, action: str, package: str, version: str) -> list[str] | None:
    if not PACKAGE_RE.match(package):
        return None
    if version and not VERSION_RE.match(version):
        return None
    target = f"{package}={version}" if manager == "apt" and version else package
    if manager == "dnf" and version:
        target = f"{package}-{version}"
    if manager == "apt":
        if action == "install":
            return ["apt-get", "-o", "APT::Sandbox::User=root", "install", "-y", "--no-install-recommends", "-o", "DPkg::Lock::Timeout=60", target]
        if action == "remove":
            return ["apt-get", "-o", "APT::Sandbox::User=root", "remove", "-y", "-o", "DPkg::Lock::Timeout=60", package]
        if action == "upgrade":
            return ["apt-get", "-o", "APT::Sandbox::User=root", "install", "-y", "--only-upgrade", "-o", "DPkg::Lock::Timeout=60", package]
    if manager == "dnf":
        if action == "install":
            return ["dnf", "install", "-y", target]
        if action == "remove":
            return ["dnf", "remove", "-y", package]
        if action == "upgrade":
            return ["dnf", "upgrade", "-y", package]
    if manager == "winget":
        if action == "install":
            return [
                "winget",
                "install",
                "--id",
                package,
                "--exact",
                "--silent",
                "--accept-package-agreements",
                "--accept-source-agreements",
                "--disable-interactivity",
            ]
        if action == "remove":
            return ["winget", "uninstall", "--id", package, "--exact", "--silent", "--disable-interactivity"]
        if action == "upgrade":
            return [
                "winget",
                "upgrade",
                "--id",
                package,
                "--exact",
                "--silent",
                "--accept-package-agreements",
                "--accept-source-agreements",
                "--disable-interactivity",
            ]
    if manager == "choco":
        if action == "install":
            cmd = ["choco", "install", "-y", "--no-progress", package]
            if version:
                cmd.extend(["--version", version])
            return cmd
        if action == "remove":
            return ["choco", "uninstall", "-y", "--no-progress", package]
        if action == "upgrade":
            return ["choco", "upgrade", "-y", "--no-progress", package]
    return None


def normalize_actions(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("actions must be a non-empty list")
    if len(raw) > MAX_ACTIONS:
        raise ValueError(f"at most {MAX_ACTIONS} package actions are allowed per job")
    normalized: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("each action must be an object")
        manager = str(item.get("manager", "")).lower()
        action = str(item.get("action", "")).lower()
        package = str(item.get("package", "")).strip()
        version = str(item.get("version") or "").strip()
        if manager not in MANAGERS:
            raise ValueError(f"unsupported manager: {manager}")
        if action not in ACTIONS:
            raise ValueError(f"unsupported action: {action}")
        if not PACKAGE_RE.match(package):
            raise ValueError("invalid package name")
        if version and not VERSION_RE.match(version):
            raise ValueError("invalid version")
        if manager == "custom":
            kind = str(item.get("kind") or "").lower()
            if kind not in CUSTOM_KINDS:
                raise ValueError("invalid custom kind")
            release_id = str(item.get("release_id") or "").strip()
            if not release_id:
                raise ValueError("custom action requires release_id")
            install_arg = str(item.get("install_arg") or "").strip()
            if install_arg and not CUSTOM_INSTALL_ARG_RE.match(install_arg):
                raise ValueError("invalid install_arg")
            download_url = str(item.get("download_url") or "").strip()
            release_sha256 = str(item.get("release_sha256") or "").strip().lower()
            release_size = int(item.get("release_size") or 0)
            needs_artifact = action == "install" or kind in {"sh", "ps1", "msi"}
            if needs_artifact:
                if not download_url or not release_sha256 or release_size < 1:
                    raise ValueError("custom action requires artifact metadata")
                if len(release_sha256) != 64 or release_sha256 != release_sha256.lower():
                    raise ValueError("invalid release_sha256")
            if action == "remove" and kind == "exe":
                raise ValueError("exe removal is not supported; use the vendor's uninstaller")
            normalized.append(
                {
                    "manager": "custom",
                    "action": action,
                    "package": package,
                    "version": version,
                    "kind": kind,
                    "release_id": release_id,
                    "install_arg": install_arg,
                    "download_url": download_url,
                    "release_sha256": release_sha256,
                    "release_size": release_size,
                }
            )
            continue
        normalized.append({"manager": manager, "action": action, "package": package, "version": version})
    return normalized


def apply_actions(
    raw_actions: Any,
    config: AgentConfig,
    remote_policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    policy = remote_policy if isinstance(remote_policy, dict) else {}
    if not config.allow_packages or not bool(policy.get("allow_packages", False)):
        return {
            "status": "failed",
            "exit_code": None,
            "stdout": "",
            "stderr": "",
            "error": "Package management is disabled by local or server policy.",
        }
    try:
        actions = normalize_actions(raw_actions)
    except ValueError as exc:
        return {"status": "failed", "exit_code": None, "stdout": "", "stderr": "", "error": str(exc)}

    from .executor import run_capture

    results: list[dict[str, Any]] = []
    lines: list[str] = []
    errors: list[str] = []
    failed = False
    env = dict(os.environ)
    env.update({"DEBIAN_FRONTEND": "noninteractive", "APT_LISTCHANGES_FRONTEND": "none"})
    for action in actions:
        if action["manager"] == "custom":
            result = _execute_custom(action, config, env)
            if result["status"] != "succeeded":
                failed = True
                if result.get("error"):
                    errors.append(f"{action['package']}: {result['error']}")
            lines.append(f"[custom] {action['action']} {action['package']}")
            if result.get("stdout"):
                lines.append(result["stdout"])
            if result.get("stderr"):
                lines.append(result["stderr"])
            results.append({**action, "status": result["status"], "exit_code": result.get("exit_code")})
            continue
        command = _command(action["manager"], action["action"], action["package"], action["version"])
        if command is None:
            results.append({**action, "status": "failed", "error": "unsupported command"})
            failed = True
            continue
        result = run_capture(command, timeout=300, max_output=min(config.max_output_bytes, 200_000), env=env)
        if result["status"] != "succeeded":
            failed = True
            if result.get("error"):
                errors.append(f"{action['package']}: {result['error']}")
        results.append({**action, "status": result["status"], "exit_code": result["exit_code"]})
        header = f"[{action['manager']}] {action['action']} {action['package']}"
        lines.append(header)
        if result.get("stdout"):
            lines.append(result["stdout"])
        if result.get("stderr"):
            lines.append(result["stderr"])
    return {
        "status": "failed" if failed else "succeeded",
        "exit_code": 1 if failed else 0,
        "stdout": "\n".join(lines)[: config.max_output_bytes],
        "stderr": "\n".join(errors)[: config.max_output_bytes],
        "error": "; ".join(errors)[:4000],
        "results": results,
    }
