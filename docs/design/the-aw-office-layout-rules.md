# The AW Office: spaces, buildings, floors, objects and placement rules

Design id: `office-layout-config-v2` (extends and supersedes `office-layout-rules-v1`, PR #84).
Card `4345bf3b-9510-8169-bed9-f6a69989f092`.
Repo: `aw-app-the-aw-office` (read at `origin/master` 44cc9ee, v0.43.0).
Status: **proposed, awaiting owner approval. Nothing is built and no coder is dispatched.**

## 0. What changed since v1

Frederico, second ask: "let's work on the definition of the floor and the
building ... I also would like to specify the floor height, the objects through
configuration. So agents could create spaces and buildings and floors through
the configuration and mcp."

| Area | v1 (PR #84) | v2 (this document) |
|---|---|---|
| Hierarchy | building, floor, rules | **space**, building, floor, **object**, rules |
| Floor | name, kind, theme, colours | adds **height**, **furnishing** and an **objects** list |
| Unit of versioning | one document per workspace | one document per **space**; a workspace holds several, one is live |
| Layout on the wire | inside every snapshot | a small signal on the status frame; the structure travels on its own route |
| MCP | 16 tools, per-entity add/update/move | 26 tools, id-keyed upserts, batch apply, validate, preview |
| "Dry run" | `office_dry_run` = where would agent X go | every write takes `dry_run`; the placement question is `office_explain_placement` |
| Code baseline | v0.34.0, no MCP surface | v0.43.0, the `/mcp` route and the reload signal exist and are reused |

Two statements in v1 were wrong and are corrected here:

- v1 said the `/mcp` route would refuse scoped keys. The route that shipped
  since (`routes.py:256`) admits a scoped key for `tools/call`. Layout tools
  need a stricter, per-tool gate (section 8.3).
- v1 named `tests/js/fixtures/golden_legacy.json` as the tower regression gate.
  That fixture holds character boxes (`tests/js/capture_golden.mjs:1`), not the
  tower. A tower fixture does not exist yet and is part of card 4 (section 11).

Rule matching (section 6) is unchanged from v1 apart from line references.

## 1. What exists today (read before proposing)

- **The tower is a constant in the browser.** `frontend/app.js:105-115` is the
  `LEVELS` table (B1, L, 1-6, RF) with the comment "Every system reads this
  table". `TOP` and `LOBBY` (`:117`) derive from it. `buildTower()` (`:477`)
  runs once from `buildWorld()` (`:338`).
- **Floor height is one number for the whole tower.** `FH = 6.4` (`app.js:97`),
  used on 24 lines: wall and window heights in `buildTower`, pillars, glass,
  heat slabs (`:671`), camera. `makeStack(FH, top, band)` (`:124-129`) turns a
  level index into a height with `(i - 1) * FH` and is tested alone by
  `tests/test_frontend_stack.py`. Lifts move in level-index units
  (`LIFT = 2.8`, `app.js:765`, `:799`), not in world units.
- **The footprint is a constant too.** `BW = 44, BD = 26` (`:97`), the elevator
  core (`CARS_Z`, `CAR_X`, `ELEV_LOBBY_X`, `:99`), the front aisle
  (`AISLE_Z = 10.6`, `:98`) and the two wings per floor (`ROOMS`, `:102`).
- **Objects are code, chosen by theme.** `layoutLevel()` (`app.js:556-641`) is a
  `switch (L.theme)` that draws every desk, sofa, plant, rack, bench and wall
  screen with literal coordinates through a `Batch` of instanced boxes
  (`:283-299`). Three helpers already look like object types: `deskUnit`
  (`:546`), `sofa` (`:554`), `plant` (`:555`). Only two things matter to
  agents: `rt.desks` (a seat each) and `rt.spots` (standing points). Agents walk
  in straight lines (`planTo`, `:777`); there is no pathfinding and nothing
  collides with furniture today.
- **Placement is decided in the browser, by agent group.** `layoutLive()`
  (`app.js:1763-1806`) sorts groups by size and fills the 14 rooms of
  `ROOM_ORDER` (`:1743-1744`, levels `[2,3,4,5,6,7,0]` x 2 wings). Seats come
  from `roomSlots()` (`:1746`): the room's desks, then a standing grid. The
  server sends no location: `Reducer.snapshot()` (`reducer.py:673-697`) ships
  `agents`, `groups`, `occupants`.
- **The occupant is the session, not the agent** (`reducer.py:13-25`, `_admit`
  at `:190`). A session sits in its agent's room (`allocSeat`, `app.js:1825`).
- **Run lineage is already held server side.** `sanitize.run()`
  (`sanitize.py:139`) keeps `agent`, `kind`, `parent_run_id`, `initiator_kind`.
  `Reducer._parent()` (`reducer.py:353`) resolves the parent run.
- **Two durable stores exist, and they are the patterns to copy.**
  - Looks: `appearance.py:211` `DbStore` over `ctx.db` (capability
    `db:own-tables`, `aw-app.json:29`), rows keyed `(tenant, workspace, ...)`,
    a revision row, and one data-modifying CTE per write
    (`appearance.py:262-269`) because the facade commits each `execute` alone.
  - Reload: `reload.py:56-88`, one row per `(tenant, workspace)`.
- **Changes already reach every worker through the status frame.** The hub
  reads the looks revision and the reload signal once per tick
  (`hub.py:166-196`) and puts them on `status()` (`hub.py:153-164`), sent on
  both SSE and poll. The worker that took the call pushes at once
  (`hub.set_reload`, `hub.py:191`). Looks do **not** ride in the snapshot: "the
  hub only carries the building's revision on the status" (`hub.py:77-80`), and
  the tab fetches the looks when the number changes (`app.js:2085`).
- **An MCP surface exists with one tool.** `mcp/handler.py:14` serves
  `office_reload_clients`; `mcp/self_register.py:22` writes the `mcp.json` the
  gateway scans; `routes.py:246-269` is the route. The tool resolves its tenant
  as `hub.tenant`, else the tenant of the stored credential
  (`routes.py:228-235`).
- **`hub.tenant` can be stale.** It is set by `poll_once` (`hub.py:278`) and the
  poller stops 60 s after the last viewer leaves. A credential swapped to
  another tenant while nobody watches leaves the old tenant in `hub.tenant`
  until the next poll. Harmless for a reload nonce; not acceptable for a layout
  write (section 9).
- **A catalogue shared by server and browser already exists.**
  `frontend/characters.json` is read by the Python validator
  (`appearance.py:25`) and by `frontend/characters.js:15`.
- **The broadcast page is a closed surface.** `broadcast.py:142-146` serves an
  explicit file list, and `/state` carries small integers only
  (`broadcast.py:1-13`). The streamer reads it with a scoped key.
- **One human setting exists.** `config_schema.tower_name` (`aw-app.json:86`),
  read lazily from `ctx.config` (`plugin.py:9`).
- **Core db facade** (`src/apps/db_tables.py:60-82`): `create` is
  `CREATE TABLE IF NOT EXISTS`, each `execute` commits on its own,
  `execute_multi` allows one statement over several own tables, and
  `session` (`:107`) hands back a real session for a multi-statement
  transaction.
- **Prior decision that overlaps.** The approved Office v2 design (card
  `42f5bf3b-9510-8124-90c6-f69372786310`) defines Town = tenant and
  **building = workspace**. Its Phase 4 (card
  `42f5bf3b-9510-810f-98ff-d2c4065e5fb3`) is still Backlog. See question 1.

## 2. Decision

1. **Four levels of configuration: space, building, floor, object.** A space is
   the site a workspace owns: its buildings, their floors, the objects on each
   floor, the ordered rule list and the fallback.
2. **A space is one versioned JSON document** in the workspace Postgres. A
   workspace can hold several spaces. Exactly one is **live**; the others are
   drafts an agent can build, validate and preview without touching what people
   are watching, then activate in one step.
3. **Floor height is a per-floor number** with a space-level default. The
   stack is the running sum of the heights.
4. **Objects are instances of a built-in catalogue of types**, placed with
   position, rotation, size and typed properties. The catalogue is one JSON
   file shared by the Python validator and the browser renderer. Agents place
   objects; they do not define new geometry.
5. **A floor is either `preset` or `custom`.** `preset` keeps today's furniture
   for its theme, drawn by today's code, and accepts extra objects. `custom`
   draws only the listed objects.
6. **With nothing stored the Office is exactly today's Office.** The default
   space is built in code: today's tower, all floors `preset`, height 6.4, no
   rules, fallback `auto`. Upgrade writes nothing.
7. **Placement is resolved on the server, per session, first match wins**
   (unchanged from v1). Rules choose the building and the floor. The seat on
   that floor follows from the floor's objects, in document order.
8. **MCP is the write path**, on the route that already exists, with id-keyed
   upserts (a retry is harmless), compare-and-swap on a revision, `dry_run` on
   every write, a whole-document put for "through configuration", and
   validate and preview tools.
9. **Live clients learn of a change from the status frame** and fetch the
   structure from its own route, the same way looks work. No page reload.
10. **Patterns are glob or regex compiled with RE2** (unchanged from v1).

What would change the decision: see "Rejected" for each runner-up.

## 3. The configuration schema

One document per space. JSON is the stored and wire form. YAML is accepted by
nothing in v1 (see "Rejected").

```json
{
  "v": 2,
  "id": "main",
  "name": null,
  "defaults": {"floor_height": 6.4},
  "buildings": [
    {"id": "main", "name": null, "style": "sunset",
     "floors": [
       {"id": "b1", "code": "B1", "name": "Garage & Server Vault", "kind": "basement", "theme": "vault"},
       {"id": "l",  "code": "L",  "name": "Lobby", "kind": "lobby", "theme": "lobby", "height": 8.0},
       {"id": "2",  "code": "2",  "name": "Dev Floor", "kind": "office", "theme": "dev",
        "objects": [
          {"id": "couch", "type": "sofa", "x": 18, "z": 7.5, "rot": 180, "props": {"color": "#2ec4b6"}}
        ]},
       {"id": "3",  "code": "3",  "name": "War Room", "kind": "office", "theme": "ops",
        "height": 9.6, "furnishing": "custom", "wall": "#c9e7f2", "floor": "#b2d7e6",
        "objects": [
          {"id": "d1", "type": "desk", "x": -8, "z": -2, "props": {"top": "#c9e7f2"}},
          {"id": "d2", "type": "desk", "x": -4, "z": -2},
          {"id": "d3", "type": "desk", "x": 0,  "z": -2},
          {"id": "wall", "type": "wall_screen", "x": 4, "z": -12.3, "y": 0.8, "size": {"w": 22, "h": 5}},
          {"id": "rug", "type": "rug", "x": 12, "z": 3, "size": {"w": 8, "d": 6}, "props": {"color": "#ff9fd0"}},
          {"id": "huddle", "type": "spot", "x": 12, "z": 3},
          {"id": "title", "type": "sign", "x": 12, "z": -12.3, "y": 6.2, "size": {"w": 8, "h": 1.4},
           "props": {"text": "WAR ROOM", "color": "#ff4fa3"}}
        ]},
       {"id": "rf", "code": "RF", "name": "Rooftop Lounge", "kind": "roof", "theme": "roof"}
     ]}
  ],
  "rules": [
    {"id": "aw-agents", "name": "AW agents", "enabled": true,
     "match": {"agent": {"glob": "aw-*"}},
     "place": {"building": "main", "floor": "3"}}
  ],
  "fallback": {"mode": "auto"}
}
```

This example passes the validator and is its positive fixture.

### 3.1 Space

| Field | Type | Default | Notes |
|---|---|---|---|
| `v` | int | 2 | document shape version; written by the server |
| `id` | slug | required | `^[a-z0-9][a-z0-9-]{0,31}$`, unique per workspace, immutable |
| `name` | text or null | null | 1 to 40 characters, the `tower.py` rule. Null on the default space keeps today's naming |
| `defaults.floor_height` | number | 6.4 | used by floors that set no `height` |
| `buildings` | array | required | 1 to 8, order is left to right on the street |
| `rules` | array | `[]` | section 6, order is evaluation order, up to 200 |
| `fallback` | object | `{"mode": "auto"}` | section 6 |

Built in, not configurable in v2: the ground, street, sea, sky and city
backdrop (`buildGround` `app.js:390`, `buildCity` `:456`), and where a building
stands (array order decides, with fixed spacing).

### 3.2 Building

| Field | Type | Default | Notes |
|---|---|---|---|
| `id` | slug | required | unique in the space, immutable |
| `name` | text or null | null | sign band text. Null on the first building keeps the `tower_name` setting |
| `style` | enum | `sunset` | the one art style that exists; see question 8 |
| `floors` | array | required | bottom to top |

The **first building is the default building**: fallback `auto` lays groups out
there and the DJ stays on its roof. Built in: the 44 x 26 footprint, the
elevator core, the front aisle, the two wings, the sign band under the roof.

Floor structure per building (same as v1): exactly one `lobby`, exactly one
`roof` and it is last, at most one `basement` and it is first, 1 to 12 `office`
floors.

### 3.3 Floor

| Field | Type | Default | Notes |
|---|---|---|---|
| `id` | slug | required | unique in the building, immutable; rules point at it |
| `code` | text | required | 1 to 3 characters, shown on the slab and the floor panel |
| `name` | text | required | 1 to 40 characters |
| `kind` | enum | required | `basement`, `lobby`, `office`, `roof`. Structural, see above |
| `theme` | enum | by kind | `vault`, `lobby`, `studio`, `dev`, `lab`, `library`, `ops`, `exec`, `roof` (the cases of `layoutLevel`, `app.js:564-640`). Sets default colours and the preset furniture |
| `height` | number | `defaults.floor_height` | **4.8 to 12.8**, one decimal. Not allowed on a `roof` (it has no ceiling) |
| `wall`, `floor` | `#rrggbb` | theme colours | overrides |
| `furnishing` | enum | `preset` | `preset` or `custom` |
| `objects` | array | `[]` | up to 200 per floor, 2,000 per space |
| `capacity` | int or null | null | display hint. Null shows the number of desks |

**Height.** The minimum is the elevator door (3.8 plus its lintel,
`app.js:518-519`) and the 0.8 wall strip above it. The maximum is twice today's
value. The sum of a building's floor heights is capped at 120 (today's tower is
57.6 plus the sign band), which keeps the whole building inside the camera's
range (`R_MAX = 340`, `app.js:100`). `kind: roof` and `kind: lobby` must use
the `roof` and `lobby` themes, because the idle lounge (`app.js:165-203`), the
DJ booth and arrivals depend on their fixed geometry.

**Furnishing.**

- `preset`: the furniture today's code draws for the theme, untouched. Any
  `objects` listed are added on top.
- `custom`: nothing is drawn except the shell (slab, walls, windows, elevator
  doors) and the listed objects. `custom` is refused on `roof` and `lobby`.

### 3.4 Object

| Field | Type | Default | Notes |
|---|---|---|---|
| `id` | slug | required | unique on the floor, `^[a-z0-9][a-z0-9_-]{0,31}$` |
| `type` | enum | required | an id from the catalogue |
| `x`, `z` | number | required | floor-local, origin at the floor centre, one decimal. `+x` is east, `+z` is the open front the camera looks into |
| `y` | number | 0 | height of the object's base above the slab (for things on a wall) |
| `rot` | enum | 0 | 0, 90, 180 or 270 degrees around the vertical axis |
| `size` | object | type default | `w`, `d`, `h`; only the dimensions the type marks resizable, inside that type's min and max |
| `props` | object | type defaults | validated against the type's property schema; an unknown key is an error |

Units are the scene's own: a desk is 2.5 wide, a floor is 44 x 26 and 6.4 tall
by default.

**The catalogue** is `frontend/object_types.json`, read by the Python validator
and the browser renderer, the same arrangement as `characters.json`. Each type
declares: default size, which dimensions resize and their bounds, the property
schema, whether it gives a **seat** or a **standing spot**, whether it may
overlap other objects, and whether it hangs on a wall. v2 ships these types,
each one a piece `layoutLevel` already draws:

| Type | Gives | Resizable | Properties | Today's source |
|---|---|---|---|---|
| `desk` | 1 seat | no | `top` colour | `deskUnit`, `app.js:546` |
| `spot` | 1 standing point, invisible | no | none | `rt.spots`, `:561` |
| `sofa` | decor | no | `color` | `:554` |
| `plant` | decor | scale 0.5 to 2 | none | `:555` |
| `table` | decor | w, d | `color` | exec table, `:617` |
| `counter` | decor | w | `color` | lobby desk, `:573` |
| `server_rack` | decor | h | none | vault, `:565` |
| `bookshelf` | decor | no | none | library, `:602` |
| `lab_bench` | decor | no | none | lab, `:593-596` |
| `easel` | decor | no | `color` | studio, `:581` |
| `wall_screen` | decor, wall | w, h | `style`: `bars` or `wave` | ops and lab walls, `:597`, `:609` |
| `partition` | decor | w, h | `color`, `glass` | new |
| `rug` | decor, may overlap | w, d | `color` | new |
| `box` | decor | w, d, h | `color`, `glow` 0 to 1 | the primitive, `Batch.add` |
| `sign` | decor, wall | w, h | `text` (1 to 40 characters, the `tower.py` rule), `color` | `neonTex`, `:302` |

A wall type hangs on the back wall, at `z = -12.3` (rule 5 of 3.5). The
origin of a `desk` is its seat, as in `deskUnit`. The sizes in the
catalogue file are the authority; a Coder derives them from the drawing code.

Built in and not placeable in v2: the pool, the bar, the DJ booth, the garage
cars, the vault LEDs, the elevators, and everything a `preset` draws.

### 3.5 Validation

Strict on write: the whole document must hold. Tolerant on read: an unreadable
stored document falls back to the default space, logs once and reports
`layout: "invalid"` on `api/status` (the `appearance.py` discipline).

Errors (the write is refused, every error carries a JSON path such as
`buildings[0].floors[3].objects[1].x`):

1. Shape: unknown keys, wrong types, ids not matching their pattern, duplicate
   ids in their scope, names breaking the 1 to 40 character rule.
2. Limits: 8 spaces per workspace, 8 buildings, 15 floors per building, 200
   objects per floor, 2,000 per space, 200 rules, 256 KB per document.
3. Structure: the floor kinds rule of 3.2; theme and kind agree; `height`
   inside 4.8 to 12.8 and absent on a roof; a building's heights sum to 120 or
   less.
4. Object: unknown type; a property not in the type's schema or out of range;
   `size` on a dimension the type does not resize, or outside its bounds.
5. Object bounds, for every type that is not a wall type: the rotated
   footprint lies inside the interior (`|x| <= 21`, `|z| <= 12`); `y >= 0`
   and `y + h <= height - 0.8`.
   A wall type (`wall_screen`, `sign`) is exempt from the `z` limit and
   follows the mounting rule instead. v2 has one mounting plane, the back
   wall, where today's code hangs its screens (`z = -12.3` at `app.js:597`
   and `:609`; the slab's half depth is 13, `app.js:97`). The object's `z`
   must be `-12.3` within `0.05` either way, `rot` must be 0, its width must
   stay inside `|x| <= 21` and east of the elevator core
   (`x - w/2 >= -15.5`), and the `y` rule above still applies. Anything else
   is an error at the object's `z` or `rot` path. Other walls are not
   mountable in v2.
6. Keep-out zones: nothing in the elevator core and its lobby (`x < -15.5`,
   the `ROOMS` west edge at `app.js:102`) and nothing in the front aisle
   (`z > 9.4`), because every route crosses them (`planTo`, `app.js:777`).
   A `spot` may stand in the aisle, as today's do.
7. Overlap: two objects on a floor may not intersect in all three axes, unless
   one of them is a type that may overlap (`rug`, `spot`).
8. Rules: every `place` names an existing building and an `office` or
   `basement` floor; every pattern compiles (section 6).
9. Deleting or re-kinding a floor or building a rule targets is refused, and
   the answer lists the rule ids.

Warnings (the write succeeds, the warnings come back):

- An `office` floor that is `custom` and has no `desk`: agents there stand.
- More sessions currently on a floor than it has seats.
- A rule that an earlier rule always shadows (v1).
- Objects added to a `preset` floor are not checked against the preset's own
  furniture (it is not data); use the preview.

### 3.6 How it composes with the placement rules

Structure and rules are two layers of one document, validated together:

1. **Structure is static.** Space, buildings, floors and objects describe the
   scene and never look at who is present.
2. **Rules choose a floor.** Section 6, first match in list order wins, on the
   server, per session. A rule names a building id and a floor id. It never
   names an object.
3. **The floor chooses the seat.** The seats of a floor are its `desk` objects
   in document order (for a `preset` floor: the preset's desks in today's
   order, then added desks), then its `spot`s, then a standing grid that skips
   object footprints (today's grid at `app.js:1754-1758`). The browser
   allocates seats from that list in the order occupants appear in the
   snapshot (`sorted by arrival`, `reducer.py:685`), so every viewer agrees.
4. **Fallback `auto`** is today's group layout (`layoutLive`), over the office
   and basement floors of the first building, two wings per floor. With the
   default space it produces today's result.
5. **Idle** occupants go to the roof of the building they are placed in.
6. **A structure edit never re-evaluates rules** (the answer cannot change),
   but it can move people: a deleted desk frees a seat, a new floor order
   changes heights. A rule edit or an activation re-resolves every occupant.

## 4. Storage and versioning

Three tables, created idempotently in `DbSpaceStore.__init__` the way
`appearance.DbStore.__init__` does (`appearance.py:215`):

| Table | Columns | Key |
|---|---|---|
| `app__the-aw-office__space` | `tenant`, `workspace`, `space_id`, `rev BIGINT`, `doc TEXT` (JSON), `schema_version INT`, `updated_by`, `updated_at` | `(tenant, workspace, space_id)` |
| `app__the-aw-office__space_history` | the same plus `op TEXT` | `(tenant, workspace, space_id, rev)` |
| `app__the-aw-office__space_live` | `tenant`, `workspace`, `space_id`, `gen BIGINT`, `updated_at` | `(tenant, workspace)` |

- **`rev`** is the revision of one space. Every accepted change adds 1. History
  keeps the newest 50 revisions per space; restore is "write revision N again
  as a new revision".
- **`gen`** is the live generation of the workspace: it grows on every write to
  the live space and on every activation. It is the only thing the hub reads
  each tick.
- **Every mutation is one transaction behind one workspace lock.** Edit,
  restore, activation and deletion all go through `ctx.db.session(...)`
  (`src/apps/db_tables.py:107`, a real SQLAlchemy session; the precedent is
  `research_search_app/deletes.py:51`), never through `execute` or
  `execute_multi`, which commit each call alone (`db_tables.py:103-105`). The
  transaction's first statement is
  `pg_advisory_xact_lock(hashtextextended('the-aw-office:layout:' || tenant || ':' || workspace, 0))`.
  Everything after it runs under the lock and is released at commit or
  rollback. Postgres runs these at READ COMMITTED, so each statement after the
  lock sees what the previous lock holder committed. The lock is advisory
  because "no row" is a valid state (the default space, generation 0) and a
  row lock cannot guard a row that does not exist. A hash collision between
  two workspaces costs a short wait and nothing else.
- **Inside the lock, in this order:** read the live pointer; read the space
  row; decide; write. An **edit** does the compare-and-swap on `space`, the
  history insert, the prune, and bumps `gen` if the pointer it just read names
  this space. An **activation** checks the target exists (or is `main`), sets
  the pointer and bumps `gen`. A **deletion** refuses if the pointer it just
  read names the space, then removes the space and its history. Because the
  pointer is read under the same lock that activation writes it under, an edit
  can no longer commit against a pointer that moved, and a deletion can no
  longer remove a space that became live a moment earlier.
- **Why one statement was not enough.** v2's first draft put an edit in one
  CTE and activation in another. Each was atomic alone, and the pair still
  raced: the edit read "B is a draft", activation made B live at generation
  12, the edit committed with no bump, and a worker that had drawn B before
  the edit stayed on the old layout at generation 12 for good.
- **Compare-and-swap, with a first-write arm** (unchanged from v1): a space
  that was never stored reports revision 0; `expected_rev = 0` is an atomic
  `INSERT ... ON CONFLICT DO NOTHING RETURNING rev`, `expected_rev >= 1` is
  `UPDATE ... WHERE rev = :expected RETURNING rev`. Zero rows returned is a
  conflict and the caller gets the current revision back.
- **A write that changes nothing writes nothing.** The service compares the
  canonical JSON (sorted keys) before and after; equal means no new revision,
  `changed: false`. This is what makes a retried call harmless.
- **No row means the default.** No `space` row for `main`: the default space
  from code, revision 0. No `space_live` row: `main` is live, generation 0.

### Migration from today's hardcoded layout

- **No data migration and no `.sql` file.** All three tables are new and
  `ctx.db.create` is idempotent, so `"migrations": {}` stays
  (`aw-app.json:82`). `default_space()` returns today's tower from code: the
  nine rows of `LEVELS` (`app.js:105-115`) as nine floors with ids `b1`, `l`,
  `1` to `6`, `rf`, all `preset`, no `height` (so 6.4), no objects, no rules.
- **The default must draw the same picture.** `preset` floors go through the
  existing `layoutLevel` cases, and a stack of equal heights gives the same
  numbers as today's `makeStack`. Card 4 proves it with a tower fixture
  (section 11).
- **The first write** to `main` stores default-plus-change at revision 1.
- **Later shape changes** bump `v` and are upgraded in the tolerant reader. The
  first schema change to a table adds `"migrations": {"dir": "migrations"}`;
  those files must not contain `:word` (the runner passes SQL through `text()`).
- **`tower_name`** keeps working: it names the first building of a space whose
  building `name` is null.

## 5. How live clients get a change

The mechanism is the one the reload signal and the looks revision already use.
The reload *action* (clear caches, reload the page) is not used for layout.

1. **Signal.** `hub.py` gains `layout_source`, a twin of `reload_source`
   (`hub.py:84`), read once per tick next to `_refresh_reload` (`hub.py:180`).
   It returns `{space, gen}` from `space_live`. `status()` (`hub.py:153`) gains
   `layout: {space, gen}`, present only after the first read, like `reload`.
   Delivery is about 2 s on any worker; the worker that took the MCP call
   pushes at once through a `set_layout` twin of `set_reload` (`hub.py:191`).
2. **Server reaction.** The tick's `{space, gen}` read is only a trigger.
   When it differs from what the hub holds, the hub calls
   `store.read_live()`: **one `SELECT`** that joins `space_live` to `space`
   and returns `space`, `gen`, `rev` and `doc` together (a `VALUES` row for
   the workspace left-joined to both tables, so "no row" still yields `main`,
   generation 0 and the default document). One statement is one snapshot, and
   writers commit the document and the generation together (section 4), so the
   pair is always consistent. The hub labels everything with the `gen` that
   read returned, never with the trigger's value: if a write lands between the
   two reads, the hub simply publishes the newer generation with its own
   document. It then
   compiles the rules, re-resolves every occupant, calls `reducer.rebase()`
   (`reducer.py:626`) and broadcasts a fresh snapshot, the path a roster change
   already takes (`hub.py:351-355`). The snapshot gains `layout: {space, gen}`
   (what its placements were resolved against) and each occupant gains `b` and
   `f`. The snapshot does **not** carry buildings, floors or objects.
3. **Structure route.** `GET api/layout/structure` returns the live space
   without `rules` and `fallback`, plus `gen`, behind the looks read gate
   (`routes.py:278-293`: a member's identity or the master key). It uses the
   same `read_live()` and returns the `gen` that came with the document, so a
   structure and its label cannot disagree either. The browser
   fetches it when the `gen` it has drawn differs from the one on a status
   frame or a snapshot, rebuilds the buildings in place, then applies the
   snapshot. A snapshot for a `gen` the tab has not drawn yet is held, newest
   only, until a structure with that `gen` or a later one arrives; a structure
   older than the held snapshot is refetched, not applied.
4. **Old tabs.** `SNAPSHOT_VERSION` and `VIEWER_V` go to 3; a tab running older
   code reloads itself on the first v3 snapshot (`app.js:1981`). That is the
   one place a page reload happens, and it is existing behaviour.
5. **Drafts cost nothing.** A write to a space that is not live changes no
   `gen`, so no viewer is disturbed. This is the reason to build in a draft and
   activate once: an agent adding 60 desks one call at a time to the live space
   would rebuild every open tab 60 times.
6. **Poll transport and reconnects** need nothing new: the signal is a level on
   the status frame, which both transports already carry (`hub.py:91`, `:121`).
7. **The broadcast page keeps drawing the default space.** Its surface is
   closed by construction and a layout carries free text (names, signs). See
   question 12.

## 6. Rule matching (unchanged from v1)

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
  or a run ends while another is still active (`apply_runs`, `reducer.py:281`).
  Also when a parent run that was unknown becomes known, when the roster changes
  the agent's group, and when the live generation changes. Never on a timer.
- **Unknown context does not match.** A rule with `workflow` or `caller` cannot
  match an occupant whose lineage is not known; evaluation continues down the
  list.
- **Missing ancestors are fetched, with a bound.** The poll reads the newest
  100 runs plus the running ones (`hub.py:306-308`), and its per-id lookups
  only cover runs it already tracks as active (`hub.py:313-319`). The hub looks
  a missing parent up with `GET /api/runs/{id}?summary=true` through the same
  tenant-bound client, for ancestors of deciding runs only, at most 10 lookups
  per poll, up to the 16-hop limit. The result goes into a lineage-only cache
  (id, agent, kind, `parent_run_id`; 2,000 entries, dropped on tenant flush)
  that `_parent()` consults after `self.runs`. It must **not** go through
  `apply_runs`, which would admit an occupant. A 404 is remembered as "unknown"
  and not retried.
- **First match wins.** No scoring, no specificity.
- **Fallback** when nothing matches: `{"mode": "auto"}` is today's group layout
  across the first building, `{"mode": "floor", "building", "floor"}` sends
  everyone unmatched to one floor.
- **Engine**: RE2 through `google-re2` in `runtime.pip_requires`. The Office is
  Tier-1 in-process: a catastrophic pattern under `re` would stall the whole
  workspace API, and patterns are written by agents over MCP. If RE2 cannot be
  installed, regex matchers are refused at write with a clear error and glob
  keeps working; there is no fallback to `re`.

Pure module `the_aw_office_app/placement.py` (no IO, same discipline as
`reducer.py`): `compile(doc)`, `resolve(compiled, ctx) -> {building, floor,
rule_id | None}`, `explain(compiled, ctx)`.

## 7. Where it lands

Backend (`the_aw_office_app/`):

- `space.py` (new): the document validator, `default_space()`, the canonical
  form, the edit operations (one pure function per operation: document in,
  document out), the store protocol with `MemorySpaceStore` and `DbSpaceStore`.
- `placement.py` (new): section 6.
- `preview.py` (new, pure): elevations, seat lists, the top-down text plan, the
  diff between two documents.
- `mcp/handler.py:14-60`: today one tool and one callback. Becomes a tool
  table (name, schema, handler, needs-master flag) so each tool carries its own
  gate; `office_reload_clients` keeps its behaviour.
- `routes.py`: `_layout_tenant()` (credential tenant, section 9);
  `mcp_post` (`:246`) passes the caller's key class to the handler;
  `GET api/layout/structure`, `GET api/layout` (full document, same read
  gate), `GET api/placements`.
- `plugin.py:34-44`: build the space store next to the looks and reload stores
  with the same refused-grant fallback, pass it to `build_routes`.
- `reducer.py`: an occupant gains `b` / `f` (`_admit` `:190`, `_occupant_view`
  `:661`); `apply_runs` (`:281`) re-resolves; `_parent` (`:353`) reads the
  lineage cache; new delta `relocate {occ, b, f}`; `snapshot()` (`:673`) gains
  `layout: {space, gen}`. The reducer takes the compiled layout as a plain
  argument and stays IO-free.
- `hub.py`: `layout_source`, `set_layout`, `layout` on `status()`, reload and
  rebase on a new generation, the bounded ancestor lookup in `_poll` (`:295`),
  and `_flush` (`:256`) also drops the compiled layout.
- `aw-app.json`: the new tool names in `contributes.mcp.provides` (`:59-61`),
  `google-re2` in `pip_requires`, one new setting (section 8.3).
- `frontend/object_types.json` (new): the catalogue.
- Untouched: `sanitize.py`, `ap_client.py`, `answer.py`, `appearance.py`,
  `reload.py`, `broadcast.py`, `stress.py`.

Frontend:

- `frontend/layout.js` (new module): the stack (`makeStack` takes a list of
  heights), the catalogue loader, `expand(object) -> boxes` (object-local boxes
  rotated and placed, fed to `Batch.add`, which already takes a rotation,
  `app.js:285`), seat lists, and the structure fetch. `makeStack` leaves
  `app.js` on purpose: it was kept inline because the broadcast relay serves an
  explicit file list (`app.js:118`), so `layout.js` and `object_types.json`
  must be added to `broadcast.STATIC` and to the streamer's scoped key in the
  same release.
- `frontend/app.js`, step A (one building, data driven):
  - `LEVELS` (`:105`) becomes data from the structure; `TOP`, `LOBBY`,
    `ROOM_ORDER` (`:1743`), `roomSlotsCache` (`:1745`) derive from it.
  - Every use of `FH` (24 lines) becomes the floor's own height (`rt.h`):
    walls, windows, fins, pillars, glass (`:498-512`), heat slabs (`:671`).
    `levelY` becomes a running sum and stays continuous for a fractional index,
    which the lifts rely on (`:125`).
  - `layoutLevel` (`:556`): `preset` floors run today's `switch` unchanged, then
    every floor draws its `objects` through `expand`. Desks and spots from
    objects are appended to `rt.desks` / `rt.spots`.
  - `buildTower` (`:477`) becomes rebuildable: one parent group per building,
    disposed and rebuilt on a new generation. `buildFloors` (`:1526`) loses its
    build-once guard. `goHome` (`:1104`) stops assuming level 5 and scales its
    distance with the building height. `buildElevators` (`:643`) already spans
    `levelY(0)` to `levelY(TOP)`.
  - `layoutLive` (`:1763`) seats rule-placed occupants on their floor (section
    3.6) and keeps the group algorithm for `auto` ones.
  - `?space=<id>` draws a draft space, structure only, with no occupants.
- Step B, several buildings: unchanged from v1. A `Building` object owns what
  are module globals today (`LEVELS`, `TOP`, `levelY`, `LV`, `HX`/`HZ`), its
  elevators, sign band and pit. `planTo` (`:777`) gains a lobby-to-lobby street
  hop. Camera overview, minimap (`:1369`) and the floor panel get a building
  selector.

## 8. MCP surface

Server `the-aw-office` on the existing route (through the gateway:
`aw__the_aw_office__*`). 26 new tools next to `office_reload_clients`.

### 8.1 Conventions for every tool

- **No tool takes a tenant or a workspace.** The target is always the
  workspace the call lands in (section 9).
- **`space`** is optional everywhere and defaults to the live space.
- **Every write takes** `expected_rev` (optional; given and stale means
  refused with the current revision; omitted means apply to the latest),
  `dry_run` (optional boolean) and `actor` (optional label, 60 characters,
  cleaned like `clean_reason` in `reload.py:29`; stored in `updated_by` as
  `mcp:<actor>`. It is a claim, not an identity: the gateway presents one key
  for every agent).
- **Every write returns** one JSON object as the text content:

  ```json
  {"ok": true, "space": "main", "rev": 7, "changed": true, "live": true,
   "gen": 12, "dry_run": false, "warnings": [], "diff": {"added": [], "removed": [], "changed": []}}
  ```

  A refused write returns `isError: true` with
  `{"ok": false, "code": "...", "errors": [{"path": "...", "message": "..."}], "rev": 7}`.
  Codes: `invalid`, `conflict`, `not_found`, `exists`, `limit`, `forbidden`,
  `disabled`, `unavailable`.
- **`dry_run: true`** runs the same code up to the store and returns the same
  answer with `"dry_run": true` and the revision the write would have produced.
  Nothing is stored and no viewer is told.
- **Ids are chosen by the caller**, so an upsert sent twice lands on the same
  entity, and the second call returns `changed: false` at the same revision.

### 8.2 Tools

Read tools:

| Tool | Inputs | Returns |
|---|---|---|
| `office_list_spaces` | none | each space: `id`, `name`, `rev`, `live`, counts of buildings, floors, objects, rules, `updated_at`, `updated_by`; plus `gen` and the limits |
| `office_get_space` | `space?`, `rev?` (a history revision), `include?` (any of `objects`, `rules`; both by default) | the document, plus computed values per floor: base height, height, seat count |
| `office_get_floor` | `space?`, `building`, `floor` | the floor, its objects, its ordered seat list with coordinates, and whether each seat comes from the preset or from an object |
| `office_list_object_types` | none | the catalogue: every type with default size, resizable dimensions and bounds, property schema, what it gives, plus the interior bounds, keep-out zones and height limits |
| `office_list_history` | `space?` | revisions held: `rev`, `op`, `updated_by`, `updated_at` |
| `office_list_placements` | none | where every present session is and which rule put it there; `live: false` with roster-only resolution when the hub is not polling |
| `office_explain_placement` | `agent?`, `workflow?`, `caller?`, `group?`, `kind?`, `space?`, `doc?` | the building and floor that context would get, the rule that won, and a per-rule trace. `doc` tests an unsaved document |

Space tools:

| Tool | Inputs | Does |
|---|---|---|
| `office_create_space` | `id`, `name?`, `from?` (`default`, `empty`, or a space id to copy) | creates a draft. Same id and same resulting document: `changed: false`. Same id, different content: `exists` |
| `office_update_space` | `space?`, `name?`, `defaults?`, `fallback?` | changes the fields given |
| `office_put_space` | `space`, `doc` | replaces the whole document (creates the space if absent). This is "through the configuration": an agent or a person writes the document of section 3 and puts it |
| `office_activate_space` | `space`, `expected_live?` | makes a draft the live space. Re-resolves every occupant. Activating the live space: `changed: false` |
| `office_restore_space` | `space?`, `rev` | writes a history revision again as a new revision. `rev: 0` on `main` is "back to the built-in tower" |
| `office_delete_space` | `space` | removes a draft and its history. Refused for the live space and for `main`. Deleting what is not there: `changed: false` |

Building, floor and object tools:

| Tool | Inputs | Does |
|---|---|---|
| `office_upsert_building` | `space?`, `building` (`id` and any fields), `position?` (index, or `before` / `after` an id), `mode?` | creates or changes a building. A new building needs its `floors` (at least lobby, one office, roof) |
| `office_delete_building` | `space?`, `building` | refused for the first building and for one a rule targets |
| `office_upsert_floor` | `space?`, `building`, `floor` (`id` and any fields, including `height`, `furnishing`, `objects`), `position?`, `mode?` | creates or changes a floor; `position` moves it in the stack |
| `office_delete_floor` | `space?`, `building`, `floor` | refused for a lobby, a roof, the last office floor, and a floor a rule targets |
| `office_upsert_objects` | `space?`, `building`, `floor`, `objects` (1 to 100) | creates or changes objects by id. Fields not sent on an existing object keep their value |
| `office_delete_objects` | `space?`, `building`, `floor`, `ids` | removes objects; unknown ids are ignored and reported |

`mode` is `upsert` (default), `create` (refused with `exists` if the id is
there) or `update` (refused with `not_found` if it is not).

Rule tools (v1's eight become three; the semantics are v1's):

| Tool | Inputs | Does |
|---|---|---|
| `office_upsert_rule` | `space?`, `rule` (`id`, `name`, `enabled`, `match`, `place`), `position?` | creates or changes a rule; a new rule goes last unless `position` says otherwise |
| `office_delete_rule` | `space?`, `rule` | removes it |
| `office_reorder_rules` | `space?`, `ids` | replaces the order; must list exactly the current ids |

Batch, validate and preview:

| Tool | Inputs | Does |
|---|---|---|
| `office_apply` | `space?`, `ops` (1 to 200 entries, each `{"op": "<tool name without office_>", ...that tool's inputs}`) | applies every operation in order to one copy of the document, validates the result once, and stores **one** revision. Any failure stores nothing and names the failing index |
| `office_validate` | `doc`, or `space?` with optional `ops` | never writes. Returns `valid`, `errors`, `warnings`. Without `doc` or `ops` it re-checks what is stored |
| `office_preview` | `doc`, or `space?` with optional `ops` or `rev?` | never writes. Returns, per building: each floor's base height, height and seat count, the building's total height; per floor a top-down text plan (one character per 2 units: desks, spots, decor, keep-out zones); the diff against the stored document; who would move among the sessions present now (`live: false` if the hub is idle); and `preview_url`, the Office with `?space=<id>` for a person or a browser tool to look at |

`office_preview` cannot return a picture: the Office renders in the browser and
this code runs inside the workspace API process. The text plan and the numbers
are what an agent reasons on; the URL is for eyes. A preview of an unsaved
`doc` has no URL (there is nothing stored to draw): put it in a draft first.

### 8.3 Permissions

- **A `tools/call` for any layout tool needs the workspace key**: the verified
  claims core attaches must have `api_key` true and `scoped` not set. Today's
  route lets a scoped key call a tool (`routes.py:256`); that stays true for
  `office_reload_clients` only. The streamer's scoped key therefore cannot read
  rules or change the layout.
- **A browser session cannot call tools** (existing rule, `routes.py:253-263`).
- **Read tools use the same gate as write tools.** Rules name agents and
  workflows; they are configuration, not a public feed.
- **A human switch.** One new setting in `config_schema`, next to `tower_name`:
  `layout_mcp_writes` (boolean, default true, "Allow agents to change the
  Office layout through MCP"). Off: every layout write answers `disabled`,
  reads keep working. It is read lazily from `ctx.config` on each call, so it
  takes effect without a restart.
- **Who the workspace key is.** Every agent that reaches the gateway presents
  it. So "may write" means "any agent of this workspace", and the safety net is
  the history, restore, drafts and the switch above. Question 10.
- **REST.** `GET api/layout/structure`, `GET api/layout` and
  `GET api/placements` use the looks read gate. There is no REST write in the
  first cards; it arrives with the in-office editor (card 7), behind the looks
  write gate (`routes.py:305-322`: identity, live membership, role, CSRF).

## 9. Tenant isolation (hard rule: no cross-tenant leakage)

- **Rows are keyed `(tenant, workspace, ...)`** inside the workspace's own
  schema, the same double boundary as looks and the reload signal.
- **No tool, route or document field names a tenant or a workspace.** Workspace
  is `AW_WORKSPACE` (`viewer.workspace_slug`, `viewer.py:72`).
- **The tenant of a layout call is the tenant of the stored credential, read on
  that call** (`ap_client.read_credentials`, `ap_client.py:69`;
  `token_tenant`, `:79`). It is **never** `hub.tenant`, which can be stale
  after the poller stopped (section 1). No credential: the call answers
  `unavailable` and nothing is read or stored. Nothing is ever stored under an
  empty tenant.
- **The hub side** already flushes all state when the credential changes tenant
  (`hub.py:274-277`). The compiled layout, the lineage cache and the `layout`
  signal go with it, and `layout_source` is called with the new tenant.
- **Structure and rules are separated on the wire.** The snapshot carries
  `layout: {space, gen}` and per-occupant building and floor ids. The structure
  route carries names, heights and objects, never rules. Rules are served only
  by `api/layout` and the MCP tools.
- **Free text is bounded and inert.** Names and sign text follow the
  `tower.py` rule (1 to 40 characters, no control characters) and are drawn as
  text on a canvas or with `textContent`, never as markup.
- **The broadcast surface gets nothing new.** `/state` keeps its closed schema.
- **Space ids are not global.** `main` in one workspace and `main` in another
  are different rows. There is no cross-workspace copy tool.
- **Tests that must exist**: two tenants on `MemorySpaceStore`, every tool
  called under A sees and changes nothing of B; a credential swapped to another
  tenant while the hub is stopped, then a write, lands under the new tenant; a
  call with no credential stores nothing; a scoped key gets `forbidden` from
  every layout tool; the structure route never contains the key `rules`.

## 10. Rejected, and why

New in v2:

- **Agents define their own geometry (meshes, arbitrary box lists per
  object).** Runner-up for objects, and `box` gives a controlled version of it.
  A free geometry format needs its own validator, its own limits on draw calls,
  and makes every object a bespoke thing the next agent cannot reason about. A
  typed catalogue keeps the Office looking like one place. I would add types to
  the catalogue before I would open the format.
- **Presets turned into data (each theme becomes a list of catalogue objects,
  copied into the floor when it is created).** Runner-up for furnishing, and
  the cleaner model: a floor would always be exactly its object list. Rejected
  for now because the default tower must look identical and the presets contain
  things outside any catalogue (animated pool, vault LEDs wired to fixed
  positions at `app.js:660`, emissive lab vials). I would switch when someone
  needs to move one piece of a preset.
- **One space per workspace (v1's model).** Simpler storage. But "agents could
  create spaces" was asked for, and without drafts the only way to preview a
  big change is to apply it to what everyone is watching.
- **Layout inside every snapshot (v1).** A space can reach 256 KB with objects
  and a snapshot goes to every subscriber on every roster change. The looks
  pattern (signal on the status frame, content on its own route) already
  solved this.
- **Telling clients to reload the page on a layout change** (reusing
  `office_reload_clients` as is). Cheapest to build. Every edit would blank
  every tab and every OBS source for seconds, and the reload path refetches
  the app's files on purpose.
- **Idempotency keys.** They need a key table with expiry. Caller-chosen ids
  plus "a write that changes nothing writes nothing" give the same safety for
  retries with no new state.
- **YAML as a stored or accepted format.** A second parser in an in-process
  app (PyYAML is not a dependency, `aw-app.json:18-20`), with its own type
  surprises, for no capability. An agent that prefers YAML converts before
  `office_put_space`.
- **Free rotation and free building positions.** Overlap checks stay exact and
  cheap with four rotations and a fixed street grid. Both can be opened later
  without changing stored documents.
- **Per-object permissions or locks.** One document, one gate.
- **Server-rendered preview images.** No GPU and no browser in the API process.

Kept from v1:

- **Normalized tables (building, floor, object, rule rows).** The invariants
  are cross-row and the facade commits each `execute` separately. One document
  with a revision gives atomic edits, trivial reorder and free history. With
  objects this is more true, not less: an `office_apply` of 200 operations is
  one row update.
- **Layout in `config_schema`.** Not MCP-addressable, no CAS or history.
- **Resolving rules in the browser.** JavaScript and Python regex differ, and
  viewers on different tabs must agree.
- **Rules per agent only.** Cannot express "this workflow runs here".
- **Python `re` with a length cap.** A length cap does not bound backtracking.
- **Hard floor capacity with overflow.** Placement would depend on arrival
  order, which differs per worker.
- **Storing layout in AP-MT.** It is presentation state of one app.

## 11. Tests

- `space.py`: every validation rule of 3.5 with a failing fixture and its JSON
  path; the section 3 example as the positive fixture; canonical form;
  no-op write keeps the revision; first-write arm and CAS conflicts against
  Postgres (two simultaneous first saves give one revision 1 and one conflict);
  history prune and restore; a write to the live space bumps `gen` in the same
  transaction, a write to a draft does not.
- Wall mounting: a `wall_screen` at `z = -12.3` and at `-12.34` passes; at
  `-12.0`, at `-12.4`, with `rot: 90`, or reaching `x < -15.5` fails with the
  path of the offending field.
- Races, against Postgres with two connections (the first holds the advisory
  lock open, the second must block, then see the first one's commit):
  edit of draft B against activation of B, in both orders, always ends with
  the edited document at a generation later than any at which the old one was
  visible; deletion of B against activation of B never leaves the pointer on
  a missing space; two edits of one space give one revision and one conflict.
- Consistent read: commit an edit between the hub's trigger read and
  `read_live()`; the snapshot carries the new generation with the new
  document, never the old generation with new placements. The same for the
  structure route.
- Idempotency: every upsert, delete, create and activate sent twice returns
  `changed: false` the second time at the same revision.
- `office_apply`: all-or-nothing, failing index reported, one revision.
- `dry_run`: same answer as the real call, store untouched, no status frame.
- `placement.py`: v1's list (first match, AND, unknown lineage, disabled rules,
  fallback modes, a catastrophic pattern in linear time, glob-only without RE2).
- Isolation: the list in section 9.
- Hub: a write on one worker changes `status.layout` on another within one
  tick; a new generation produces exactly one snapshot; a draft write produces
  no frame.
- Reducer: `relocate` emitted exactly when placement changes; two active runs
  of one session on different floors, finishing the newer one relocates to the
  older run's floor; a fetched ancestor creates no occupant.
- Frontend, pure (`node`, the `tests/test_frontend_stack.py` technique):
  `makeStack` with equal heights equals today's numbers; with mixed heights it
  is monotonic, continuous, and its inverse round-trips; `expand` for every
  catalogue type at the four rotations stays inside its declared footprint.
- **Tower fixture (new, the regression gate for card 4)**: before the
  refactor, record the box list a recording `Batch` receives for today's tower
  (the `tests/js/capture_golden.mjs` technique). After, the default space must
  produce the same list.
- Catalogue: the Python validator and the browser loader read the same file;
  a type present in one and unknown to the other fails a test.
- MCP: `tools/list` schema for every tool, a live check that the gateway lists
  them after install, scoped key refused, `layout_mcp_writes` off refuses
  writes.

## 12. What this makes harder later

- **Town (Office v2 Phase 4).** "Space" is now the thing a workspace owns, and
  "building" is something defined inside it. Phase 4 has to show one space per
  workspace side by side, and its per-viewer filter must stay keyed on the
  run's workspace, never on the building.
- **The footprint is baked into stored documents.** Object coordinates are
  absolute in a 44 x 26 floor. A later configurable footprint needs a document
  upgrade or a per-floor origin rule.
- **Preset floors stay code.** Their furniture cannot be moved or removed one
  piece at a time, and additions are not checked against it. Every new
  built-in theme is a code change, not a configuration change.
- **The catalogue is an API.** Stored documents name its types and properties.
  A type can gain properties; it cannot lose or rename one without an upgrade
  step in the tolerant reader.
- **One document, one writer at a time.** Two agents editing the same space
  conflict at document level and one must retry. Fine for a few agents.
- **Placement is per session and context dependent** (v1): the same agent can
  be on two floors at once.
- **Seat order is document order.** Reordering desks moves people.
- **Several spaces means several histories** and 8 x 256 KB x 51 revisions as
  the worst case per workspace in Postgres (about 100 MB). The limits are the
  budget; raising one raises this.
- **A native dependency** (`google-re2`) enters a Tier-1 app (v1).
- **`IDLE_CAP = 88`** (`reducer.py:46`) is "the roof's fixed seats". With
  several roofs it becomes a per-building number (v1).

## 13. Risks for the Coders

- **Tenant.** Layout calls must take the tenant from the credential on each
  call. Copying `_reload_clients` (`routes.py:231`) as is would copy its
  `hub.tenant` shortcut.
- **The MCP gate is per tool.** The route-level `has_key` (`routes.py:256`)
  admits scoped keys. Do not widen it and do not rely on it for layout tools.
- **One locked transaction per mutation** (section 4): the advisory lock
  first, then the pointer read, then the writes, all in one
  `ctx.db.session` transaction. A `gen` bumped in a second call can be lost,
  and a pointer read before the lock is stale. Either way viewers never hear
  of a change. Declare the three tables as schema-less Core tables so the
  engine's schema translation applies; raw `text()` SQL bypasses it.
- **Read the document and its generation in one statement** (section 5). Two
  reads can straddle a commit and label new placements with an old
  generation.
- **`ctx.db.create` cannot express a foreign key to another app table.**
  Integrity lives in the validator.
- **`FH` is everywhere and some uses are not floor heights.** `i * FH` appears
  in camera and click math; each of the 24 lines needs a decision, and
  `lvlOfY` (`app.js:127`) must stay the exact inverse of `levelY` or clicking a
  floor picks the wrong one.
- **Lifts move in level-index units** (`app.js:799`): with mixed heights a car
  visibly speeds up through a tall floor. Convert the speed to world units.
- **Rebuilding leaks.** `buildTower` allocates materials, textures
  (`neonTex`) and instanced meshes and never disposes them because it runs
  once. A rebuild must dispose them or every layout edit leaks GPU memory.
  `matCache` (`app.js:272`) grows with every new colour an object brings.
- **`roomSlotsCache` and `LIVE.desks` are computed once** (`app.js:1745`,
  `:1800`). They must be dropped on a rebuild, and occupants re-seated.
- **A held snapshot.** The tab must not apply a snapshot whose `gen` it has not
  drawn; applying it against the old floors puts people on floors that no
  longer exist.
- **New frontend files** must be added to `broadcast.STATIC`
  (`broadcast.py:142`) and to the streamer's scoped key before the release
  that imports them (the `dj.js` trap, `docs/the-aw-office.md:214`).
- **An idle hub does not poll**, so a layout written while nobody watches is
  loaded when the next viewer arrives. `office_list_placements` and
  `office_preview` must say `live: false` rather than show a stale picture.
- **`mcp.json` is rewritten only when its entry changes**
  (`self_register.py:39`). New tools need no new entry, but the gateway must
  rescan `tools/list`. "The tools appear through the gateway" is an acceptance
  check.
- **The parent run can be outside the 100-row window** (v1): use the bounded
  ancestor lookup and never guess a caller.

## 14. Implementation cards (proposed, none created)

In delivery order. Each depends on the one before unless noted.

1. **Space store, validator and catalogue.** `space.py`, `object_types.json`,
   `preview.py`, the three tables, `default_space()`. No visual change, no
   route. Acceptance: the section 11 tests for these modules; an install with
   nothing stored reports the default space at revision 0; two-tenant isolation.
2. **MCP surface for structure.** The tool table in `mcp/handler.py`, the
   per-tool gate, the credential tenant, `layout_mcp_writes`, every tool of 8.2
   except the three rule tools, `office_list_placements` and
   `office_explain_placement`; `GET api/layout/structure` and `GET api/layout`.
   Acceptance: tools listed and callable through the gateway on the live
   workspace; scoped key refused; a draft space created, a floor of height 9.6
   with objects added, validated, previewed and activated over MCP; every write
   repeated returns `changed: false`.
3. **Live signal.** `layout_source`, `status.layout`, snapshot
   `layout: {space, gen}`, version 3. Acceptance: a write on one worker changes
   the status frame on another within one tick; a draft write sends nothing.
   Independent of card 2's tools once card 1 is in.
4. **Data-driven floors, heights and objects in the tower (frontend step A).**
   `layout.js`, the tower fixture, rebuild in place, `?space=`. Acceptance: the
   default space draws today's tower (fixture identical); a floor's height
   changed over MCP shows live without a page reload; a `custom` floor shows
   exactly its objects and agents sit at its desks; add, rename, reorder and
   remove a floor live; repeated edits do not grow GPU memory.
5. **Placement rules.** `placement.py`, RE2, the rule tools,
   `office_explain_placement`, `office_list_placements`, reducer `b` / `f` and
   `relocate`, the ancestor lookup, `layoutLive` seating by floor. Acceptance:
   a rule moves a running agent to the named floor; first match wins; the
   section 11 reducer and lineage tests. Can start after card 3; needs card 4
   to be visible.
6. **Several buildings (frontend step B).** Building refactor, street, walking
   between lobbies, building selector, camera. Acceptance: two buildings with
   different floor counts and heights, an agent placed in each, frame rate
   within the current budget on the low-quality path. The expensive card; a
   UX-Proto pass on the street and the selector first is recommended, and its
   size is a Product Owner conversation.
7. **(Optional) in-office editor**, with the REST write twin. Only if question
   6 says yes.

Compared with v1 the order changed: structure (heights and objects) now comes
before rules, because that is what this ask is about and it is useful without
any rule. After card 4 an agent can build and furnish floors in one tower.

## 15. Open questions for Frederico

Each has a recommended answer. Question 1 is still the one that shapes the
rest.

1. **Building vs the approved Town model.** Office v2 says each workspace is a
   building. Here a building is something you define, inside a space.
   **Recommended:** a workspace owns a *space* holding the buildings it defines,
   and Town (Phase 4) later shows one space per workspace, side by side.
   Alternative: keep building = workspace and let rules carry a `workspace`
   matcher. Which one?
2. **What is a "space"?** You said agents could create spaces. I read it as the
   whole site: the place that holds buildings. **Recommended:** yes, and a
   workspace can keep several (one live, the rest drafts to prepare and
   preview). Alternative reading: a space is a room or zone inside a floor. If
   you meant that, it becomes a new object type (`zone`) and spaces as drafts
   get another name.
3. **Preset or empty by default.** When an agent adds a floor without listing
   objects, should it come furnished by its theme? **Recommended:** yes
   (`preset`), and the agent says `custom` when it wants an empty floor to
   build on.
4. **How much freedom for objects.** **Recommended:** a fixed catalogue of 15
   types plus a generic coloured `box`, four rotations, sizes inside limits.
   Alternative: let agents define new shapes. More freedom, less consistency,
   a much larger build.
5. **Floor height limits.** **Recommended:** 4.8 to 12.8 per floor (today is
   6.4), 120 per building. Do you want taller atriums than twice today's floor?
6. **Who edits.** **Recommended:** MCP only for now (agents, and you through an
   agent), with a setting to switch agent edits off. Alternative: also an
   editor inside the Office (card 7).
7. **Glob, regex or both** for rules. **Recommended:** both, glob as the
   default form. OK to add the RE2 dependency?
8. **Per-building looks.** **Recommended for now:** one art style, different
   names, colours, heights and furniture. Alternative: distinct building styles.
9. **"Agents to agents".** Read as caller to callee: "when X calls Y, Y works
   on floor F". **Recommended:** that meaning, and a rule moves only the callee.
10. **May any agent restructure the live Office?** Every agent reaches MCP with
    the same workspace key, so I cannot tell them apart. **Recommended:** yes,
    protected by history (50 undo steps per space), drafts and the off switch.
    Alternative: agents may only edit drafts and a person activates.
11. **Does a session move between runs?** **Recommended:** yes, the avatar
    walks to the new floor when its next run matches a different rule.
12. **Custom layout on the public broadcast (OBS) page.** Today that page can
    only receive numbers, by design, so it would keep showing the built-in
    tower. **Recommended:** later, send it the structure without any text
    (heights, object types, positions, colours), which keeps it leak-proof.
13. **Named desks.** Should a desk be reservable for an agent ("the architect's
    desk")? **Recommended:** not in the first version; rules choose the floor
    and seats fill in order. It is a small addition later (`props.for`).
14. **Unmatched agents.** **Recommended:** today's automatic group layout in
    the first building. Alternative: one "unassigned" floor.
15. **Floor capacity.** **Recommended:** display only (it defaults to the
    number of desks). Alternative: a hard limit with overflow.
16. **Match on display name as well as slug?** **Recommended:** slug only.

Not verified: that `google-re2` installs on every target image; frame rate with
more than one building; whether the gateway forwards anything that identifies
the calling agent (assumed not, which is why `actor` is a label); that the
gateway refreshes `tools/list` without a restart when an already-registered
server gains tools.
