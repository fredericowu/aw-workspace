---
name: aw-marketplace
description: >-
  Install, update and inspect marketplace apps through the workspace's own
  marketplace MCP tools (aw__marketplace__*): the 5 read tools, the 3 mutating
  tools, the marketplace.agent_access setting (off | read | manage), plan
  tokens, and what stays human-only. Use whenever asked to list, install or
  update apps, or check why a marketplace tool refused.
---

# Marketplace MCP tools

Served by core at `POST /api/marketplace/mcp`, registered with the gateway as
`aw__marketplace__*` through `<apps root>/_core/mcp.json`. 8 tools.

| Tool | Needs | Does |
|---|---|---|
| `list_marketplace_apps` | read | catalog vs installed version, state |
| `get_marketplace_app` | read | one app: permissions, dependents, hazards |
| `get_app_operation` | read | status of an install/update (by operation_id, or app_id history) |
| `list_marketplace_sources` | read | sources; `has_credential` only, never a token |
| `test_marketplace_source` | read | fetch one source now |
| `install_app` | manage | start an install, returns `operation_id` |
| `update_app` | manage | update one installed app |
| `update_all_apps` | manage | update every outdated, non-sideloaded app |

**Human-only, no tool exists:** uninstall, and marketplace source
add/update/delete. Do them in the UI or `aw-workspace-cli`.

## Access: `marketplace.agent_access`

`off` (no marketplace tool works) | `read` (default) | `manage`. Only a
signed-in user (JWT) can change it: `PUT /api/marketplace/agent-access
{"mode": "manage"}` or Settings. An API-key caller, which is what an agent
holds, gets 403, on the generic `/api/settings/marketplace.agent_access` too.
A refused mutating call returns `{"ok": false, "error": {"code":
"access_denied", ...}}` as a normal result and writes an audit row. Ask the
human to raise the mode; do not look for a way around it.

## Plan tokens

- `dry_run=true` on `install_app` / `update_app` returns the plan and a
  10 minute `plan_token`. A plan with hazards (container recreate, gateway or
  run-host restart, sideloaded, tools stale until new session) is refused
  without its token (`plan_token_required` / `_invalid` / `_expired`).
- `update_all_apps` is always two steps: call it (or `dry_run=true`) for the
  list and a token, then call again with `plan_token`. The token is bound to
  the exact set and versions shown; if the set changes it is invalid, re-plan.
  Apps whose update restarts the gateway or the run host are skipped and must
  be updated one by one with `update_app`.

## After starting

Calls return at once with an `operation_id`; poll `get_app_operation`. Updating
`mcp-gateway` or `agents-platform-runners` is detached: end the turn, and expect
to need a fresh MCP session. The tools never restart core or the gateway; if a
plan says `core_too_old`, the workspace itself must be updated first
(`aw-workspace-restart`). Every mutation is audited
(`marketplace_operations`: caller run, agent, session) and raises a
notification.

The gate is a guardrail, not a security boundary: an agent with a shell already
holds the workspace API key and can call the CLI or REST directly.
