# MCP — AI control and AI-assisted tests

Sextant embeds an [MCP](https://modelcontextprotocol.io) server (via the official
Python SDK) so AI assistants can drive the fleet control surface — inspect the
fleet, dispatch non-destructive commands, and run the repo test suite — with the
same auth, TLS, and audit trail a human operator has.

The embedded server is **opt-in**: it is not part of the default install. The
production install stays lean; the MCP server is built only when the SDK is
present and the dashboard toggle is on.

## What is available to an AI

| Tool | Access | What it does |
| --- | --- | --- |
| `inspect_fleet` | any signed-in user | Dashboard snapshot: counts, agent states, recent activity |
| `inspect_agent` | any signed-in user | Detailed status and recent commands for one agent |
| `inspect_notifications` | admin | Notification service status and recent delivery log |
| `inspect_docker` | any signed-in user | Docker host inventory, or one host's detail |
| `inspect_discovery` | any signed-in user | Discovery summary and devices (filtered) |
| `dispatch_command` | operator | Dispatch a safe (non-destructive) command — `refresh` or `service` (`always`/`never` policy applies) |
| `dispatch_wol` | operator | Wake-on-LAN packet to an agent (broadcast, port 9, 3 packets by default) |
| `tests_run_suite` | operator | Run pytest (and the jsdom dashboard smoke test when reachable) inside the configured dev checkout |

Destructive actions — shell, power, reboot/shutdown, package sync, Docker
clone/remove, managed configs, updates, enrollment, user management, login
flows — are **not** exposed. Each tool is audited with the calling user and
argument summary; every call re-verifies the user's role before it dispatches.

## Enable / disable

| Source | Effect |
| --- | --- |
| `pip install sextant[mcp]` | lets the SDK be imported |
| Dashboard: **Settings → MCP** → *Enable the embedded MCP server** | gates the surface; safe toggling is audited |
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
   (default 60 minutes; persistent minimum 1 minute).
4. Paste the token into the client's Authorization header and point the client
   at `https://<your-server>/mcp/`.

The token is an HMAC-SHA256-signed payload with the user id (`sub`), an
expiry, and a `jti`. Tokens are verified for every tool call and re-checked
against the current dashboard role on every call. The token is deliberately
short-lived — it is not a dashboard session.

`SEXTANT_MCP_TOKEN_TTL_MINUTES` overrides the lifetime (bounded to at least 1
minute). The token is the only credential issued — no refresh token, no
long-lived API key.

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
| `SEXTANT_MCP_TOKEN_TTL_MINUTES` | `60` | Bearer token lifetime |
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
- AI clients are optional. Production installs can omit the `mcp` extra
  entirely; every other Sextant feature is unaffected.
