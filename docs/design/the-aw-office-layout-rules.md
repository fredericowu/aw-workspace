# The AW Office: the world as one specification (town, buildings, floors, objects, rules)

Design id: `office-world-spec-v3` (supersedes `office-layout-config-v2`, PR #85, and `office-layout-rules-v1`, PR #84).
Card `4345bf3b-9510-8169-bed9-f6a69989f092`.
Repo: `aw-app-the-aw-office` (read at `origin/master` 44cc9ee, v0.43.0). Also read: `agents-platform-multitenant` and this repo's `src/apps/` at `origin/master`.
Status: **the owner's decisions are final (section 0). Design only: nothing is built, no implementation card exists yet, no coder is dispatched.** Section 17 lists the cards for the Product Owner to create.

## 0. Decisions

Frederico answered the open questions of v2 on 2026-12-12. His words, and what
each one fixes in this design:

| # | Owner's answer (verbatim) | What it fixes |
|---|---|---|
| 1 | "since the Ap-mt is tied to a tenant and would have all the agents and their runs, it won't make sense to run an office per workspace. We can have one workspace building the whole town and it would have the rules, what building is called or agents working there" | **One world per AP-MT tenant.** It lives in the workspace where the Office is installed. Buildings are whatever the world defines; "building = workspace" stops being a fixed model and becomes something a rule can express (section 4) |
| 2 | "Whole site/town/building, I want the world do be build by specification, we would be able to build same thing we have today but using json file as world_and_rules.json" | **The whole world is one file, `world_and_rules.json`** (section 5). Today's tower ships as that file and is the seed (section 6) |
| 3 | "Empty, objects and design Needs to be specified" | **A new floor is empty.** No theme draws furniture. Every object and every colour is in the file |
| 4 | "All, catalogues, free form" | **Named catalogues and free-form shapes**, both (sections 5.5 to 5.7) |
| 5 | "We can set our default as is today but we will let it be specified by the config/agent/mcp" | **Defaults equal today's values and live in the file**, so config, agents and MCP can change them (section 5.2) |
| 6 | "Mcp and json and a card to build inside the settings of the app (aw app settings itself for now is good, simple thing)" | **Three editing surfaces:** MCP tools, the JSON file, and a simple card in the app's settings (section 10). No editor inside the 3D scene |
| 7 | "Yes we can have agents editing live, a copy of each version can be saved and loaded" | **Agents edit the live world. Every change is a saved version** that can be listed, viewed, named and restored (section 7). Drafts are dropped |
| 8 | "ok" | **Broadcast page:** it keeps drawing the built-in tower for now; a later card sends it the structure with all text removed (section 8, card 8) |

v2 had sixteen questions and the owner answered a merged list of eight. The
v2 questions he did not answer one by one are settled with the recommendation
v2 gave. They are listed so nobody takes them for owner decisions:

- Rules accept glob and regex, regex compiled with RE2 (v2 Q7).
- One art style for the building shell; names, colours, heights and contents
  differ (v2 Q8).
- "Agents to agents" means caller to callee, and a rule moves only the callee
  (v2 Q9).
- A session walks to another floor when its next run matches a different rule
  (v2 Q11).
- No reserved desks in the first version (v2 Q13).
- Unmatched agents use today's automatic group layout (v2 Q14).
- Floor capacity is a display number, never a hard limit (v2 Q15).
- Rules match slugs, not display names (v2 Q16).

## 1. What the decisions changed since v2

| Area | v2 (PR #85) | v3 (this document) |
|---|---|---|
| Owner of the layout | one workspace | **one AP-MT tenant**; stored in the workspace that hosts the Office |
| Top level | several "spaces" per workspace, one live | **one world**, one linear version history |
| Storage key | `(tenant, workspace, space_id)` | `(tenant)` |
| Drafts | yes, with an activate step | **none**. Edits are live; versions, dry run and restore are the safety net |
| Numbers on the wire | space revision plus a live generation | **one number**, the world version |
| Furniture | `preset` floors drawn by code, or `custom` | **always data**. The theme `switch` in `layoutLevel` is deleted once the seed is proven equal |
| Objects | 15 fixed types, agents cannot define shapes | **catalogues** (built-in `core` plus custom ones in the file) **and inline free-form shapes** |
| Today's tower | built in code when nothing is stored | **a shipped file**, `world_and_rules.json` |
| Town | not configurable | in the file: name, backdrop scene, where each building stands, objects on the ground |
| Defaults | constants in code | a `defaults` block in the file; only safety caps stay in code |
| Rules | agent, kind, group, workflow, caller | adds **`workspace`** (the run's execution workspace); a rule may place by building only |
| Editing | MCP only, editor optional | MCP, JSON import and export, **settings card** |
| Overlap of objects | an error | a warning (free-form pieces legitimately touch) |
| Wall mounting rule | a special case with its own tolerance | gone; one volume check covers it (section 5.8) |

Two v2 review findings were about races between an edit and an activation, and
about reading the document and its generation in two steps. Both problems are
removed by the simpler model: there is no activation, and the document and its
version are one row (section 7).

Rule matching (section 9) is v2's apart from the two additions above.

## 2. What exists today (read before proposing)

Unchanged facts from v2, still true at v0.43.0:

- **The tower is a constant in the browser.** `frontend/app.js:105-115` is the
  `LEVELS` table (B1, L, 1-6, RF). `TOP` and `LOBBY` (`:117`) derive from it.
  `buildTower()` (`:477`) runs once from `buildWorld()` (`:338`).
- **Floor height is one number.** `FH = 6.4` (`app.js:97`), used on 24 lines.
  `makeStack` (`:124-129`) is tested alone by `tests/test_frontend_stack.py`.
  Lifts move in level-index units (`app.js:765`, `:799`).
- **The footprint is a constant.** `BW = 44, BD = 26` (`:97`), the elevator
  core (`CARS_Z`, `CAR_X`, `ELEV_LOBBY_X`, `:99`), the front aisle
  (`AISLE_Z = 10.6`, `:98`), the two wings (`ROOMS`, `:102`).
- **Placement is decided in the browser, by agent group.** `layoutLive()`
  (`app.js:1763-1806`). The server sends no location (`reducer.py:673-697`).
- **The occupant is the session** (`reducer.py:13-25`, `_admit` at `:190`).
- **Two durable stores are the patterns to copy:** looks
  (`appearance.py:211`, rows keyed `(tenant, workspace, ...)`) and the reload
  signal (`reload.py:56-88`).
- **Changes reach every worker through the status frame** (`hub.py:153-196`).
  Looks do not ride in the snapshot; the tab fetches them when a number on the
  status frame changes (`app.js:2085`).
- **An MCP surface exists with one tool** (`mcp/handler.py:14`,
  `mcp/self_register.py:22`, `routes.py:246-269`).
- **`hub.tenant` can be stale** after the poller stops (`hub.py:278`).
- **The broadcast page is a closed surface** (`broadcast.py:142-146`,
  `broadcast.py:1-13`).
- **Core db facade:** each `execute` commits alone; `session` gives a real
  transaction (`src/apps/db_tables.py:60-107`).

New facts read for v3:

- **The Office already receives the whole tenant.** The hub calls
  `GET /api/runs` with the workspace's identity JWT and sends no workspace
  selector (`ap_client.py:1-13`). AP-MT resolves the tenant from the token and
  `list_runs` has no workspace filter (`agents-platform-multitenant`
  `backend/app/api/runs.py:93-125`). So one Office in one workspace already
  shows the agents and runs of every workspace of its tenant, in one tower.
- **Each run knows where it executed, and the Office throws that away.**
  `Run.workspace` is the execution workspace, inherited by child runs
  (`backend/app/models.py:741`), and it is on the run payload
  (`backend/app/schemas.py:431`) and on the tenant event stream
  (`backend/app/core/tenant_events.py:88`, `:123`). `sanitize.run()`
  (`sanitize.py:139-159`) does not keep it. Only pending questions keep a
  workspace (`sanitize.py:192`).
- **Agents carry a default workspace** (`backend/app/models.py:307`), not kept
  by `sanitize.agent()` either.
- **Today's furniture is already a list of boxes.** `layoutLevel()`
  (`app.js:556-641`) draws every desk, sofa, rack, shelf, screen, the bar and
  the pool with `Batch.add(w, h, d, material, x, y, z, ry, rx, rz)`
  (`app.js:285`). `deskUnit` is 7 boxes (`:546`), `sofa` 4 (`:554`), `plant` 3
  (`:555`). Three kinds of material appear: a plain colour, a colour with
  emissive glow or transparency (lab vials at `:595`, the aquarium at `:615`),
  and two animated ones (`rt.scrMat` for desk screens, `W.poolMat` for water
  at `:629`). This is what makes "the same tower from a file" possible.
- **Plain boxes cost one draw call in total.** `Batch` puts every plain-colour
  box into one instanced mesh with a colour per instance; each special
  material gets its own mesh (`app.js:281-299`). `matCache` (`:272`) never
  shrinks.
- **The rooftop lounge is positions in code**, not furniture:
  `LOUNGE_BLOCKS` (`app.js:168`) holds 22 huddle centres with up to 4 seats
  each, which is where `IDLE_CAP = 88` comes from (`reducer.py:46`).
- **Some scenery is not a box list:** the vault LEDs are an animated instanced
  mesh wired to rack positions (`app.js:660-662`), the DJ booth is drawn by
  its own code, and the sky, ground, sea, street traffic and city backdrop are
  built by `buildSkyDeco` (`:358`), `buildGround` (`:390`) and `buildCity`
  (`:456`, cars at `:474`).
- **The demo cast owns desks by level index** (`CAST`, `app.js:139`; the
  `near()` skip in `layoutLevel`, `:559-560`).
- **An app can put a panel in the settings page.** `contributes.settings_panels`
  (`src/apps/manifest.py:143`, collected at `src/apps/runtime.py:955`) takes
  either a schema panel (`repos/aw-app-aws/aw-app.json:39`) or a window
  (`repos/aw-app-agents-platform-runners/aw-app.json:83`). The Office's own
  window is an iframe onto its route (`windows/main.json`).
- **Prior decision that this one overtakes.** Office v2 (card
  `42f5bf3b-9510-8124-90c6-f69372786310`) defined Town = tenant and
  building = workspace, with a per-viewer filter in Phase 4 (card
  `42f5bf3b-9510-810f-98ff-d2c4065e5fb3`, Backlog). See section 4.4.

## 3. Decision

1. **One world per AP-MT tenant**, stored in the Postgres of the workspace
   that hosts the Office, keyed by tenant alone.
2. **The world is one JSON document, `world_and_rules.json`:** town, defaults,
   catalogues, buildings, floors, objects, rules and fallback. It is the
   stored form, the wire form, the import and export form and the seed form.
3. **Today's tower is that file.** It ships in the app as the seed. With
   nothing stored, the Office reads the seed and looks exactly like today.
4. **A floor is exactly its object list.** New floors are empty. There are no
   themes and no code-drawn presets.
5. **Objects come from named catalogues or are inline free-form shapes.** A
   shape is a short list of primitives. The built-in `core` catalogue holds
   today's furniture; a world can define its own catalogues in the file.
6. **Defaults are data, caps are code.** Everything with a sensible default
   (floor height, footprint, colours, spacing) is in the file's `defaults`
   block with today's value. The limits that protect every viewer's browser
   are constants in code and are not overridable.
7. **Agents edit the live world.** Every accepted change is a new version.
   Versions can be listed, viewed, named and restored. There are no drafts.
8. **Three editing surfaces:** MCP tools, the whole file (get, put, download,
   upload), and a simple card in the app's settings.
9. **Placement is resolved on the server, per session, first match wins.**
   Rules gain a `workspace` matcher so the tenant's workspaces can be mapped to
   buildings or floors.
10. **Live clients learn of a change from the status frame** and fetch the
    structure from its own route. No page reload.

What would change the decision: see "Rejected" for each runner-up.

## 4. One world per tenant

### 4.1 Where the world lives

The Office is an in-process app of one workspace, and that workspace's
Postgres is the only durable store it has. The world is stored there, in rows
keyed by the tenant of the Agents Platform credential. That workspace is the
town's host: "one workspace building the whole town".

- The world is the same for every member who opens that Office.
- Looks (`appearance.py`) and the reload signal (`reload.py`) keep their
  `(tenant, workspace)` keys. They are not part of this change.
- `tower_name` (`aw-app.json:86`) keeps working: it names the first building
  when that building's `name` is null.

### 4.2 How agents from all workspaces arrive

They already do (section 2): the run list is tenant wide. Two small changes
make the workspace usable:

- `sanitize.run()` keeps `workspace`, cleaned with `ident()` like every other
  slug. It stays inside the hub, like `session_id`; it is never put on the
  wire to a browser.
- Rules gain the matcher `workspace` (section 9), tested against the deciding
  run's execution workspace. A run with no workspace never matches such a rule.

That is enough to write "which agents work where" for a whole tenant:

```json
{"id": "mac-mini", "match": {"workspace": {"glob": "fredericowu"}},
 "place": {"building": "annex"}}
```

puts everything that executes on workspace `fredericowu` in the building
`annex`. The old "building = workspace" model is now one rule per workspace,
written by whoever builds the town, instead of a fixed law.

### 4.3 The Office installed in a second workspace of the same tenant

It has its own Postgres, so it holds **its own copy** of the world, starting
from the seed. Nothing synchronises the two. The supported setup is one host
workspace per tenant. Moving or copying a world is download there, upload
here. This is a named cost (section 15), and the runner-up design that removes
it is in section 13.

### 4.4 What this does to the approved Town plan (for the Product Owner)

Office v2 Phase 4 promised that a viewer who is a member of one workspace sees
"only that building, with zero other workspace names, counts, metadata or
activity". That promise was written for "building = workspace". It does not
survive answer 1 as written:

- Buildings no longer map to workspaces unless a rule says so.
- The viewers of a town are the members of the host workspace (the looks read
  gate, `routes.py:278-293`). Today they already see sanitized activity from
  the whole tenant, because the hub has never filtered by workspace.
- This design adds **no per-viewer filter**. A member of the host workspace
  sees the whole town.

Whether a per-viewer filter is still wanted, and what Phase 4 becomes, is a
product decision. It is flagged here for the Product Owner and is not absorbed
into this design. If it is wanted, the hook exists: the hub will hold each
run's workspace (4.2) and the viewer check already knows the viewer's
memberships (`viewer.py:100-103`).

The hard rule is unchanged and is restated in section 11: nothing crosses a
tenant.

## 5. The specification: `world_and_rules.json`

One document. JSON only. Unknown keys are refused everywhere.

```json
{
  "v": 3,
  "town": {"name": null, "scene": "sunset-coast", "objects": []},
  "defaults": {
    "floor_height": 6.4,
    "footprint": {"w": 44, "d": 26},
    "wall": "#fbe8d0", "floor": "#f6dcc4",
    "building_gap": 30
  },
  "catalogues": {
    "studio": {
      "types": {
        "standing-desk": {
          "gives": "seat",
          "params": {"top": "#efe0cc"},
          "parts": [
            {"p": "box", "at": [0, 0, 1.15], "size": [2.2, 1.25, 0.85], "color": "#9b8aa8"},
            {"p": "box", "at": [0, 1.25, 1.15], "size": [2.5, 0.14, 1.15], "color": "$top"},
            {"p": "box", "at": [0, 1.4, 1.45], "size": [0.85, 0.55, 0.07], "color": "#16122a", "fx": "screen"}
          ]
        }
      },
      "templates": {}
    }
  },
  "buildings": [
    {"id": "main", "name": null,
     "floors": [
       {"id": "b1", "code": "B1", "name": "Garage & Server Vault", "kind": "basement",
        "wall": "#4a4366", "floor": "#3a3352", "objects": []},
       {"id": "l", "code": "L", "name": "Lobby", "kind": "lobby", "height": 8.0, "objects": []},
       {"id": "3", "code": "3", "name": "War Room", "kind": "office", "height": 9.6,
        "wall": "#c9e7f2", "floor": "#b2d7e6",
        "objects": [
          {"id": "d1", "type": "core/desk", "x": -8, "z": -2, "props": {"top": "#c9e7f2"}},
          {"id": "d2", "type": "studio/standing-desk", "x": -4, "z": -2},
          {"id": "huddle", "type": "core/spot", "x": 12, "z": 3},
          {"id": "lamp", "x": 12, "z": -6, "shape": [
            {"p": "cylinder", "at": [0, 0, 0], "size": [0.3, 3.2, 0.3], "color": "#dddddd"},
            {"p": "sphere", "at": [0, 3.2, 0], "size": [1, 1, 1], "color": "#ffd166", "glow": 0.6}
          ]},
          {"id": "title", "x": 12, "z": -12.3, "y": 6.2, "shape": [
            {"p": "text", "at": [0, 0, 0], "size": [8, 1.4], "text": "WAR ROOM", "color": "#ff4fa3"}
          ]}
        ]},
       {"id": "rf", "code": "RF", "name": "Rooftop Lounge", "kind": "roof",
        "objects": [{"id": "h1", "type": "core/huddle", "x": -12.5, "z": 3.4}]}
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

This example passes the validator and is one of its positive fixtures. The
other one is the seed (section 6).

### 5.1 Town

| Field | Type | Default | Notes |
|---|---|---|---|
| `name` | text or null | null | 1 to 40 characters, the `tower.py` rule |
| `scene` | enum | `sunset-coast` | the backdrop: sky, ground, sea, street with traffic, distant city. `sunset-coast` is today's (`buildSkyDeco`, `buildGround`, `buildCity`). `plain` is flat ground and sky only. A scene is code; the file picks one |
| `objects` | array | `[]` | objects standing on the ground between buildings, in town coordinates. Same object shape as on a floor. Decor only: no seats. Opened in card 7 |

### 5.2 Defaults

Everything a floor or building may leave out. The seed sets today's values.

| Field | Seed value | Used by |
|---|---|---|
| `floor_height` | 6.4 | a floor with no `height` |
| `footprint` | 44 x 26 | a building with no `footprint` |
| `wall`, `floor` | lobby colours | a floor with no colours |
| `building_gap` | 30 | spacing for a building with no `at` |

Changing a default is an ordinary edit of the file (`office_update_world`, a
put, or the settings card). It changes every floor or building that relies on
it, at once.

### 5.3 Building

| Field | Type | Default | Notes |
|---|---|---|---|
| `id` | slug | required | `^[a-z0-9][a-z0-9-]{0,31}$`, unique, immutable |
| `name` | text or null | null | sign band text. Null on the first building keeps `tower_name` |
| `at` | `{x, z}` | by order | where the building stands in the town. Without it, buildings line up along the street in array order, `building_gap` apart. Opened in card 7 |
| `footprint` | `{w, d}` | `defaults.footprint` | 30 to 80 wide, 20 to 40 deep. The elevator core, the front aisle and the interior are measured from the edges (5.8). Opened in card 7; until then only the default is accepted |
| `floors` | array | required | bottom to top |

The **first building is the default building**: fallback `auto` lays groups
out there. The shell is drawn by code from these fields: slabs, walls,
windows, side glass, the elevator core with its doors and its rooftop housing,
the sign band under the roof. The shell is the one art style (decision list,
v2 Q8).

Floor structure per building, unchanged: exactly one `lobby`, exactly one
`roof` and it is last, at most one `basement` and it is first, 1 to 12
`office` floors.

### 5.4 Floor

| Field | Type | Default | Notes |
|---|---|---|---|
| `id` | slug | required | unique in the building, immutable; rules point at it |
| `code` | text | required | 1 to 3 characters |
| `name` | text | required | 1 to 40 characters |
| `kind` | enum | required | `basement`, `lobby`, `office`, `roof`. Structural only |
| `height` | number | `defaults.floor_height` | one decimal. Not allowed on a `roof` |
| `wall`, `floor` | `#rrggbb` | `defaults` | |
| `objects` | array | `[]` | **empty unless listed** |
| `capacity` | int or null | null | display hint. Null shows the number of seats |

`theme` and `furnishing` from v2 are gone. A floor created with no objects is
an empty room with its shell, and agents sent there stand on a grid. To start
from something, an agent passes `template` to `office_upsert_floor`
(section 10.2): the template's objects are **copied into the floor at write
time**, so the stored file is still fully explicit.

### 5.5 Object

An object is either an instance of a catalogue type, or an inline shape.
Exactly one of `type` and `shape` is present.

| Field | Type | Default | Notes |
|---|---|---|---|
| `id` | slug | required | unique on the floor |
| `type` | `"<catalogue>/<type>"` | | for example `core/desk`, `studio/standing-desk` |
| `shape` | array of parts | | 1 to 64 primitives (5.7). An inline shape is decor: it gives no seat |
| `x`, `z` | number | required | floor-local, origin at the floor centre, one decimal. `+x` is east, `+z` is the open front |
| `y` | number | 0 | height of the object's base above the slab |
| `rot` | integer | 0 | degrees around the vertical axis, 0 to 359 |
| `scale` | number | 1 | uniform, 0.25 to 4 |
| `props` | object | type defaults | values for the type's `params`. An unknown key is an error. Not allowed with `shape` |

### 5.6 Catalogues

A catalogue is a named set of **types** and **templates**.

- **`core`** ships with the app as `frontend/catalogues/core.json`. It is
  read-only and is not copied into the world file. It holds today's furniture
  as types, and one template per floor of today's tower.
- **Custom catalogues** are defined inside the world file under `catalogues`,
  up to 16, by name (the slug pattern; `core` is reserved). They are edited
  like everything else and are versioned with the world.

A **type** is:

| Field | Notes |
|---|---|
| `parts` | 1 to 64 primitives (5.7), in the object's own coordinates |
| `gives` | `seat` (one working seat at the object's origin, facing `+z`), `idle` (idle seats, with `seats`: 1 to 4 on a ring), `spot` (one standing point), or absent (decor) |
| `params` | named colours with defaults. A part's `color` may be `"$name"`. Colours only; no numbers, no expressions |
| `fixture` | `core` only. The type is drawn by code instead of `parts`, because it is animated or wired to other things |

A type's parts are primitives only. A type cannot contain another type, so
nothing nests and nothing can expand without bound.

`core` types, each one a piece today's code draws:

| Type | Gives | Today's source |
|---|---|---|
| `core/desk` | seat | `deskUnit`, `app.js:546` |
| `core/spot` | spot, invisible | `rt.spots`, `:561` |
| `core/huddle` | idle, 4 seats, invisible | one entry of `LOUNGE_BLOCKS`, `:168` |
| `core/sofa`, `core/plant` | decor | `:554`, `:555` |
| `core/counter`, `core/table`, `core/bookshelf`, `core/lab_bench`, `core/easel`, `core/wall_screen`, `core/lounger`, `core/umbrella`, `core/palm`, `core/bar`, `core/pool` | decor | the cases of `layoutLevel`, `:564-640` |
| `core/server_rack` | decor, fixture | racks plus their LEDs, `:565`, `:660-662` |
| `core/dj_booth` | decor, fixture | the rooftop booth. Roof only, at most one per world |

The catalogue file is the authority on sizes; a Coder derives them from the
drawing code. The list above is the minimum; the seed proof (section 6) decides
whether more are needed.

A **template** is a named list of objects (up to 400) that reference types.
It exists to be copied into a floor. Templates do not reference templates.

### 5.7 Free-form shapes: the primitive set

A part is one primitive:

| Field | Type | Default | Notes |
|---|---|---|---|
| `p` | enum | required | `box`, `cylinder`, `sphere`, `cone`, `wedge`, `text` |
| `at` | `[x, y, z]` | required | centre of the base, in the object's coordinates |
| `size` | `[w, h, d]` | required | each 0.02 to 60. `text` takes `[w, h]` |
| `rot` | `[rx, ry, rz]` | `[0, 0, 0]` | degrees |
| `color` | `#rrggbb` or `$param` | required | |
| `glow` | number | 0 | 0 to 1, emissive strength |
| `opacity` | number | 1 | 0.2 to 1 |
| `fx` | enum or null | null | `screen` (the animated desk screen) or `water` (the pool surface). Named effects only |
| `text` | text | | `text` parts only: 1 to 40 characters, the `tower.py` rule |

Why this set: every line of today's furniture is a scaled, rotated box with
one of three kinds of material (section 2), so `box` with `rot`, `glow`,
`opacity` and `fx` already reproduces the tower. The other four solids are
unit shapes scaled per instance, so each costs one extra instanced mesh, not
one per object. `text` is the existing neon sign technique (`neonTex`,
`app.js:302`).

What a shape can **not** contain, by construction: a URL, an image, a texture,
a mesh file, a script, an expression, a loop, an animation other than the two
named effects, or a reference to another object. A shape is numbers, colours
and short text.

### 5.8 Limits, validation and rendering cost

**Caps in code** (not in the file; the same for every tenant; returned by
`office_get_limits`):

| Cap | Value | Why |
|---|---|---|
| Document size | 1 MB | one row, one fetch |
| Buildings | 8 | frame rate |
| Floors per building | 15 | 1 lobby, 1 roof, 1 basement, 12 office |
| Floor height | 4.8 to 19.2 | the minimum is the elevator door plus its lintel (`app.js:518-519`); the maximum is three of today's floors |
| Sum of a building's heights | 160 | the camera's range (`R_MAX = 340`, `app.js:100`), which card 4 turns into a value computed from the tallest building |
| Objects | 400 per floor, 6,000 per world | |
| Parts | 64 per type or inline shape | |
| **Primitive instances** | 30,000 per world, after expanding every object | the real rendering budget |
| **Special materials** | 64 per world | each distinct combination of colour with `glow`, `opacity` or `fx` is its own mesh and draw call. Plain colours are free: they share one mesh per primitive kind |
| `text` parts | 200 per world | each is a canvas texture |
| Custom catalogues | 16, 200 types each, 50 templates each | |
| Rules | 200 | |

The numbers are proposals sized from today's tower, which is on the order of
1,500 furniture boxes. Card 4 measures frame rate at the caps on the
low-quality path and may lower them before they become promises.

Every write computes the **cost** of the resulting world (instances, special
materials, text parts, bytes) and returns it next to the caps. A write that
would pass a cap is refused with code `limit` and the path of the object that
crossed it.

**Validation.** Strict on write: the whole document must hold. Tolerant on
read: an unreadable stored document falls back to the seed, logs once and
reports `world: "invalid"` on `api/status` (the `appearance.py` discipline).
Errors carry a JSON path such as `buildings[0].floors[3].objects[1].x`.

Errors:

1. Shape of the document: unknown keys, wrong types, bad ids, duplicate ids in
   their scope, names breaking the 1 to 40 character rule.
2. Caps: the table above.
3. Structure: the floor kinds rule of 5.3; `height` in range and absent on a
   roof; the sum of heights.
4. References: an unknown catalogue or type; a `props` key the type does not
   declare; a `$param` the type does not declare; a `template` that does not
   exist; `core/dj_booth` off a roof or twice.
5. **Volume.** The object's bounding box (its parts, scaled, rotated and
   placed) must lie inside the room shell, limits included:
   - on a `lobby`, `office` or `basement` floor: inside the footprint
     (`|x| <= w/2`, `|z| <= d/2`), base at or above the slab, top at or below
     the floor's height. Touching the ceiling is allowed: the vault pillars
     run slab to ceiling (`B.add(0.6, FH, 0.6, ...)`, `app.js:568`);
   - on a `roof`: inside the footprint grown by 2 units on every side, base at
     or above the slab, top at most 12 units above it. The roof palms overhang
     the east edge by about 1 unit and stand about 7 units tall (`app.js:634`).

   Comparisons use a tolerance of 0.001. This single check replaces v2's wall
   mounting rule: today's wall screens (`z = -12.3`, 0.2 deep, `app.js:597`,
   `:609`) must pass it, which is a test. A floor whose `height` is lowered
   under an object's top is refused with that object's path.
6. **Keep-out zones are not errors.** They are the warnings `keep_out` and
   `low_clearance` below. Nothing collides with furniture in today's code and
   routes are computed from fixed lines, not from what stands on the floor
   (`planTo`, `app.js:777`), so an object in the aisle is ugly, not broken.
   Making them errors would also refuse today's tower: see "The seed and the
   validator" below.
7. Rules: every `place` names an existing building, and when it names a floor,
   an `office` or `basement` floor of that building; every pattern compiles.
8. Deleting or re-kinding something a rule targets, or deleting a catalogue
   type or template that objects use, is refused and the answer lists the
   users.

Warnings (the write succeeds; each carries a code and the object's path):

- `keep_out`: a solid object reaches into the elevator core and its lobby
  (the west 6.5 units of an indoor floor; `x < -15.5` on today's footprint,
  `app.js:102`) or into the front aisle (the front 3.6 units; `z > 9.4`
  today). `core/spot` and `core/huddle` never warn. Not raised on a roof.
- `low_clearance`: an object's top is less than 0.8 under the ceiling.
- Two objects overlap. Free-form pieces touch on purpose (a lamp on a table),
  and nothing collides with furniture today, so this is advice, not a rule.
- A seat or a spot is inside another object's bounding box.
- An `office` floor with no seat: agents there stand.
- More sessions currently on a floor than it has seats.
- A building with no `core/huddle`: its idle agents go to the first building's
  roof.
- A rule that an earlier rule always shadows.

**The seed and the validator.** The seed goes through the same validator as
`office_put_world`, with no bypass and no seed-only tolerance. It must produce
zero errors. Its warnings are expected and are recorded in a fixture
(`tests/fixtures/seed_warnings.json`: code and path, in order), so a change
that adds or removes one is seen in review. Read from `layoutLevel` at
44cc9ee, the seed warns at least here:

| Piece | Where | Warning |
|---|---|---|
| vault pillars, slab to ceiling | `app.js:568` | `low_clearance` |
| lobby plants at `z = 9`, reaching `z = 9.55` | `app.js:576` | `keep_out` (aisle) |
| dev floor plants at `z = 9` | `app.js:589` | `keep_out` (aisle) |
| executive plant at `(-14.5, 9)`, scale 1.2, reaching `z = 9.66` | `app.js:616` | `keep_out` (aisle) |
| first library shelf, centre `x = -14`, 3.6 wide, reaching `x = -15.8` | `app.js:602` | `keep_out` (core) |

This list comes from reading the code, not from running it, so it may be
short. The recorded fixture of section 6 is the authority: card 1 generates
the warning fixture from the expanded seed and a reviewer reads it once.
If the recorded tower shows a piece outside the volume limits of error 5,
the limit is widened to admit it and the change is written here; the seed is
never special-cased.

What would change this: if furniture ever blocks movement, the two warnings
become errors, with zones measured from the recorded fixture, and the seed's
plants and shelf move first.

### 5.9 Seats

- **Working seats** of a floor are its `seat` objects in document order, then
  its `spot`s, then a standing grid that skips object footprints (today's grid,
  `app.js:1754-1758`). The browser fills them in the order occupants appear in
  the snapshot (`reducer.py:685`), so every viewer agrees.
- **Idle seats** are the `idle` objects of the building's roof, in document
  order, filled by today's huddle logic (`takeSlot`, `app.js:178`). With none,
  the first building's are used.
- `IDLE_CAP` (`reducer.py:46`) stays 88 and is a ceiling, not a count: the
  seed has exactly 22 huddles of 4.

## 6. Today's tower as the seed file

`frontend/world_and_rules.json` ships in the app. It is the world every tenant
has until someone changes it.

| Today, in code | In the seed file |
|---|---|
| `LEVELS`, 9 rows (`app.js:105-115`) | one building `main`, 9 floors with ids `b1`, `l`, `1` to `6`, `rf`, the same codes, names and colours, no `height` |
| `FH`, `BW`, `BD` (`:97`) | `defaults.floor_height` 6.4, `defaults.footprint` 44 x 26 |
| the theme cases of `layoutLevel` (`:564-640`) | each floor's `objects`: `core` types where a piece repeats, inline shapes for one-off pieces (the vault's floor stripes and pillars, the studio's shirt wall) |
| `rt.desks`, `rt.spots` | `core/desk` and `core/spot` objects in today's order. The lobby's two seats with no furniture (`:578`) are covered by the note below |
| `LOUNGE_BLOCKS` (`:168`) | 22 `core/huddle` objects on the roof |
| vault LEDs, DJ booth | the fixtures `core/server_rack` and `core/dj_booth` |
| the roof elevator housing (`:636`) | part of the shell, with the rest of the elevator core |
| sky, ground, sea, traffic, city | `town.scene: "sunset-coast"` |
| group placement (`layoutLive`) | no rules, `fallback: {"mode": "auto"}` |

Note on the lobby: today it pushes two desk positions behind the counter
without drawing a desk (`rt.desks.push`, `app.js:578`). The seed needs a type
that gives a seat and draws nothing; `core/seat` is added to the catalogue for
it if the proof below shows `core/spot` changes who sits where.

**The proof, and it comes first (card 1).** Before any drawing code changes:

1. Record what today's code draws: run `buildTower` and `layoutLevel` against
   a recording `Batch` (the `tests/js/capture_golden.mjs` technique) and save
   the list of boxes with their materials, plus the desk, spot and lounge
   positions per floor. This is the tower fixture v2 said did not exist.
2. Expand the seed file with the new, pure expansion code.
3. The two lists must be equal as sets, and the seat lists equal in order.

If a piece of today's tower cannot be written in the file, this test is where
it shows, and the answer is a new `core` type or primitive field, not a
code-drawn exception. Until the test passes, the claim "the same tower from a
file" is unproven.

**Upgrade writes nothing.** No stored row means the seed, at version 0. The
first accepted change stores seed-plus-change as version 1. A tenant that
never edits follows the seed of whatever app version is installed.

**The demo replay keeps the seed.** It depends on `CAST` homes by level index
(`app.js:139`). When the platform is unreachable and the demo plays, the tab
draws the seed, whatever is stored.

## 7. Versions and storage

Two tables, created idempotently in the store's constructor the way
`appearance.DbStore.__init__` does (`appearance.py:215`):

| Table | Columns | Key |
|---|---|---|
| `app__the-aw-office__world` | `tenant`, `rev BIGINT`, `doc TEXT` (JSON), `schema_version INT`, `updated_by`, `updated_at` | `(tenant)` |
| `app__the-aw-office__world_version` | `tenant`, `rev`, `doc`, `op TEXT`, `label TEXT NULL`, `pinned BOOL`, `updated_by`, `updated_at` | `(tenant, rev)` |

- **`rev` is the version and the only number.** Every accepted change adds 1.
  The live world is always the newest version. There is no live pointer and no
  separate generation.
- **Every version is kept as a full copy** in `world_version`, with who made
  it, how (`op`: the tool or `put`, `restore`, `settings`), and when.
- **Saving a version** means giving it a `label` and pinning it
  (`office_save_version`). A pinned version is never pruned. Up to 50.
- **Labels and pins have their own write path.** They are facts about a
  history row, not about the world, so they do not go through the change
  pipeline and the canonical JSON comparison does not apply to them. In one
  transaction under the same advisory lock: read the `world_version` row for
  `(tenant, rev)`, compare `label` and `pinned` with what was asked, and
  `UPDATE` only those two columns when they differ. The `world` row, `doc`,
  `rev`, `op`, `updated_by` and `updated_at` are untouched, no version is
  added, nothing is pruned and no signal goes to live tabs. The answer has
  its own no-change rule: the same label on an already pinned version returns
  `changed: false`. `pinned: false` unpins and keeps the label; the row then
  falls under normal retention at the next write. The 51st pin is refused
  with `limit`. An unknown or pruned `rev` is refused with `not_found`. The
  call is recorded in the app log with the actor, not in a column.
- **Version 0 cannot be labelled or pinned.** It is the seed shipped in the
  app: it has no history row, it is never pruned and it is always restorable,
  so a pin would protect nothing. `office_save_version` on `rev: 0` is refused
  with `not_stored`. That includes the default target on a tenant that has
  never edited, where the current version is 0; the message says the built-in
  tower is always available as version 0. No row is created to hold a label.
- **Loading a version** is two things. *View*: `office_get_world` with `rev`,
  or the Office opened with `?version=<rev>`, which draws that version's
  structure with no occupants and changes nothing. *Restore*: write that
  version again as the newest one (`office_restore_version`). `rev: 0` is the
  seed.
- **Retention:** the newest 200 unpinned versions and every pinned one. Older
  unpinned versions are pruned in the same transaction as the write that
  pushes them out. This is the one place "every version" has a ceiling; it is
  a code constant and a storage decision, section 15.
- **One transaction per change.** Through `ctx.db.session(...)`
  (`src/apps/db_tables.py:107`; precedent `research_search_app/deletes.py:51`),
  never `execute`, which commits each call alone. First statement:
  `pg_advisory_xact_lock(hashtextextended('the-aw-office:world:' || tenant, 0))`.
  Then: read the row, apply the change to the document, validate, write the
  row, insert the version, prune. The lock makes read-change-write safe when
  the caller sent no `expected_rev`; it is advisory because "no row" is a valid
  state.
- **Compare-and-swap is still offered.** A caller that sends `expected_rev`
  and is stale gets `conflict` and the current version. A world never stored
  reports version 0.
- **A change that changes nothing writes nothing.** Canonical JSON (sorted
  keys) before and after; equal means no new version and `changed: false`.
  This is what makes a retried call harmless.
- **No `.sql` migration.** Both tables are new and `ctx.db.create` is
  idempotent, so `"migrations": {}` stays (`aw-app.json:82`). Later shape
  changes bump `v` and are upgraded in the tolerant reader. If a migration
  file is ever added it must not contain `:word` (the runner passes SQL through
  `text()`).

## 8. How live clients get a change

The mechanism is the one the looks revision already uses.

1. **Signal.** `hub.py` gains `world_source`, a twin of `reload_source`
   (`hub.py:84`), read once per tick: one primary-key lookup returning `rev`.
   `status()` (`hub.py:153`) gains `world: {rev}`. Delivery is about 2 s on any
   worker; the worker that took the write pushes at once through a twin of
   `set_reload` (`hub.py:191`).
2. **Server reaction.** When `rev` differs from what the hub holds, it reads
   `rev` and `doc` together (one row, one statement, so they cannot disagree),
   compiles the rules, re-resolves every occupant, calls `reducer.rebase()`
   (`reducer.py:626`) and broadcasts a fresh snapshot. The snapshot gains
   `world: {rev}` and each occupant gains `b` and `f`. It does **not** carry
   the structure.
3. **Structure route.** `GET api/world/structure` returns the live document
   without `rules` and `fallback`, plus `rev`, behind the looks read gate
   (`routes.py:278-293`). `?rev=N` returns a stored version. The tab fetches it
   when the `rev` it has drawn differs from a status frame or a snapshot,
   rebuilds in place, then applies the snapshot. A snapshot for a `rev` the tab
   has not drawn is held, newest only, until that structure arrives.
   **Deltas are held with it.** Today the transport hands every delta to the
   scene at once and moves its cursor on (`live.js:52-54`, `:88-89`). Left
   alone, an arrival that follows a held snapshot would be drawn on the old
   layout and then wiped when the held snapshot replaces the roster. So a
   small pure gate, `frontend/worldsync.js`, sits between `live.js` and the
   scene:
   - `drawn`: the `rev` on screen. A snapshot whose `world.rev` equals it, and
     every delta while nothing is held, pass straight through, as today.
   - A snapshot for another `rev` is held and starts the structure fetch. From
     then on every delta is appended to a queue instead of being applied. The
     transport cursor keeps advancing; nothing is asked of the server again.
   - A newer snapshot replaces the held one and empties the queue. This is
     safe because the hub emits one snapshot per version and a snapshot is
     complete.
   - When the structure for the held `rev` is drawn: apply the held snapshot,
     replay the queued deltas with `seq` above the snapshot's, in order, and
     go back to passing through.
   - If the structure that arrives is for a newer `rev` than the held
     snapshot, keep it and keep holding: the snapshot for that `rev` is on its
     way and will find its structure already fetched.
   - **When it cannot replay, it asks for a fresh snapshot.** The queue passes
     2,000 deltas, the structure fetch fails three times, or 10 s pass with a
     snapshot still held: drop the held snapshot and the queue and call a new
     `resync()` on the transport. In poll mode that is the next request sent
     without `since`; in stream mode it is closing the `EventSource` and
     opening a new one, which starts with a snapshot and carries no
     `Last-Event-ID`. The old picture stays on screen meanwhile.
4. **Bursts.** An agent that makes 60 small edits produces 60 versions. The
   tab draws only the newest: it starts at most one rebuild at a time and
   skips to the latest `rev` when one finishes. `office_apply` (one version for
   many operations) is the recommended way and the tool descriptions say so.
5. **Old tabs.** `SNAPSHOT_VERSION` and `VIEWER_V` go to 3; a tab running
   older code reloads itself on the first v3 snapshot (`app.js:1981`).
6. **The broadcast page keeps drawing the seed** until card 8, which sends it
   the structure with every `text` part, name, label and id removed, so the
   page still cannot carry free text.

## 9. Rule matching

A rule matches when **every matcher it names** matches (AND). OR is two rules.
A matcher is `{"glob": "..."}` or `{"regex": "..."}`, always a **full match**,
case sensitive.

| Matcher | Tested against | Source |
|---|---|---|
| `agent` | the occupant's agent slug (for a workflow's own avatar, the workflow slug) | `run.agent` |
| `kind` | `agent` or `workflow` (plain value) | `run.kind` |
| `group` | the agent's group slug | roster (`reducer.py:121`) |
| `workflow` | slug of the nearest workflow run above the deciding run | walk `parent_run_id`, at most 16 hops |
| `caller` | agent slug of the direct parent run. `caller` + `agent` is the agent-to-agent rule | `Reducer._parent()` |
| `workspace` | **new.** The deciding run's execution workspace | `run.workspace` (section 4.2) |

`place` is `{"building": "<id>", "floor": "<id>"}` or, **new**,
`{"building": "<id>"}` alone: the occupant goes to that building and the
group layout picks the floor there, the way `auto` does in the first building.

Unchanged from v2:

- **Deciding run**: the occupant's most recently started active run. With no
  active run, the placement it already has stays.
- **Re-evaluated** when the session's set of active runs changes, when an
  unknown parent becomes known, when the roster changes the agent's group, and
  when the world version changes. Never on a timer.
- **Unknown context does not match**, and evaluation continues down the list.
- **Missing ancestors are fetched, with a bound**: `GET /api/runs/{id}?summary=true`
  for ancestors of deciding runs only, at most 10 per poll, up to 16 hops, into
  a lineage-only cache (2,000 entries, dropped on tenant flush) that must not
  go through `apply_runs`.
- **First match wins.** No scoring.
- **Fallback**: `{"mode": "auto"}` is today's group layout in the first
  building; `{"mode": "floor", "building", "floor"}` sends everyone unmatched
  to one floor.
- **Engine**: RE2 through `google-re2`. The Office runs inside the workspace
  API process and patterns are written by agents. If RE2 cannot be installed,
  regex matchers are refused at write and glob keeps working; there is no
  fallback to `re`.
- **Idle** occupants go to the idle seats of the building they are placed in.

Pure module `the_aw_office_app/placement.py`: `compile(doc)`,
`resolve(compiled, ctx)`, `explain(compiled, ctx)`.

## 10. Editing surfaces

### 10.1 Conventions for every MCP tool

- **No tool takes a tenant or a workspace.**
- **Every write takes** `expected_rev` (optional), `dry_run` (optional) and
  `actor` (optional label, 60 characters, cleaned like `clean_reason` in
  `reload.py:29`, stored as `mcp:<actor>`; a claim, not an identity).
- **Every write returns**

  ```json
  {"ok": true, "rev": 7, "changed": true, "dry_run": false, "warnings": [],
   "cost": {"instances": 1840, "special_materials": 9, "text": 3, "bytes": 41200},
   "diff": {"added": [], "removed": [], "changed": []}}
  ```

  A refused write returns `isError: true` with
  `{"ok": false, "code": "...", "errors": [{"path": "...", "message": "..."}], "rev": 7}`.
  Codes: `invalid`, `conflict`, `not_found`, `exists`, `limit`, `forbidden`,
  `disabled`, `unavailable`.
- **`dry_run: true`** runs the same code up to the store and returns the same
  answer. Nothing is stored and no viewer is told.
- **Ids are chosen by the caller**, so an upsert sent twice returns
  `changed: false` the second time.

### 10.2 MCP tools

Server `the-aw-office` on the existing route. 25 tools next to
`office_reload_clients`.

Read:

| Tool | Inputs | Returns |
|---|---|---|
| `office_get_world` | `rev?`, `include?` (any of `objects`, `rules`, `catalogues`) | the document (this **is** `world_and_rules.json`), plus computed values per floor: base height, height, seat count |
| `office_get_floor` | `building`, `floor` | the floor, its objects, its ordered seat list with coordinates |
| `office_list_catalogues` | `catalogue?` | `core` and the custom ones: every type with its parts count, bounding box, `gives`, `params`; every template with its object count |
| `office_get_limits` | none | the caps of 5.8, the current `defaults`, and the live world's cost against the caps |
| `office_list_versions` | `pinned_only?` | versions held: `rev`, `op`, `label`, `pinned`, `updated_by`, `updated_at` |
| `office_list_placements` | none | where every present session is and which rule put it there; `live: false` when the hub is not polling |
| `office_explain_placement` | `agent?`, `workflow?`, `caller?`, `group?`, `kind?`, `workspace?`, `doc?` | the building and floor that context would get, the rule that won, a per-rule trace |

Whole world and versions:

| Tool | Inputs | Does |
|---|---|---|
| `office_put_world` | `doc` | replaces the whole document. This is "by specification": write the file, put it |
| `office_update_world` | `town?`, `defaults?`, `fallback?` | changes the fields given |
| `office_save_version` | `label`, `rev?`, `pinned?` | names and pins a stored version (the current one by default) so it is never pruned; `pinned: false` unpins. History metadata only: no new version (section 7). `rev: 0` is refused with `not_stored` |
| `office_restore_version` | `rev` | writes that version again as the newest. `rev: 0` is the seed |

Buildings, floors, objects, catalogues:

| Tool | Inputs | Does |
|---|---|---|
| `office_upsert_building` | `building` (`id` and any fields), `position?`, `mode?` | creates or changes a building. A new one needs lobby, one office floor and roof; they may be empty |
| `office_delete_building` | `building` | refused for the first building and for one a rule targets |
| `office_upsert_floor` | `building`, `floor` (`id` and any fields), `position?`, `mode?`, `template?` | creates or changes a floor. A new floor has no objects unless `objects` or `template` is given |
| `office_delete_floor` | `building`, `floor` | refused for a lobby, a roof, the last office floor, a floor a rule targets |
| `office_upsert_objects` | `building`, `floor`, `objects` (1 to 100) | creates or changes objects by id |
| `office_delete_objects` | `building`, `floor`, `ids` | removes objects; unknown ids are ignored and reported |
| `office_upsert_catalogue` | `catalogue`, `types?`, `templates?` | creates a custom catalogue or merges entries into it by id |
| `office_delete_catalogue_entries` | `catalogue`, `types?`, `templates?`, `all?` | refused while objects use a type; the answer lists them |

`mode` is `upsert` (default), `create` or `update`.

Rules:

| Tool | Inputs | Does |
|---|---|---|
| `office_upsert_rule` | `rule`, `position?` | creates or changes a rule |
| `office_delete_rule` | `rule` | removes it |
| `office_reorder_rules` | `ids` | replaces the order; must list exactly the current ids |

Batch, validate, preview:

| Tool | Inputs | Does |
|---|---|---|
| `office_apply` | `ops` (1 to 200, each `{"op": "<tool name without office_>", ...}`) | applies every operation in order to one copy, validates once, stores **one** version. Any failure stores nothing and names the failing index |
| `office_validate` | `doc`, or `ops` | never writes. `valid`, `errors`, `warnings`, `cost` |
| `office_preview` | `doc`, or `ops`, or `rev` | never writes. Per building: heights, seat counts; per floor a top-down text plan (one character per 2 units); the diff against the live world; who would move; and for a stored `rev`, `preview_url` (the Office with `?version=<rev>`) |

There is no picture of an unsaved document: the Office renders in the browser
and this code runs in the API process. The text plan, the numbers and the cost
are what an agent reasons on. To look at something with eyes, apply it and
open the Office; if it is wrong, restore the previous version.

### 10.3 The JSON file

The document is the interface, not an export format with a second meaning:

- `office_get_world` and `office_put_world` over MCP.
- `GET api/world` (the full file, with rules) and `PUT api/world` over REST.
- Download and upload in the settings card.
- The seed in the package.

All four are the same shape and go through the same validator. A file
downloaded from one tenant and uploaded in another is valid there: the
document holds no tenant, no workspace binding and no credential. Rules in it
name agent, workflow and workspace slugs, which simply match nothing where
they do not exist.

### 10.4 The settings card

A panel in the app's settings, in the workspace's own settings page. Simple on
purpose.

- **Manifest.** Two entries in `contributes.settings_panels`: the existing
  settings form (`"schema_ref": "#/config_schema"`, the shape at
  `repos/aw-app-aws/aw-app.json:39`) and a window panel
  (`"window": "the-aw-office.settings"`, the shape at
  `repos/aw-app-agents-platform-runners/aw-app.json:83`). The window is
  declarative with one iframe onto `/api/apps/the-aw-office/settings`, like
  `windows/main.json`.
- **The page** (`frontend/settings.html`, `frontend/settings.js`) shows:
  1. the live version, who changed it and when, and its cost against the caps;
  2. **Download** `world_and_rules.json`;
  3. **Upload or paste** a file, **Validate** (errors with their paths,
     warnings, a summary of what would change), then **Apply**;
  4. the version list with **View** (opens the Office at `?version=`),
     **Restore** and **Name** (pin);
  5. **Reset to the built-in tower** (restore version 0).
- It has no per-object form and no drag and drop. Editing a desk means editing
  the file or asking an agent.
- **Confirmations are inline.** No `confirm()` and no modal: the page is an
  iframe.
- **REST behind it:** `GET api/world`, `GET api/world/versions`,
  `POST api/world/validate`, `PUT api/world`, `POST api/world/restore`,
  `POST api/world/versions/{rev}/pin` (body `{label, pinned}`, the metadata
  path of section 7; the card offers no Name button on version 0). Reads use
  the looks read gate. Writes
  use the looks write gate (`routes.py:305-322`: identity, live membership,
  role, CSRF) and are recorded as `settings:<sub>`.

### 10.5 Permissions

- **A `tools/call` for any world tool needs the workspace key**: verified
  claims with `api_key` true and `scoped` not set. Today's route lets a scoped
  key call a tool (`routes.py:256`); that stays true for
  `office_reload_clients` only.
- **Read tools use the same gate as write tools.** Rules name agents,
  workflows and workspaces.
- **A browser session cannot call tools** (`routes.py:253-263`).
- **A human switch.** One new setting next to `tower_name`:
  `layout_mcp_writes` (boolean, default true, "Allow agents to change the
  Office through MCP"). Off: every MCP write answers `disabled`; reads and the
  settings card keep working. Read lazily from `ctx.config` on each call.
- **Who can edit the town.** Any agent that reaches the host workspace's
  gateway, and any member of the host workspace with a write role. An agent
  that runs on another workspace of the tenant is *shown* in the town but
  cannot *edit* it unless it is given the host workspace's gateway.

## 11. Tenant isolation (hard rule: nothing crosses a tenant)

- **World rows are keyed by tenant.** Looks and reload rows keep
  `(tenant, workspace)`.
- **The tenant of a world call is the tenant of the stored credential, read on
  that call** (`ap_client.read_credentials`, `ap_client.py:69`;
  `token_tenant`, `:79`). Never `hub.tenant`, which can be stale. No
  credential: the call answers `unavailable` and nothing is read or stored.
  Nothing is ever stored under an empty tenant.
- **No tool, route or document field names a tenant.** The validator refuses
  unknown keys, so a document cannot smuggle one in.
- **A credential swapped to another tenant** leaves the old tenant's world in
  the table under its own key, unreachable from the new tenant. The hub
  already flushes all state on that swap (`hub.py:274-277`); the compiled
  world, the lineage cache and the `world` signal go with it.
- **`workspace` is a slug inside the tenant.** It reaches the hub from AP-MT,
  which filters by the token's tenant before anything else. It is used for
  matching only and is not sent to browsers.
- **Structure and rules are separated on the wire.** The snapshot carries
  `world: {rev}` and per-occupant building and floor ids. The structure route
  carries names, colours, shapes and catalogues, never rules. Rules are served
  only by `GET api/world` and the MCP tools.
- **Free text is bounded and inert.** Names, labels and `text` parts follow
  the `tower.py` rule and are drawn on a canvas or with `textContent`.
- **Shapes cannot reach out.** No field of a part can hold a URL or code
  (5.7).
- **The broadcast surface gets nothing new** until card 8, and then no text.
- **Tests that must exist:** two tenants on the memory store, every tool and
  route called under A sees and changes nothing of B; a credential swapped
  while the hub is stopped, then a write, lands under the new tenant; no
  credential stores nothing; a scoped key gets `forbidden` from every world
  tool; the structure route never contains the key `rules`; a document with a
  `tenant` or `workspace` key at any level is refused; `workspace` never
  appears in a snapshot, a delta or the structure.

## 12. Where it lands

Backend (`the_aw_office_app/`):

- `world.py` (new): the validator, the seed loader, the canonical form, the
  edit operations (one pure function each: document in, document out), the
  store protocol with a memory store and a Postgres store.
- `shapes.py` (new, pure): expand an object into primitives, bounding boxes,
  the cost count. The Python twin of the browser's expansion.
- `placement.py` (new): section 9.
- `preview.py` (new, pure): elevations, seat lists, the text plan, the diff.
- `sanitize.py:139`: `run()` keeps `workspace`.
- `mcp/handler.py:14-60`: becomes a tool table (name, schema, handler,
  needs-master flag). `office_reload_clients` keeps its behaviour.
- `routes.py`: `_world_tenant()` (credential tenant); `mcp_post` (`:246`)
  passes the caller's key class; the `api/world*` routes; `GET settings`.
- `plugin.py:34-44`: build the world store next to the looks and reload
  stores, with the same refused-grant fallback.
- `reducer.py`: an occupant gains `b` / `f` (`_admit` `:190`,
  `_occupant_view` `:661`); `apply_runs` (`:281`) re-resolves; `_parent`
  (`:353`) reads the lineage cache; new delta `relocate {occ, b, f}`;
  `snapshot()` (`:673`) gains `world: {rev}`. The reducer takes the compiled
  world as a plain argument and stays IO-free.
- `hub.py`: `world_source`, the push twin, `world` on `status()`, reload and
  rebase on a new version, the bounded ancestor lookup in `_poll` (`:295`),
  `_flush` (`:256`) drops the compiled world.
- `aw-app.json`: the tool names in `contributes.mcp.provides` (`:59-61`),
  `google-re2`, the setting, the settings window and the two panels.
- `frontend/world_and_rules.json` (new): the seed.
  `frontend/catalogues/core.json` (new): the `core` catalogue. Both are read
  by Python and by the browser, the `characters.json` arrangement
  (`appearance.py:25`).
- Untouched: `ap_client.py`, `answer.py`, `appearance.py`, `reload.py`,
  `stress.py`, `viewer.py`. `broadcast.py` only in card 8.

Frontend:

- `frontend/worldsync.js` (new, pure, no DOM): the hold, queue, replay and
  resync gate of section 8, step 3. `frontend/live.js` gains `resync()` and nothing
  else; its handlers stay as they are.
- `frontend/layout.js` (new): the stack from a list of heights, the catalogue
  loader, `expand(object)`, seat lists, the structure fetch. It,
  `worldsync.js` and the two JSON files must be added to `broadcast.STATIC` (`broadcast.py:142`) and to
  the streamer's scoped key in the release that imports them.
- `frontend/app.js`, one building from data:
  - `LEVELS` (`:105`) becomes data; `TOP`, `LOBBY`, `ROOM_ORDER` (`:1743`),
    `roomSlotsCache` (`:1745`) derive from it.
  - Every use of `FH` becomes the floor's own height. `levelY` becomes a
    running sum and stays continuous for a fractional index.
  - **`layoutLevel` (`:556`) loses its `switch`.** Every floor draws its
    objects through `expand`, which feeds `Batch.add` for boxes and four new
    instanced meshes for the other solids. `deskUnit`, `sofa` and `plant` move
    into `core.json` as parts.
  - `LOUNGE_BLOCKS` (`:168`) is replaced by the roof's `idle` objects.
  - `buildTower` (`:477`) becomes rebuildable: one parent group per building,
    disposed and rebuilt on a new version. `buildFloors` (`:1526`) loses its
    build-once guard.
  - `layoutLive` (`:1763`) seats rule-placed occupants on their floor and
    keeps the group algorithm for the rest.
  - `?version=<rev>` draws a stored version, structure only.
- Several buildings and the town (card 7): a `Building` object owns what are
  module globals today (`LEVELS`, `TOP`, `levelY`, `LV`, `HX` / `HZ`), its
  elevators, sign band and pit; the interior constants become offsets from the
  footprint's edges; `at`; `town.objects`; `planTo` (`:777`) gains a
  lobby-to-lobby street hop; camera, minimap (`:1369`) and floor panel get a
  building selector.
- `frontend/settings.html`, `frontend/settings.js`, `windows/settings.json`
  (new): the settings card.

## 13. Rejected, and why

New in v3:

- **Storing the world in AP-MT, as a tenant-level document.** Runner-up for
  decision 1. It is the only design where two workspaces of a tenant see one
  world, and AP-MT already owns the tenant boundary. Rejected now because the
  owner described one workspace building the town, because it adds a table, an
  API and a deploy to another repo before anything is visible, and because the
  live signal would need a second poll. I would switch when a second workspace
  of the same tenant needs to show the same town.
- **Keeping drafts (v2's spaces and activation).** Runner-up for decision 7.
  A draft lets an agent build and look before anyone sees it. Rejected because
  the owner chose live edits with saved versions, and drafts were where v2's
  races lived (pointer, generation, activation against edit). Dry run, the text
  preview, one-version batches and one-call restore cover the need. I would
  bring drafts back if live edits disturb viewers in practice.
- **Keeping code-drawn presets next to data floors (v2).** Answers 2 and 3
  rule it out: a tower that is partly code cannot be "built by specification".
- **Themes that fill a new floor.** Answer 3. A template copied at write time
  gives the same convenience and leaves the file explicit.
- **A richer shape language** (arbitrary meshes, glTF uploads, CSG, textures,
  images, per-part animation, parametric expressions). Each needs its own
  validator and its own cost model, and each is a way to put something
  unbounded or external into every viewer's browser. Six scaled solids, a
  colour, two named effects and short text reproduce today's tower and keep
  cost countable. I would add a primitive or a named effect before opening the
  format.
- **Types that contain types.** Nesting makes cost and bounds recursive. A
  template covers "a group of things".
- **Limits in the file.** A document that can raise its own caps has no caps.
  Defaults are in the file; caps are in code.
- **Overlap as an error (v2).** With free-form pieces it would refuse normal
  compositions, and nothing collides with furniture anyway.
- **The world as a file on disk that the app watches.** It reads well ("a
  json file") but the app runs in several worker processes, a file has no
  compare-and-swap and no history, and the host tree has been reverted under
  the app before. The file is the format; Postgres is the store.
- **The world in `config_schema`.** No history, not addressable over MCP, and
  an install pass has reverted a fresh config save before.
- **A full editor in the settings card or in the scene.** Answer 6 asks for a
  simple thing.
- **Keeping every version forever.** One megabyte per version with no ceiling
  is a disk incident waiting for a busy agent. Pinning keeps the ones that
  matter.

Kept from v2 and v1:

- **Normalized tables** (building, floor, object, rule rows): the invariants
  are cross-row; one document gives atomic edits and free history.
- **The structure inside every snapshot:** too large; the looks pattern
  already solved it.
- **Telling clients to reload the page** on a change.
- **Idempotency keys:** caller-chosen ids plus "no change writes nothing" give
  the same safety.
- **YAML.**
- **Resolving rules in the browser. Rules per agent only. Python `re` with a
  length cap. Hard floor capacity with overflow. Server-rendered preview
  images. Per-object permissions.**

## 14. Tests

- **Seed proof** (section 6): the recorded box list of today's tower equals
  the expansion of the seed; seat, spot and lounge positions equal in order.
- `world.py`: every error of 5.8 with a failing fixture and its JSON path;
  the section 5 example and the seed as positive fixtures; canonical form;
  a no-change write keeps the version.
- **Seed through the write validator**: the seed passes the validator used
  by `office_put_world` with zero errors, and its warnings equal
  `seed_warnings.json`. A pillar exactly as tall as the floor passes; one
  0.01 taller fails; an indoor object in the aisle warns `keep_out` and is
  stored.
- `shapes.py`: bounding box of every primitive at several rotations; a wall
  screen at `z = -12.3` passes and one through the back wall fails; cost
  counts; every cap refused one step past its value.
- **Two expansions agree.** One shared fixture file of objects; the Python
  expansion and the browser expansion (run in `node`) give the same primitives
  and the same bounding boxes.
- Store, against Postgres: two first writes at once give one version 1 and one
  conflict; two writes without `expected_rev` both land, in order; a stale
  `expected_rev` is refused; restore writes a new version; pruning keeps 200
  unpinned and every pinned one; the row and its version row are written
  together or not at all.
- Idempotency: every upsert, delete and restore sent twice returns
  `changed: false` the second time.
- Version metadata: pinning a stored version persists across a new store
  instance and leaves `rev`, `doc` and the version count unchanged; the same
  pin again returns `changed: false`; a pinned version survives pruning and
  an unpinned one is pruned at the next write past 200; `rev: 0` returns
  `not_stored`, with nothing stored and with something stored; the 51st pin
  returns `limit`.
- `office_apply`: all or nothing, failing index reported, one version.
- `dry_run`: same answer, store untouched, no status frame.
- Templates: a floor created from a template stores the copied objects; a
  later change to the template does not change the floor.
- `placement.py`: v2's list, plus `workspace` (match, no match, a run with no
  workspace never matches) and building-only `place`.
- Isolation: the list in section 11.
- Hub: a write on one worker changes `status.world` on another within one
  tick; a new version produces exactly one snapshot.
- Reducer: `relocate` exactly when placement changes; a fetched ancestor
  creates no occupant.
- `worldsync.js`, pure (`node`), with a structure response the test delays:
  a snapshot for a new version, then an arrival delta, then the structure.
  The arrival is on screen afterwards and was never drawn on the old layout.
  Also: a delta at or below the held snapshot's `seq` is not replayed; a
  second snapshot drops the first one's queue; 2,001 queued deltas or a
  failed fetch call `resync()` once; with nothing held, deltas pass through
  untouched.
- Frontend, pure (`node`): the stack with equal heights equals today's
  numbers; with mixed heights it is monotonic, continuous and its inverse
  round-trips.
- Frontend, live: repeated rebuilds do not grow GPU memory; a burst of 60
  versions ends on the newest with no more than a handful of rebuilds; frame
  rate at the caps on the low-quality path.
- Settings card: upload an invalid file shows the error paths and stores
  nothing; apply, restore and pin work with a write role and are refused
  without one; no CSRF token, no write.
- MCP: `tools/list` schema for every tool; the gateway lists them after
  install; a scoped key is refused; `layout_mcp_writes` off refuses writes.

## 15. What this makes harder later

- **One host workspace per tenant.** A second Office in the same tenant has a
  second world. Fixing that later means moving the store into AP-MT (the
  runner-up) and migrating the rows.
- **A per-viewer workspace filter** (the old Phase 4 promise) is now a filter
  over occupants of a shared town, and building names are tenant-wide text
  that such a filter cannot hide.
- **The catalogue is an API.** Stored worlds name `core` types and their
  params. A type can gain a param; it cannot lose or rename one without an
  upgrade step in the tolerant reader. The same holds for primitive fields.
- **Every app release can move the seed.** Tenants that never edited follow
  it; tenants that edited do not. A fix to the default tower does not reach an
  edited world.
- **Two expansions** (Python for validation and cost, JavaScript for drawing)
  must stay equal. The shared fixture is the guard; it has to grow with every
  new primitive.
- **Coordinates are absolute in the floor.** A footprint change moves the
  walls and the keep-out zones. An object left outside the new footprint
  makes the write fail (validated as a whole); an object left in a keep-out
  zone only warns.
- **Live edits are visible at once.** A wrong edit is on screen until someone
  restores. There is no "prepare, then publish".
- **Seat order is document order.** Reordering desks moves people.
- **Placement is per session and context dependent**: the same agent can be on
  two floors at once.
- **Storage:** up to 250 versions of up to 1 MB per tenant in the host
  workspace's Postgres (250 MB worst case, a few megabytes in practice).
- **A native dependency** (`google-re2`) enters an in-process app.
- **`IDLE_CAP = 88`** is a ceiling shared by all buildings.

## 16. Risks for the Coders

- **Tenant.** World calls take the tenant from the credential on each call.
  Copying `_reload_clients` (`routes.py:231`) copies its `hub.tenant`
  shortcut.
- **The key is the tenant alone.** The looks and reload stores next door use
  `(tenant, workspace)`; do not copy their key.
- **`workspace` must not leak.** It is kept by `sanitize.run()` for matching.
  `_occupant_view` (`reducer.py:661`) and every delta are allowlists; keep it
  out of them and test for its absence.
- **The MCP gate is per tool.** The route-level `has_key` (`routes.py:256`)
  admits scoped keys.
- **One locked transaction per change** (section 7). A version row written in
  a second call can be lost.
- **`near()` and the demo cast** (`app.js:559-560`): today a desk is skipped
  when a cast member's home is close. The recorded fixture must be taken with
  the cast in place and the seed must reproduce the result, or the demo and
  the live tower differ by a few desks.
- **`FH` is everywhere and some uses are not floor heights** (camera and click
  math). `lvlOfY` (`app.js:127`) must stay the exact inverse of `levelY`.
- **Lifts move in level-index units** (`app.js:799`): convert the speed to
  world units or a car speeds up through a tall floor.
- **Rebuilding leaks.** `buildTower` never disposes materials, textures or
  instanced meshes because it runs once. `matCache` (`app.js:272`) grows with
  every colour; with agent-chosen colours it must be scoped to a build and
  cleared.
- **Special materials are draw calls.** Count them the way `Batch` does
  (`app.js:285`): plain colours merge, everything else does not. A validator
  that counts differently from the renderer makes the cap meaningless.
- **`rt.scrMat` and `W.poolMat` are shared objects** that the frame loop
  animates. `fx` must map onto those same shared materials, not create one per
  part.
- **A held snapshot.** The tab must not apply a snapshot whose version it has
  not drawn, and must not apply the deltas that follow it either: `live.js`
  dispatches them at once and advances `st.seq`, so a resume cursor is no way
  to get them back. They go through `worldsync.js` (section 8, step 3).
- **New frontend files** go into `broadcast.STATIC` and the streamer's scoped
  key before the release that imports them (the `dj.js` trap,
  `docs/the-aw-office.md:214`).
- **An idle hub does not poll**, so a world written while nobody watches is
  loaded when the next viewer arrives. Tools that describe the present must
  say `live: false`.
- **`mcp.json` is rewritten only when its entry changes**
  (`self_register.py:39`). "The tools appear through the gateway" is an
  acceptance check.
- **The settings page is an iframe:** no modals, and it needs its own
  `body { padding: 12px }`.
- **A settings window may replace the gear's form.** Whether a window panel
  and a schema panel show side by side is not verified (section 18); `tower_name`
  and `layout_mcp_writes` must stay reachable either way.

## 17. Implementation cards (for the Product Owner to create)

Design only so far; none of these exist. Order is dependency order. Each card
ships on its own and leaves the Office working. All are in
`aw-app-the-aw-office`.

1. **World spec core: file format, validator, seed, versions.**
   `world.py`, `shapes.py`, `preview.py`, `core.json`, `world_and_rules.json`,
   the two tables, the caps, the cost count. No route, no visible change.
   Depends on: nothing.
   Acceptance: the seed proof of section 6 passes (today's recorded box list
   equals the expanded seed, seats in order); the seed passes the write
   validator with zero errors and its warnings equal the recorded list; every
   error of 5.8 has a failing fixture; a label or pin on a stored version
   persists without a new version and version 0 refuses it; the store tests of section 14 pass against Postgres; two-tenant
   isolation on the store; an install with nothing stored reports the seed at
   version 0.
2. **MCP tools and read routes for the world.**
   The tool table, the per-tool gate, the credential tenant,
   `layout_mcp_writes`, every tool of 10.2 except the three rule tools,
   `office_list_placements` and `office_explain_placement`; `GET api/world`,
   `GET api/world/versions`; a skill telling agents how to build a world.
   Depends on: 1. Parallel with 3.
   Acceptance: tools listed and callable through the gateway on the live
   workspace; a scoped key refused; over MCP, an empty floor of height 9.6 is
   added, furnished from a template and with one inline shape, a custom
   catalogue type is defined and placed, the version is named, an older version
   is restored; every write repeated returns `changed: false`; a write past a
   cap is refused with `limit`.
3. **Live signal and structure route.**
   `world_source`, `status.world`, snapshot `world: {rev}`, version 3,
   `GET api/world/structure`.
   Depends on: 1. Parallel with 2.
   Acceptance: a write on one worker changes the status frame on another
   within one tick; the structure never contains `rules`; an old tab reloads
   once.
4. **Draw the world from the file (one building).**
   `layout.js`, `worldsync.js` and `resync()` in `live.js`, the five primitives beside `box`, `fx`, the `switch` removed
   from `layoutLevel`, per-floor heights, the lounge from `idle` objects,
   rebuild in place, `?version=`, the camera range from the building height.
   Depends on: 3. Parallel with 2, 5 and 6. Its live checks need 2 merged.
   Acceptance: with nothing stored the tower is today's (the fixture is equal
   and a screenshot comparison agrees); a floor height changed over MCP shows
   without a page reload; an empty floor is empty and agents stand; a floor
   shows exactly its objects and agents sit at its seats; an agent that arrives
   while the new structure is still loading is on screen afterwards (the
   `worldsync.js` test of section 14); a burst of 60 edits settles on the
   newest; repeated edits do not grow GPU memory; frame rate
   holds at the caps on the low-quality path, or the caps are lowered in this
   card.
5. **Settings card.**
   The settings window and panels, `settings.html`, `settings.js`, the REST
   write routes.
   Depends on: 2. Parallel with 4 and 6.
   Acceptance: from the workspace settings page a member with a write role
   downloads the file, uploads an edited one, sees validation errors with
   paths for a broken one, applies a good one, names a version, views and
   restores an older one, and resets to the built-in tower; a member without
   the role can read and cannot write; `tower_name` and `layout_mcp_writes`
   are still reachable.
6. **Placement rules across the tenant's workspaces.**
   `placement.py`, RE2, the rule tools, `office_explain_placement`,
   `office_list_placements`, `sanitize.run` keeps `workspace`, the `workspace`
   matcher, building-only `place`, reducer `b` / `f` and `relocate`, the
   ancestor lookup, seating by floor.
   Depends on: 3. Parallel with 4 and 5. Visible once 4 is merged.
   Acceptance: a rule moves a running agent to the named floor; a `workspace`
   rule moves runs that executed on workspace `fredericowu` and leaves runs of
   workspace `aw` where they were, on the live tenant; first match wins;
   `workspace` appears in no snapshot or delta; the section 14 reducer and
   lineage tests.
7. **Several buildings and the town.**
   The `Building` refactor, `at`, `footprint`, `town.objects`, `scene: plain`,
   the street hop, the building selector, the camera.
   Depends on: 4. Building-level rules need 6.
   Acceptance: two buildings with different floor counts, heights and
   footprints; an agent placed in each by a rule; an agent walks between
   lobbies; frame rate within the current budget on the low-quality path.
   The expensive card. A UX-Proto pass on the street and the selector first is
   recommended, and its size is a Product Owner conversation.
8. **Broadcast page draws the tenant's world, with no text.**
   A text-free structure for `broadcast.py`, the new files in its static list
   and scoped key.
   Depends on: 4. Parallel with 5, 6 and 7.
   Acceptance: the OBS page shows the same buildings and furniture as the
   Office; its payload contains no name, label, id or `text` part; `/state`
   keeps its closed schema.

What can run at the same time: after 1, cards 2 and 3 together. After 3,
cards 4 and 6 together, and 5 as soon as 2 is in. Cards 7 and 8 after 4.

Also for the Product Owner, not a card of this design: Office v2 Phase 4
(card `42f5bf3b-9510-810f-98ff-d2c4065e5fb3`) rests on "building = workspace"
and a per-viewer filter. Section 4.4 explains why it needs to be rewritten or
closed.

## 18. Not verified

- That the seed can reproduce the tower exactly. The reading of `layoutLevel`
  says yes; the proof is card 1's first test and it may add `core` types.
- The caps in 5.8. They are sized from today's tower, not measured.
- Where the inner face of the back wall is, to the decimal (5.8 rule 5).
- That a schema panel and a window panel show together in the settings page.
- That `google-re2` installs on every target image.
- Frame rate with more than one building.
- Whether the gateway forwards anything that identifies the calling agent
  (assumed not, which is why `actor` is a label).
- That the gateway refreshes `tools/list` without a restart when an
  already-registered server gains tools.
- That every run the Office shows carries a workspace. `Run.workspace` is null
  for older runs and for runs with no override (`models.py:735-741`); such a
  run matches no `workspace` rule, by design.
