# MCP — AI control and AI-assisted tests

Sextant embeds an [MCP](https://modelcontextprotocol.io) server (via the official
Python SDK) so AI assistants can drive the fleet control surface — inspect the
fleet, dispatch commands, manage agent update rollouts, and run the repo test
suite — with the same auth, TLS, and audit trail a human operator has.

The embedded server is **opt-in**: it is not part of the default install. The
production install stays lean; the MCP server is built only when the SDK is
present and the dashboard toggle is on.

## What is available to an AI

| Tool | Access | What it does |
| --- | --- | --- |
| `inspect_fleet` | any signed-in user | Dashboard snapshot: counts, agent states, recent activity |
| `inspect_agent` | any signed-in user | Detailed status and recent commands for one agent |
| `inspect_agent_events` | any signed-in user | The agent's event log (online/offline, version, alert transitions) |
| `inspect_notifications` | admin | Notification service status and recent delivery log |
| `inspect_docker` | any signed-in user | Docker host inventory, or one host's detail |
| `inspect_discovery` | any signed-in user | Discovery summary and devices (filtered) |
| `dispatch_command` | operator | Queue any command kind the REST API allows — `shell`, `power`, `service`, `refresh`, `docker`, `discovery`, `package`, `managed_configs` (admin-only `domain`). Returns immediately with the queued row |
| `get_command` | any signed-in user | One command's status and bounded stdout/stderr tails (default 8 KB each, `tail_chars` up to 64 KB). Poll until terminal |
| `list_commands` | any signed-in user | Command history, fleet-wide or per agent, filtered by status or free text |
| `cancel_command` | operator | Cancel a command that is still queued |
| `retry_command` | operator | Re-queue a failed or cancelled command with its original arguments |
| `dispatch_wol` | operator | Wake-on-LAN packet to an agent (broadcast, port 9, 3 packets by default) |
| `list_rollouts` | any signed-in user | All agent update rollouts (newest first) |
| `inspect_rollout` | any signed-in user | One rollout with per-agent progress and a pending/directed/succeeded/failed summary |
| `list_update_profiles` | any signed-in user | Agent profiles with counts, target version, and most-deployed version |
| `create_rollout` | admin | Create an update rollout for a profile (auto-stages the target wheel from the feed; duplicate active/paused rollouts are rejected) |
| `set_rollout_status` | admin | Pause (`paused`) or resume (`active`) a rollout; resuming directs the next batch immediately |
| `retry_rollout` | admin | Reset failed agents to pending and re-advance the rollout |
| `delete_rollout` | admin | Delete a rollout and its per-agent rows |
| `server_update_status` | admin | Control-server update status: installed version, latest feed release, and whether an update or rollback can be applied |
| `server_update_apply` | admin | Self-update the control server to the latest feed release (stages, publishes the matching agent wheel, switches `current`, requests a restart — the session drops briefly) |
| `server_update_rollback` | admin | Switch the control server back to the previous recorded release and request a restart |
| `import_agent_releases` | admin | Download agent wheels from the update feed into the local package store (optionally prune to deployed/rollout/keep versions) |
| `tests_run_suite` | operator | Run pytest (and the jsdom dashboard smoke test when reachable) inside the configured dev checkout |

Server policy, agent local ceilings, and per-kind gates still apply: a command
dispatched through MCP is subject to the same profile rules, local `allow_*`
flags, and admin checks as one sent from the dashboard. `domain` commands
require administrator access; the rest require operator access. Every tool call
is audited with the calling user and argument summary, and every call re-verifies
the user's role before it dispatches.

There is deliberately **no blocking wait tool**: agents dispatch, then poll
`get_command` until the status is terminal.

## Recommended agent workflow

1. `inspect_agent` — check the agent's state. If it is offline, `dispatch_wol`
   and re-check after a few seconds (the agent registers on its next heartbeat).
2. `dispatch_command` — queue the work; it returns immediately with
   `status: "queued"` and a command id.
3. `get_command` — poll until the status is `succeeded`, `failed`, or
   `cancelled`. The agent picks commands up on its next heartbeat (typically
   within a minute); queued commands expire after the configured TTL.
4. `cancel_command` — stop a command that is still queued if the plan changes.
   `retry_command` re-queues a failed or cancelled command.

Rollout workflow: `list_update_profiles` → `create_rollout` →
`inspect_rollout` to watch batches → `set_rollout_status` to pause/resume →
`retry_rollout` after fixing a failed agent → `delete_rollout` when done.

Control-server release workflow: `server_update_status` to see the installed and
latest versions → `import_agent_releases` to stage agent wheels from the feed →
`server_update_apply` to self-update the server (it publishes the matching agent
wheel to the store and restarts, dropping the session briefly) →
`server_update_rollback` to return to the previous release if needed. Use
`create_rollout` to push the new agent version to the fleet afterwards.

## Enable / disable

| Source | Effect |
| --- | --- |
| `pip install sextant[mcp]` | lets the SDK be imported |
| Dashboard: **Settings → MCP** → *Enable the embedded MCP server* | gates the surface; safe toggling is audited |
| `SEXTANT_MCP_ENABLED` | `0`/`false`/`off`/`no` shuts the surface off entirely, even if the dashboard has it on. Any other truthy string enables it (subject to the dashboard toggle) |

Without the SDK, the dashboard shows the toggle set to Off and the `/mcp`
surface returns `503` — nothing else is affected.

## Authentication and tokens

AI clients authenticate with a **lifetime-bounded bearer token** minted at the
handoff page, not with a dashboard login session.

1. Open `/mcp/auth` in a browser and sign in (the normal Sextant login).
2. The page shows a consent notice and a one-click **"Generate bearer token"**
   button (CSRF-protected, same auth contract as the dashboard).
3. A token is issued for that user, valid for `SEXTANT_MCP_TOKEN_TTL_MINUTES`
   (default 24 hours; cap 7 days; minimum 1 minute).
4. Paste the token into the client's Authorization header and point the client
   at `https://<your-server>/mcp/`.

The token is an HMAC-SHA256-signed payload with the user id (`sub`), an
expiry, and a `jti`. Tokens are verified for every tool call and re-checked
against the current dashboard role on every call. An expired, tampered, or
foreign token is rejected with a `401` whose body says the token is invalid or
expired and points at `/mcp/auth` — mint a new one there and restart the client
with it; there is no refresh flow.

`SEXTANT_MCP_TOKEN_TTL_MINUTES` overrides the lifetime (bounded to at least 1
minute and at most 7 days). The token is the only credential issued — no
refresh token, no long-lived API key. Longer TTLs trade convenience for
security: a leaked token grants MCP access until it expires, so prefer the
shortest TTL that covers your working sessions, and revoke by rotating the
server secret or disabling MCP if one leaks.

## `SEXTANT_MCP_TEST_CHECKOUT`

`tests_run_suite` runs inside a checkout that has a full dev environment
(`.venv/bin/python`, `tests/`). Point the env var at that checkout:

```bash
export SEXTANT_MCP_TEST_CHECKOUT=/home/you/src/sextant
```

The checkout must contain the `sextant_control` package, `tests/`, and its own
`.venv`. The tool runs `pytest -q tests/` there, plus `ui-tests/ui-smoke.js`
(via node) if the checkout has `ui-tests/node_modules/jsdom`. Results are
bounded and reported as `{available, exit_code, output_tail, ...}`.

## Environment

| Variable | Default | Purpose |
| --- | --- | --- |
| `SEXTANT_MCP_ENABLED` | unset (follows dashboard toggle) | `0`/`false`/`off`/`no` shuts the surface off, dashboard setting ignored |
| `SEXTANT_MCP_TOKEN_TTL_MINUTES` | `1440` | Bearer token lifetime (capped at 10080 = 7 days) |
| `SEXTANT_MCP_TEST_CHECKOUT` | unset | Repo checkout used by `tests_run_suite` |

## Security considerations

- The MCP sub-app is mounted inside the same FastAPI app — same TLS termination,
  same host allowlist, same session handling; it is **not** a separate port.
- The sub-app is Streamable HTTP with DNS rebinding protection disabled
  (because the console is behind existing auth/TLS termination) and the path
  scoped `/`-mounted at `/mcp`. All calls are behind the normal same-origin
  auth contract.
- Every tool call re-verifies the bearer token, re-checks the dashboard RBAC
  with the current user, and writes an audit row — token validity is
  re-checked on every tool call, not just at session establishment.
- Mutating tools are gated by role the same way the REST API is: `power`,
  `shell`, `service`, `docker`, and the rollout mutators require operator or
  admin access; `domain` commands are admin-only.
- AI clients are optional. Production installs can omit the `mcp` extra
  entirely; every other Sextant feature is unaffected.