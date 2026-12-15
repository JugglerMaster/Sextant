# Changelog

All notable changes to Sextant are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
semantic versioning.

## [0.8.36] - 2026-12-15

### Fixed

- **Directed-update result reporting no longer crashes.** `_report_update_result`
  read `self.config.id`, a field that does not exist on `AgentConfig` (the field
  is `agent_id`), so every result POST raised `AttributeError` that was swallowed
  by the surrounding `except`. On Windows this made the server-side rollout sweep
  mark updates as failed even though the new version had been fully staged and
  the `current` junction switched — the only missing step was the agent restart,
  and the failure looked like an update failure. A regression test now asserts
  the report reaches `/api/agent/<agent_id>/update/result` on both the success
  and failure paths.

- **Windows self-restart path hardened.** `schtasks /End` alone proved unable to
  terminate the agent process (both 0.8.35 Windows rollouts stalled with the
  task still registered as "running", so every follow-up `/Run` was refused and
  the machine kept running the stale version). The detached restart script now
  follows `/End` with a direct `Stop-Process -Force`, clears stale "currently
  running" task state before retrying `/Run`, waits up to 30 s for the new
  process to appear, and logs every step to
  `SextantAgent\restart.log` under `%ProgramData%` so future failures can be
  diagnosed after the fact.

## [0.8.35] - 2026-12-15

### Added

- **Configurable disk/memory alert thresholds.** The hardcoded 80%/90%
  warning/critical levels are now server settings: `SEXTANT_ALERT_DISK_WARNING_PCT`,
  `SEXTANT_ALERT_DISK_CRITICAL_PCT`, `SEXTANT_ALERT_MEMORY_WARNING_PCT`, and
  `SEXTANT_ALERT_MEMORY_CRITICAL_PCT` (defaults 80/90, range 0–100). A threshold
  of 0 disables that level fleet-wide, which is the permanent-silence escape hatch
  for a condition an operator has decided not to chase (e.g. a disk that is known
  to sit at 83%). Open incidents for a disabled condition clear on the next
  heartbeat; re-enabling the threshold revives the alert as a fresh incident.

## [0.8.34] - 2026-12-15

### Fixed

- **Domain login policy now auto-detects the realm again.** The `realm list`
  output parser in the agent's domain login policy tested for indentation on
  the *stripped* line, so it could never be true and every indented detail
  line reset the candidate realm to empty. Domain detection therefore always
  returned "not joined to exactly one Active Directory domain" unless the
  command carried an explicit `domain` argument. Indentation is now checked on
  the raw line, and parser tests cover joined, unjoined, multi-realm, and
  listed-but-unconfigured `realm list` output (previously only monkeypatched
  around).

## [0.8.33] - 2026-12-15

### Added

- **MCP release-management tools.** The embedded MCP server now exposes the
  control-server release flow so an AI operator can run the deploy/release
  loop itself: `server_update_status` (installed vs. latest feed release and
  whether an update/rollback is applicable), `server_update_apply` (self-update
  the server to the latest feed release — stages it, publishes the matching
  agent wheel to the store, switches `current`, and requests the restart),
  `server_update_rollback` (return to the previous recorded release), and
  `import_agent_releases` (stage agent wheels from the update feed into the
  local package store, with optional pruning). All four are admin-only, reuse
  the dashboard's cached feed check and the same audit trail as the REST
  update endpoints, and are documented in `docs/MCP.md`. `server_update_apply`
  and `server_update_rollback` restart the server, briefly dropping the MCP
  session and dashboard.

## [0.8.32] - 2026-12-15

### Fixed

- **Domain login policy now actually enables PAM SSH logins.** OpenSSH keeps
  the *first* occurrence of a config keyword, so on hosts whose `sshd_config`
  sets `UsePAM no`, `PasswordAuthentication no`, or an `AllowUsers`/
  `AllowGroups` list — and that does not load `sshd_config.d` drop-ins — the
  policy's managed block (appended before the first `Match` line) was being
  silently shadowed. Domain users were then still refused at login. The agent
  now comments out any conflicting top-level `UsePAM`,
  `PasswordAuthentication`, `KbdInteractiveAuthentication`, or
  `ChallengeResponseAuthentication` directives when it writes the managed
  block, and afterwards verifies the *effective* `sshd -T` configuration
  matches the policy (PAM on, the requested password-auth setting, no allow
  lists), rolling back if it does not. Backups are taken before the managed
  block is rewritten.

## [0.8.31] - 2026-12-12

### Fixed

- **Rollout agent rows are scoped to their own rollout.** The query behind
  rollout inspection and batch advancement selected every
  `agent_rollout_agents` row in the database instead of only the requested
  rollout's — with more than one rollout on record, `inspect_rollout` showed
  mixed rows from old rollouts, and `advance_rollout` could compute batches
  from another rollout's agents (a settled rollout could be held open, or a
  batch could advance on another rollout's pending rows). Every other
  rollout query already filtered by rollout id.

## [0.8.30] - 2026-12-12

### Added

- **MCP command tools.** `dispatch_command` now accepts every command kind the
  REST API allows — `shell`, `power`, `service`, `refresh`, `docker`,
  `discovery`, `package`, and `managed_configs` (`domain` is admin-only) — with
  the same role gates, policy checks, and audit trail as the dashboard. New
  tools: `get_command` (status plus bounded stdout/stderr tails, any user),
  `list_commands` (history with status/text filters, any user),
  `cancel_command` and `retry_command` (operator). There is deliberately no
  blocking wait tool; clients poll `get_command`.
- **MCP rollout-management tools.** `list_rollouts`, `inspect_rollout`, and
  `list_update_profiles` are available to any signed-in user; `create_rollout`,
  `set_rollout_status`, `retry_rollout`, and `delete_rollout` are admin-only
  and replicate the REST rollout semantics (duplicate active/paused rollouts
  rejected, target wheel auto-staged, resume directs the next batch
  immediately).
- **Documented agent workflow** in docs/MCP.md: `inspect_agent` → wake if
  offline → `dispatch_command` → poll `get_command` → `cancel_command` if
  needed, plus the rollout workflow.

### Changed

- **MCP bearer tokens live longer.** Default lifetime is now 24 hours (was 1
  hour) and the cap is 7 days (was 10 hours), so agent-driven sessions no
  longer die mid-workflow. `SEXTANT_MCP_TOKEN_TTL_MINUTES` still overrides.
- **Resuming a rollout directs the next batch immediately** instead of waiting
  for the 30-second background sweep.

### Fixed

- **Resuming a paused rollout no longer returns 422.** The status update model
  did not accept `"active"`, so the dashboard resume button failed even though
  the API docs described it.
- **Expired MCP tokens now fail with an actionable message.** The `/mcp` gate
  returns a `401` whose body says the token is invalid or expired and points
  at `/mcp/auth`, instead of the SDK's bare `401`.

## [0.8.29] - 2026-12-12

### Fixed

- **Disk alerts no longer duplicate for Docker overlay mounts.** The Linux
  disk collector now skips overlay mounts whose upper/lower/work directories
  live on a filesystem it already reports (the same underlying disk), and
  dedupes overlays sharing the same backing devices among themselves.
- **Windows agent self-update no longer kills itself before reporting.** The
  synchronous `schtasks /End` + `/Run` restart terminated the agent process
  mid-update, leaving rollouts without a result; the restart is now scheduled
  in a detached process, matching the Linux behavior.
- **The Windows agent restart is verified and retried.** The detached restart
  now keeps re-running `schtasks /Run` until the agent process is actually
  back, so a transient restart failure can no longer leave the machine
  permanently offline with the version junction already switched.
- **Release pruning never touches the running release.** The agent no longer
  prunes the release directory its own process executes from — on Windows the
  locked files would fail to delete, leaving a half-destroyed release behind.
- **Rollout target wheels are staged automatically.** Creating a rollout for
  a version that is not in the agent store yet stages the wheel from the
  update feed first instead of failing with a 404.
- **Rollout failures notify the operator.** An agent that reports a failed
  update — or a directed agent that times out during the sweep — queues a
  warning notification through the existing pipeline, deduplicated per
  rollout and agent.
- **Rollouts can be deleted at any time.** The guard requiring an active
  rollout to be cancelled before deletion is gone.

### Changed

- **Duplicate rollouts are rejected.** Creating a second active or paused
  rollout for the same profile returns 409, so two rollouts can no longer
  fight over the same agents.
- **Store pruning.** Preparing agent updates now trims the agent-wheel store
  to the newest feed release, versions currently deployed on any agent (so
  rollbacks keep working), and active/paused rollout targets; everything
  else is deleted (row and blob).
- **Yank removed in favor of full deletion.** Store releases are hard-deleted
  — database row and content-addressed blob — via
  `DELETE /api/store/releases/{id}`, the store UI, or `sextant store-delete`.
  The `yanked_at`/`yanked_reason` columns are dropped from the schema.
- **Store UI rolls up per package.** The store page shows one row per package
  (package name first) with the latest version plus the older ones listed
  alongside, replacing the per-package group blocks.

### Added

- The embedded MCP server exposes `inspect_agent_events`, letting MCP clients
  read an agent's event log (up to 720 hours, 200 events).

## [0.8.28] - 2026-12-12

### Fixed

- **Server self-update no longer dies in the staged-venv health check on hosts
  without the `mcp` extra.** `sextant_control.mcp_server` defined
  `MCPBearerVerifier(TokenVerifier)` at module level, but `TokenVerifier` is
  only imported when the optional MCP SDK is present. Because `server.py`
  imports that module unconditionally, the `sextant --help` health check of a
  freshly staged release venv crashed with `NameError: TokenVerifier` on hosts
  that had not installed `mcp`, silently aborting every update ("Update now"
  never changed the running version). The verifier class is now defined only
  when the SDK is importable, and `stage_venv` carries an installed `mcp`
  extra into the new release venv alongside `ldap3`/`winrm`.
- The embedded MCP server reports the real package version instead of a
  hardcoded one.

### Changed

- **Alert snooze is now offered in days, and snoozed alerts are truly hidden.**
  The alert center and machine drawer replace the minutes-based `prompt()`
  with a proper dialog offering day presets (1/3/7/14/30 days) plus a custom
  days field, and the server-side cap rises from 10080 to 43200 minutes
  (30 days). Snoozed alerts are hidden by default in the alert center and
  drawer; a "Show N snoozed alerts" toggle reveals them so they stay
  reviewable and clearable, and they become active again automatically when
  the snooze expires.
- Test-only fix: `test_session_cookie_uid_must_match_session_row` now replaces
  the session cookie in the httpx jar instead of appending a second cookie of
  the same name, so the forged-cookie path is actually exercised.

## [0.8.27] - 2026-11-29

### Added

- **MCP support for AI control and AI-assisted tests** — an opt-in embedded
  MCP server (`sextant[mcp]` extra, at `/mcp` in the same FastAPI app) for AI
  assistants to drive the fleet control surface under operators' RBAC and the
  same auth/TLS termination.

  - Dashboard **Settings -> MCP** tab: enable toggle, SDK/tests status, and the
    handoff page link. The toggle is stored in SQLite; the `SEXTANT_MCP_ENABLED`
    env var shuts the surface off entirely regardless of the toggle.
  - Streamable HTTP sub-app at `/mcp` with the official `mcp` SDK (2.3+), same
    host/auth/CSRF handling as the rest of the app; RBAC is re-verified on every
    tool call and every call is audited.
  - Tools: `inspect_fleet`, `inspect_agent`, `inspect_notifications` (admin),
    `inspect_docker`, `inspect_discovery`, `dispatch_command` (safe `refresh`/
    `service` kinds only, operator), `dispatch_wol` (operator),
    `tests_run_suite` (pytest + jsdom UI smoke test, operator).
  - Handoff page at `/mcp/auth`: signs in with the same cookie/CSRF contract, issues a
    short-lived HMAC-signed bearer token (lifetime bounded by
    `SEXTANT_MCP_TOKEN_TTL_MINUTES`, default 60 minutes). The token is last-line
    auth, not a dashboard session.
  - No MCP history table; all calls route through the existing audit log.
  - Destructive kinds (shell/power/reboot/shutdown, package sync, managed
    configs, updates, enrollment, user management, destructive commands, login
    flows) are not exposed.

### Changed

- `serialize_system_settings` and `normalize_patch` now persist an `mcp` section
  (`enabled` boolean); `PATCH /api/system/settings` accepts it and audits the
  change the same way as other sections.
- Test-only fixes: per-test `app.state.db` references in `server.py`
  (handoff routes and the MCP gate) so tests can seed per-test settings.

## [0.8.26] - 2026-11-29

### Added

- **Managed configs** (admin page, nav item, ADMIN_PAGES): text-based files
  stored server-side (slug, path, target user, mode, scope, SHA-256/size), pinned
  to every agent. Supports three modes — block (replace when changed or missing),
  existence (create if missing), removal (delete if present) — and three scopes —
  all machines, one profile, or a device list. Sync is operator-triggered:
  `POST /api/managed-configs/sync` and
  `/api/agents/{agent_id}/managed-configs/sync` queue one command per applicable
  agent; the agent verifies SHA-256 over the authenticated channel and applies
  atomically (0600, optional target-user chown). Admin CRUD via
  `GET/POST/PUT/DELETE /api/managed-configs`, plus per-agent drift state in the
  list API; agent-facing content endpoint for the agent to fetch and verify.
- `GET /api/managed-configs/{slug}` — single config detail with content.
- New server table `managed_configs` (slug, path, target_user, mode, scope,
  profile_id, devices, content, sha256, size, enabled, created/updated_at) and
  `managed_config_state` (agent_id, slug, status, applied_at, mode, hash, error,
  detail) for per-agent drift tracking; sync result audit
  `managed_configs.sync_result`.
- Agent-local `allow_managed_configs` (default on) and server policy flag
  `allow_managed_configs` (in `allow_packages`-style profile settings), gated per
  profile — mirrors the custom-packages `allow_packages` pattern.


## [0.8.25] - 2026-11-28

### Added

- Admin-only **Notifications** page (nav item, ADMIN_PAGES): a status banner
  (enablement, interval, last tick/send, delivery counts), a **Send test**
  action, a **Retry failed** action, a delivery log with status pills
  (status, attempts, error, time), and a Refresh button.

## [0.8.24] - 2026-11-28

### Added

- Admin-only Store page (nav item): publish new custom artifacts/releases, upload a release with `X-Artifact-Type`/`X-Filename`/`X-Channel` headers, create a package (`POST /api/store/packages`), and yank releases — server-computed SHA-256/size, verification result shown in the publish form.
- Packages tab: per-rule `enabled` checkbox (skips the rule at sync/drift), per-rule **Apply now** (`POST .../packages/sync?rule=<manager>|<package>`), and pin-mode chips (`pinned`/`latest`/`pinned`).
- Packages tab: a pending-action badge in the drawer actions, shown as a warning chip when drift exists (click to jump to the Packages tab).
- Per-agent `allow_packages` checkbox in the remote action policy (agent-edit dialog) persists through the agent PUT payload and is shown on the agent detail drawer.
- Sync endpoint now accepts a `rule=` filter (`manager|package`, validated) so only the matching rules are queued.
- Custom rules: `enabled` is honored in both the rule editor (roundtrip) and sync (disabled rules are skipped).

### Fixed

- Custom rules: `set_agent_packages` now persists `enabled` (previously hardcoded `True`) on the custom branch.
- `replace_package_rules` now stores `enabled` from the rule input (previously always `1`).

## [0.8.23] - 2026-11-28

### Added

- Custom package management: operator-declared, store-pinned artifacts
  (`.deb`/`.rpm`/`.sh` on Linux, `.exe`/`.msi`/`.ps1` on Windows) applied
  through the existing Packages tab and desired-state drift engine via a new
  `custom` manager.
  - A `custom` rule pins an exact store release (`artifact_release_id`);
    `latest` is rejected and the rule stores the release version as
    `version_spec`.
  - The artifact bytes are delivered through the authenticated HTTPS channel
    (`GET /api/agent/{id}/store/releases/{release_id}/download`) and verified
    by size + SHA-256 before any install; a tampered or truncated download is
    a hard failure. No external URLs at runtime.
  - Argv-based install/remove recipes (`apt-get install`, `dnf install`,
    `bash`, `msiexec`, `powershell.exe`, etc.) — no shell, no pipes.
    `install_arg` (exe only, `^[A-Za-z0-9+._:~/-]{1,64}$`) is passed as a single
    argv token.
  - Custom-installed packages are reported in the same agent heartbeat
    inventory as apt/winget rows (`manager: "custom"`), so drift detection and
    the Packages tab work uniformly.
  - Agent-side bookkeeping via a local `custom-packages.json` state file
    (0600), included in inventory reporting.
- Package rule editor in the Packages tab for `custom` rules: kind selector,
  store-release picker (filters to matching kind, excludes yanked), exe-only
  install-arg input, and a custom drift-action detail line.
- Store CLI `store-publish` now accepts `sh` and `ps1` artifacts.
- Tests: `tests/test_custom_packages.py` (API round-trip, yanked/kind-mismatch
  rejection, missing-release rejection, `latest` rejection, drift computation,
  sync queueing) and `tests/test_packages.py` (normalize, argv builders, state
  file round-trip, installer path).

### Fixed

- Package rules `custom` now re-check the pinned release on both the drift
  path and the sync path (server-side) so a yanked/missing pinned release
  cannot reach the agent.


## [0.8.22] - 2026-11-18

### Added

- Manual **Update agent** button in the device drawer (next to Reboot/Shut
  down) that queues an agent self-update command. The command runs the
  agent's update CLI with `--apply --restart`; the restart is scheduled in a
  detached process so the result is reported before the service is torn down.

## [0.8.21] - 2026-11-18

### Fixed

- Restarting or stopping the agent's own service through Sextant's remote
  shell no longer fails with exit -15 (SIGTERM). The agent now detects
  commands that target the agent service and schedules the restart in a
  detached process, returning success immediately so the result is reported
  before the service is torn down. The same fix applies to the self-update
  and rollback restart paths.

## [0.8.20] - 2026-11-17

### Fixed

- Agent update rollouts no longer stall when the agent had already logged a
  notice for the target version: a `directed` update now bypasses the
  notify-only dedupe and is applied on the next heartbeat.
- A directed rollout is marked successful when the agent heartbeats from the
  target version. Self-updates restart the agent before it can post
  `/update/result`, so the result report could be lost and the rollout would
  time out even though the update applied.

## [0.8.19] - 2026-11-17

### Added

- Tabs on the Updates page (Server and Agents) so the server-update and
  agent-rollout sections are no longer one long block of text.
- Visual separators in the Docker container action row to group lifecycle
  actions from destructive actions.
- Test coverage for agent update rollouts (`tests/test_agent_rollouts.py`):
  create, advance, status, complete, pause, rollback, retry, and 409 guards.
- Test coverage for `run_power`, `run_service`, and `_normalize_windows_startup`
  (`tests/test_agent_extra.py`).

### Fixed

- `report_agent_update_result` now records the self-update event through
  `record_agent_event` (correct `agent_events` columns) instead of an
  out-of-schema `INSERT` that would 500.
- Manual agent rollback now inserts the command via a direct `INSERT INTO
  commands` (the `database.create_command` helper does not exist).
- Rollout detail now includes `last_batch_settled_at` (validation window).

## [0.8.18] - 2026-11-17

### Added

- "Prep agent wheels" action on the Updates page downloads every published
  agent wheel from the update feed into the local store and lists all available
  agent versions with the newest selected by default.
- Server updates publish the applied wheel into the local agent store
  automatically when the store is enabled.
- Delete button on completed/paused/cancelled rollouts in the Updates page.
  Active rollouts must be paused before they can be deleted. Deleting a
  rollout removes its tracking and agent rows (via `ON DELETE CASCADE`); agents
  already updated are unaffected.

### Changed

- Agent update target versions are sorted newest-first in the Updates page.
- `download_artifact` can compute the SHA-256 when the feed does not publish one.
- Rollout list now shows the profile name (and target version) instead of the
  opaque `rollout_` id, so you can tell which profile a rollout targets at a
  glance.
- Per-agent rollout detail now shows the agent name, hostname, and current
  version (previously blank due to wrong field names).

### Fixed

- Publisher callback arg mismatch: `apply_update` called the publisher with
  `wheel=...` while `_publish_agent_wheel` expected `wheel_path=...`, which
  would raise a `TypeError` when a server update applied with the store enabled.
- Windows self-update now records `.previous_version` after switching the
  `current` junction, so `sextant-agent rollback` works there too. The POSIX
  switch path ignores legacy `.venv` targets instead of failing.
- Agents on profiles with a slow heartbeat no longer flap offline between
  check-ins. The online window is now one full `heartbeat_seconds` cadence plus
  a grace period (`max(30, heartbeat_seconds / 4)`), never below
  `SEXTANT_OFFLINE_AFTER_SECONDS`, so a 360s Workstation cadence stays online
  instead of being marked offline 90s after every heartbeat. The negotiated
  cadence is stored on the agent row and used by the dashboard, command
  policy, discovery relay, notification loop, Docker host view, and the
  heartbeat-stale badge.

## [0.8.14] - 2026-11-16

### Added

- Agent update rollout UI on the Updates page:
  - Create a rollout: pick a profile, target agent release, batch size, and validation settings.
  - Rollout list with progress bar and per-agent status.
  - Per-agent status table with last error.
  - Actions: view, pause/resume, retry failed, rollback an agent.

## [0.8.13] - 2026-11-16

### Added

- Agent update rollout system with per-agent state tracking and rollback:
  - `agent_rollouts` and `agent_rollout_agents` tables track directed updates per agent.
  - Rollout endpoints: create, list, get, status, retry, rollback.
  - Server tracks rollout state and advances rollouts when all agents are complete.
  - Background sweep marks stale directed agents as failed and advances rollouts.
  - Agent auto-applies directed updates and reports the result to the server.
  - Agent rollback command handling and rollback_update in selfupdate.
  - `_switch_current` now stores the previous version for rollback.

## [0.8.12] - 2026-11-16

### Fixed

- Notification recovery test flakiness: SQLite backup API for per-test DB copy
  (handles WAL mode) and retry in `_recovery_notification` for transient
  read-visibility timing.

## [0.8.11] - 2026-11-16

### Added

- `deploy/install-agent-bootstrap.py`: a single cross-platform bootstrap that
  downloads the current source from the repository and runs the platform
  installer, so agent install no longer requires a pre-existing source checkout.

### Changed

- Enrollment page and server now emit a single install command per OS that
  fetches the source from the repository (raw `main` branch) and runs the
  installer:
  - Linux: `curl -fsSL <repo>/deploy/install-agent-bootstrap.py -o /tmp/sextant-install.py && sudo python3 /tmp/sextant-install.py <server> <token> "$(hostname)"`
  - Windows (elevated PowerShell): `curl.exe -fsSL <repo>/deploy/install-agent-bootstrap.py -o $env:TEMP\sextant-install.py; python $env:TEMP\sextant-install.py <server> <token> $env:COMPUTERNAME`
- The bootstrap exposes the installer's options as flags (`--tag`, `--source-dir`,
  `--profile`, `--watch-service`, `--agent-tags`, `--ca-file`, `--no-self-update`,
  `--allow-discovery`, `--no-packages`) and still honors the installer's full
  set of environment variables on Linux.
- Updated `docs/INSTALL.md` agent install sections and the UI smoke test to
  match the new commands.

## [0.8.10] - 2026-11-16

### Changed

- Test suite is now ~6x faster: `create_app` (route/middleware registration)
  runs once per pytest-xdist worker instead of once per test, and each test gets
  a fresh DB copied from a session-scoped seed. Added `pytest-xdist` to dev
  dependencies.

### Fixed

- SSE dashboard stream and `notify_dashboard()` now read `app.state.dashboard_state`
  at call time, so per-test dashboard state swaps (and the session-scoped app)
  stay consistent.

## [0.8.9] - 2026-11-15

### Added

- Audit log now supports server-side pagination, filtering (actor, action,
  free-text search, and date range), and CSV export (`/api/export/audit.csv`),
  with a matching paginated/filterable dashboard table and Export CSV button.

## [0.8.8] - 2026-11-15

### Fixed

- The device drawer now shows **Wake** for any agent that has reported a MAC
  address, including machines that are currently online, and bulk wake now
  includes online machines instead of silently skipping them.
- History and trend charts now render an empty state (gridlines, axis labels,
  and a "No data" note) instead of a blank chart when the selected range has no
  telemetry samples.

## [0.8.7] - 2026-11-13

### Changed

- The single-machine **Shut down** action in the device drawer now shuts the
  machine down immediately (`shutdown ... now`) instead of scheduling it one
  minute out. Reboot and bulk power actions keep their existing 30-second delay.

## [0.8.6] - 2026-11-13

### Fixed

- Dashboard asset URLs now include the release version, and `/static/*`
  responses send `Cache-Control: no-cache`. Previously a browser could keep
  running the pre-upgrade `app.js` after the server updated, so the new
  Enrollment page showed empty Linux and Windows install-command boxes. The
  Enrollment page also fills those commands when it is opened, not only on
  sign-in.

## [0.8.5] - 2026-11-13

### Added

- The Enrollment screen now shows ready-to-run Linux and Windows installer
  commands. Before a token is generated the commands show an
  `insert enrollment code here` placeholder; generating a token inserts the
  code into the hint and both commands, each with its own copy button. The API
  response adds `install_commands` (Linux and Windows) alongside the existing
  `install_command`.

## [0.8.4] - 2026-11-12

### Fixed

- Linux domain-join prerequisite installation now includes `libnss-sss`,
  `libpam-sss`, and PackageKit, and starts `packagekit`. realmd uses PackageKit
  for its package check; without it, realmd reports installed packages as
  missing and refuses to join.

## [0.8.3] - 2026-11-12

### Changed

- Heartbeat wait messages now use the machine's configured heartbeat interval
  instead of a hard-coded 30 seconds, including the domain-join log, remote
  shell hint, and queued command status.

## [0.8.2] - 2026-11-12

### Fixed

- Linux domain join now obtains a Kerberos ticket with `kinit` and runs
  `realm join --unattended` from that ticket, avoiding realmd's unreliable PTY
  password prompt. `adcli join --stdin-password` remains the fallback.

## [0.8.1] - 2026-11-12

### Fixed

- Linux domain join now sends the password immediately for realmd/adcli's
  `--stdin-password` mode instead of waiting for a prompt. This fixes
  `Preauthentication failed` when the account and DNS are correct.

## [0.8.0] - 2026-11-12

### Added

- Minimize button on the machine drawer. Minimized machines appear in a bottom
  tray, keep their tab and terminal state, survive navigation to other sections,
  and can be restored or closed independently. Multiple machines can be
  minimized at once; the tray is not persisted across a full page reload.
- Search box on the Discovery inventory that matches the whole device row:
  IP, hostname, MAC, vendor, type, OS, state, source, segment, ports, tags,
  notes, evidence, wake status, and linked agent name.
- A server-side per-agent **Docker collection** setting. It can enable Docker
  inventory even when the local agent config and profile default deny it, with
  separate server toggles for exec, Compose, and cleanup.

### Changed

- Remote install shows the live job log first, with the paginated job history
  below it (8 jobs per page).
- The remote installer now installs the distribution's venv package when
  `python3 -m venv` fails, instead of only printing an error.

### Fixed

- Domain-join watcher fixes, DNS cache flush, apt sandbox compatibility,
  discovery search, and the other 0.7.3 fixes are included.

## [0.7.3] - 2026-11-12

### Added

- A search box on the Discovery inventory searches the whole device row:
  IP, hostname, MAC, vendor, type, OS guess, state, source, segment, open
  ports, tags, notes, evidence, wake status, and linked agent name.

### Fixed

- The domain-join dialog tracks the join and status commands independently, so
  a failed join now shows its output instead of staying on "command queued".
  Check status is disabled while a join is active.
- Linux prerequisite installs work with the agent's `NoNewPrivileges` unit by
  disabling apt's sandbox user for agent-driven apt commands. Package
  management uses the same fix.
- Added an optional DNS cache flush before joining (`ipconfig /flushdns` on
  Windows; `resolvectl`, `systemd-resolve`, or `nscd` on Linux). Supplying a DC
  in auto mode now selects adcli so the override is honored.

## [0.7.2] - 2026-11-12

### Fixed

- Remote install restarts `sextant-agent` after enrollment, so re-installing
  over an already-running agent loads the rotated token instead of exiting with
  HTTP 401 and showing the host offline.

## [0.7.1] - 2026-11-12

### Fixed

- Remote install uses the release's published wheel filename without adding a
  second `sextant-` prefix, so pip accepts the uploaded wheel.

## [0.7.0] - 2026-11-12

### Added

- **Join domain** on the machine drawer for Windows and Linux agents.
  Windows uses `Add-Computer` without an immediate restart; Linux prefers
  `realm join` and falls back to `adcli`. Optional OU, computer name, DC,
  prerequisite package installation, per-run reboot, and a read-only status
  check. Admin-only and audited.
- Domain-join passwords are held only in server memory until the agent fetches
  the command, then injected into the agent process without touching SQLite,
  argv, or logs.

### Fixed

- SSH key permission errors now explain that the Sextant service user cannot
  read the key.
- Remote install uploads the published `.whl` filename, so pip accepts wheels
  stored under their SHA-256 blob name.
- The remote installer recreates a virtualenv that is missing `pip` and gives a
  clear error when the target lacks `python3-venv`.
- The remote-install job log is now explicitly white for readability.

## [0.6.7] - 2026-11-12

### Changed

- The Discovery remote-install dialog defaults the agent profile to
  **Workstation** instead of the first profile returned by the server.

## [0.6.6] - 2026-11-12

### Added

- The Discovery device drawer has an admin **Remote install** action. It opens
  a prefilled onboarding dialog for the discovered IP: Linux uses the configured
  SSH key, Windows uses WinRM over HTTPS with a one-time password, and it starts
  the normal remote-install job and opens its live log.

## [0.6.5] - 2026-11-12

### Changed

- The Security page now points directory setup at Settings -> Domain &
  directory instead of only environment variables.

## [0.6.4] - 2026-11-12

### Fixed

- The settings module imports cleanly on Windows, where the POSIX `pwd`
  module is unavailable. System-user SSH configuration is explicitly
  Linux/macOS-only; every other setting remains available.

## [0.6.3] - 2026-11-12

### Changed

- Settings -> Domain now derives and shows the DNS domain from the Base DN when
  one was not saved, clarifies that multiple group DNs use semicolons or
  newlines, and labels TLS as LDAPS.

## [0.6.2] - 2026-11-12

### Fixed

- **Test directory** now uses the effective environment-provided LDAP/AD
  configuration before the first UI save instead of reporting that directory
  login is disabled.
- Server updates carry installed optional extras (currently `ldap3` and
  `pywinrm`) into the new release venv, so directory login keeps working after
  an update.

## [0.6.1] - 2026-11-12

### Fixed

- LDAP/AD group lists preserve the commas inside a distinguished name. Use
  semicolons or newlines between multiple group DNs. This fixes full-DN role
  mapping and the group fields shown in Settings.
- Saving domain settings persists an environment-provided bind password to the
  managed secret file, so the configuration survives later env changes.

## [0.6.0] - 2026-11-12

### Added

- A **Settings** page with a self-service **Profile** tab and admin **Server**,
  **Domain & directory**, and **SSH** tabs.
- Server settings can be changed from the UI and are persisted in SQLite over
  the environment defaults: public URL, allowed hosts, session length, offline
  threshold, enrollment token lifetime, secure cookies, and proxy trust. A
  restart action covers the host/secure-cookie changes installed at startup.
- Domain & directory settings configure AD/Samba/LDAP from the UI: domain name,
  server/port, LDAPS and CA path, base/bind DN, write-only bind password, user
  filter, attribute mapping for username/display name/email/groups, group role
  mapping, default role, and a live **Test directory** diagnostic.
- SSH settings can upload or paste a managed private key, or use a local system
  user's `~/.ssh` key and config. The effective path, readability, and
  fingerprint are shown; private keys are never returned.
- `PATCH /api/me` for local display name and email.

### Changed

- LDAP authentication now reads configurable attribute names instead of
  hard-coding `sAMAccountName`, `displayName`, `mail`, and `memberOf`.
- Remote install can pass a system user's `~/.ssh/config` to `ssh`/`scp`.
- The sidebar adds **Settings**; the command palette includes it.

## [0.5.9] - 2026-11-12

### Changed

- The Discovery filter bar now wraps and gives the state/type/segment/vendor
  selects a usable width, so the new **Changed** and **Conflict** state options
  are easy to read and choose.

## [0.5.8] - 2026-11-12

### Fixed

- A reused hostname with a rotated private/randomized MAC is now absorbed as a
  **MAC changed** identity change instead of remaining a hostname conflict.
  This clears stale phone duplicates that kept showing as conflicts.

## [0.5.7] - 2026-11-12

### Changed

- Split Discovery into tabs: **Discover** keeps the scan form, summary, and
  device list; **Topology** holds segments; **Imports** holds external scan and
  lease ingestion; and each connector has its own admin tab (**SNMP**, **UniFi**,
  **RouterOS**, **OPNsense**, **Proxmox**, **ESXi**).
- The Discovery state filter now includes **Changed** and **Conflict**. The
  separate identity-conflict checkbox was removed.
- A device seen in a later scan moves from **New** to **Known** automatically;
  operator decisions are preserved.

### Fixed

- MAC-less observations now merge into the row that already owns the IP instead
  of creating duplicate devices that kept showing as new.
- An IP change on the same MAC is reported as **IP changed** with the previous
  and current address, not as a conflict.
- A MAC change against a stale row is absorbed into that row and reported as
  **MAC changed**. Stale duplicate rows sharing an IP or hostname are merged,
  with their event history preserved.
- Historical `identity_conflict` events no longer keep a device flagged as
  conflicted after the identity has been reconciled.

## [0.5.6] - 2026-11-12

### Changed

- Version-alignment release for validating the update-only topbar shortcut and
  the Updates tab. No functional code changes.

## [0.5.5] - 2026-11-12

### Changed

- Removed the top-right Refresh now button. Fleet data already refreshes through
  live SSE with polling fallback.
- Moved server updates to their own admin **Updates** tab.
- Added an update-only topbar shortcut with an up-arrow icon. It appears only
  while a newer release is known and navigates to the Updates tab.
- Changed the command-palette trigger to a search icon and a Search tooltip,
  while keeping Ctrl/Cmd+K.

## [0.5.4] - 2026-11-12

### Fixed

- After a server update or rollback, the admin UI now polls the update status
  until the restarted service reports the new version and then reloads itself.
  This clears the stale "Restart pending" state and loads the new static assets.

## [0.5.3] - 2026-11-12

### Changed

- Version-alignment release for validating the live server self-update path from
  0.5.2 to 0.5.3. No functional code changes.

## [0.5.2] - 2026-11-12

### Added

- Admin server self-update: daily cached GitHub/static-feed checks (default 24
  hours, 1–168 range), a Security-page Updates panel, and a login banner with
  **Check now**, **Update now**, and **Release notes**.
- Manual apply stages `/opt/sextant/releases/<version>/venv`, installs the wheel
  with dependencies, health-checks `sextant --help` plus an import/version
  check, atomically repoints `/opt/sextant/current`, and records the previous
  target for **Rollback**.
- Release metadata now carries asset SHA-256 (GitHub asset digest or static feed
  `sha256`), selects the server wheel by filename/architecture, and disables
  Apply with an explanation when no hash is published.
- Root-owned systemd restart handoff (`sextant-update-restart.path`/`.service`
  and `/usr/local/sbin/sextant-update-restart`) so the unprivileged server never
  calls `systemctl` directly. The main unit now runs
  `/opt/sextant/current/bin/sextant` and sets `TimeoutStopSec=15`.
- Uvicorn graceful-shutdown timeout (`SEXTANT_GRACEFUL_SHUTDOWN_SECONDS`, default
  10s) so open SSE connections do not block an update restart.
- Audit entries for check, check-now, apply, and rollback with feed-token and
  credential redaction.

### Changed

- `SEXTANT_UPDATE_CHECK_HOURS` now defaults to 24 instead of 6.

## [0.5.1] - 2026-11-12

### Fixed

- Live fleet updates no longer re-render self-managed drawer tabs (Trends,
  History, Packages, Remote) while they are open. This stops the Trends drawer
  from jumping back to the top and flickering on every SSE refresh.
- Overview refreshes preserve the drawer scroll position; the fleet grid is
  refreshed when the drawer closes instead of being rebuilt behind it.
- Heartbeat and inventory ages now resolve to seconds after 5 seconds instead
  of continuing to say "just now" for an entire heartbeat interval. The card
  heartbeat value also has an absolute-time title.

## [0.5.0] - 2026-11-12

### Added

- CIDR-scoped network discovery (D1–D2): default-off with an audited
  authorization acknowledgement, private CIDR allowlists/excludes, neighbour
  table + reverse DNS + bundled OUI + passive SSDP collection, opt-in TCP
  connect/banner/TLS fingerprinting, device classification, MAC/IP/hostname
  merging, deduplicated change events, a cancellable bounded scan worker, and a
  Discovery page with filters, device drawer, scan progress/history, and
  disabled/unacknowledged states. Agent-relayed discovery (D3) lets an eligible
  Linux agent scan its own allowlisted VLAN over the existing outbound command
  channel and report bounded results back; local, profile, per-agent policy, and
  server relay gates all apply. Discovery analysis (D4) adds exposure and
  identity-conflict views, per-segment topology summaries, TCP/neighbour wake
  verification, and bounded audited CSV/JSON export. Discovery onboarding (D5)
  promotes a device to a wake target, a one-time Linux install command, a manual
  Windows elevated-PowerShell command, or an existing-agent link, without
  duplicating wake targets or exposing tokens after the response. Discovery
  integrations (D6) add Nmap XML/JSON, arp-scan, dnsmasq/ISC lease, and normalized
  JSON imports; bounded stdlib SNMP v2c polling; and read-only UniFi/RouterOS/
  OPNsense/Proxmox/ESXi adapters. All integrations are off by default, admin-only,
  audited, and use write-only in-memory secrets that are never persisted or
  logged. Live vendor connectors are marked unverified; ESXi is fixture-only.
  Credential-based Windows remote install is implemented over WinRM/HTTPS with
  the optional `windows-remote` (pywinrm) extra: certificate validation, a
  one-time admin password held only in the job thread, SHA-256 wheel checks,
  reviewed PowerShell installer, redacted logs/audit, SYSTEM scheduled task, and
  authenticated-heartbeat success verification. OpenSSH for Windows remains a
  future alternative, and live WinRM is fake-transport tested in CI.

### Changed

- Replaced the former light skin with a flat **Classic** theme: white panels, Windows blue accent, Segoe UI, square controls, and no gradient glows. The dark theme is still the default and now uses one teal accent for tags and statistics, with semantic colors reserved for status/alerts.

## [0.4.1] - 2026-11-11

### Fixed

- Agent enrollment no longer pins Docker action gates to the profile state at
  enrollment time. Enabling Docker in a profile later now takes effect without
  manually editing each agent policy. Per-agent policy remains an optional
  additional restriction.
- The Docker Hosts page correctly picks up an agent after its profile is enabled.

## [0.4.0] - 2026-11-11

### Added

- Telegram notifications for offline/online, disk, memory, GPU-temperature, and
  watched-service incidents, with per-incident deduplication, acknowledgement
  and snooze suppression, recovery messages, a persisted outbox with retry and
  backoff, admin status/log/test/retry API endpoints, and `sextant notify-test`,
  `notify-log`, and `sextant notify-retry` CLI commands.
- Docker Hosts and Compose Files views for Linux agents: bounded engine and
  container/image/volume/network inventory, cached host detail, allowlisted
  container actions, logs, one-shot exec, cleanup, an interactive `docker exec`
  console, server-side Compose revisions and multi-host deploy/update/down/
  rollback, drift indicators, health events, and a validated container clone.
- Agent cards show the reported agent version; the API and CSV export already
  include it.

## [0.3.1] - 2026-11-11

### Added

- Windows self-update now switches the active release instead of staging only.
  The installer creates a stable `current` directory junction, the scheduled task
  points at `current\Scripts\sextant-agent.exe`, and `sextant-agent update
  --apply --restart` migrates a legacy task action, repoints the junction, and
  restarts the `SextantAgent` task.
- Windows installer accepts a built wheel as `SourcePath` as well as a source
  tree.

### Fixed

- Windows update preserves the previous junction target if the new junction
  cannot be created.
- Release pruning never removes the active release.

## [0.3.0] - 2026-11-11

### Added

- Sextant product identity, `sextant` server CLI, `sextant-agent` client CLI,
  `SEXTANT_*` environment variables, and new Linux/Windows install paths.
- Incremental command stdout/stderr streaming from the agent over SSE, with
  ordered chunks, bounded replay, and final-result reconciliation.
- Change-driven dashboard SSE with a shared per-revision snapshot cache, a
  periodic safety refresh, and in-stream session revalidation.
- Server-side paginated command history with status/text/time filters and
  filtered CSV export.
- Gap-aware telemetry charts with real timestamp axes and explicit null buckets.
- Persistent agent event log, event timeline, and the What changed summary.
- Keyed incremental fleet rendering, bounded card rendering, batch fleet
  actions with per-agent results, and per-user server-side saved views.
- Playwright + axe-core browser tests across dark/light themes and desktop/mobile
  widths, plus keyboard and focus coverage.
- Alert incident lifecycle: first/last seen, resolved state, recurrence as a new
  incident, acknowledgement TTL, and lifecycle events.

### Fixed

- Small command output is now flushed while the process is still running.
- The Linux installer resolves the systemd unit correctly when `SOURCE_DIR` is a
  built wheel.
- Inline styles blocked by the Content Security Policy were removed.
- SVG charts now render correctly in real browsers.

### Validated

- 192 Python tests, 10 browser tests, and a live Raspberry Pi armv7l install,
  telemetry run, streaming command, SSE check, self-update from 0.2.0 to 0.3.0,
  and alert/saved-view/bulk-action API flow.

## [0.2.0] - 2026-11-09

Pre-rename baseline: agents, profiles, package inventory and store, remote
install, telemetry history, alerts, fleet UI, and the initial test suite.

[0.8.6]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.8.6
[0.8.5]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.8.5
[0.8.4]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.8.4
[0.8.3]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.8.3
[0.8.2]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.8.2
[0.8.1]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.8.1
[0.8.0]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.8.0
[0.7.3]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.7.3
[0.7.2]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.7.2
[0.7.1]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.7.1
[0.7.0]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.7.0
[0.6.7]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.6.7
[0.6.6]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.6.6
[0.6.5]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.6.5
[0.6.4]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.6.4
[0.6.3]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.6.3
[0.6.2]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.6.2
[0.6.1]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.6.1
[0.6.0]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.6.0
[0.5.9]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.5.9
[0.5.8]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.5.8
[0.5.7]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.5.7
[0.5.6]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.5.6
[0.5.5]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.5.5
[0.5.4]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.5.4
[0.5.3]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.5.3
[0.5.2]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.5.2
[0.5.1]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.5.1
[0.5.0]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.5.0
[0.4.1]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.4.1
[0.4.0]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.4.0
[0.3.1]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.3.1
[0.3.0]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.3.0
[0.2.0]: https://github.com/JugglerMaster/Sextant/releases/tag/v0.2.0
