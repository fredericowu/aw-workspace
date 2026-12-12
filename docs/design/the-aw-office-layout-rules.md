# The AW Office: building/floor definitions and placement rules

Design id: `office-layout-rules-v1`. Card `4345bf3b-9510-8169-bed9-f6a69989f092`.
Repo: `aw-app-the-aw-office` (read at `origin/master` d9194c9, v0.34.0).
Status: **proposed, awaiting owner approval. Nothing is built and no coder is dispatched.**

## 1. The ask

Frederico: define buildings and floors as data that can be added and changed,
controllable through MCP, stored in the workspace Postgres. An ordered list of
rules says where agents work: "this workflow runs in this building/floor,
agents `aw-*` run in another building, another floor", with patterns over agent
name, workflow, and agent-to-agent calls. The first matching rule in list order
wins.

## 2. What exists today (read before proposing)

- **The tower is a constant in the browser.** `frontend/app.js:102-111` is the
  `LEVELS` table (B1, L, 1-6, RF) with the comment "Every system reads this
  table". `TOP` and `LOBBY` (`:113`) derive from it. `buildTower()` (`:476`)
  runs once from `buildWorld()` (`:354`).
- **Placement is decided in the browser, by agent group.** `layoutLive()`
  (`app.js:1789-1832`) sorts groups by size and fills the 14 rooms of
  `ROOM_ORDER` (`:1769`, hard-coded levels `[2,3,4,5,6,7,0]` x 2 wings). The
  server sends no location at all: `Reducer.snapshot()` (`reducer.py:673-697`)
  ships `agents`, `groups`, `occupants`.
- **The occupant is the session, not the agent** (`reducer.py:13-25`,
  `_admit` at `:190`). Desks belong to agent slugs (`LIVE.desks`, `app.js:1826`),
  a session sits in its agent's room (`allocSeat`, `:1851`).
- **Run lineage is already held server side.** `sanitize.run()`
  (`sanitize.py:139-158`) keeps `agent` (source slug), `kind` (agent|workflow),
  `parent_run_id`, `initiator_kind`. `Reducer._parent()` (`reducer.py:353`)
  resolves the parent run. AP-MT sets `parent_run_id` to the workflow run for
  every workflow child (`agents-platform-multitenant/backend/app/core/executor.py:4603-4607`),
  so "the workflow this agent is working for" is derivable with no AP-MT change.
- **One durable store exists, and it is the pattern to copy.**
  `appearance.py:262-334`: `DbStore` over `ctx.db` (capability `db:own-tables`,
  already granted in `aw-app.json:28`), rows keyed `(tenant, workspace, ...)`,
  plus a revision row. `hub.py:159-171` reads the revision every tick and puts
  it on the status frame, which is how a write on one worker reaches viewers on
  the other workers within one tick.
- **Writes are identity-only today.** `viewer.py:160-165`: scoped keys are
  denied, the master API key reads and never writes.
- **No MCP surface.** The manifest has no `contributes.mcp` and the app writes
  no `mcp.json`. The house pattern for a Tier-1 app is an HTTP `/mcp` route
  plus a self-written `mcp.json` (`aw-app-tasks/tasks_app/mcp/self_register.py:44-84`,
  `http_handler.py:335`). Declaring `contributes.mcp` alone serves zero tools.
- **Core db facade** (`src/apps/db_tables.py:60-106`): `create` is
  `CREATE TABLE IF NOT EXISTS`, each `execute` commits on its own,
  `execute_multi` allows one statement over several own tables. Schema
  evolution is `migrations.dir` (`src/apps/migrations.py:1-30`); the manifest
  has `"migrations": {}` today.
- **Prior decision that overlaps.** The approved Office v2 design (card
  `42f5bf3b-9510-8124-90c6-f69372786310`) defines Town = tenant and
  **building = workspace**. Its Phase 4 (card `42f5bf3b-9510-810f-98ff-d2c4065e5fb3`)
  is still Backlog and unbuilt: `sanitize.run()` still drops the run's
  workspace. This design gives "building" a second meaning. See question 1.

## 3. Decision

1. **Layout is one versioned document per building owner `(tenant, workspace)`**
   in the workspace Postgres: buildings, their floors, the ordered rule list and
   the fallback. Every change is a compare-and-swap on a revision.
2. **Placement is resolved on the server, per occupant (session)**, by a pure
   module, first match wins in list order. The browser receives the resolved
   building and floor. It never sees or evaluates a pattern.
3. **With no stored layout the Office behaves exactly as today.** The default
   layout is the current tower, built in code, with zero rules and fallback
   `auto` (today's group layout). Upgrade writes nothing.
4. **MCP through the app's own `/mcp` route and `mcp.json`**, with a REST twin
   that a later in-office editor can use.
5. **Patterns are glob or regex, compiled with RE2**, never the backtracking
   `re` module.
6. **Frontend in two steps**: data-driven floors in the one tower first, then
   several towers.

What would change the decision: see "Rejected" for each runner-up.

## 4. Data model

Two tables, created idempotently in a `DbLayoutStore.__init__` the same way
`appearance.DbStore.__init__` does:

| Table | Columns | Key |
|---|---|---|
| `app__the-aw-office__layout` | `tenant`, `workspace`, `rev BIGINT`, `doc TEXT` (JSON), `schema_version INT`, `updated_by`, `updated_at` | `(tenant, workspace)` |
| `app__the-aw-office__layout_history` | `tenant`, `workspace`, `rev`, `doc`, `op TEXT`, `updated_by`, `updated_at` | `(tenant, workspace, rev)` |

Write = one data-modifying CTE through `ctx.db.execute_multi` (the technique at
`appearance.py:315`), chained with the history insert and a prune to the newest
50 revisions. Zero rows written means the caller lost the race and gets the
current revision back.

A workspace that has never been edited has **no row**: the default layout is
synthesized and reported as revision 0. The write therefore has two arms in the
same statement, selected by `expected_rev`:

- `expected_rev = 0` (first write): `INSERT ... SELECT ... WHERE :expected = 0
  ON CONFLICT (tenant, workspace) DO NOTHING RETURNING rev`, storing revision 1.
  The primary key makes this atomic: of two simultaneous first saves one inserts
  revision 1 and the other returns zero rows, which is a conflict.
- `expected_rev >= 1`: `UPDATE ... SET rev = rev + 1 WHERE rev = :expected
  RETURNING rev`.

`expected_rev = 0` against an existing row, and `expected_rev >= 1` against a
missing row, both write nothing and report a conflict. An unconditional upsert
(the appearance store's `ON CONFLICT DO UPDATE`, `appearance.py:264-268`) is not
usable here because it would overwrite a concurrent first save.

Document (`v: 1`):

```json
{
  "v": 1,
  "buildings": [
    {"id": "main", "name": null, "style": "sunset",
     "floors": [
       {"id": "b1", "code": "B1", "name": "Garage & Server Vault", "kind": "basement", "theme": "vault"},
       {"id": "l",  "code": "L",  "name": "Lobby", "kind": "lobby", "theme": "lobby"},
       {"id": "2",  "code": "2",  "name": "Dev Floor", "kind": "office", "theme": "dev", "capacity": null},
       {"id": "3",  "code": "3",  "name": "Coders", "kind": "office", "theme": "lab"},
       {"id": "5",  "code": "5",  "name": "Kanban Motion", "kind": "office", "theme": "ops"},
       {"id": "rf", "code": "RF", "name": "Rooftop Lounge", "kind": "roof", "theme": "roof"}
     ]},
    {"id": "annex", "name": "Annex", "style": "sunset",
     "floors": [
       {"id": "l",  "code": "L",  "name": "Lobby", "kind": "lobby", "theme": "lobby"},
       {"id": "2",  "code": "2",  "name": "AW Floor", "kind": "office", "theme": "ops"},
       {"id": "rf", "code": "RF", "name": "Rooftop", "kind": "roof", "theme": "roof"}
     ]}
  ],
  "rules": [
    {"id": "r-7f3a", "name": "AW agents", "enabled": true,
     "match": {"agent": {"glob": "aw-*"}},
     "place": {"building": "annex", "floor": "2"}},
    {"id": "r-91c2", "name": "Kanban Motion crew", "enabled": true,
     "match": {"workflow": {"regex": "kanban-.*"}},
     "place": {"building": "main", "floor": "5"}},
    {"id": "r-0b44", "name": "Coders called by the architect", "enabled": true,
     "match": {"caller": {"glob": "architect"}, "agent": {"glob": "coder*"}},
     "place": {"building": "main", "floor": "3"}}
  ],
  "fallback": {"mode": "auto"}
}
```

This example passes the strict validator (every rule target is a declared
`office` floor) and is the validator's positive fixture.

- **Order is array order.** Buildings left to right on the street, floors bottom
  to top, rules first to last. "Reorder" is a permutation of an array, which is
  what "whichever order is on the definition list" means.
- **Floor `kind`** is structural, because the scene depends on it: every
  building has exactly one `lobby` (arrivals, `LOBBY` at `app.js:113`) and one
  `roof` on top (idle lounge and, on the default building, the DJ), at most one
  `basement` at the bottom, and 1 to 12 `office` floors. Rules may only target
  `office` and `basement` floors.
- **`theme`** is an id from the existing set drawn by `layoutLevel()`
  (`app.js:555`: vault, lobby, studio, dev, lab, library, ops, exec, roof).
  Optional `wall` / `floor` hex colours override the theme defaults.
- **`capacity`** is a display hint only in v1 (the floor panel shows n / cap).
  It does not divert anyone. See "Rejected".
- **Names** (`building.name`, `floor.name`, `rule.name`) follow the `tower.py`
  rule: trimmed, 1 to 40 characters, no control characters, rendered as text.
  A `null` name on the default building keeps the `tower_name` setting.
- **Limits**: 8 buildings, 200 rules, pattern 128 characters, document 64 KB.
- **Validation** mirrors `appearance.py`: strict on write (the whole document
  must be consistent: one default building, structural floors present, every
  rule target exists, every pattern compiles), tolerant on read (an unreadable
  stored document falls back to the default layout, logs once and reports
  `layout: "invalid"` on `api/status` until a valid write clears it).
- **Deleting** a floor or building that a rule targets is refused, and the
  answer lists the rule ids.

### Migration

- No `.sql` migration in v1. Both tables are new and `ctx.db.create` is
  idempotent, so `"migrations": {}` stays. The first later schema change adds
  `"migrations": {"dir": "migrations"}`; those files must not contain `:word`
  (the runner passes SQL through `text()`, which reads it as a bind parameter).
- The existing tower is not written anywhere at upgrade. `default_layout()`
  returns it from code (the nine levels of `app.js:102-111`, building id
  `main`). The first write stores default-plus-change at revision 1.
- Document shape changes bump `v` and are handled in the tolerant reader.

## 5. Rule matching

A rule matches when **every matcher it names** matches (AND). OR is two rules.
A matcher is `{"glob": "..."}` or `{"regex": "..."}`, always a **full match**,
case sensitive.

| Matcher | Tested against | Source |
|---|---|---|
| `agent` | the occupant's agent slug (for a workflow's own avatar, the workflow slug) | `run.agent` |
| `kind` | `agent` or `workflow` (plain value, no pattern) | `run.kind` |
| `group` | the agent's group slug | roster (`reducer.py:121`) |
| `workflow` | slug of the nearest workflow run above the occupant's deciding run (or the run itself when it is a workflow run) | walk `parent_run_id`, at most 16 hops |
| `caller` | agent slug of the direct parent run. `caller` + `agent` is the agent-to-agent rule | `Reducer._parent()` |

- **Deciding run**: the occupant's most recently started active run. With no
  active run, the placement it already has stays.
- **Re-evaluated** when the session's set of active runs changes: a run starts,
  or a run ends while another is still active (the deciding run can end first,
  and the older run then becomes the deciding run; `apply_runs` handles the
  end transition at `reducer.py:336-340`). Also when a parent run that was
  unknown becomes known, when the roster changes the agent's group, and when
  the layout revision changes. Never on a timer.
- **Unknown context does not match.** A rule with `workflow` or `caller` cannot
  match an occupant whose lineage is not known; evaluation continues down the
  list. A resumed session has no `parent_run_id` (AP-MT `executor.py:1418`), so
  it keeps the placement of the run that had one.
- **Missing ancestors are fetched, with a bound.** A deciding run can name a
  `parent_run_id` the reducer has never seen: the poll reads the newest 100
  runs plus the running ones (`hub.py:280-282`), and its per-id lookups only
  cover runs it already tracks as active (`hub.py:286-298`). A finished parent
  older than that window never arrives on its own, so the hub looks it up:
  `GET /api/runs/{id}?summary=true` (the call already made at `hub.py:290`),
  through the same tenant-bound client, for ancestors of deciding runs only,
  at most 10 lookups per poll, continuing up the chain on later polls to the
  16-hop limit. The result goes into a lineage-only cache (id, agent, kind,
  `parent_run_id`; capped at 2,000 entries, dropped on tenant flush) that
  `_parent()` consults after `self.runs`. It must **not** go through
  `apply_runs`, which would admit an occupant and emit start and end events
  for a run nobody should see walk in (`reducer.py:333-334`). A 404 or a
  refused lookup is remembered as "unknown" and not retried; the occupant
  then stays on whatever the rest of the list gives it.
- **First match wins.** No scoring, no specificity. A rule shadowed by an
  earlier one is not an error; the dry-run shows it.
- **Fallback** when nothing matches: `{"mode": "auto"}` is today's group layout
  across the default building, `{"mode": "floor", "building", "floor"}` sends
  everyone unmatched to one floor.
- **Idle** occupants go to the roof of the building they are placed in.
- **Engine**: RE2 through `google-re2` in `runtime.pip_requires`. The Office is
  Tier-1 in-process: a catastrophic pattern under `re` would stall the whole
  workspace API, and patterns will be written by agents over MCP. `import re2`
  fails in this workspace today (checked on Python 3.12), so it is a new
  dependency. If it cannot be installed, regex matchers are refused at write
  with a clear error and glob keeps working; there is no fallback to `re`.

New pure module `the_aw_office_app/placement.py` (no IO, same discipline as
`reducer.py`): `compile(doc)`, `resolve(compiled, ctx) -> {building, floor,
rule_id | None}`, `explain(compiled, ctx)` for the dry-run.

## 6. Where it lands

Backend (`the_aw_office_app/`):

- `layout.py` (new): document validation, `default_layout()`, store protocol
  with `NullLayoutStore` / `MemoryLayoutStore` / `DbLayoutStore`.
- `placement.py` (new): as above.
- `plugin.py:31-36`: build the layout store next to the looks store, pass it to
  `build_routes`, call the MCP self-register.
- `reducer.py`: an occupant gains `b` / `f` (`_admit` `:190`, `_occupant_view`
  `:661`); `apply_runs` (`:281`) re-resolves on run start and on run end while
  another run of the session is active; `_parent` (`:353`) also reads the
  lineage cache; new delta
  `relocate {occ, b, f}`; `snapshot()` (`:673`) gains `layout` (buildings and
  floors only, never the rules). The reducer takes the compiled layout as a
  plain argument and stays IO-free.
- `hub.py:159-171`: a `layout_source` twin of `appearance_source`. On a new
  revision: reload, re-resolve every occupant, `reducer.rebase()` (`:626`) and
  send a fresh snapshot (the same path a roster change uses). `status()`
  (`:149`) gains `layout_rev`. The tenant flush (`_flush`, `:230`) also drops
  the compiled layout. `_poll` (`:268`) gains the bounded ancestor lookup
  described in section 5.
- `routes.py`: `GET api/layout`, `PUT api/layout` (whole document, `expected_rev`),
  `POST api/layout/dry-run`, `GET api/placements`, and `POST mcp`.
- `mcp/` (new): `http_handler.py`, `self_register.py`, copied from
  `aw-app-tasks`. `aw-app.json` gains `contributes.mcp` (`reload_on_save`,
  `provides`) and `google-re2`.
- Untouched: `sanitize.py` (no new upstream field is needed), `ap_client.py`,
  `answer.py`, `appearance.py`, `broadcast.py` (its `/state` schema stays closed;
  the broadcast page always draws the default layout), `stress.py` (private
  reducer with no layout, so `auto`).

Frontend (`frontend/app.js`):

- Step A, data-driven floors in one tower: `LEVELS` (`:102`) becomes data from
  `snap.layout`; `TOP`, `LOBBY`, `ROOM_ORDER` (`:1769`), `roomSlotsCache`
  (`:1770`) derive from it; `makeStack` (`:121`) is already parametric;
  `buildTower` (`:476`) becomes rebuildable on a layout change; `buildFloors`
  (`:1569`) loses its build-once guard; `goHome` (`:1147`) stops assuming level 5;
  `layoutLive` (`:1789`) seats rule-placed occupants on their floor and keeps
  the group algorithm for `auto` ones. `VIEWER_V` goes to 3 with
  `SNAPSHOT_VERSION`; an old tab reloads itself (`app.js:2010`).
- Step B, several towers: a `Building` object owns what are module globals
  today (`LEVELS` 16 uses, `TOP` 36, `levelY` 39, `LV` 13, `HX`/`HZ` 55), its
  elevators (`:642`), sign band (`:528`), pit (`:393-400`). `planTo` (`:780`)
  gains a lobby-to-lobby street hop. Camera overview, minimap (`:1412`) and the
  floor panel get a building selector. The DJ stays on the default building.

## 7. MCP surface

Server name `the-aw-office` (through the gateway: `aw__the_aw_office__*`).

| Tool | Does |
|---|---|
| `office_get_layout` | revision, buildings, floors, rules, fallback, engine status |
| `office_upsert_building`, `office_delete_building`, `office_move_building` | create/rename/restyle, remove (refused if default or targeted), reorder |
| `office_upsert_floor`, `office_delete_floor`, `office_move_floor` | add/rename/retheme a floor, remove, change its position in the stack |
| `office_add_rule`, `office_update_rule`, `office_delete_rule` | rule CRUD; `add` takes an optional position (default: end) |
| `office_move_rule` | move one rule to a position, or before/after another rule |
| `office_reorder_rules` | replace the whole order; must list exactly the current ids |
| `office_set_fallback` | `auto`, or one building/floor |
| `office_dry_run` | "where would agent X / workflow Y / X called by Z go": the placement, the rule that won, and a per-rule trace. Optional `layout` argument tests a proposed document without saving it |
| `office_list_placements` | where every present session is right now and which rule put it there; roster-only resolution with `live: false` when the hub is not polling |
| `office_restore_layout` | bring back a revision from history |

- Every write accepts `expected_rev`. Given and stale: refused with the current
  revision. Omitted: applied to the latest revision.
- Every write is a read-modify-validate-write of the document, so MCP, REST and
  a later editor share one code path and one set of invariants.

**Who may write.** Browser REST writes reuse the looks gate
(`routes.py:248-265`: identity token, live membership, role, CSRF, same origin).
The `/mcp` route is the one new exception to "API keys never write"
(`viewer.py:162`): it accepts the workspace master key, which is what the
gateway presents for every app, and refuses scoped keys, so the streamer's
`office-live-read` key cannot reach it. This is deliberate and is the cost of
"controllable through MCP".

## 8. Tenant isolation

- Rows are keyed `(tenant, workspace)` inside the workspace's own schema, the
  same double boundary as agent looks.
- **No tool or route takes a tenant or workspace argument.** Workspace is
  `AW_WORKSPACE`. For the browser the tenant is `hub.tenant`. For MCP the hub
  may be idle (it polls only while someone watches), so the tenant is read from
  the stored Agents Platform credential (`ap_client.token_tenant`, `ap_client.py:79`).
  No credential means writes are refused; nothing is ever stored under an empty
  tenant.
- A credential that changes tenant already flushes hub state (`hub.py:248-252`);
  the compiled layout and `layout_rev` go with it and the new tenant's document
  is loaded.
- The feed carries building and floor ids and names only. Rules and patterns
  are served only by `api/layout` and the MCP tools.
- `office_list_placements` exposes nothing the snapshot does not already give a
  master-key reader.

## 9. Tests

- `placement.py`: table-driven first-match, AND semantics, unknown lineage,
  disabled rules, fallback modes, a catastrophic pattern returning in linear
  time, glob-only mode when `re2` is absent.
- `layout.py`: strict write and tolerant read, every invariant, CAS conflict,
  history prune, restore. The section 4 example document is the positive
  fixture. First write: `expected_rev = 0` with no row stores revision 1; two
  simultaneous first saves give one revision 1 and one conflict (run against
  Postgres, not only the memory store); `expected_rev >= 1` with no row and
  `expected_rev = 0` with a row both conflict.
- Isolation: two tenants on `MemoryLayoutStore`, a write under A invisible under
  B; hub tenant flip swaps the layout; an MCP write with no credential stores
  nothing.
- Reducer: `relocate` emitted exactly when placement changes; snapshot with no
  stored layout is byte-identical to today's apart from the added keys. Two
  active runs of one session on different floors: finishing the newer one
  while the older stays active relocates the occupant to the older run's
  floor.
- Lineage: a running child whose parent is in neither polling list gets its
  `workflow` / `caller` rule after the bounded lookup; the fetched parent
  creates no occupant and no start or end event; a 404 parent is not retried
  and the child falls through to later rules; the per-poll budget holds.
- Frontend: `tests/js/fixtures/golden_legacy.json` must still pass under the
  default layout (the regression gate for steps A and B); `makeStack` tests for
  other floor counts.
- MCP: `tools/list` schema, each tool, scoped key refused, and a live check that
  the gateway actually lists the tools after install.

## 10. Rejected, and why

- **Three normalized tables (building, floor, rule with a position column).**
  Runner-up. The invariants are cross-row (one lobby and one roof per building,
  every rule target exists, a gap-free order) and the facade commits each
  `execute` separately, so every reorder or delete would need a hand-built
  multi-table CTE or the ORM session. The consumer always loads the whole layout
  anyway. One document with a revision gives atomic edits, trivial reorder and
  free history. I would switch if rules reach the thousands or need per-row
  permissions.
- **Layout in `config_schema` (like `tower_name`).** Config saves are not
  MCP-addressable, have no CAS or history, and an install pass has reverted a
  fresh config save before.
- **Resolving rules in the browser** (where layout lives today). JavaScript and
  Python regex differ, dry-run and "list placements" over MCP need a server
  answer anyway, and viewers on different tabs must agree.
- **Rules per agent only** (static, roster-level). Simpler, but it cannot
  express "this workflow runs here" or agent-to-agent, which are two of the
  three things asked for.
- **Python `re` with a pattern length cap or a hand-written "safe subset"
  check.** A length cap does not bound backtracking and a home-made validator is
  the kind of code that is wrong quietly.
- **Hard floor capacity with overflow to the next rule.** Placement would depend
  on arrival order, which differs per worker, so two viewers could disagree.
- **Storing layout in AP-MT.** It is presentation state of one app; AP-MT should
  not learn about floors.
- **A manifest-only `contributes.mcp`.** Serves zero tools.

## 11. What this makes harder later

- **Town (Office v2 Phase 4).** "Building" now means an operator-defined tower.
  Phase 4 must either nest (one lot per workspace, each holding that workspace's
  towers) or add a `workspace` matcher. Its per-viewer filter must stay keyed on
  the run's workspace, never on the building, because a rule can put two
  workspaces' runs in one tower.
- **Placement is per session and context dependent.** The same agent can be on
  two floors at once. Anything that assumes "an agent has one desk" (looks are
  fine, the roster's room chips are not) has to change, and going back to
  per-agent desks later means deleting the `workflow` and `caller` matchers.
- **One document, one writer at a time.** Two editors conflict at document
  level. Fine for an owner and a few agents, wrong for many concurrent editors.
- **The wire format grows a layout contract** (`snapshot.layout`, `b`/`f`,
  `relocate`) that the broadcast page and the stress source must keep honouring.
- **A native dependency** (`google-re2`) enters a Tier-1 app.
- **`IDLE_CAP = 88`** (`reducer.py:46`) is "the roof's fixed seats". With several
  roofs it becomes a per-building number.

## 12. Risks for the Coders

- `hub.tenant` is empty until the hub has polled. MCP writes must not use it.
- The parent run can be outside the 100-row run window when the child arrives,
  and a finished parent never shows up on its own. Use the bounded ancestor
  lookup (section 5), keep fetched ancestors out of `apply_runs`, and never
  guess a caller.
- `ctx.db.create` cannot express a foreign key to another app table (it only
  qualifies the table being created). Integrity lives in the document validator.
- `app.js` is one 2,277-line module of globals. Step B is a refactor of every
  system, not an addition; land step A first and keep the golden fixture green.
- `buildTower` allocates materials and groups that are never disposed today
  because it runs once. A rebuild must dispose them or the tab leaks GPU memory
  on every layout edit.
- A new frontend file must be added to `broadcast.STATIC` and to the streamer's
  scoped key before the release that serves it (the `dj.js` trap,
  `docs/the-aw-office.md:206`).
- A new `mcp.json` is only picked up when the gateway rescans. "Tools appear in
  `tools/list` through the gateway" is an acceptance check, not an assumption.
- An idle hub does not poll, so a layout written while nobody watches is only
  loaded when the next viewer arrives. `office_list_placements` must say
  `live: false` rather than show a stale picture.
- The CAS statement, the history insert and the prune must be one statement.

## 13. Implementation cards (proposed, none created)

In delivery order. Each depends on the one before unless noted.

1. **Layout store, validator and placement engine.** `layout.py`,
   `placement.py`, `GET/PUT api/layout`, `POST api/layout/dry-run`, RE2
   dependency. No visual change. Acceptance: tests of section 9 for these
   modules; an install with no stored layout serves the default layout; a
   two-tenant isolation test.
2. **MCP surface.** `/mcp`, self-register, the tools of section 7 except
   `office_list_placements`, `contributes.mcp`, docs. Acceptance: tools listed
   and callable through the gateway on the live workspace; scoped key refused;
   a rule added, moved and dry-run over MCP.
3. **Live placement in the hub.** Reducer `b`/`f` and `relocate`, `layout_rev`
   on status, rebase on change, `GET api/placements`, `office_list_placements`.
   Additive on the wire, no viewer change yet. Acceptance: a rule saved on one
   worker changes the snapshot on another within one tick.
4. **Data-driven floors in the tower (frontend step A).** Viewer v3. Acceptance:
   add, rename, retheme, reorder and remove a floor over MCP and see it live
   without reload; a rule moves a running agent to the named floor; golden
   fixture unchanged under the default layout.
5. **Several towers (frontend step B).** Building refactor, street, walking
   between lobbies, building selector, camera. Acceptance: two buildings with
   different floor counts, an agent placed in each, inter-building handoff arcs,
   frame rate within the current budget on the low-quality path. This is the
   expensive card; a UX-Proto pass on the street and the selector first is
   recommended, and its size is a Product Owner conversation.
6. **(Optional) in-office editor** for buildings, floors and rules in the drawer.
   Only if question 6 says yes.

Cards 1 to 3 are backend and can be reviewed without any visual risk. After
card 4 the feature is usable in one tower. Card 5 is where "another building"
becomes visible.

## 14. Open product questions

1. **Building vs the approved Town model.** Office v2 says each workspace is a
   building. Here a building is something you define. Recommended: a workspace
   owns a lot with the towers it defines, and Town (Phase 4) later shows one lot
   per workspace. Alternative: add a `workspace` matcher and let rules decide
   everything. Which one?
2. **Glob, regex or both.** `aw-*` is a glob; you said regex. Recommended: both,
   glob as the default form. OK to add the RE2 dependency?
3. **"Agents to agents".** Read as caller to callee: "when X calls Y, Y works on
   floor F". Is that the meaning, and should a rule also be able to move the
   caller?
4. **Does a session move between runs?** Recommended: yes, the avatar walks to
   the new floor when its next run matches a different rule. Alternative: an
   agent has one home and never moves (drops workflow and agent-to-agent rules).
5. **Unmatched agents.** Recommended default: today's automatic group layout in
   the main building. Alternative: one "unassigned" floor.
6. **Who edits.** MCP only for now (agents and you through an agent), or also an
   editor inside the Office?
7. **Floor capacity.** Display only (recommended), or a hard limit with overflow?
8. **Per-building looks.** One art style with different names, colours and floor
   themes (recommended for v1), or distinct building styles?
9. **Match on display name as well as slug?** Recommended: slug only.
