# Managed Configs v1

Managed Configs is the server-side "config deployment" surface: text-based files,
stored on the server, forced to stay identical to the server's copy by the agent.
It is the generalization of the OpenCode live-intel plugin rollout (removed):
the mechanism is reusable for any text-based file — plugins, service definitions,
cron files, config fragments, etc. — not just OpenCode.

This is v1. It is intentionally small and explicit rather than a full idempotent
configuration-management framework. Out of scope (v2): history/rollback, multi-file
groups with ordering, conditional/templated content, Windows support, remote-sync
cadence (sync is operator-triggered), and the Store-pipeline/artifact-publish flow.

## What it does

- Server keeps one text file per managed config (`content`, cap 256 KiB), with a
  SHA-256 hash, a size, a target path, a target user, a mode, and a scope.
- The admin/operator syncs a config (or all configs); the server queues one
  command per applicable agent.
- On the agent, the command fetches the file content over the authenticated
  channel (same bearer-token helper as the Store release download), verifies its
  SHA-256 and size, then applies it atomically (staged temp file, then rename —
  never a half-written file).
- The agent reports per-config outcomes; the server records them and computes
  drift per device.

## Mode semantics (the value of each config's `mode`)

| mode | agent behavior |
|---|---|
| `block` | **Force the file to match the server copy.** If the file is missing or its hash differs from the server's expected hash, the agent atomically writes the server's content, replacing whatever is there (0600, owned by the target user). If the file matches, the agent does nothing. This is the "keep this file in sync — block local edits" behavior. |
| `existence` | **Create the file if it is missing.** If the file exists, the agent does nothing (no hash check on existing files, so local edits to an existing file are left alone). Missing → the agent writes the server's content atomically (0600, owned by the target user). |
| `removal` | **Remove the file.** If the file exists, the agent deletes it. If it is already gone, it is a no-op. |

These are the three composable options the user asked for (block / exist / remove).
They are mutually exclusive per config — never mixed. Three independent configs
can still achieve block + existence + removal in the same machine, one per file.

## Targeting

Each config is scoped like a package rule with three scopes:

| scope | meaning |
|---|---|
| `all` | every enrolled agent (`agents.profile_id` is ignored) |
| `profile` | agents whose `profile_id` matches the configured profile |
| `devices` | exactly the agents in the configured device list |

All three are per-device-targeted in the end; the scope is the selector.

## Hash and identity

- `content` bytes are hashed at create/update time: `sha256` (lowercase hex) and
  `size` (bytes) are stored in the row and used for every later comparison,
  including the agent-side verification before any write.
- `path` is relative to `$HOME` (never absolute, no symlinks, Unix-style,
  at most 8 components, no `..`) — the same restrictions as Compose Files.
- `target_user` is the OS user the file must be owned by and `run` under —
  like the Compose Files `COMPOSE_FILES.md` convention, default `dadisc01`,
  always settable per config.
- `mode` must be one of `block`, `existence`, `removal`.

## Sync flow

1. `POST /api/agents/{agent_id}/managed-configs/sync` (operator) — queues the
   command for one agent. Body: `{"slugs": ["optional", "filter"]}`, optional.
2. `POST /api/managed-configs/sync` (operator) — queues sync for all agents that
   the given act applies to. Body: `{"slugs": [...]}` (optional, all configs).
3. The server computes the applicable agent set, queues one
   `managed_configs` command per agent with the metadata (slug, path, mode,
   target_user, sha256, size). Content is never queued — the agent fetches it.
4. The agent derives per-config results locally:
   - `block`: `missing` → write, `differs` → write, `matches` → no-op.
   - `existence`: `missing` → write, `exists` → no-op.
   - `removal`: `exists` → delete, `absent` → no-op.
   - Errors (fetch failure, hash mismatch, IO failure, not approved) → `failed`.
5. The agent posts the result (`stdout` carries the per-config JSON array).
   The server records each outcome into `managed_config_state` keyed by
   `(agent_id, slug)` and reports drift in the API.

## Atomic write

The agent writes to a temp file in the same directory (`<dir>/.sextant-<uuid>.tmp`,
mode 0600), fsyncs it, then `os.rename()`s over the target. This means readers
never see a half-written file, and the write is atomic on the same filesystem.
Parent directories are created as needed (the target user must have write access
to the parent path, e.g. `$HOME/.config/...`).

Removal is an `os.unlink`, not a delete-subtree — parent directories are left
alone.

## Failure semantics

- Verification/fetch failure: the agent reports the whole config as `failed`
  (and does NOT write anything).
- `block`/`existence` write failure: the config is reported failed; the file is
  left untouched (an existing mismatch is not destroyed).
- `removal` failure: reported failed; file left untouched.
- The agent continues to the next config even if one fails — partial success is
  reported so the operator sees the exact state, rather than one bad config hiding
  the rest.

## Linux-first

v1 implements the Linux path. Windows v1 is out of scope. The existing Compose
Files stack and Custom Packages engine are already Linux-first-in-practice;
Managed Configs inherits that. The context manager experience is the same on
both platforms once the code path is extended.

## Consistency with the rest of the server

- Permission gating mirrors the Custom Packages flow: admins configure the
  desired state (`POST/PUT/DELETE /api/managed-configs`), operators trigger syncs.
- Sync is NOT automatic — queuing happens on operator intent, like the packages
  sync filter. A configurable cadence is deliberately out of the loop.
- Sync is never silent: any 422/403/500 surfaces immediately and audit-records
  `managed_configs.sync`.
- Nothing here disables `opencode.jsonc` or touches OpenCode. The OpenCode
  live-intel plugin rollout is removed; this doc describes the generic surface.

## Non-goals (v1 explicit)

- No history, rollback, or time-series of what a config did.
- No multi-config atomic transactions (configs are applied in order).
- No Store/artifact publish pipeline for configs — they are native server-side
  rows, not a Store release.
- No manual override button.
- No signed config content, signed hashes, or attestable provenance.
- No automatic-reconciled cadence (it is fully operator-triggered).

## API surface (v1)

Admin:
- `GET /api/managed-configs` — list configs (with per-agent drift attached when
  `?agent_id=` is supplied).
- `GET /api/managed-configs/{slug}` — single config detail (includes content).
- `POST /api/managed-configs` — create a config.
- `PUT /api/managed-configs/{slug}` — full/partial update (the slug is read-only
  after creation).
- `DELETE /api/managed-configs/{slug}` — delete a config.

Operator:
- `POST /api/managed-configs/sync` — body `{"slugs": ["..."]}` or omitted to
  apply to every enabled config; queues one command per applicable agent.
- `POST /api/agents/{agent_id}/managed-configs/sync` — sync one agent (optional
  `{"slugs": ["..."]}`).

Agent-side (bearer, no admin):
- `GET /api/agent/{agent_id}/managed-configs/{slug}/content` — returns
  `{"slug":..., "sha256":..., "size":..., "content":"..."}` for the given
  agent's applicable config, or 404 (not applicable — the agent must be a
  member of the config's scope, otherwise it gets the same 404). Content is never
  queued in a command payload.

## Drift chips

In the API (`GET /api/managed-configs?agent_id=...`) and the UI, each config row
carries a per-agent `state` string — `converged`, `failed` — or no state at all
(never applied). A per-agent drift summary pill per row is computed by the UI from
the `managed_config_state` rows; `converged` means the agent reported the target
file was written/created/removed/already-correct, `failed` means the result
reported a failure, and `—` means no record yet.
