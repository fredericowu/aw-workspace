# The AW Office: which 3D framework fits the world spec

Design id: `office-framework-options-v1`. Opinion and research only: no code, no new cards.
Card `4345bf3b-9510-8169-bed9-f6a69989f092`. Companion to
`docs/design/the-aw-office-layout-rules.md` (`office-world-spec-v3`, PR #86).
Sources read on 2026-12-12: each project's GitHub repository (API, README, schema
files, package files), the npm registry and jsDelivr. The Office was read at
`tekflox/aw-app-the-aw-office` `origin/master` 44cc9ee (v0.43.0).

## 1. Recommendation

**Stay on plain three.js and keep our own `world_and_rules.json`. Adopt none of the
five runtimes.** Borrow two ideas, no code:

1. From Tiny World Builder: publish the format as a JSON Schema file that agents
   can read, kept equal to the validator by a test.
2. From MML: nothing to build now. If we ever want the world to open in another
   viewer, write a one-way exporter (world to MML or glTF) at that point.

Why, in one paragraph: what we want is a validated JSON file that agents edit, a
tenant-private store with versions, and cheap drawing on an iPad and in OBS. None
of the five gives us the first two; all five replace only the drawing layer, which
is the part that already works and is already cheap. Each one would cost a rewrite
of about 3,500 lines of working frontend before card 4 could start, and four of
the five draw one object per element where our code batches the plain boxes of
each floor into one mesh.

What would change this call: a need for VR headsets (then A-Frame), a need for
visitors walking around as avatars with voice and chat (then MML), or a need for
imported 3D models with physics and heavy materials (then PlayCanvas engine). None
of these is in the owner's decisions today.

Runner-up: A-Frame. It is the only one that is three.js underneath, MIT, light,
and able to redraw in place by changing attributes. It still loses, see section 4.

## 2. What each option is (verified)

| Option | What it is | License | Latest release | Last commit | Size of community |
|---|---|---|---|---|---|
| three.js (today) | 3D drawing library. We vendor r160 (released 2023-12-22) | MIT | r187, 2026-10-30 | 2026-12-12 | 120,933 stars; 171 M npm downloads a month |
| MML (`mml-io/mml`) | HTML-like tags for 3D (`m-cube`, `m-model`, 22 tags) plus "Networked DOM": the document runs on a server and browsers mirror it | MIT | v0.26.1, 2026-03-12 | 2026-03-11 | 137 stars; 1,716 npm downloads a month (`@mml-io/mml-web`) |
| Tiny World Builder (`jasonkneen/tiny-world-builder`) | A finished voxel island editor (terrain cells, houses, trees, animals), one HTML file of about 29,000 lines. An app, not a library | AGPL-3.0 | no releases, no tags | 2026-12-12 | 1,667 stars; created 2026-05-10; one main author |
| JanusXR / JanusWeb (`jbaicoianu/janusweb`) | A browser for linked VR rooms written in its own markup, with avatars and shared presence. Built on three.js and its own engine (`elation-engine`) | MIT | v1.7.6, 2026-08-24 | 2026-09-11 | 208 stars; 2,858 npm downloads a month; one main author (2,303 commits, next 31) |
| A-Frame (`aframevr/aframe`) | HTML tags for 3D and VR on top of its own bundled three.js build (`super-three` 0.185.0) | MIT | 1.8.0, 2026-06-24 (the one before: 1.7.1, 2025-04-01) | 2026-07-13 | 17,743 stars; 168,173 npm downloads a month |
| PlayCanvas (`playcanvas/engine`, `playcanvas/editor`) | A full game engine (WebGL2 and WebGPU) plus a cloud editor | MIT (engine and editor frontend) | engine v2.24.4, 2026-12-09; editor v2.36.11, 2026-12-10 | 2026-12-12 | 17,474 stars; 880,163 npm downloads a month |

Download size as published (bytes): three r160 minified 670,681 (our vendored
copy is 1,272,972 unminified); A-Frame 1.8.0 minified 1,323,403; PlayCanvas
2.24.4 minified 2,897,108; MML standalone web client 0.26.1 11,404,248.

Facts that decide things:

- **MML is HTML with scripts, not JSON.** Its schema is XSD. A document normally
  carries a `<script>` that changes it. Our format forbids scripts by construction
  (layout doc section 5.7). Its primitives are cube, sphere, cylinder, plane,
  model, label, image, video, audio, light; no cone and no wedge.
- **MML has two modes.** Its README says "Networking is optional". In the
  browser-local mode the page holds the document and our own code changes the
  tags when the Office's update signal arrives; no extra server. In the shared
  mode the document runs on a Node server (`networked-dom-server`) and browsers
  mirror it. Only the shared mode adds a server next to our Python app.
- **MML's three.js adapter batches only duplicate meshes inside loaded models**
  (`packages/mml-web-threejs/src/ThreeJSAutoInstanceScene.ts`, header comment).
  A code search finds no other batching in the repository.
- **Tiny World Builder's world is a grid of cells** (8x8 to 20x20) with a fixed
  list of terrain and object kinds (`world.schema.json`, version 4). It has no
  floors, heights, towers or free shapes. Login is Netlify Identity or a crypto
  wallet. AGPL-3.0 means that if we ship any of its code in the Office, we must
  offer the source of the whole combined frontend to every user who loads it.
  `tekflox/aw-app-the-aw-office` is a private repository.
- **JanusWeb's defaults point at third parties.** The README loads the script
  from `web.janusvr.com` and lists `networking: true` with presence server
  `wss://presence.janusvr.com:5567/` as defaults. Both would have to be turned
  off and self-hosted.
- **A-Frame has no batching in its core** (code search for `InstancedMesh` under
  `src/`: zero hits). One entity is one object. It also brings its own three.js,
  so our vendored copy would have to go and every direct call move to
  `AFRAME.THREE`.
- **The PlayCanvas editor runs on playcanvas.com.** Its README says the editor
  "can be accessed at https://playcanvas.com" and that local development loads a
  local frontend into a scene on playcanvas.com. Its MCP server works "through
  an open Editor session". So editing through it puts the world on their cloud.
  Only the engine is usable under our tenant rule.

## 3. What the Office has today (read, with paths)

- The scene is 3,561 lines of JavaScript in ten files; `frontend/app.js` is
  2,248 lines with 154 functions and imports three.js directly.
- Each floor batches its plain-colour static boxes into one mesh and creates
  separate batches for special materials (`frontend/app.js:281-298`,
  `frontend/app.js:485-522`). So today's tower costs a few meshes per floor,
  not one for the whole world. The layout doc's budget (plain colours share one
  mesh per primitive kind, section 5.8) is a target for card 4, not what exists.
- Quality drops by itself on a slow GPU (shadows off, lower resolution:
  `frontend/app.js:2139-2154`), and a "lite" mode starts lower with a frame cap
  (`frontend/app.js:316`).
- The OBS page is the same scene: `frontend/broadcast.js:4` imports `app.js`,
  fed only four band numbers and no names. Its files are an explicit allowlist
  (`the_aw_office_app/broadcast.py:142-146`).
- Characters, lifts, the rooftop DJ, the wardrobe and the inspect drawer are all
  code against three.js objects (`app.js:643`, `app.js:681`, `dj.js`,
  `wardrobe.js`, `characters.js`).

## 4. Comparison

Scale: good, ok, poor. "Rewrite" means the 3,561 lines of section 3.

| Criterion | three.js + our JSON | MML | Tiny World Builder | JanusWeb | A-Frame | PlayCanvas |
|---|---|---|---|---|---|---|
| Declarative, validated JSON that agents edit over MCP | good: it is the design | poor: HTML and scripts, XSD; our rules, seats and caps still need our validator | poor: JSON, but a cell grid that cannot describe a tower | poor: its own markup | ok: we translate JSON to tags ourselves | poor with the engine (no scene format we would use); the editor format lives in their cloud |
| Live redraw in place | ok: card 3 and 4 build it | good: browser-local mode redraws when our code changes the tags, with no extra server; the shared mode needs a Node server beside the app | not a feature we can reuse | built for shared rooms, not for our feed | good: change an attribute, the scene follows | ok: we build it, as with three.js |
| Drawing cost, iPad and phones | good: one mesh per floor for plain boxes, quality steps already there | poor: one object per tag, 11 MB client | not applicable | poor: heavy client built for VR rooms | poor to ok: one object per entity, thousands of DOM nodes at our caps | ok: strong engine, 2.9 MB before our code |
| OBS and the text-free page | good: same code, already works | poor: second runtime to allowlist; text-free is still our job | not applicable | poor | ok: works in a page; adds its own VR button and loop | ok |
| Tenant isolation, no third-party hosting | good | ok: self-hostable, but a new server to isolate per tenant | poor as shipped (Netlify accounts); fine only as ideas | poor by default, ok after disabling presence and self-hosting | good | engine good; editor poor (their cloud) |
| License | MIT | MIT | AGPL-3.0: do not ship its code | MIT | MIT | MIT |
| Lock-in and rewrite | none | high: rewrite, plus characters and lifts stay custom | not usable as a base | high: rewrite inside someone else's browser model | medium: rewrite as components, lose direct control of the renderer | high: full rewrite in another engine |
| Maintenance risk | low: largest community; we are 27 releases behind, by choice | high: quiet for 9 months, small user base, version 0.x | high: 7 months old, no releases, one author | high: one author | medium: slow release rhythm (15 months between the last two) | low |

Effort against the eight cards of layout doc section 17. "Same" means the card
is built as written.

| Card | three.js + our JSON | MML | A-Frame | PlayCanvas engine | JanusWeb | Tiny World Builder |
|---|---|---|---|---|---|---|
| 1 World spec core | same | bigger: second schema to keep in step | same | same | same | not applicable |
| 2 MCP tools | same | same | same | same | same | not applicable |
| 3 Live signal | same | same in browser-local mode; replaced by a Node server only in the shared mode | same | same | same | not applicable |
| 4 Draw from file | same | rewrite first, then a JSON to MML translator | rewrite first, then a JSON to tags translator | rewrite first | rewrite first | not applicable |
| 5 Settings card | same | same | same | same | same | not applicable |
| 6 Placement rules | same | same | same | same | same | not applicable |
| 7 Several buildings | same | harder: draw cost grows per tag | harder: draw cost grows per entity | same after the rewrite | harder | not applicable |
| 8 Broadcast page | same | bigger: new files, new server path | bigger: new bundle in the allowlist and scoped key | bigger: same reason | bigger | not applicable |

Cards 1, 2, 3, 5 and 6 are Python and do not care which library draws. That is
the main finding: a framework only touches cards 4, 7 and 8, and there it adds a
rewrite and removes nothing.

## 5. Rejected, and why

- **A-Frame (runner-up).** Good fit for live updates and MIT. Rejected because
  it draws one object per entity where we batch, puts thousands of custom
  elements in the page at our caps (6,000 objects, up to 64 parts each), takes
  over the render loop that our quality steps use, and replaces our three.js
  with its own build. We would switch if VR became a goal.
- **MML.** The idea closest to ours: a declarative world on a server, mirrored
  live. Rejected because the document is executable HTML, the project has been
  quiet since March 2026, and it has no answer for seats, floors, rules,
  versions or caps. Its shared mode would also add a Node server to a Python
  app; its browser-local mode would not, but then MML is only a second way to
  write what our own drawing code already does. We would look again if we
  wanted visitors inside the world.
- **PlayCanvas.** The healthiest project here. Rejected because its strength is
  the cloud editor, which breaks the tenant rule, and the engine alone is a full
  rewrite for no gain on a scene made of coloured boxes.
- **JanusWeb.** A browser for VR rooms with shared presence. Wrong shape, one
  maintainer, third-party defaults.
- **Tiny World Builder.** An app for voxel islands, AGPL, no releases. Only its
  way of publishing a schema for AI tools is worth copying, as an idea.
- **Changing our JSON to look like MML or A-Frame attributes.** It buys no
  compatibility unless we also run their runtime, and it would reopen a format
  the owner approved today.

## 6. What changes in the card plan

- **Dropped: none. Merged: none. Order: unchanged.**
- **Card 1, one optional addition** (Product Owner's call): ship
  `world.schema.json` (JSON Schema, unknown keys refused) next to the Python
  validator, with a test that both accept and refuse the same fixtures, and
  hand it to agents in the card 2 skill. The Python validator stays the
  authority, because caps, seats and cross-references cannot be said in JSON
  Schema.
- **Card 4, one sentence to add to its acceptance:** record draw calls and frame
  rate at the caps on an iPad and in OBS. The doubt left is our own caps, not
  the library.
- **Not a card of this plan:** moving the vendored three.js from r160 to a
  current release. Nothing here needs it.

## 7. What this makes harder later

- No VR and no walking visitors without real work. Both are easier in A-Frame
  or MML.
- Our format is ours alone. No outside tool opens it, and every new primitive
  or effect is our code. An exporter is the way out, and it is not built.
- We keep owning a 2,248-line scene file with global state; card 7 still has to
  refactor it (layout doc section 15).

## 8. Cheapest spike to settle the remaining doubt

Half a day, one throwaway HTML page, no app code. Two fixtures, both at the
budgets of layout doc section 5.8, because the object count alone does not
load the renderer:

- **Card 4 fixture (one building):** 15 floors, 400 objects per floor (6,000
  objects), expanded to the full 30,000 primitive instances, with 64 special
  materials and 200 `text` parts.
- **Card 7 fixture (eight buildings):** the same world totals spread over 8
  buildings.

Draw each three ways: our batched boxes on three.js r160, the same world as
A-Frame 1.8.0 entities, and optionally as browser-local MML tags in its
three.js viewer. Record draw calls, frame rate and memory on an iPad and in an
OBS browser source (`obs_bench`). If our path is not clearly ahead, or it
cannot hold frame rate, reopen this document. If it is ahead, the question is
closed; the one-building result sets card 4's caps and the eight-building
result sets card 7's.

## 9. Not verified

- No frame rate or draw call was measured for any option. Every performance
  statement here is reasoned from how each library draws.
- That MML draws one object per primitive tag: inferred from the one batching
  file and a code search, not from reading every element.
- That "Tiny World Builder" means `jasonkneen/tiny-world-builder`. I did not
  run it. The AGPL reading is mine, not legal advice.
- PlayCanvas editor pricing and self-hosting terms (seen only in a search
  result), and its engine's batching features (not re-read).
- JanusWeb's markup tag set, and whether its networking switches off cleanly.
- Which community batching component for A-Frame is maintained.
- The effort to move our code from three.js r160 to r187.
- npm and star counts are a snapshot of 2026-12-12.
