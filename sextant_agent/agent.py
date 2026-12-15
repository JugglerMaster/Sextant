from __future__ import annotations

import atexit
import logging
import queue
import random
import signal
import threading
import time
from typing import Any

from .client import AgentClient, AgentHTTPError
from .collectors import MetricsCollector
from .config import AgentConfig
from .console import ConsoleError, ConsoleManager
from .docker import DOCKER_MUTATION_ACTIONS, DockerCollector
from .executor import execute_command
from . import selfupdate

logger = logging.getLogger("sextant_agent")

OUTPUT_BATCH_SECONDS = 0.15
OUTPUT_BATCH_CHARS = 16 * 1024


class _OutputUploader:
    """Batch command output chunks onto a background upload thread.

    Streaming is best-effort: a failed upload is logged and dropped so it can
    never prevent the final result from being posted.
    """

    def __init__(self, client: AgentClient, command_id: str):
        self.client = client
        self.command_id = command_id
        self._queue: queue.Queue[tuple[str, str] | None] = queue.Queue()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def push(self, stream: str, text: str) -> None:
        if text:
            self._queue.put((stream, text))

    def close(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._queue.put(None)
        self._thread.join(timeout)

    def _run(self) -> None:
        buffers = {"stdout": [], "stderr": []}
        sizes = {"stdout": 0, "stderr": 0}
        seqs = {"stdout": 0, "stderr": 0}
        last_flush = time.monotonic()

        def flush(stream: str | None = None) -> None:
            nonlocal last_flush
            streams = [stream] if stream else ["stdout", "stderr"]
            for name in streams:
                text = "".join(buffers[name])
                if not text:
                    continue
                buffers[name].clear()
                sizes[name] = 0
                seqs[name] += 1
                try:
                    self.client.send_output(self.command_id, name, seqs[name], text)
                except Exception as exc:
                    logger.warning(
                        "Dropping command %s %s output chunk %s: %s",
                        self.command_id,
                        name,
                        seqs[name],
                        exc,
                    )
            last_flush = time.monotonic()

        while True:
            try:
                item = self._queue.get(timeout=0.1)
            except queue.Empty:
                if time.monotonic() - last_flush >= OUTPUT_BATCH_SECONDS:
                    flush()
                if self._stop.is_set() and self._queue.empty():
                    flush()
                    return
                continue
            if item is None:
                flush()
                return
            stream, text = item
            buffers[stream].append(text)
            sizes[stream] += len(text)
            if sizes[stream] >= OUTPUT_BATCH_CHARS:
                flush(stream)
            elif time.monotonic() - last_flush >= OUTPUT_BATCH_SECONDS:
                flush()
        # Any chunks still buffered are flushed by the sentinel or idleness path.


class AgentRunner:
    def __init__(self, config: AgentConfig):
        self.config = config
        self.client = AgentClient(config)
        self.collector = MetricsCollector(config)
        self.docker = DockerCollector(config)
        self.stop_event = threading.Event()
        self.console = ConsoleManager(config, self.client, self.stop_event)
        atexit.register(self.console.close_all)
        self.remote_policy: dict[str, Any] = {}
        self._installed_signals = False
        self._update_notice: str | None = None
        self._local_max_output_bytes = config.max_output_bytes
        self._local_allow_self_update = config.allow_self_update

    def install_signal_handlers(self) -> None:
        if self._installed_signals:
            return
        self._installed_signals = True
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, self._handle_signal)
            except (ValueError, OSError):
                pass

    def _handle_signal(self, signum, _frame) -> None:
        logger.info("Received signal %s, stopping after the current operation.", signum)
        self.stop_event.set()

    def run(self, once: bool = False) -> int:
        self.install_signal_handlers()
        logger.info(
            "Agent %s starting against %s (interval=%ss, shell=%s, power=%s, service=%s)",
            self.config.agent_id,
            self.config.server_url,
            self.config.interval,
            self.config.allow_shell,
            self.config.allow_power,
            self.config.allow_service,
        )
        failures = 0
        while not self.stop_event.is_set():
            try:
                snapshot = self.collector.snapshot()
                snapshot["docker"] = self.docker.summary()
                response = self.client.heartbeat(snapshot)
                self.collector.ack_package_payload(response.get("package_inventory_revision"))
                failures = 0
                self._apply_policy(response.get("policy"))
                self._apply_profile(response.get("profile"))
                if response.get("request_package_inventory") == "full":
                    self.collector.request_package_full()
                if response.get("request_docker_inventory"):
                    self.docker.request_inventory()
                self._note_update(response.get("agent_update"))
                commands = response.get("commands") or []
                for command in commands:
                    if self.stop_event.is_set():
                        break
                    self._execute(command)
                self._upload_docker_inventory()
                if once:
                    return 0
                if commands:
                    # Only one command is dispatched per heartbeat; poll again
                    # immediately so a backlog drains without waiting a full
                    # interval between commands.
                    if self.stop_event.wait(0.5):
                        break
                    continue
            except AgentHTTPError as exc:
                if exc.status in {401, 403}:
                    logger.error("Agent credentials rejected (%s). Update the agent config token.", exc)
                    return 2
                logger.error("Heartbeat rejected: %s", exc)
                failures += 1
            except Exception as exc:
                failures += 1
                logger.warning("Heartbeat failed: %s", exc)

            if once:
                return 1
            wait = self.config.interval
            if failures:
                wait = min(wait, 15)
            wait += random.uniform(0, min(5, wait / 4))
            if self.stop_event.wait(wait):
                break
        return 0

    def _execute(self, command: dict[str, Any]) -> None:
        command_id = str(command.get("id", ""))
        kind = str(command.get("kind", ""))
        logger.info("Executing command %s (%s)", command_id, kind)
        if kind == "docker":
            self._execute_docker(command)
            return
        if kind == "discovery":
            self._execute_discovery(command)
            return
        if kind == "refresh":
            self.collector.request_inventory_refresh()
            self.docker.request_inventory()
            return
        if kind == "rollback":
            self._execute_rollback(command)
            return
        uploader = _OutputUploader(self.client, command_id) if command_id else None

        def on_chunk(stream: str, text: str) -> None:
            if uploader is not None:
                uploader.push(stream, text)

        started = time.time()
        try:
            result = execute_command(command, self.config, self.remote_policy, on_chunk=on_chunk, client=self.client)
        except Exception as exc:  # defensive: never let one command kill the agent loop
            logger.exception("Command %s crashed the executor", command_id)
            result = {
                "status": "failed",
                "exit_code": None,
                "stdout": "",
                "stderr": "",
                "error": f"Agent executor error: {type(exc).__name__}",
            }
        finally:
            # Flush accepted output before posting the result so the server can
            # emit the final chunk before the terminal command event.
            if uploader is not None:
                uploader.close()
        result.setdefault("started_at", "")
        result["started_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started))
        result["completed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        logger.info(
            "Command %s finished: %s exit=%s in %.1fs",
            command_id,
            result.get("status"),
            result.get("exit_code"),
            time.time() - started,
        )

        self._post_result(command_id, result)

    def _execute_docker(self, command: dict[str, Any]) -> None:
        command_id = str(command.get("id", ""))
        args = command.get("args") if isinstance(command.get("args"), dict) else {}
        action = str(args.get("action", "")).lower()
        started = time.time()
        if action == "console.open":
            if not self.docker.exec_enabled():
                result = {
                    "status": "failed",
                    "exit_code": None,
                    "stdout": "",
                    "stderr": "",
                    "error": "Interactive console is disabled by local or server policy.",
                }
            else:
                session_id = str(args.get("session_id", "") or "")
                container_id, error = self.docker.resolve_container(
                    str(args.get("container_id", "") or "")
                )
                if container_id is None:
                    result = {
                        "status": "failed",
                        "exit_code": None,
                        "stdout": "",
                        "stderr": "",
                        "error": error,
                    }
                else:
                    try:
                        self.console.open(
                            session_id,
                            container_id,
                            args,
                            self.docker._docker_env(),
                        )
                        result = {
                            "status": "succeeded",
                            "exit_code": 0,
                            "stdout": "Container console opened.",
                            "stderr": "",
                            "error": "",
                        }
                    except ConsoleError as exc:
                        result = {
                            "status": "failed",
                            "exit_code": None,
                            "stdout": "",
                            "stderr": "",
                            "error": str(exc),
                        }
        elif action == "inventory.refresh":
            if not self.docker.enabled():
                result = {
                    "status": "failed",
                    "exit_code": None,
                    "stdout": "",
                    "stderr": "",
                    "error": "Docker collection is disabled by local config, profile, or server policy.",
                }
            elif self._upload_docker_inventory(force=True):
                result = {
                    "status": "succeeded",
                    "exit_code": 0,
                    "stdout": "Docker inventory refreshed.",
                    "stderr": "",
                    "error": "",
                }
            else:
                result = {
                    "status": "failed",
                    "exit_code": None,
                    "stdout": "",
                    "stderr": "",
                    "error": "Docker inventory could not be collected or uploaded.",
                }
        elif action.startswith("compose."):
            deployment_id = str(args.get("deployment_id", "") or "")
            try:
                bundle, headers = self.client.download_bundle(
                    f"/api/agent/{self.config.agent_id}/docker/deployments/{deployment_id}/bundle",
                    max_bytes=4 * 1024 * 1024,
                )
                result = self.docker.execute_compose(action, args, bundle, headers)
            except Exception as exc:
                result = {
                    "status": "failed",
                    "exit_code": None,
                    "stdout": "",
                    "stderr": "",
                    "error": f"Compose bundle download failed: {exc}",
                }
            if result.get("status") == "succeeded":
                self._upload_docker_inventory(force=True)
        else:
            result = self.docker.execute_action(action, args)
            if result.get("status") == "succeeded" and action in DOCKER_MUTATION_ACTIONS:
                self._upload_docker_inventory(force=True)
        result["started_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started))
        result["completed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self._post_result(command_id, result)

    def _execute_discovery(self, command: dict[str, Any]) -> None:
        from .discovery import AgentDiscoveryError, discovery_allowed, run_agent_scan

        command_id = str(command.get("id", ""))
        args = command.get("args") if isinstance(command.get("args"), dict) else {}
        started = time.time()
        if not discovery_allowed(self.config, self.remote_policy):
            result = {
                "status": "failed",
                "exit_code": None,
                "stdout": "",
                "stderr": "",
                "error": "Agent discovery is disabled by local config or server policy.",
            }
        elif str(args.get("action", "")).lower() != "discovery.scan":
            result = {
                "status": "failed",
                "exit_code": None,
                "stdout": "",
                "stderr": "",
                "error": "Unsupported discovery action.",
            }
        else:
            scan_id = str(args.get("scan_id", "") or "")
            try:
                if not scan_id:
                    raise AgentDiscoveryError("scan_id is required")
                report = run_agent_scan(
                    scope=args.get("scope") or [],
                    methods=args.get("methods") or [],
                    ports=args.get("ports") or [],
                    timeout_ms=int(args.get("timeout_ms", 600)),
                    concurrency=int(args.get("concurrency", 16)),
                    max_hosts=int(args.get("max_hosts", 512)),
                    excludes=args.get("exclude") or [],
                    deadline_seconds=float(args.get("budget_seconds") or 120.0),
                )
                if report.get("status") != "succeeded":
                    raise AgentDiscoveryError(str(report.get("error") or "Discovery scan failed."))
                self.client.report_discovery(scan_id, report)
                result = {
                    "status": "succeeded",
                    "exit_code": 0,
                    "stdout": (
                        f"Discovery scan {scan_id} reported "
                        f"{len(report.get('devices') or [])} device(s) for "
                        f"{report.get('segment') or 'the agent segment'}."
                    ),
                    "stderr": "",
                    "error": "",
                }
            except Exception as exc:
                result = {
                    "status": "failed",
                    "exit_code": None,
                    "stdout": "",
                    "stderr": "",
                    "error": f"Discovery scan failed: {exc}"[:4000],
                }
        result["started_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started))
        result["completed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self._post_result(command_id, result)

    def _upload_docker_inventory(self, force: bool = False) -> bool:
        payload = self.docker.collect_inventory(force=force)
        if payload is None:
            return False
        try:
            self.client.upload_docker_inventory(payload)
            logger.info(
                "Uploaded Docker inventory revision %s (%s containers, %s images)",
                payload.get("revision"),
                len(payload.get("containers") or []),
                len(payload.get("images") or []),
            )
            return True
        except Exception as exc:
            logger.warning("Could not upload Docker inventory: %s", exc)
            self.docker.request_inventory()
            return False

    def _execute_rollback(self, command: dict[str, Any]) -> None:
        """Rollback the agent to the previous version."""
        command_id = str(command.get("id", ""))
        logger.info("Rolling back agent %s", command.get("reason", ""))
        try:
            result = selfupdate.rollback_update(self.config, restart=True)
        except Exception as exc:
            result = {"status": "failed", "error": str(exc)}
        status = result.get("status", "failed")
        error = result.get("error", "")
        logger.info("Rollback %s: %s", status, error or "")
        if status == "switched":
            self._report_update_result("success", result.get("version", ""), "")
        else:
            self._report_update_result("failure", "", error or "")
        self._post_result(command_id, {"status": status, "exit_code": None, "stdout": "", "stderr": error, "error": error})

    def _post_result(self, command_id: str, result: dict[str, Any]) -> None:
        if not command_id:
            return
        last_error: Exception | None = None
        for attempt in range(1, 4):
            try:
                self.client.send_result(command_id, result)
                return
            except Exception as exc:
                last_error = exc
                logger.warning("Could not post result for %s (attempt %s/3): %s", command_id, attempt, exc)
                if self.stop_event.wait(2 * attempt):
                    return
        logger.error("Giving up posting result for %s: %s", command_id, last_error)

    def _note_update(self, info: Any) -> None:
        if not isinstance(info, dict) or not info.get("available"):
            return
        if not self.config.allow_self_update:
            logger.warning("Agent update %s is available but allow_self_update is false.", info.get("version"))
            return
        version = str(info.get("version") or "")
        if info.get("directed"):
            # A rollout directive is an instruction to update now. Do not let
            # the notice dedupe below swallow it when this version was already
            # announced on an earlier heartbeat.
            self._apply_directed_update(info)
            return
        if version and version == self._update_notice:
            return
        self._update_notice = version
        logger.warning(
            "Agent update %s is available (current %s). Run: sextant-agent update --apply --restart",
            info.get("version"),
            info.get("current_version"),
        )

    def _apply_directed_update(self, info: dict[str, Any]) -> None:
        """Apply a server-directed update and report the result."""
        version = str(info.get("version") or "")
        logger.info("Applying directed agent update to %s", version)
        try:
            result = selfupdate.apply_update(
                self.config,
                info,
                restart=True,
            )
        except Exception as exc:
            result = {"status": "failed", "error": str(exc)}
        status = result.get("status", "failed")
        error = result.get("error", "")
        if status in {"switched", "staged"}:
            self._report_update_result("success", version, "")
        else:
            self._report_update_result("failure", version, error or "")
        logger.info("Directed update %s: %s", status, error or "")

    def _report_update_result(self, status: str, version: str, error: str) -> None:
        """Report the update result to the server."""
        try:
            self.client._request(
                "POST",
                f"/api/agent/{self.config.agent_id}/update/result",
                {
                    "status": status,
                    "version": version,
                    "error": error,
                },
            )
        except Exception as exc:
            logger.warning("Failed to report update result: %s", exc)

    def _apply_profile(self, profile: Any) -> None:
        if not isinstance(profile, dict):
            return
        collection = profile.get("collection") if isinstance(profile.get("collection"), dict) else {}
        modules = profile.get("modules") if isinstance(profile.get("modules"), dict) else {}
        update = profile.get("update") if isinstance(profile.get("update"), dict) else {}
        self.config.interval = max(10, min(int(profile.get("heartbeat_seconds", self.config.interval)), 3600))
        self.config.service_inventory_interval = max(
            60, min(int(collection.get("service_inventory_seconds", 21600)), 86400)
        )
        self.config.package_inventory_interval = max(
            300, min(int(collection.get("package_inventory_seconds", 86400)), 604800)
        )
        self.config.package_full_interval = max(
            3600, min(int(collection.get("package_full_seconds", 604800)), 2592000)
        )
        self.config.max_output_bytes = min(
            self._local_max_output_bytes, max(1024, int(profile.get("max_output_bytes", 200000)))
        )
        self.config.allow_self_update = self._local_allow_self_update and bool(
            update.get("allow_self_update", True)
        ) and bool(modules.get("self_update", True))
        self.remote_policy["allow_shell"] = bool(self.remote_policy.get("allow_shell", True)) and bool(
            modules.get("shell", True)
        )
        self.remote_policy["allow_power"] = bool(self.remote_policy.get("allow_power", True)) and bool(
            modules.get("power", True)
        )
        self.remote_policy["allow_service"] = bool(self.remote_policy.get("allow_service", True)) and bool(
            modules.get("service_control", True)
        )
        self.remote_policy["allow_packages"] = bool(self.remote_policy.get("allow_packages", False)) and bool(
            modules.get("package_management", False)
        )
        self.remote_policy["allow_docker"] = bool(self.remote_policy.get("allow_docker", False)) and bool(
            modules.get("docker", False)
        )
        self.remote_policy["allow_docker_exec"] = bool(
            self.remote_policy.get("allow_docker_exec", False)
        ) and bool(modules.get("docker", False))
        self.remote_policy["allow_docker_compose"] = bool(
            self.remote_policy.get("allow_docker_compose", False)
        ) and bool(modules.get("docker", False))
        self.remote_policy["allow_docker_prune"] = bool(
            self.remote_policy.get("allow_docker_prune", False)
        ) and bool(modules.get("docker", False))
        self.remote_policy["allow_discovery"] = bool(
            self.remote_policy.get("allow_discovery", False)
        ) and bool(modules.get("discovery", False))
        self.collector.set_profile(profile)
        self.docker.set_profile(profile)
        self.docker.set_policy(self.remote_policy)

    def _apply_policy(self, policy: Any) -> None:
        if not isinstance(policy, dict):
            return
        watches = policy.get("watch_services")
        if isinstance(watches, list):
            self.collector.set_watch_services([str(item) for item in watches])
        self.remote_policy = {
            "allow_shell": bool(policy.get("allow_shell", True)),
            "allow_power": bool(policy.get("allow_power", True)),
            "allow_service": bool(policy.get("allow_service", True)),
            "allow_packages": bool(policy.get("allow_packages", False)),
            "allow_docker": bool(policy.get("allow_docker", False)),
            "allow_docker_exec": bool(policy.get("allow_docker_exec", False)),
            "allow_docker_compose": bool(policy.get("allow_docker_compose", False)),
            "allow_docker_prune": bool(policy.get("allow_docker_prune", False)),
            "docker_enabled": bool(policy.get("docker_enabled", False)),
            "allow_discovery": bool(policy.get("allow_discovery", False)),
        }
        self.docker.set_policy(self.remote_policy)

    def health(self) -> dict[str, Any]:
        return self.client.health()
