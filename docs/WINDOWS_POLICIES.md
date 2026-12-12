# Windows Policies v1

**Status:** Proposed. Not implemented.

Windows Policies is the first shippable slice of typed Windows machine policy —
a small, code-defined catalog of known Windows settings that an admin enables
per fleet scope and that agents converge to continuously. It is the subset of
[Domain management](DOMAIN_MANAGEMENT.md) phase D3 that works **today**, on
workgroup machines, without directory inventory, GPO tooling, or approvals.
The full D3 engine (precedence, directory-group targeting, dangerous-action
workflows, GPO conflict handling) remains planned there; this document is what
ships first.

Related: [Domain management plan](DOMAIN_MANAGEMENT.md) (D3),
[Samba AD setup](SAMBA_AD.md), [Agent domain join](DOMAIN_JOIN.md),
[Managed Configs](MANAGED_CONFIGS.md) (the mechanism this mirrors),
[Agents](AGENTS.md), [Roadmap](ROADMAP.md).

---

## 1. Why

UAC token filtering blocks remote administration of workgroup Windows machines.
By default (`LocalAccountTokenFilterPolicy = 0`), a **local** admin account that
authenticates over the network receives a filtered standard-user token:
`ADMIN$`, `C$`, the Service Control Manager, WMI, and scheduled-task remoting
all deny. Domain accounts are not filtered, but the fleet is not domain-joined
yet, and even after the join, workgroup-local recovery and lab machines still
need this setting.

This exact gap blocked remote recovery of a stuck workstation agent: every
remote admin path (services, WMI, `schtasks` over RPC) was denied by token
filtering even though the credentials authenticated.

Sextant needs a small, safe, audited way to converge a **known** set of machine
settings — not a generic registry writer, and not a second GPO.

## 2. Decisions (locked)

| Question | Decision |
|---|---|
| Domain path | **Domain-aware deploy.** The agent reports domain membership; assignments can target `any`, `workgroup`, or `domain_joined`. GPO ownership is reported, not enforced, in v1. |
| Catalog | **Admin-shares only for v1**, with a catalog mechanism built so more entries append cleanly. Catalog entries are code-defined, never user input. |
| Primitive | **Registry values** — hive, key, value name, type, data. No services, tasks, or groups in v1. |
| Deployment | **Mirror Managed Configs**: scope `all`/`profile`/`devices`, per-agent state, one command kind, one `allow_*` gate. |
| Enforcement | **Continuous reconcile**: the agent checks assigned values on the inventory cadence, self-heals drift, and reports state. |

## 3. The `admin_shares` policy

| Field | Value |
|---|---|
| Slug | `admin_shares` |
| Hive / key | `HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System` |
| Value name | `LocalAccountTokenFilterPolicy` |
| Type / data | `REG_DWORD` = `1` (enabled) |
| Disabled state | value **absent** (the Windows default — reconcile deletes it) |
| Reboot required | no (new connections pick it up immediately) |

**Effect:** local admin accounts get a full token over the network, so
`ADMIN$`/`C$` file access, service control, WMI, and remote task scheduling
work with local admin credentials.

**Risk, stated plainly:** this widens the remote-administration surface for
local accounts — that is the point, and it is why the policy is code-defined,
admin-assigned, audited, and gated by both local config and server policy. It
does not create accounts, change passwords, or open firewall ports.

## 4. Catalog and safety rules

The catalog is a module-level definition in code (`sextant_control/windows_policies.py`),
validated at import time. v1 contains exactly one entry (`admin_shares`).

Schema per entry:

```python
{
  "slug": "admin_shares",
  "title": "Admin shares (local-account token filtering)",
  "description": "...",
  "hive": "HKLM",
  "key": r"SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System",
  "value_name": "LocalAccountTokenFilterPolicy",
  "reg_type": "REG_DWORD",
  "enabled_data": 1,
  "disabled_data": None,   # None => value absent is the desired disabled state
  "reboot_required": False,
}
```

Hard rules enforced by the catalog loader (mirroring
[Domain management §9](DOMAIN_MANAGEMENT.md#9-policy-model)):

- `HKLM` only. No user hives — user policy is GPO-only in the domain plan.
- Every entry is validated against the dangerous-prefix denylist
  (`Winlogon`, `Image File Execution Options`, `SYSTEM\CurrentControlSet\Services`,
  `Run`, `RunOnce`, `SECURITY`, `SAM`, `Control\Lsa`). A catalog entry that hits
  the denylist fails at import — a future entry can never silently become a
  persistence or code-execution vector.
- `REG_DWORD`, `REG_QWORD`, `REG_SZ`, `REG_EXPAND_SZ`, `REG_MULTI_SZ` only.
- Adding an entry is a deliberate code change: review, CHANGELOG, tests.
  There is no user-facing registry editor in v1.

## 5. Data model (migration v18)

```sql
CREATE TABLE windows_policy_assignments (
    slug             TEXT PRIMARY KEY,
    enabled          INTEGER NOT NULL DEFAULT 0,
    scope            TEXT NOT NULL DEFAULT 'devices',   -- all | profile | devices
    scope_profile_id TEXT NOT NULL DEFAULT '',
    scope_devices    TEXT NOT NULL DEFAULT '[]',        -- JSON array of agent ids
    target           TEXT NOT NULL DEFAULT 'any',       -- any | workgroup | domain_joined
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE TABLE windows_policy_state (
    agent_id        TEXT NOT NULL,
    slug            TEXT NOT NULL,
    state           TEXT NOT NULL,            -- converged | drift | failed
    detail          TEXT NOT NULL DEFAULT '{}',  -- JSON: current value, last error, applied_at
    reboot_required INTEGER NOT NULL DEFAULT 0,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (agent_id, slug)
);
```

One assignment per catalog slug (like one managed config per slug). Assignment
rows are the only mutable state; catalog contents live in code.

## 6. Command protocol

New command kind: `windows_policies`.

- **Server → agent** (queued by sync): the full spec travels in the command —
  values are tiny, so unlike Managed Configs there is no content-fetch
  endpoint. Payload:

  ```json
  {
    "policies": [
      {
        "slug": "admin_shares",
        "desired": "enabled",
        "hive": "HKLM",
        "key": "SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Policies\\System",
        "value_name": "LocalAccountTokenFilterPolicy",
        "reg_type": "REG_DWORD",
        "data": 1,
        "reboot_required": false
      }
    ]
  }
  ```

- **Agent execution** (Windows, SYSTEM):
  - local gate `allow_windows_policies` — false rejects the command;
  - for each policy: read the current value; if it already matches desired →
    `converged` (no-op); if not → write (or delete when `disabled_data` is
    `None` and desired is `disabled`), journal the previous value into the
    result detail, report `converged` with before/after;
  - any read/write failure → `failed` with the reason; continue with the next
    policy so partial results are visible;
  - `reboot_required` policies report `reboot_required: true` in the result;
    v1 never reboots automatically (use the normal power action);
  - **Linux agents report `unsupported_os`** (same pattern as discovery).

- **Result recording:** the server records per-policy outcomes into
  `windows_policy_state` (keyed by `agent_id` + `slug`), exactly like
  `managed_config_state`.

## 7. Continuous reconcile

- On the profile's inventory cadence (and on `refresh`), the agent reads every
  **assigned** policy's current value and includes a compact
  `windows_policies` status block in the heartbeat — sent only when it changes
  or when the server asks (same rule the domain plan uses for policy reports,
  to keep heartbeats small).
- Drift detection: value differs from desired → state becomes `drift` and the
  agent **self-heals on the next command cycle** (re-apply, report the
  transition). Re-apply is bounded to one attempt per inventory cycle so a
  failing write does not spin.
- Unassigned/disabled policies: when an assignment is deleted or disabled, the
  next sync queues a `disabled` desired state; the agent deletes the value
  (restoring the Windows default) and reports `converged`.
- Sync remains operator-triggered for immediate/forced application (scope
  changes, first deploy, post-recovery); reconcile is the ongoing guarantee.

## 8. Domain awareness

- **Collector change:** the Windows fast/inventory collector reports
  `part_of_domain` (bool) and `domain_name` (string) from
  `Win32_ComputerSystem`, cached on the inventory cadence. The server stores
  both on the agent row.
- **Assignment targeting:** `target` filters the applicable agent set at
  queue time — `any` (default), `workgroup` (only agents with
  `part_of_domain = false`), or `domain_joined`. Agents whose membership does
  not match are skipped, not failed.
- **UI:** domain-joined badge on the machine list/drawer; the Policies page
  shows per-agent state split by membership.
- **GPO note (report-only in v1):** on a domain-joined machine, a domain GPO
  that manages the same value wins at the next `gpupdate`, and Sextant's
  reconcile will fight it. v1 documents this and recommends the split:
  **GPO owns the domain baseline; Sextant policies cover workgroup and local
  needs.** Conflict detection/refusal (the `override_gpo` workflow) is D3/D5
  territory, not v1.
- **Why it still matters after the join:** domain accounts bypass token
  filtering, so `admin_shares` is mainly for workgroup machines, pre-join
  recovery, and lab hosts — which is exactly the current fleet state.

## 9. Gating (three layers, like every action)

1. **Agent local:** `allow_windows_policies: bool = True` in `AgentConfig`
   (default true, mirroring `allow_managed_configs`). Local denial is never
   overridden by the server.
2. **Profile/server policy:** add `"windows_policies": "allow_windows_policies"`
   to the command-kind policy map in `server.py`; the profile must carry the
   `allow_windows_policies` action (seeded true for `workstation` and `server`
   profiles in migration v18, editable per profile). Queueing raises 409 when
   either layer denies.
3. **OS:** the server refuses to queue `windows_policies` for non-Windows
   agents (409), mirroring the Docker OS check. The agent double-checks.

## 10. API surface

Admin:

- `GET /api/windows-policies` — catalog + assignments, with per-agent state
  attached when `?agent_id=` is supplied.
- `PUT /api/windows-policies/{slug}` — create/update the assignment
  (`enabled`, `scope`, `scope_profile_id`, `scope_devices`, `target`).
- `DELETE /api/windows-policies/{slug}` — disable and remove the assignment.

Operator:

- `POST /api/windows-policies/sync` — queue the effective set for every
  applicable agent (optional `{"slugs": [...]}`).
- `POST /api/agents/{agent_id}/windows-policies/sync` — queue for one agent.

Agent (bearer): state flows through the heartbeat block and command results;
no content endpoint is needed.

Every mutation audits (`windows_policies.created/updated/deleted/sync_queued`),
mirroring the managed-configs audit actions.

## 11. UI

- **Windows Policies page** (after Managed Configs): one row per catalog entry
  — slug, title, description, enabled toggle, scope selector, `target`
  filter, and a per-agent state chip (`converged` / `drift` / `failed` / `—`)
  computed from `windows_policy_state`. Sync button per row and fleet-wide.
- **Machine drawer:** domain-joined badge; a Policies section listing the
  agent's assigned policies, current value, state, and last error.
- The page also answers "list all policies": the catalog plus every
  assignment's scope and per-agent convergence is visible in one place.

## 12. Phases

| Phase | Deliverable |
|---|---|
| P1 | Catalog + denylist validation, assignments/state schema (v18), gating, command kind, agent apply via `winreg`, sync endpoints + result recording, tests. |
| P2 | Domain-membership collector field, `target` filter, drawer badge. |
| P3 | Continuous reconcile (inventory status block, self-heal, drift transitions), Policies page, UI smoke tests. |

P1+P2 can ship as 0.8.32; P3 as 0.8.33 — or together, decided at implementation
time. Either way the release workflow (version bump, CHANGELOG, wheel build,
tag, GitHub release) applies per build.

## 13. Testing

- Unit: catalog loader rejects denylist hits and unknown hives/types;
  assignment validation (scope combinations, target values); scope/target
  resolution against agent rows; state transitions.
- Agent: fake-`winreg` apply/read/delete, desired-disabled deletes the value,
  local gate rejects, Linux reports `unsupported_os`, reboot_required passes
  through.
- Server: 409s from local/profile/OS gates, queueing computes the right agent
  set, result recording writes state, reconcile status block changes propagate.
- UI: page render, toggle/scope flow, state chips (ui-smoke + Playwright as
  with other pages).

## 14. Acceptance criteria

- Admin enables `admin_shares` scoped to `devices` = one workstation: the agent
  converges the value, state shows `converged`, audit records the assignment
  and sync.
- Manual drift (value deleted locally) is detected and self-healed on the next
  cycle; the transition is visible in state.
- Disabling the assignment queues a `disabled` desired state; the agent deletes
  the value, restoring UAC filtering; state shows `converged`.
- `allow_windows_policies = false` in agent config rejects the command; the
  server cannot re-enable it.
- Non-Windows agents get 409 at queue time and never see the command.
- A domain-joined agent shows the badge; `target = workgroup` assignments skip
  it.
- A catalog entry targeting a denylisted key fails at import (test).
- Every step is audited; no secret or raw registry dump leaves the agent beyond
  the bounded per-policy detail.

## 15. Non-goals (v1 explicit)

- No user-defined or arbitrary registry policies — catalog only.
- No `HKCU`/user policy (GPO-only per the domain plan).
- No GPO conflict enforcement — report and document only.
- No service/scheduled-task/local-group policy kinds (D3 adds typed kinds).
- No automatic reboot for `reboot_required` policies.
- No directory-group/OU targeting (needs D1 inventory; assignments can adopt
  it later without rework — scope rows already key on slug).
- No Windows domain login policy — the existing domain login policy stays
  Linux-only ([DOMAIN_JOIN.md](DOMAIN_JOIN.md#domain-login-policy)).

## 16. Relationship to the domain plan

This is D3 shipped early and smaller: same registry primitive, same safety
rules, same agent-protocol shape — minus precedence, approvals, canary rings,
directory targeting, and GPO tooling. When D1 (directory inventory) lands,
assignment targeting can grow directory-group/OU scopes; when D5 (GPO bridge)
lands, the GPO-conflict rule moves from "documented" to "enforced".

The immediate operational context: the next work item after this feature is
**fully configuring the domain** (Samba AD DC per [SAMBA_AD.md](SAMBA_AD.md),
then joining Windows clients via
[DOMAIN_JOIN.md](DOMAIN_JOIN.md)). `admin_shares` covers the workgroup gap
until the join is done; after the join, domain accounts handle remote admin and
this policy mainly serves workgroup/lab hosts.
