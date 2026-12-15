# HTTP API

Base URL: `https://ops.example.com`. All request and response bodies are JSON unless noted.

Interactive docs are intentionally disabled (`/docs`, `/openapi.json`).

## Authentication

### Browser/session API

1. `POST /api/auth/login` with `username`, `password`, and optional `mode` (`auto`, `local`, `ad`).
2. The response sets an HttpOnly `sextant_session` cookie and returns a CSRF token, the user, permissions, and public settings.
3. Send the cookie on subsequent requests.
4. Send `X-CSRF-Token: <token>` on every `POST`, `PATCH`, or `DELETE` except agent endpoints and login.
5. Every request also checks the server-side session row. Sessions can be revoked individually or all at once; disabling a user or resetting a password invalidates their sessions.

```bash
curl -fsS -c /tmp/rc.cookies \
  -H 'Content-Type: application/json' \
  -d '{"username":"alice","password":"…","mode":"auto"}' \
  https://ops.example.com/api/auth/login > /tmp/rc.login.json

CSRF=$(python3 -c 'import json;print(json.load(open("/tmp/rc.login.json"))["csrf"])')
curl -fsS -b /tmp/rc.cookies https://ops.example.com/api/dashboard
```

The session cookie expires after `SEXTANT_SESSION_HOURS` (default 12, max 8784 hours). A password change issues a new cookie and invalidates older sessions for that user.

### Agent API

Agents send:

```http
Authorization: Bearer sextant_agent_...
```

The path agent ID and token must belong together. Enrollment uses a one-time enrollment token in the request body instead of a bearer token.

## Public endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/health` | Liveness/version, no secrets |
| `GET` | `/api/auth/config` | Whether LDAP is enabled, version, public URL |
| `POST` | `/api/auth/login` | Local/AD login; sets cookie |

## Session/user endpoints

| Method | Path | Role | Purpose |
| --- | --- | --- | --- |
| `POST` | `/api/auth/logout` | any | Revoke current session and clear cookie |
| `GET` | `/api/me` | any | Current user, CSRF, permissions, public settings |
| `GET` | `/api/settings` | any | Public settings + server time + permissions |
| `POST` | `/api/me/password` | any local user | Change password, revoke other sessions, issue new session |
| `GET` | `/api/sessions` | any | List your active sessions |
| `DELETE` | `/api/sessions/{id}` | self/admin | Revoke one session; current session also clears the cookie |
| `GET` | `/api/users/{id}/sessions` | admin | List a user's active sessions |
| `POST` | `/api/users/{id}/revoke-sessions` | admin | Revoke all sessions; self gets a fresh session |
| `POST` | `/api/users/{id}/reset-password` | admin | Reset a local password and revoke sessions |

`GET /api/me` example:

```json
{
  "user": {
    "id": 1,
    "username": "alice",
    "display_name": "Alice",
    "email": "",
    "role": "admin",
    "source": "local",
    "active": true,
    "created_at": "2026-11-06T07:00:00Z",
    "last_login_at": "2026-11-06T08:00:00Z",
    "csrf": "…"
  },
  "settings": {
    "ldap_enabled": false,
    "local_auth": true,
    "offline_after_seconds": 90,
    "version": "0.2.0",
    "public_url": "https://ops.example.com"
  },
  "permissions": {"operate": true, "admin": true, "viewer": true}
}
```

`GET /api/sessions`:

```json
{
  "sessions": [
    {
      "id": "ses_...",
      "created_at": "2026-11-06T08:00:00Z",
      "last_seen_at": "2026-11-06T08:05:00Z",
      "expires_at": "2026-11-06T20:00:00Z",
      "ip": "10.0.0.5",
      "user_agent": "Firefox/…",
      "current": true
    }
  ]
}
```

## Saved views

Saved fleet views are stored per user on the server. Any signed-in user manages
only their own views; names are unique per user (case-insensitive).

| Method | Path | Role | Purpose |
| --- | --- | --- | --- |
| `GET` | `/api/saved-views` | any | List your saved views |
| `POST` | `/api/saved-views` | any | Create a view (`409` if the name already exists) |
| `DELETE` | `/api/saved-views/{id}` | owner | Delete one of your views (`404` for another user's id) |

Create body:

```json
{
  "name": "GPU hosts",
  "filters": {"status": "online", "profile": "prof_server", "tag": "gpu", "search": "studio"}
}
```

`filters` must be a JSON object. Allowed keys are `status` (`all`, `online`,
`offline`, `alerts`), `profile`, `tag`, and `search`. Unknown keys, non-string
values, or an invalid status return `400`. The filters are normalized and
returned with the view:

```json
{
  "view": {
    "id": "sv_123",
    "name": "GPU hosts",
    "filters": {"status": "online", "profile": "prof_server", "tag": "gpu", "search": "studio"},
    "created_at": "2026-11-06T08:00:00Z",
    "updated_at": "2026-11-06T08:00:00Z"
  }
}
```

The browser imports legacy `sextant.savedViews` localStorage entries once after
sign-in, skipping names that already exist on the server. localStorage is not
the source of truth for saved views.

## Fleet endpoints

| Method | Path | Role | Purpose |
| --- | --- | --- | --- |
| `GET` | `/api/dashboard` | any | Stats + all agents with latest telemetry |
| `GET` | `/api/events` | any | SSE stream: immediate dashboard snapshot, then change-driven updates |
| `GET` | `/api/agents/{id}` | any | One agent + latest 50 commands |
| `GET` | `/api/agents/{id}/history?hours=24&points=200` | any | Gap-aware telemetry history (1–720 hours, 10–1000 buckets) |
| `GET` | `/api/agents/{id}/events?hours=24&limit=100` | any | Persistent state-change events, newest first (1–720 hours, 1–500 events) |
| `POST` | `/api/agents/{id}/alerts/{key}/ack` | operator | Acknowledge the current alert incident |
| `POST` | `/api/agents/{id}/alerts/{key}/snooze` | operator | Snooze the current alert incident (5–43200 minutes, i.e. up to 30 days) |
| `DELETE` | `/api/agents/{id}/alerts/{key}` | operator | Clear the acknowledgement/snooze on the current incident |
| `PATCH` | `/api/agents/{id}` | admin | Edit tags, notes, watched services, action policy |
| `POST` | `/api/agents/{id}/commands` | operator | Queue a command |
| `GET` | `/api/agents/{id}/commands?limit=50&offset=0` | any | Paginated command history (limit 1–200) |
| `GET` | `/api/commands/{id}` | any | One command with full output |
| `GET` | `/api/commands/{id}/events` | operator | SSE stream: command status/result plus incremental output until terminal |
| `POST` | `/api/commands/{id}/cancel` | operator | Cancel a still-queued command |
| `POST` | `/api/commands/{id}/retry` | operator | Retry a failed/cancelled command as a new row |
| `POST` | `/api/agents/{id}/wake` | operator | Send WoL to the agent's MAC |
| `POST` | `/api/agents/bulk` | operator/admin | Batch refresh, wake, power, service, or profile action |
| `POST` | `/api/agents/{id}/rotate-token` | admin | Rotate agent bearer token |
| `DELETE` | `/api/agents/{id}` | admin | Delete agent and command history |

Dashboard agent fields include `online`, `last_seen`, `cpu_pct`, `mem_pct`, `mem_total`, `mem_used`, `uptime_seconds`, `disks`, `gpus`, `services`, `startup`, `alerts`, `alert_count`, tags, IP/MAC, machine ID, OS, agent version, watched services, and the server policy. Alert objects add incident identity and lifecycle fields:

```json
{
  "key": "disk:!2F",
  "level": "warning",
  "message": "Disk / is 85% full",
  "incident_id": "inc_ab12cd34ef56",
  "first_seen_at": "2026-11-06T07:10:00Z",
  "last_seen_at": "2026-11-06T08:00:00Z",
  "acknowledged": true,
  "acknowledged_at": "2026-11-06T07:30:00Z",
  "acknowledged_by": "alice",
  "snoozed": false,
  "snoozed_until": null
}
```

Alert conditions are computed from the latest heartbeat telemetry and reconciled into `alert_states` whenever the dashboard or agent detail is built and on each notification evaluation tick. Disk and memory thresholds are configurable: `SEXTANT_ALERT_DISK_WARNING_PCT`, `SEXTANT_ALERT_DISK_CRITICAL_PCT`, `SEXTANT_ALERT_MEMORY_WARNING_PCT`, and `SEXTANT_ALERT_MEMORY_CRITICAL_PCT` (defaults 80 and 90, range 0–100). A threshold of 0 disables that level fleet-wide — the way to permanently silence a condition you have decided not to chase, such as a disk that is known to sit at 83%; open incidents for a disabled condition clear on the next heartbeat. A new condition receives a fresh `incident_id`, `first_seen_at`, and `last_seen_at`. A still-present condition only advances `last_seen_at`, preserving an acknowledgement. A condition that disappears is marked cleared and loses its acknowledgement and snooze. If the same key later reappears it starts a new incident with a new id and fresh first-seen time, so a resolved-then-recurring alert is never silently muted. Acknowledgements also expire after `SEXTANT_ALERT_ACK_TTL_HOURS` (default 168, 1–8760), at which point the alert becomes active again and must be re-acknowledged. Snoozes keep their explicit `snoozed_until` expiry. `alert_count` counts only current alerts that are unacknowledged and not snoozed.

### Notifications (Telegram MVP)

Configured by `SEXTANT_TELEGRAM_*` environment variables. The background evaluator runs when `SEXTANT_NOTIFY_ENABLED=1` and both a bot token and chat id are set. It reconciles health conditions and offline/online transitions every `SEXTANT_NOTIFY_INTERVAL_SECONDS`, writes an outbox row per incident, and delivers with retry/backoff. The bot token is never returned by the API.

| Method | Path | Role | Purpose |
| --- | --- | --- | --- |
| `GET` | `/api/notifications/status` | admin | Channel configuration summary, last tick/send, last error, outbox counts |
| `GET` | `/api/notifications/log?limit=50` | admin | Recent outbox rows (1–200, newest first) |
| `POST` | `/api/notifications/test` | admin | Send a Telegram test message |
| `POST` | `/api/notifications/retry` | admin | Requeue all failed deliveries |

A notification row includes `event_key`, `kind`, `severity`, `agent_id`, `title`, `body`, `url`, `status` (`pending`, `sent`, `failed`), `attempts`, `next_attempt_at`, `sent_at`, and a redacted `error`. Deduplication is by `event_key` (`alert.raised:<agent>:<incident>`, `agent.offline:<agent>:<incident>`, and their recovery keys).

CLI equivalents:

```bash
sextant notify-test
sextant notify-log --limit 20
sextant notify-retry
```

### Live updates (Server-Sent Events)

Both streams use the normal session cookie (`sextant_session`) and return
`Content-Type: text/event-stream`. They are same-origin; the CSP already allows
`connect-src 'self'`. Heartbeat comment lines are sent every 15 seconds.

`GET /api/events` sends the complete dashboard payload (identical to
`GET /api/dashboard`) as the first `dashboard` event. After that it is
change-driven: agent enrollment/heartbeat, command queue/cancel/retry/result,
alert actions, agent/profile changes, and similar dashboard mutations wake the
stream and cause a new `dashboard` event. A bounded safety refresh (about every
10 seconds) re-emits the payload even when no request changed state so
time-derived fields such as `online`/`offline` and `server_time` stay current.
Comment keep-alives are sent every 15 seconds.

All streams in one server process share an in-process revision counter and
snapshot cache: clients at the same revision reuse one dashboard build instead
of rebuilding per client. This is single-node state; it is not coordinated
across multiple server processes or replicas.

The signed session cookie is revalidated against the `sessions` and `users`
tables every few seconds while the stream is open. If the session is revoked,
expires, the user is disabled, or `session_version` changes, the server sends a
final `auth` event and closes the stream. The browser closes its `EventSource`
and returns to the login view rather than reconnecting. If the stream fails for
any other reason, the browser falls back to the 10-second dashboard polling.
The stream is paused when the tab is hidden and reconnected when it becomes
visible.

```text
event: dashboard
data: {"server_time":"…","stats":{…},"agents":[…]}

: keep-alive

event: auth
data: {"authenticated":false}
```

`GET /api/commands/{id}/events` requires operator access. The first event is
always the current `command` snapshot. Stored output chunks are then replayed
(bounded to the newest 2,000 chunks) so a reconnecting browser catches up.
While the command is active the stream polls once per second and emits:

- `output` for each new chunk: `{"command_id","stream","seq","text"}` where
  `stream` is `stdout` or `stderr` and `seq` is per-stream and starts at 1.
- `command` with the same `{"command": {...}}` shape as `GET /api/commands/{id}`
  whenever the row changes. New output is sent before the matching status
  change, so the terminal command event is the last event before the stream
  closes (`succeeded`, `failed`, or `cancelled`).

```text
event: command
data: {"command":{"id":"cmd_123","status":"dispatched",…}}

event: output
data: {"command_id":"cmd_123","stream":"stdout","seq":1,"text":"line one\n"}

event: output
data: {"command_id":"cmd_123","stream":"stderr","seq":1,"text":"warning\n"}

event: command
data: {"command":{"id":"cmd_123","status":"succeeded","stdout":"…",…}}
```

Chunk delivery is best-effort. The final `command` result remains authoritative:
it is what is stored for history and what the UI uses after the terminal event.
If the stream is unavailable, the UI falls back to polling
`GET /api/commands/{id}`.

### Queue a command

```http
POST /api/agents/agt_123/commands
X-CSRF-Token: …
Content-Type: application/json

{"kind":"shell","args":{"shell":"bash","command":"df -h","timeout":30}}
```

Kinds and validated arguments:

```json
{"kind":"shell","args":{"shell":"bash","command":"uptime","timeout":60}}
{"kind":"service","args":{"action":"restart","name":"nginx.service"}}
{"kind":"power","args":{"action":"shutdown","delay":30}}
{"kind":"refresh","args":{}}
{"kind":"package","args":{"actions":[{"manager":"apt","action":"install","package":"nginx"}]}}
{"kind":"docker","args":{"action":"inventory.refresh"}}
{"kind":"docker","args":{"action":"console.open","session_id":"con_…","container_id":"a1b2…","shell":"sh","user":"","workdir":"/","rows":32,"cols":100}}
```

- `shell`: `bash` | `powershell` | `cmd`; command 1–8000 chars; timeout 5–300 seconds.
- `service`: `start` | `stop` | `restart` | `enable` | `disable` | `status`; name matches a conservative pattern.
- `power`: `shutdown` | `reboot` | `cancel`; delay 0–600 seconds.
- `refresh`: no args.
- `package`: 1–25 actions; each has `manager` (`apt` | `dnf` | `winget` | `choco`), `action` (`install` | `remove` | `upgrade`), `package`, optional `version`. Requires both the agent-local `allow_packages` flag and the server policy flag.
- `docker`: D2 accepts `inventory.refresh` plus the allowlisted actions above. D5 adds `container.clone` and multi-host Compose deployment (one `docker` command per host). The Linux agent, profile Docker module, action gate (`allow_docker`, `allow_docker_exec`, or `allow_docker_prune`), and per-agent policy must all allow the requested action. Raw Docker flags and unknown fields are rejected. Inventory uploads can emit deduplicated `docker.health` agent events.

Queue guardrails:

- `SEXTANT_OFFLINE_COMMAND_POLICY=reject` refuses commands for offline agents (409). The default `queue` holds them until the next heartbeat.
- `SEXTANT_MAX_QUEUED_COMMANDS_PER_AGENT` caps waiting work (409 when full).
- `SEXTANT_QUEUED_COMMAND_TTL_HOURS` expires queued work so offline endpoints do not receive stale commands.
- Dispatched work fails after its shell timeout plus `SEXTANT_DISPATCHED_GRACE_SECONDS`.
- Only `queued` commands can be cancelled. If a command is already `dispatched`, the agent may execute it; cancellation returns 409.
- `failed`/`cancelled` commands can be retried, creating a new command row and audit entry.
- Commands blocked by the agent's server policy (shell/power/service) are rejected with 409 before they enter the queue.

Response is the queued command. It stays `queued` until the agent's next heartbeat, then `dispatched`, then `succeeded` or `failed`.

```json
{
  "id": "cmd_123",
  "agent_id": "agt_123",
  "kind": "shell",
  "args": {"shell": "bash", "command": "df -h", "timeout": 30},
  "status": "queued",
  "created_by": "alice",
  "created_at": "2026-11-06T08:00:00Z",
  "dispatched_at": null,
  "completed_at": null,
  "exit_code": null,
  "stdout": "",
  "stderr": "",
  "error": ""
}
```

Poll `GET /api/commands/{id}` until `status` is terminal. Results are idempotent.

### Batch fleet actions

```http
POST /api/agents/bulk
X-CSRF-Token: …
Content-Type: application/json

{
  "action": "service_restart",
  "agent_ids": ["agt_123", "agt_456"],
  "args": {"name": "nginx.service"}
}
```

`action` is one of `refresh`, `wake`, `reboot`, `shutdown`, `service_start`,
`service_stop`, `service_restart`, or `profile_apply`. Generic aliases also
work: `service` with `args.action` (`start`/`stop`/`restart`), `power` with
`args.action` (`reboot`/`shutdown`), `profile`, and `refresh_telemetry`.
`agent_ids` is required
and capped at 200 unique ids. `args` are the same arguments accepted by the
single-agent endpoints: `name` for service actions, optional `delay` for power
actions, optional `broadcast`/`port`/`packets` for wake, and `profile` for
profile apply.

Refresh, wake, power, and service actions require operator access.
`profile_apply` requires admin. The route reuses the single-agent command queue,
policy checks, WoL validation, and profile validation. One bad agent does not
abort the rest; each result is returned independently:

```json
{
  "action": "service_restart",
  "bulk_id": "blk_123",
  "results": [
    {"agent_id": "agt_123", "name": "web-01", "status": "queued", "message": "Service restart queued for nginx.service.", "command_id": "cmd_123"},
    {"agent_id": "agt_456", "name": "web-02", "status": "failed", "message": "Agent is offline and the server policy rejects new commands."}
  ],
  "summary": {"total": 2, "queued": 1, "sent": 0, "updated": 0, "failed": 1}
}
```

Statuses are `queued` (command accepted), `sent` (wake packet sent), `updated`
(profile applied), and `failed`. Per-agent failures still return `200`; invalid
actions, arguments, or an oversized id list return `400`/`422`. The batch
request is audited as `agents.bulk`, and each individual command, wake, or
profile update keeps its own audit entry with the `bulk_id`.

Cancel and retry:

```http
POST /api/commands/cmd_123/cancel
X-CSRF-Token: …
Content-Type: application/json
{}
```

```http
POST /api/commands/cmd_123/retry
X-CSRF-Token: …
Content-Type: application/json
{}
```

Both return the command (cancel) or the new queued command (retry).

### Read command history

```http
GET /api/agents/agt_123/commands?limit=50&offset=0&status=failed&q=needle&since=2026-01-01T00:00:00Z&until=2026-01-31T23:59:59Z
```

Any authenticated role can read command history. All parameters are optional:

| Parameter | Meaning |
| --- | --- |
| `limit` | Page size, 1–200 (default 50) |
| `offset` | Zero-based row offset (default 0) |
| `status` | `queued`, `dispatched`, `running`, `succeeded`, `failed`, or `cancelled` |
| `q` | Case-insensitive text search across kind, status, stdout, stderr, error, and stored args |
| `since` / `until` | Inclusive ISO 8601 bounds on `created_at` |

The response keeps the existing `commands` key and adds pagination metadata:

```json
{
  "commands": [{"id": "cmd_123", "status": "failed", "...": "..."}],
  "total": 143,
  "limit": 50,
  "offset": 50
}
```

`total` is the number of matching rows before pagination. Invalid ranges, statuses, and timestamps return 400; unknown agents return 404. `GET /api/agents/{id}` still includes its bounded latest-50 preview for overview/timeline use, but the History tab uses this endpoint. CSV export accepts the same filters:

```http
GET /api/export/commands.csv?agent_id=agt_123&status=failed&q=needle
```

The CSV includes `created_at`, `completed_at`, `kind`, `status`, `exit_code`, a human-readable `description`, raw `args`, `stdout`, `stderr`, `error`, `agent_id`, and `id`. Python's CSV writer quotes commas, quotes, and embedded newlines safely.

### Edit an agent policy

```http
PATCH /api/agents/agt_123
X-CSRF-Token: …
Content-Type: application/json

{
  "name": "Studio PC",
  "tags": ["office", "gpu"],
  "notes": "Managed by ops",
  "watch_services": ["sshd", "nginx"],
  "allow_shell": true,
  "allow_power": false,
  "allow_service": true
}
```

All fields are optional, but at least one must be present. Policy applies on the next heartbeat. The agent's local config is a hard ceiling; server policy cannot re-enable a locally denied action. Watch services set here are authoritative for the server-managed watch list.

### Read telemetry history

```http
GET /api/agents/agt_123/history?hours=24&points=200
```

Any authenticated role can read. `hours` must be 1–720 and `points` must be 10–1000. The server filters to the lookback window and averages samples into exactly `points` time buckets, so the response stays bounded even for long-running agents. Every bucket is returned; buckets with no heartbeat contain explicit `null` metric values and a real bucket timestamp. This lets charts break the line across an offline interval instead of drawing through it. Unknown agents return 404. Points are sorted ascending by time:

```json
{
  "agent_id": "agt_123",
  "hours": 24,
  "points": [
    {
      "at": "2026-11-06T07:59:36Z",
      "cpu_pct": null,
      "mem_pct": null,
      "disk_max_pct": null,
      "gpu_max_util": null,
      "gpu_max_temp": null,
      "service_down": null
    },
    {
      "at": "2026-11-06T08:00:00Z",
      "cpu_pct": 22.5,
      "mem_pct": 37.5,
      "disk_max_pct": 95.0,
      "gpu_max_util": 97.0,
      "gpu_max_temp": 71.0,
      "service_down": 0
    }
  ]
}
```

One sample is stored per heartbeat, derived from the latest validated payload. History is kept for `SEXTANT_TELEMETRY_RETENTION_DAYS` (default 7, 1–365) and disabled entirely with `SEXTANT_TELEMETRY_HISTORY=0`. Disabling history does not affect the latest telemetry shown on the dashboard.

### Read agent state-change events

```http
GET /api/agents/agt_123/events?hours=24&limit=100
```

Any authenticated role can read. `hours` must be 1–720 and `limit` must be 1–500. Events are returned newest first. Unknown agents return 404; invalid ranges return 400. Each event has a small fixed schema:

```json
{
  "agent_id": "agt_123",
  "hours": 24,
  "events": [
    {
      "id": 42,
      "agent_id": "agt_123",
      "at": "2026-11-06T08:00:00Z",
      "kind": "service",
      "severity": "critical",
      "title": "Service Spooler stopped",
      "detail": {"service": "Spooler", "from": "running", "to": "stopped"}
    }
  ]
}
```

Kinds are `online`, `service`, `package`, `version`, `profile`, `alert`, `docker.health`, and `discovery`. Discovery events are recorded for a linked enrolled agent when a device is first discovered or a new port appears. Alert detail identifies the lifecycle action (`raised`, `cleared`, `acknowledged`, `reacknowledged`, `snoozed`, or `acknowledgement_expired`) plus the `incident_id` where applicable. Raises are recorded on the first heartbeat that sees a condition; a recurrence is still a `raised` event with `recurrence: true` and the previous incident id. Steady heartbeats only advance `last_seen_at` and do not create events. Events are recorded best-effort: a failed event write never breaks a heartbeat or command path. Detail is deliberately bounded (for package transitions, at most the first ten names plus counts and a `truncated` flag), and an oversized detail payload is replaced with `{"truncated": true}`. Events are pruned with `SEXTANT_COMMAND_RETENTION_DAYS` (default 90).

## Discovery (D1–D2)

Discovery is off by default. Scans require `SEXTANT_DISCOVERY_ENABLED=1`, an
admin-stored authorization acknowledgement, a private CIDR allowlist, and a
scope that is inside that allowlist. Viewers can read; operators can scan,
cancel, and edit device metadata; admins can change the acknowledgement and
delete devices. All state-changing calls require CSRF.

### Settings and acknowledgement

`GET /api/discovery/settings` returns the effective configuration:

```json
{
  "enabled": true,
  "acknowledged": true,
  "acknowledged_at": "2026-11-06T08:00:00Z",
  "acknowledged_by": "admin",
  "acknowledgement_text": "I am authorized to scan these networks",
  "cidrs": ["192.168.1.0/24"],
  "cidr_errors": [],
  "exclude": ["192.168.1.1/32"],
  "methods": ["neigh", "dns", "oui", "ssdp", "tcp"],
  "probe_ports": [22, 53, 80, 443],
  "active_probes": true,
  "interval_hours": 0,
  "max_hosts": 1024,
  "concurrency": 32,
  "timeout_ms": 600,
  "retention_days": 90,
  "agent_relay": false,
  "export_limit": 10000,
  "disabled_reasons": []
}
```

Admins record the acknowledgement (the text must match exactly):

```http
PATCH /api/discovery/settings
X-CSRF-Token: …
Content-Type: application/json

{"acknowledged": true, "acknowledgement": "I am authorized to scan these networks"}
```

`{"acknowledged": false}` clears it. Both actions are audited as
`discovery.acknowledged` / `discovery.acknowledgement_cleared`.

### Devices

`GET /api/discovery/devices?state=new&segment=192.168.1.0%2F24&q=printer&type=printer&vendor=VMware&no_agent=true&admin_ports=true&limit=50&offset=0`

Optional filters: `state` (`new`, `known`, `ignored`, `promoted`), `segment`,
`q`, `type`, `vendor`, `no_agent`, `admin_ports`, and `mac`. Returns
`devices`, `total`, `limit`, `offset`, and a `summary` with state/type/segment/
vendor counts. `limit` is 1–500.

```json
{
  "devices": [{
    "id": "dev_…",
    "ip": "192.168.1.40",
    "mac": "b8:27:eb:11:22:33",
    "hostname": "printer.lan",
    "vendor": "Raspberry Pi Foundation",
    "device_type": "printer",
    "os_guess": "Embedded",
    "confidence": 0.9,
    "state": "new",
    "segment": "192.168.1.0/24",
    "open_ports": [80, 631],
    "services": {"80": {"protocol": "http", "status": 200, "server": "nginx/1.24"}},
    "evidence": {"methods": ["neigh", "dns", "oui", "ssdp"], "neighbor": true},
    "agent_id": null,
    "wake_target_id": null,
    "tags": ["office"],
    "mac_randomized": false
  }],
  "total": 1,
  "summary": {"total": 1, "new": 1, "no_agent": 1, "states": {"new": 1}}
}
```

`GET /api/discovery/devices/{id}` adds `events`, the linked `agent` (same shape
as the dashboard agent), and the linked `wake_target`.

`PATCH /api/discovery/devices/{id}` (operator+) accepts any of `tags`, `notes`,
and `state`; the action is audited. `DELETE /api/discovery/devices/{id}`
(admin) removes the device and its events.

### Scans

```http
POST /api/discovery/scan
X-CSRF-Token: …
Content-Type: application/json

{"scope": ["192.168.1.0/24"], "methods": ["neigh", "dns", "oui", "ssdp"]}
```

`scope` is optional (defaults to the full allowlist), but every supplied CIDR
must be inside an allowlisted range. `methods` must be a subset of the
configured methods. `tcp` requires `SEXTANT_DISCOVERY_ACTIVE_PROBES=1`.
Out-of-scope targets, individual hosts, host caps, and empty scopes return
`400`; disabled or unacknowledged discovery returns `403`; concurrent or
rapid starts return `429` with `Retry-After`.

```json
{"scan": {"id": "dsc_…", "status": "queued", "scope": ["192.168.1.0/24"],
          "methods": ["neigh", "dns", "oui", "ssdp"], "progress": 0,
          "hosts_found": 0, "cancel_requested": false}}
```

`GET /api/discovery/scans?limit=50&offset=0` lists history and
`active_scan_id`. `GET /api/discovery/scans/{id}` returns one scan. Status is
`queued`, `running`, `succeeded`, `failed`, or `cancelled`. Progress is a
percentage plus `hosts_scanned`.

`POST /api/discovery/scans/{id}/cancel` requests cancellation. A finished scan
returns `409`. The worker notices the request between hosts and records
`discovery.scan_cancelled`; a normal finish records
`discovery.scan_finished`.

### Agent relay (D3)

`GET /api/discovery/agents` (viewer+) returns relay eligibility:

```json
{
  "relay_enabled": true,
  "local_flag_required": true,
  "agents": [{
    "id": "agt_…", "name": "VLAN 20 scanner", "hostname": "scan-20",
    "os": "linux", "ip": "192.168.20.10", "segment": "192.168.20.0/24",
    "online": true, "eligible": true, "reasons": [],
    "discovery_module": true, "allow_discovery": true
  }]
}
```

Relay is eligible only when `SEXTANT_DISCOVERY_ENABLED=1`,
`SEXTANT_DISCOVERY_AGENT_RELAY=1`, the agent is Linux, the profile enables
`modules.discovery`, and the per-agent policy has `allow_discovery=true`. The
agent's local `allow_discovery` flag is a separate hard ceiling and is not
visible to the server.

`POST /api/agents/{agent_id}/discover` (operator+, CSRF) queues a scan for one
agent:

```json
{"scope": ["192.168.20.0/24"], "methods": ["neigh", "dns", "oui", "ssdp", "tcp"]}
```

`scope` is optional; when omitted the server uses the allowlisted CIDR that
contains the agent's reported IP. Every supplied scope must contain the agent
IP, be inside `SEXTANT_DISCOVERY_CIDRS`, and respect excludes and
`SEXTANT_DISCOVERY_MAX_HOSTS`. The response contains the `scan` row and the
queued `discovery` command. One scan may be active per agent. The scan records
`agent_id`, `source=agent:<id>`, and `command_id`; `GET /api/discovery/scans`
includes those fields.

The agent posts bounded results with its bearer token:

```http
POST /api/agent/{agent_id}/discovery/report
Authorization: Bearer sextant_agent_…
Content-Type: application/json

{
  "scan_id": "dsc_…",
  "source": "agent:agt_…",
  "collected_at": "2026-11-12T08:00:00Z",
  "segment": "192.168.20.0/24",
  "devices": [{
    "ip": "192.168.20.40",
    "mac": "b8:27:eb:11:22:33",
    "hostname": "printer.lan",
    "vendor": "Raspberry Pi Foundation",
    "open_ports": [22, 80, 631],
    "services": {"22": {"protocol": "ssh", "banner": "SSH-2.0-OpenSSH_9.6"}},
    "mdns": {},
    "ssdp": {},
    "evidence": {"methods": ["neigh", "dns", "oui", "tcp"], "neighbor": true}
  }],
  "truncated": false,
  "error": ""
}
```

The report must belong to the authenticated agent's scan and the scan must still
be queued/running. Failed reports mark the scan failed. Devices outside the scan
scope or inside an exclude return `400` and fail the scan. Limits: 512 devices,
64 ports and 8 KiB per evidence/service object, and a 1 MB request body (`413`
above that). Merging is atomic and uses the same MAC → IP → hostname rules,
classification, linkage, and event deduplication as server scans.
`source=agent:<id>`, the computed segment, and relay evidence are stored on each
device. Cancelling a queued agent scan also cancels its queued command; a report
that arrives after cancellation is rejected and the scan stays cancelled.

## Discovery analysis, export, and promotion (D4–D5)

### Exposure, conflicts, and segments

`GET /api/discovery/devices?exposure=true` returns devices with an admin port
(`22`, `3389`, `5900`, `5985`, `5986`, `8006`) open and no linked agent. The
`summary` object includes `exposure`, `conflicts`, `managed`, `unmanaged`, and
per-segment objects with `count`, `new`, `managed`, `unmanaged`, `exposure`,
`gateway_hint`, and `gateway_source`.

`GET /api/discovery/devices?conflict=true` filters to identity conflicts.
`GET /api/discovery/conflicts[?device_id=…]` (viewer+) returns grouped
`mac_multiple_ips`, `ip_multiple_macs`, `hostname_multiple_identities`, and
event-derived conflicts. Device detail also returns `conflicts`,
`agent_candidates`, and an `identity_conflict` flag.

### Export

`GET /api/discovery/export?format=csv|json` (admin, CSRF not needed for GET)
accepts `state`, `segment`, `q`, `type`, `vendor`, `no_agent`,
`admin_ports`, `exposure`, `conflict`, `mac`, and `limit`. It is audited as
`discovery.exported` and returns at most `SEXTANT_DISCOVERY_EXPORT_LIMIT` rows.
`X-Discovery-Truncated: true` indicates more matches exist. JSON includes
`total`, `returned`, `truncated`, and `devices`.

### Promotion

All promotion routes require operator+ and CSRF. They set the device state to
`promoted`, write a deduplicated `promoted` discovery event, and audit
`discovery.device_promoted`. Ignored/deleted handling follows the normal 404/409
rules; a device without a MAC cannot create a wake target.

`POST /api/discovery/devices/{id}/wake-target`

```json
{"name": "Office PC", "broadcast": "255.255.255.255", "port": 9}
```

Creates a wake target from the observed MAC/IP or reuses an existing target for
the same MAC, links `wake_target_id`, and returns `{device, wake_target,
duplicate}`.

`POST /api/discovery/devices/{id}/link-agent`

```json
{"agent_id": "agt_…"}
```

Links an already enrolled agent when the discovered MAC matches the agent MAC.
A mismatch or a different existing link returns `409`.

`POST /api/discovery/devices/{id}/promote`

```json
{"target": "linux_agent", "name": "printer.lan", "expires_minutes": 30}
```

`target` is `wake_target`, `linux_agent`, `windows_agent`, or `existing_agent`.
`existing_agent` requires `agent_id`. Wake-target promotion accepts
`name`/`broadcast`/`port`. Install promotion accepts `name`/`expires_minutes`
(5–1440) and returns:

```json
{
  "device": {},
  "enrollment": {
    "id": "enr_…",
    "token": "sextant_enroll_…",
    "os": "linux",
    "name": "printer.lan",
    "address": "192.168.1.40",
    "expires_at": "2026-11-12T09:00:00Z",
    "install_command": "sudo …",
    "prerequisites": ["…"],
    "windows_plan": ""
  }
}
```

The token is returned **only in this response** and is stored only as a SHA-256
hash. It is not returned by the enrollment-token list, audit log, events, or
subsequent device reads. The install command is prefilled with the discovered
name and address. Windows returns a manual elevated PowerShell command with a
link to [WINDOWS_REMOTE_INSTALL.md](WINDOWS_REMOTE_INSTALL.md); the separate
credential-based Windows remote install over WinRM is available from the
**Remote install** page.

### Wake verification

`POST /api/discovery/devices/{id}/verify` (operator+, CSRF) requires discovery
enabled and acknowledged. It checks the neighbour table and, when
`SEXTANT_DISCOVERY_ACTIVE_PROBES=1`, bounded TCP connect ports. It returns
`verification.status` (`woke`, `sent`, or `failed`) and updates the device
`wake_status`/`wake_verified_at`. A linked wake target that has been used makes
an otherwise unreachable device `sent`; reachable means `woke`. Every check is
audited (`discovery.wake_verified`) and emits a deduplicated `wake_verified`
event. No ICMP or raw sockets are used.

## Discovery imports, SNMP, and vendor adapters (D6)

### Import

`POST /api/discovery/import` (admin, CSRF) accepts JSON:

```json
{
  "format": "nmap-xml",
  "filename": "lab.xml",
  "content": "<nmaprun>…</nmaprun>",
  "dry_run": false
}
```

Formats are `nmap-xml`, `nmap-json`, `arp-scan`, `dnsmasq`, `isc-dhcpd`, and
`json` (normalized devices). Content is capped at 1 MB and 2,000 devices;
malformed XML/JSON/DOCTYPE/ENTITY input is rejected, and unsafe/non-private
addresses are skipped and counted. `dry_run: true` returns parsed/new/existing/
skipped/truncated counts and a small sample without writing data. A committed
import creates a `discovery_scans` row with `source=import:<format>`, merges by
MAC → IP → hostname, emits deduplicated events, and audits
`discovery.imported`. Parse failures audit `discovery.import_failed`.

### Integration settings

`GET /api/discovery/integrations` (admin) returns all six kinds (`snmp`,
`unifi`, `routeros`, `opnsense`, `proxmox`, `esxi`) with enabled/config,
`secret_fields`, `secret_configured`, `live_supported`, `verified`,
`fixture_only`, `last_error`, and `last_checked_at`. Secret values are never
returned.

`PATCH /api/discovery/integrations/{kind}` (admin, CSRF):

```json
{
  "enabled": true,
  "config": {"targets": ["192.168.1.0/24"], "timeout_ms": 600},
  "secrets": {"community": "…"},
  "clear_secrets": false
}
```

Config is validated per kind. All integrations default off. Secrets are held in
process memory only; they are not persisted in SQLite and are lost on restart.
SNMP requires private IP/CIDR targets and a community. Vendor connectors require
HTTPS (except localhost labs), validate TLS by default, and bound timeout and
response size. UniFi/RouterOS/OPNsense/Proxmox use documented read-only JSON
endpoints but are marked **unverified** against live vendor versions. ESXi is
fixture/export-only and returns a clear error for live test/poll.

`POST /api/discovery/integrations/{kind}/test` performs one bounded read-only
check. `POST /api/discovery/integrations/{kind}/poll` requires the integration
to be enabled, performs a bounded manual poll, merges devices with
`source=snmp` or `source=adapter:<kind>`, and returns the scan/results. Both
audit success/failure and store a redacted `last_error`; credentials are never
included in audit detail or error responses.

## Docker Hosts (D1–D5)

Docker is off by default. A host appears only when the Linux agent reports Docker,
the agent profile enables `modules.docker` and `actions.allow_docker`, and the
local `allow_docker` flag is true. Windows agents report `unsupported_os` and
never appear. The server stores cached inventory; it never connects to a Docker
socket.

| Method | Path | Role | Purpose |
| --- | --- | --- | --- |
| `GET` | `/api/docker/hosts` | viewer+ | Host summaries, counts, versions, availability/reason, and freshness |
| `GET` | `/api/docker/hosts/{agent_id}` | viewer+ | One selected host plus cached containers, images, volumes, networks, deployment history, and capabilities |
| `POST` | `/api/docker/hosts/{agent_id}/refresh` | operator+ | Queue a non-mutating `docker` / `inventory.refresh` command |
| `POST` | `/api/docker/hosts/{agent_id}/actions` | operator+ | Queue an allowlisted container/image/volume/network action |
| `POST` | `/api/docker/hosts/{agent_id}/containers/{container_id}/exec` | operator+ | Queue a one-shot container exec |
| `GET` | `/api/docker/hosts/{agent_id}/cleanup` | viewer+ | Cached cleanup counts and candidates |
| `POST` | `/api/docker/hosts/{agent_id}/cleanup` | operator+ | Queue one cleanup scope |

Host response shape (counts abbreviated):

```json
{
  "agent_id": "agt_123",
  "name": "docker-01",
  "hostname": "docker-01",
  "os": "linux",
  "online": true,
  "available": true,
  "reason": "",
  "engine_version": "27.5.1",
  "api_version": "1.47",
  "compose_version": "2.32.4",
  "compose_available": true,
  "rootless": false,
  "storage_driver": "overlay2",
  "counts": {"containers": 4, "running": 3, "stopped": 1, "unhealthy": 0, "images": 5, "volumes": 2, "networks": 3},
  "inventory_hash": "…",
  "inventory_revision": 7,
  "inventory_at": "2026-11-11T12:00:00Z",
  "collected_at": "2026-11-11T12:00:00Z",
  "heartbeat_at": "2026-11-11T12:00:10Z",
  "age_seconds": 10,
  "stale": false
}
```

`POST /api/docker/hosts/{id}/refresh` returns the queued command with
`"queued": true`. It obeys the normal offline-command policy and the
one-command-per-heartbeat queue.

Docker action bodies are strict and action-specific:

```json
{"action":"container.restart","container_id":"a1b2…"}
{"action":"container.rename","container_id":"a1b2…","new_name":"web-2"}
{"action":"container.remove","container_id":"a1b2…","force":true,"remove_volumes":false}
{"action":"container.update","container_id":"a1b2…","restart_policy":"unless-stopped","memory":"512m","cpus":"1.5","pids_limit":256}
{"action":"container.logs","container_id":"a1b2…","tail":500,"timestamps":true}
{"action":"container.inspect","container_id":"a1b2…"}
{"action":"container.clone","container_id":"a1b2…","new_name":"web-clone","image_id":"sha256:…","command":["nginx","-g","daemon off;"],"restart_policy":"unless-stopped","memory":"512m","cpus":"1.5","pids_limit":256,"network_ids":["c3d4…"],"acknowledge_drift":false}
{"action":"image.remove","image_id":"sha256:…"}
{"action":"volume.remove","volume_name":"web_data"}
{"action":"network.remove","network_id":"c3d4…"}
```

`container.clone` accepts only the fields shown. The image and networks must
exist in the latest inventory. The source container is not modified. Host bind
mounts, env values, devices, capabilities, privileged mode, and arbitrary flags
are rejected. A Compose-managed source is blocked unless `acknowledge_drift` is
true; the UI explains that a later `docker compose up` may revert the clone.

One-shot exec body:

```json
{"shell":"bash","user":"root","workdir":"/srv/app","command":"id && uname -a","timeout":60}
```

Cleanup body:

```json
{"scope":"dangling_images","include_compose":false}
```

Allowed scopes: `stopped_containers`, `dangling_images`, `unused_images`,
`unused_volumes`, `unused_networks`, `build_cache`. There is no combined
"prune everything" action; volumes are never included by default.

Action requests require operator role and CSRF, a reachable Docker engine,
profile/policy `allow_docker`, and the relevant exec/prune gate. One active
Docker mutation is allowed per host. The target must exist in the cached
inventory; the agent resolves it again with `docker inspect`. Every request and
result is audited. Result output is returned through the normal command
endpoint, and completed mutations create `docker.action` agent events.

Container health transitions create `docker.health` agent events. The server
compares each inventory upload with the previous cached container health and
records an event only when a container becomes `unhealthy` (severity `warning`)
or recovers from `unhealthy` to `healthy` (severity `success`). Detail includes
`host`, `container_id`, `container_name`, `from`, and `to`. Repeated inventory
uploads in the same state do not create duplicate rows. These events appear in
`GET /api/agents/{id}/events` and the agent timeline; they are not yet Telegram
alert rows.

### Compose library and deployments

| Method | Path | Role | Purpose |
| --- | --- | --- | --- |
| `GET` | `/api/docker/stacks` | viewer+ | Stack metadata, revision count, deployed host count |
| `GET` | `/api/docker/stacks/{id}` | viewer+ | Stack metadata/revisions; admin also gets file contents |
| `POST` | `/api/docker/stacks` | admin | Create a stack and first immutable revision |
| `PUT` | `/api/docker/stacks/{id}` | admin | Save files as a new immutable revision |
| `DELETE` | `/api/docker/stacks/{id}` | admin | Delete only when no active deployment remains |
| `POST` | `/api/docker/stacks/{id}/deploy` | operator+ | Deploy up/down/restart/pull to one host (`agent_id`) or up to 20 hosts (`agent_ids`) |
| `GET` | `/api/docker/deployments?agent_id=&stack_id=&limit=` | viewer+ | Deployment history |
| `GET` | `/api/docker/deployments/{id}` | viewer+ | One deployment with bounded log |
| `GET` | `/api/docker/settings` | admin | Effective Compose dir, source, limits, counts |
| `PATCH` | `/api/docker/settings` | admin | Migrate/change Compose dir when not fixed by env |

Create/update body:

```json
{
  "slug": "web",
  "name": "Web stack",
  "description": "Public web",
  "files": {
    "compose.yaml": "services:\n  web:\n    image: nginx:latest\n",
    ".env": "TOKEN=..."
  },
  "message": "initial"
}
```

Flat files only: exactly one `compose.yaml`/`compose.yml`, optional `.env`, and
`*.yaml`/`*.yml` overrides. `build:` services, traversal, symlinks, oversized
files, and non-Compose extensions are rejected. `.env` content is admin-only;
operators/viewers receive file names and revision metadata but no contents.

Deploy body:

```json
{
  "agent_ids": ["agt_123", "agt_456"],
  "revision_hash": "…64 hex…",
  "project_name": "sextant_web",
  "action": "up",
  "pull_before_up": true,
  "remove_volumes": false
}
```

Use either `agent_id` (legacy single-host response) or `agent_ids` (1–20 hosts),
never both. `agent_ids` creates one deployment and one command per host and
returns:

```json
{
  "results": [
    {"agent_id": "agt_123", "agent_name": "docker-01", "status": "queued", "deployment": {"…": "…"}, "command": {"…": "…"}},
    {"agent_id": "agt_456", "status": "failed", "error": "Compose deployment is disabled…", "status_code": 409}
  ],
  "summary": {"total": 2, "queued": 1, "failed": 1}
}
```

Per-host availability, Compose capability, revision lookup, project-name
collision, and queue checks run independently. A failure on one host does not
cancel the others. The single `agent_id` shape remains
`{"deployment": …, "command": …, "summary": …}`.

The project name is unique per host among active Sextant deployments and must
not collide with an external Compose project. Down/restart/pull use the active
deployment when no revision is supplied. `remove_volumes` only affects `down`
and is never enabled by default.

Deployment objects expose `compose_config_hash`, `config_drift`, and `drift`.
The server captures the Compose config-hash baseline from the active
deployment's Compose-managed containers when they agree; a later mismatch sets
`config_drift`/`drift` so the UI can badge the deployment.

The command carries only the deployment/stack IDs, revision hash, and project
name. The agent downloads the exact revision bundle:

```http
GET /api/agent/agt_123/docker/deployments/dep_123/bundle
Authorization: Bearer sextant_agent_...
```

The response is a gzip/tar bundle with `X-Bundle-Sha256`,
`X-Compose-Revision`, `X-Compose-Pull`, and `X-Compose-Remove-Volumes`
headers. The agent verifies the bundle hash/size and extracted revision hash
before running Compose. Failed deploys leave the previous active deployment
intact. A queued deployment can be cancelled through the normal command cancel
route.

### Interactive console

The console is `docker exec`, never `docker attach`. Live stdin/stdout are held
in memory for the single server process; no transcript is stored.

| Method | Path | Role | Purpose |
| --- | --- | --- | --- |
| `POST` | `/api/docker/hosts/{agent_id}/containers/{container_id}/console` | operator+ | Open a console; returns session ID/status |
| `GET` | `/api/docker/console/{session_id}/events` | creating operator | SSE status/output stream |
| `POST` | `/api/docker/console/{session_id}/input` | creating operator | Send a bounded base64 stdin chunk |
| `POST` | `/api/docker/console/{session_id}/resize` | creating operator | Resize rows/columns |
| `DELETE` | `/api/docker/console/{session_id}` | creating operator | Request close |

Open body:

```json
{"shell":"bash","user":"root","workdir":"/srv","rows":32,"cols":100}
```

Shells are `sh`, `bash`, or `ash`; user/workdir are optional and validated.
Opening requires operator role, CSRF, host capability, and the agent/profile
`allow_docker_exec` gate. The server enforces a per-agent cap, idle timeout,
bounded stdin/output, and closes sessions on explicit close, logout/revocation,
server restart, agent disconnect, or missed polls.

SSE events are `status` (`opening`, `open`, `closing`, `closed`, `exited`,
`failed`) and `output` with base64 PTY bytes. Input body is `{"data":"<base64>"}`. Keystrokes
and output are not audited or written to SQLite; only open/close/failure metadata
and bounded error/exit status are recorded.

Agent endpoints (bearer auth, session ownership checked):

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/api/agent/{id}/docker/console/{session_id}/poll` | Hold up to `SEXTANT_DOCKER_CONSOLE_POLL_SECONDS` for input/resize/close; `204` on idle |
| `POST` | `/api/agent/{id}/docker/console/{session_id}/output` | Upload bounded base64 PTY output |
| `POST` | `/api/agent/{id}/docker/console/{session_id}/closed` | Final exit/error status |

## Package management

| Method | Route | Role | Purpose |
|---|---|---|---|
| GET | `/api/agents/{id}/packages` | any | Inventory, detected managers, desired-state rules, and drift |
| PUT | `/api/agents/{id}/packages` | admin | Replace the per-device rule list |
| POST | `/api/agents/{id}/packages/sync` | operator+ | Queue a batched `package` command for current drift |

Rules are `{manager, package, desired_state, version_spec}` where `desired_state` is `present`, `absent`, `latest`, or `version`. Sync computes the minimum actions (install/remove/upgrade, at most 25) and queues them as one command. Package actions require the agent-local `allow_packages` flag and the server policy flag; either can deny.

## Package store (Tier 0)

| Method | Route | Role | Purpose |
|---|---|---|---|
| GET | `/api/store/packages` | any | Catalog |
| GET | `/api/store/packages/{slug}` | any | Package metadata and releases |
| POST | `/api/store/packages` | admin | Create package metadata |
| PUT | `/api/store/packages/{slug}/releases/{version}` | admin | Upload an artifact (raw body) |
| DELETE | `/api/store/releases/{id}` | admin | Delete a release (row and blob) |
| GET | `/api/agent/{agent_id}/store/releases/{id}/download` | agent bearer | Download an artifact |
| GET | `/api/store/events` | admin | Publish/download/delete events |
| GET | `/api/store/stats` | admin | Package/release counts and blob usage |

Upload headers: `X-Artifact-Type` (`agent-wheel`, `deb`, `rpm`, `msi`, `msix`, `zip`, `exe`), `X-Filename`, optional `X-Sha256`, `X-Channel`, `X-Min-Version`, `X-Notes-Url`, `X-Mandatory`. The server computes SHA-256 and size from the body; a supplied hash must match. CLI equivalents: `sextant store-publish`, `store-list`, `store-delete`.

## Agent profiles

| Method | Route | Role | Purpose |
|---|---|---|---|
| GET | `/api/profiles` | any | List profiles with settings, revision, and assigned count |
| POST | `/api/profiles` | admin | Create a custom profile |
| PATCH | `/api/profiles/{id or slug}` | admin | Update name/description/settings (bumps revision) |
| DELETE | `/api/profiles/{id or slug}` | admin | Delete an unassigned, non-system profile |
| POST | `/api/profiles/{id or slug}/reset` | admin | Reset a built-in profile to defaults |

Profiles control heartbeat cadence, service/package inventory cadence, module flags, action gates, self-update policy, and output caps. They are edited globally; agents receive the current profile in every heartbeat response. Enrollment accepts `"profile": "workstation" | "server" | <custom-slug>`; an empty value preserves the existing profile on re-enrollment.

Tag assignments:

| Method | Route | Role | Purpose |
|---|---|---|---|
| GET | `/api/profile-tags` | any | List tag → profile assignments |
| PUT | `/api/profile-tags/{tag}` | admin | Assign a profile to a tag; applies to matching agents |
| DELETE | `/api/profile-tags/{tag}` | admin | Remove a tag assignment |

`PATCH /api/agents/{id}` accepts `{"profile": "server"}` to reassign a device without re-enrollment. Profile values are not editable per device.

## Server updates

| Method | Route | Role | Purpose |
|---|---|---|---|
| GET | `/api/update/status?force=false` | admin | Cached server release check and admin panel state |
| POST | `/api/update/check` | admin + CSRF | Force a fresh check (the **Check now** action) |
| POST | `/api/update/apply` | admin + CSRF | Stage, verify, health-check, switch, and request restart |
| POST | `/api/update/rollback` | admin + CSRF | Repoint `current` to the previous release and request restart |
| GET | `/api/agent/{agent_id}/update?current_version=…` | agent bearer | Latest agent release in the store |

`POST /api/update/apply` takes `{"version": "0.5.2"}`. It rejects a target that
is not the latest available release, already current, missing a server wheel,
missing a SHA-256 or size, or larger than the configured download limit. The
response includes `status`, `version`, `previous_version`, `restart_required`,
`restarting`, `restart_requested`, and `instructions`. The server never calls
`systemctl`; it writes the root-owned restart trigger.

`GET /api/update/status` includes `enabled`, `feed`, `feed_kind`, `feed_state`,
`current_version`, `latest_version`, `update_available`, `url`, `notes`,
`assets`, `selected_asset`, `hash_available`, `apply_available`,
`apply_disabled_reason`, `checked_at`, `last_checked`,
`check_interval_hours`, `rollback_available`, `previous_version`,
`restart_pending`, and `error`. Feed URLs are sanitized before audit; tokens and
credentials are never logged.

| Method | Route | Role | Purpose |
|---|---|---|---|
| GET | `/api/export/agents.csv` | any | Export agent inventory CSV |
| GET | `/api/export/packages.csv?agent_id=…` | any | Export package inventory CSV (all agents if omitted) |
| GET | `/api/export/commands.csv?agent_id=…` | any | Export filtered command history CSV (all agents if omitted) |

## Remote install (admin; Linux SSH and Windows WinRM)

| Method | Route | Purpose |
|---|---|---|
| POST | `/api/remote-install/test` | SSH or WinRM prerequisite check |
| POST | `/api/remote-install` | Start an install job |
| GET | `/api/remote-install` | List jobs |
| GET | `/api/remote-install/{id}` | Job detail and log |

Linux jobs use key-based SSH, one job at a time, with host-key verification
disabled for rebuilt hosts. See [REMOTE_INSTALL.md](REMOTE_INSTALL.md).

Windows jobs use WinRM over HTTPS with the optional `pywinrm` extra. Request:

```json
{
  "host": "192.168.1.40",
  "port": 5986,
  "user": "CORP\\Administrator",
  "password": "one-time secret",
  "name": "studio-pc",
  "profile": "workstation",
  "watch_services": ["Spooler"],
  "os": "windows",
  "transport": "winrm"
}
```

The password is used only by the job thread and is never stored, logged, or
returned. Jobs have `os` and `transport` fields; the log/audit redact the
password and one-time token. A Windows job is successful only after an
authenticated agent heartbeat is observed. See
[WINDOWS_REMOTE_INSTALL.md](WINDOWS_REMOTE_INSTALL.md) for target and certificate
requirements.

`SEXTANT_UPDATE_FEED=github:owner/repo` or an HTTPS JSON URL enables the check. The dashboard shows an admin banner and Security-page Updates panel when a newer server version exists. Apply is always an explicit admin action; it is never automatic. A release with no SHA-256 digest is displayed with Apply disabled.

### Wake an agent

```http
POST /api/agents/agt_123/wake
X-CSRF-Token: …
Content-Type: application/json

{"broadcast":"192.168.1.255","port":9,"packets":3}
```

The agent must have reported a MAC. Response:

```json
{"sent": 3, "mac": "AA:BB:CC:DD:EE:FF", "broadcast": "192.168.1.255", "port": 9}
```

## Wake targets

| Method | Path | Role | Purpose |
| --- | --- | --- | --- |
| `GET` | `/api/wake-targets` | any | List saved targets |
| `POST` | `/api/wake-targets` | operator | Create target |
| `DELETE` | `/api/wake-targets/{id}` | operator | Delete target |
| `POST` | `/api/wake-targets/{id}/wake` | operator | Send magic packet |

Create body:

```json
{"name":"Office PC","mac":"AA:BB:CC:DD:EE:FF","ip":"192.168.1.50","broadcast":"192.168.1.255","port":9}
```

`mac` accepts colon or dash separators and is returned normalized. `broadcast` must be an IPv4 address.

## Enrollment (admin)

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/api/enrollment-tokens` | Issue a one-time token |
| `GET` | `/api/enrollment-tokens` | List tokens (hashes never returned) |
| `DELETE` | `/api/enrollment-tokens/{id}` | Revoke an unused token |

Create body:

```json
{"label":"Linux lab","expires_minutes":30}
```

`expires_minutes` is optional (5–1440). When omitted, `SEXTANT_ENROLLMENT_TTL_MINUTES` (default 30) is used.

Response includes the plaintext token **once**, a bare enroll command, and
OS-specific installer commands:

```json
{
  "id": "enr_123",
  "token": "sextant_enroll_...",
  "label": "Linux lab",
  "expires_at": "2026-11-06T08:30:00Z",
  "install_command": "sextant-agent enroll --server https://ops.example.com --token sextant_enroll_...",
  "install_commands": {
    "linux": "sudo ./deploy/install-linux-agent.sh 'https://ops.example.com' 'sextant_enroll_...' \"$(hostname)\"",
    "windows": ".\\deploy\\install-windows-agent.ps1 -Server 'https://ops.example.com' -Token 'sextant_enroll_...' -Name $env:COMPUTERNAME"
  }
}
```

## Users (admin)

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/users` | List users, active flag, and session count |
| `POST` | `/api/users` | Create local user |
| `PATCH` | `/api/users/{id}` | Change role and/or active state |
| `POST` | `/api/users/{id}/reset-password` | Reset local password and revoke sessions |
| `GET` | `/api/users/{id}/sessions` | List active sessions |
| `POST` | `/api/users/{id}/revoke-sessions` | Revoke all sessions |

Create body:

```json
{"username":"bob","display_name":"Bob","email":"bob@example.com","role":"operator","password":"at least 12 characters"}
```

Update body (at least one field):

```json
{"role": "viewer", "active": true}
```

Roles: `viewer`, `operator`, `admin`. The last **active** admin cannot be demoted or deactivated. You cannot deactivate your own account. Disabling a user revokes every session and increments their session version.

Reset body:

```json
{"new_password": "a new long password"}
```

AD-backed users cannot have a local password reset; change it in the directory.

Revoking all sessions on your own account returns a new CSRF token and user object, and sets a fresh session cookie:

```json
{"revoked": 3, "csrf": "…", "user": {"id": 1, "username": "admin", "role": "admin", "active": true}}
```

Resetting a password returns `{"user_id": 2, "username": "bob"}`. Resetting your own password also returns a fresh `csrf`/`user` and sets a new session cookie.

## Audit (admin)

`GET /api/audit` returns newest-first events with server-side pagination and
filtering:

```text
GET /api/audit?limit=100&offset=0&actor=alice&action=auth.login&q=search&since=2026-01-01T00:00:00Z&until=2026-01-31T23:59:59Z
```

- `limit` — 1–500 (default 100).
- `offset` — zero or greater.
- `actor` — exact match on the actor username.
- `action` — exact match on the action name.
- `q` — case-insensitive substring match across actor, action, target,
  detail, and source IP.
- `since` / `until` — ISO 8601 timestamps (inclusive) on the event time.

Response:

```json
{
  "events": [
    {
      "id": 42,
      "at": "2026-11-06T08:00:00Z",
      "actor": "alice",
      "action": "command.created",
      "target": "agt_123",
      "detail": {"command_id":"cmd_123","kind":"shell","agent":"box"},
      "ip": "10.0.0.5"
    }
  ],
  "total": 1,
  "limit": 100,
  "offset": 0
}
```

`GET /api/export/audit.csv` exports the filtered audit log as CSV
(admin-only) with the same `actor`, `action`, `q`, `since`, and `until`
filters:

```text
GET /api/export/audit.csv?actor=alice&action=auth.login&q=search&since=2026-01-01T00:00:00Z&until=2026-01-31T23:59:59Z
```

Columns: `at,actor,action,target,ip,detail` (detail is the JSON blob).

## Agent endpoints

These paths bypass browser CSRF and use the agent bearer token.

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| `POST` | `/api/agent/enroll` | enrollment token in body | Exchange one-time token for agent credentials |
| `POST` | `/api/agent/{id}/heartbeat` | Bearer | Upload telemetry + Docker summary, fetch queued commands |
| `POST` | `/api/agent/{id}/docker/inventory` | Bearer | Upload a bounded full Docker inventory |
| `GET` | `/api/agent/{id}/docker/deployments/{deployment_id}/bundle` | Bearer | Download the exact Compose revision bundle for a deployment owned by that agent |
| `POST` | `/api/agent/{id}/commands/{command_id}/output` | Bearer | Upload an incremental stdout/stderr chunk |
| `POST` | `/api/agent/{id}/commands/{command_id}/result` | Bearer | Upload the authoritative final command result |

### Enroll

```http
POST /api/agent/enroll
Content-Type: application/json

{
  "enrollment_token": "sextant_enroll_...",
  "hostname": "box-01",
  "name": "box-01",
  "machine_id": "4f3c…",
  "os": "linux",
  "os_version": "Ubuntu 24.04",
  "arch": "x86_64",
  "ip": "192.0.2.10",
  "mac": "AA:BB:CC:DD:EE:FF",
  "agent_version": "0.2.0",
  "profile": "server",
  "tags": ["lab"],
  "watch_services": ["ssh"],
  "notes": ""
}
```

Response (credentials shown once):

```json
{
  "agent_id": "agt_123",
  "agent_token": "sextant_agent_...",
  "reenrolled": false,
  "server_time": "2026-11-06T08:00:00Z",
  "heartbeat_interval": 30,
  "profile": "server",
  "version": "0.2.0"
}
```

If `machine_id` matches an existing agent, the server updates that row, invalidates the old token, preserves command history and admin policy, and returns `reenrolled: true`.

### Heartbeat

```http
POST /api/agent/agt_123/heartbeat
Authorization: Bearer sextant_agent_...
Content-Type: application/json

{
  "hostname": "box-01",
  "machine_id": "4f3c…",
  "os": "linux",
  "os_version": "Ubuntu 24.04",
  "arch": "x86_64",
  "ip": "192.0.2.10",
  "mac": "AA:BB:CC:DD:EE:FF",
  "agent_version": "0.2.0",
  "cpu_pct": 12.5,
  "mem_pct": 38.0,
  "mem_total": 17179869184,
  "mem_used": 6528350208,
  "uptime_seconds": 7200,
  "disks": [
    {"mount":"/","total":107374182400,"used":10737418240,"free":96636764160,"percent":10.0,"fs":"ext4"}
  ],
  "gpus": [
    {"name":"NVIDIA RTX 4090","util_pct":97.0,"mem_used":21474836480,"mem_total":25769803776,"temp_c":71.0}
  ],
  "services": [
    {"name":"ssh.service","display_name":"OpenSSH","status":"running","startup":"enabled","watched":true}
  ],
  "startup": [
    {"name":"nginx.service","command":"systemctl enable nginx.service","source":"systemd","enabled":true}
  ],
  "packages": [
    {"manager":"apt","package":"nginx","version":"1.24.0-1","arch":"amd64","source":""}
  ],
  "package_managers": [
    {"name":"apt","version":"2.7.14"}
  ],
  "package_inventory_hash": "…",
  "package_inventory_full": false,
  "package_inventory_collected_at": "2026-11-10T12:00:00Z",
  "package_inventory_mode": "delta",
  "package_inventory_base_revision": 4,
  "package_inventory_revision": 5,
  "package_inventory_deletes": [["apt", "telnet"]],
  "service_inventory_collected_at": "2026-11-10T12:00:00Z",
  "docker": {
    "available": true,
    "reason": "",
    "engine_version": "27.5.1",
    "api_version": "1.47",
    "compose_version": "2.32.4",
    "compose_available": true,
    "rootless": false,
    "storage_driver": "overlay2",
    "cgroup_driver": "systemd",
    "docker_root_dir": "/var/lib/docker",
    "counts": {"containers": 4, "running": 3, "stopped": 1, "unhealthy": 0, "images": 5, "volumes": 2, "networks": 3},
    "inventory_hash": "…",
    "inventory_revision": 7,
    "collected_at": "2026-11-10T12:00:00Z"
  },
  "extra": {
    "cpu_model":"…",
    "kernel":"6.8",
    "gpu_source":"nvidia-smi",
    "gpu_processes":[{"pid":4242,"name":"python3","mem_used":8589934592}]
  }
}
```

Response:

```json
{
  "server_time": "2026-11-06T08:00:05Z",
  "offline_after_seconds": 90,
  "policy": {
    "allow_shell": true,
    "allow_power": false,
    "allow_service": true,
    "allow_packages": false,
    "allow_docker": false,
    "allow_docker_exec": false,
    "allow_docker_compose": false,
    "allow_docker_prune": false,
    "watch_services": ["sshd", "nginx"]
  },
  "profile": {
    "id": "prof_server",
    "slug": "server",
    "revision": 3,
    "heartbeat_seconds": 30,
    "modules": {"telemetry": true, "services": true, "packages": true, "docker": false},
    "collection": {
      "service_inventory_seconds": 3600,
      "package_inventory_seconds": 21600,
      "package_full_seconds": 604800,
      "docker_inventory_seconds": 300
    },
    "actions": {"allow_shell": true, "allow_power": true, "allow_service": true, "allow_packages": true, "allow_docker": false, "allow_docker_exec": false, "allow_docker_compose": false, "allow_docker_prune": false}
  },
  "request_package_inventory": "",
  "package_inventory_revision": 5,
  "request_docker_inventory": "",
  "agent_update": {
    "available": true,
    "current_version": "0.2.0",
    "version": "0.3.0",
    "sha256": "…",
    "size": 123456,
    "download_url": "/api/agent/agt_123/store/releases/rel_123/download"
  },
  "commands": [
    {"id":"cmd_123","kind":"shell","args":{"shell":"bash","command":"uptime","timeout":60},"created_at":"2026-11-06T08:00:00Z"}
  ]
}
```

The agent applies `policy` before executing any commands in that heartbeat. Local config remains a hard ceiling.

The server marks returned commands `dispatched` before sending. An agent that crashes after receiving but before reporting leaves the command `dispatched`; create a new command or inspect history. There is no automatic redelivery.

### Docker inventory upload

```http
POST /api/agent/agt_123/docker/inventory
Authorization: Bearer sextant_agent_...
Content-Type: application/json

{
  "summary": {"available": true, "engine_version": "27.5.1", "compose_available": true, "...": "..."},
  "containers": [{"id": "a1b2…", "name": "web-1", "image": "nginx:latest", "state": "running", "...": "..."}],
  "images": [{"id": "sha256:…", "repo_tags": ["nginx:latest"], "size": 187000000, "dangling": false}],
  "volumes": [{"name": "web_data", "driver": "local", "scope": "local", "in_use": false}],
  "networks": [{"id": "c3d4…", "name": "web_default", "driver": "bridge", "scope": "local"}],
  "collected_at": "2026-11-11T12:00:00Z",
  "hash": "…64 hex…",
  "revision": 7
}
```

The payload is strict: unknown fields, row caps (1000 containers, 2000 images,
1000 volumes, 500 networks), an oversized body, a hash/summary mismatch, a
non-Linux agent, or a Docker-disabled profile/policy returns `4xx`. The server
replaces the host's cached inventory atomically and recomputes counts from the
rows. Container environment variables are never part of the payload.

### Command output chunk

```http
POST /api/agent/agt_123/commands/cmd_123/output
Authorization: Bearer sextant_agent_...
Content-Type: application/json

{"stream":"stdout","seq":1,"text":"line one\n"}
```

The command must belong to the authenticated agent (`404` otherwise), must be
`dispatched` or `running` (`409` for `queued` or terminal states), and `seq`
must increase strictly within each stream. Re-posting the same
`(command_id, stream, seq)` and text is idempotent; using the same sequence with
different text returns `409`. A chunk is limited to 64 KiB and the per-command
stored total (stdout + stderr) is capped by `SEXTANT_COMMAND_OUTPUT_LIMIT`
(200,000 characters by default, `413` when exceeded). Output chunks leave the
command status unchanged; the final result sets the terminal state.

The agent batches/throttles chunks (about 150 ms or 16 KiB) on a background
thread. Chunk uploads are best-effort and never block the final result upload;
the result below remains authoritative.

### Command result

```http
POST /api/agent/agt_123/commands/cmd_123/result
Authorization: Bearer sextant_agent_...
Content-Type: application/json

{"status":"succeeded","exit_code":0,"stdout":"...","stderr":"","error":""}
```

`status` is `succeeded` or `failed`. The server force-fails a “succeeded” result with a non-zero exit code. Output is truncated to `SEXTANT_COMMAND_OUTPUT_LIMIT` (200,000 chars). Re-posting a terminal command returns the stored result with `"idempotent": true`. The final result is stored on the command row; streamed chunks are supplemental and are pruned with the command retention window.

## Status codes

| Code | Meaning |
| --- | --- |
| `200` | Success |
| `204` | Deleted/logged out, no body |
| `400` | Validation or business rule failure |
| `401` | Missing/expired session, bad login, bad agent/enrollment token |
| `403` | Role or CSRF failure |
| `404` | Unknown agent/command/target/user/saved view (or a view owned by another user) |
| `409` | Duplicate username or saved-view name, result/output for an undispatched or finished command, output sequence conflict, queue full, offline-policy rejection, cancel after dispatch, revoking an already-used enrollment token |
| `413` | Body over `SEXTANT_MAX_BODY_BYTES`, output chunk over 64 KiB, or per-command output over `SEXTANT_COMMAND_OUTPUT_LIMIT` |
| `422` | Pydantic shape/field validation |
| `429` | Login or discovery scan rate limit |
| `502` | Wake packet send failure |
| `503` | LDAP directory unavailable |

Errors are `{"detail":"..."}` (FastAPI validation errors use its standard list shape).
