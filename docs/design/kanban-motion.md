# Kanban Motion: Planned-to-Done on the Agents Kanban board

**Parent card:** `4275bf3b-9510-8180-be5d-f25dfe154839` (Kanban Motion: extend
Kanban Sweep to pull Planned cards and keep them in motion until Done).
**Delivery cards:** KM1 to KM7 under that parent. This doc is KM7
(`4275bf3b-9510-81b2-860c-cf3137208a1d`).
**Design of record:** three `DESIGN v1` comments on the parent card, ref
`design-4275bf3b-kanban-motion`, Architect run `e2c8e1191b9741a1b41f6a7f033b792a`,
2026-11-29.
**Status:** live as of 2026-12-01. Frederico approved go-live. One known gap
is recorded in section 9 and is not resolved.

This describes what shipped, read from the code and the live records on
2026-12-01, not what was planned. Section 8 lists every place the shipped
behaviour differs from the design.

## 1. The decision

Frederico (Telegram, 2026-11-29): the Kanban Sweep should also take cards in
Planned and keep them in motion, as "the generic framework that would get
things from planned to done".

Kanban Motion is **one operation Plan firing one dag workflow**, both slugged
`kanban-motion`, with deterministic steps and no LLM when nothing is eligible:

1. a WIP gate (`planned_intake` check),
2. **Planned intake**: pull Planned cards into In Progress and dispatch their
   children one at a time,
3. the existing **attention sweep**: one Project Manager driver run per stale
   In Progress or Need Human card.

The Plan runs on a 6 hour cadence (`cadence_seconds` 21600).

## 2. Where it lives

| Piece | Location |
|---|---|
| Intake engine | `repos/aw-app-agents-platform-runners/agents_platform_runners_app/kanban_dispatch.py`: `sweep_planned`, `_parent_skip`, `_pick_child`, `_execute_intake`, the `PLANNED_*` constants, the dispatch journal and the tick lock |
| REST door (the only live one) | `routes.py`: `POST /kanban/sweep-planned` (execute-secret guarded; reached as `/api/apps/agents-platform-runners/kanban/sweep-planned`) |
| Preview door | `work_loop.py`: the `planned` loop in `LOOP_FUNCS`. Always a dry run, whatever the caller asks |
| Attention side | `kanban_dispatch.py`: `sweep_attention`, the `epic-managed-by-intake` skip, `build_driver_input` |
| Workflow | live record `kanban-motion` (dag), nodes `intake`, `planned`, `check`, `sweep` |
| Plan | live record `kanban-motion` (id `7528318ef83d4b61b6cfb281f405dce0`, kind `operation`) |
| `Repo` board property | `aw-app-notion` v0.60.0 (KM4) |

Workflow graph as it runs now:

```
intake   gate  check=planned_intake                  (WIP brake, visible on the iteration)
planned  http  POST .../kanban/sweep-planned          needs: intake
                body {"dry_run": false, "iteration_plan_slug": "kanban-motion"}
check    http  GET  .../notion/kanban/cards-need-attention?limit=25&reping=true
                condition json.has_work
sweep    http  POST .../kanban/sweep-attention        needs: check
                body {"limit": 25, "plan_slug": "kanban-motion"}
```

A blocked gate skips `planned` (its dependent) and nothing else: `check` and
`sweep` still run, so stale cards keep getting driven while intake is braked.
The Plan has `planned_intake_gate_enabled: true`, threshold 20.

Rollback copies of the workflow and Plan from before go-live are in
`/opt/aw-workspace/.tmp/km6/` (`workflow_before.json`, `plan_before.json`).
Before go-live the `planned` node did not exist and `intake` was a recorder
only.

## 3. What one live tick does

Order inside `sweep_planned(dry_run=False)`:

1. **Refuse unless inside a running iteration.** `dry_run=false` needs
   `iteration_plan_slug` naming a Plan with a running iteration, else
   `PlannedIntakeRefused` (HTTP 409) before anything is touched. A second live
   tick at once is also refused (an `flock` on
   `data/agents-platform-runners/planned-intake.lock`, so it holds across
   worker processes).
2. **WIP brake**, read once, before any move: Need Human + In Progress above
   the threshold (20) blocks intake. A truncated or unreadable count fails
   closed (blocked). This is the second enforcement of the brake: the gate
   node is the first, and the in-function check means a manual call to the
   route cannot bypass it.
3. **24h token budget**: sum of `TotalTokens` over the cards intake dispatched
   in the last 24 hours. At or over 100M, or an unreadable journal, blocks new
   dispatches (fails closed).
4. **Continuation first**: for each In Progress parent that has children,
   dispatch its next open child. Finish what is started before spending on new
   pulls.
5. **Pulls**: for each eligible Planned parent, in priority then age order,
   move it to In Progress, stamp `PlanSlug` only if it was empty, add one
   comment naming the iteration, and dispatch its next child.
6. **Intake record** (corrected by card 4295bf3b; the earlier `intake-pulled`
   / `intake-dispatched-<agent>` annotations were never rendered by the ledger
   reader and shared a key space with the attention sweep, so they are gone):
   one row per evaluated candidate (pulls, skips, caps, In Progress
   continuations) goes to the iteration's own `intake` record through
   `POST /api/plans/{slug}/iterations/{id}/intake`. Dry runs persist rows only
   when `iteration_plan_slug` resolves to a running iteration; the default
   empty-body preview returns its rows in the response only. Every call is one
   intake tick with its own `tick_id` (design v2): the rules below (first
   evaluated write per card wins, mode fixed by the first write, one outcome
   per card) apply per tick, so a preview and a live tick, or two live ticks,
   can share an iteration. An identical outcome replay is acknowledged, a
   different one is a stored 409, and an iteration keeps at most 12 ticks (a
   new tick drops the oldest dry-run tick; when all 12 are live, the next
   evaluated write is a stored 409, so that tick returns `ledger_blind` with no
   board writes and intake stays blind for the iteration). The evaluated
   rows are written once per tick before any board write; each live row's outcome is
   written right after its actions. Live acts only on rows AP-MT accepted. If
   the evaluated-row write fails, the tick returns `ledger_blind` before any
   board write. If an outcome write fails twice, the tick returns
   `ledger_blind` and stops further writes; earlier board changes and
   dispatches still stand and need reconciling. The ledger reader shows intake
   as a separate intake section, flagging cards that are also attention rows.

A child goes through `sweep_ready`'s single-card path, so it gets the same
claim, dispatch fence, size-hold check, agent validation and run id stamp as
any other dispatch. It goes to its own `AgentSlug`, else the workspace default
coder.

The route answers after at most 24 seconds. If the tick is still running it
returns `{"ok": true, "pending": true}` and the tick finishes in the
background; the result is then on the iteration ledger and the cards.

## 4. Eligibility

Each rule is a fact read from the board, not a judgment (`_parent_skip`). A
Planned card is **not** pulled when:

| Skip reason | Meaning |
|---|---|
| `decision-tag` | Carries the tag `decision`. This is how "needs a human decision" is detected |
| `qa-findings-card` | Carries the `qa-findings` tag |
| `parent-is-planned` | Its parent card is itself Planned; it moves when the parent does |
| `plan-pulls-its-own-cards` | Its `PlanSlug` names an **active** Plan whose follow-up workflow is `plan-motion` (that Plan pulls its own cards). Any other `PlanSlug` is pulled and left as is |
| `pending-ask-human` | It has a pending `ask_human` question |
| `human-judged-block` | Its `SweepBlock` is a human-judged park |
| `size-hold` | Held by the card-size gate, when the gate is in `enforce` mode |

If the pending-question list or the size-hold list cannot be read, every
otherwise-eligible row becomes `withheld`: never a false "pull".

In Progress parents are checked by the same function (minus the
parent-is-planned rule), so attention and intake cannot disagree about who
owns an epic.

**Choosing the child.** `_pick_child` picks one child per parent, oldest first.
`ChildCards` relation order is used only if `created_time` never decreases
along it (Notion gives no ordering guarantee); otherwise the sort is
`created_time`, then title, then relation position. The rules:

- One child in flight per parent. A child In Progress or Ready counts, unless
  its `SweepBlock` is human-judged (then the owner is the bottleneck, not the
  repo, and siblings may go). This guarantee is only as complete as the
  `ChildCards` relation the board summary returns: Notion can truncate a long
  relation (25 inline items), and intake checks only the ids it was given. If
  the only child already in flight is omitted, intake can dispatch a visible
  Backlog sibling and a second child runs for that parent.
- Only Backlog or Planned children are dispatchable. Intake skips
  `decision`-tagged and size-held children. If the next otherwise eligible
  child already has an active run, intake stops selection for that parent
  (reported as `in_flight_child`) and does not move on to an idle sibling.
- A child that cannot be read fails closed: no pick for that parent.
- No children: the parent is pulled with no dispatch, and the Project Manager
  routes it. All children terminal: pulled with no dispatch, and the Project
  Manager closes it.

## 5. Caps and budget

These are code constants in `kanban_dispatch.py`, not settings:

| Constant | Value |
|---|---|
| `PLANNED_MAX_PARENTS_PER_TICK` | 1 |
| `PLANNED_HARD_MAX_PARENTS` | 3 (a higher request is clamped) |
| `PLANNED_MAX_DISPATCHES_PER_TICK` | 3, counting continuation and new pulls together |
| `PLANNED_WIP_THRESHOLD` | 20 (Need Human + In Progress) |
| `PLANNED_TOKEN_BUDGET_24H` | 100,000,000 |
| `PLANNED_LIST_LIMIT` | 100 cards per lane read |

A pulled parent that has a dispatchable child is held back when the dispatch
cap is already used (it would otherwise sit In Progress with no motion).

**The 24h budget reads a journal, not the iteration ledger.** Each dispatch is
appended to `data/agents-platform-runners/planned-intake-dispatches.jsonl`
*before* the run is launched, then `TotalTokens` of those child cards is
summed. `TotalTokens` is a card's lifetime total, so a child that had spend
before intake touched it is over-counted: the safe direction. If the journal
cannot be written, the tick stops writing (`journal_blind`): spending past an
unmeasurable budget is worse than doing nothing. The Plan's own
`budget_tokens` (20M per day) does not cover this: for an operation Plan it
counts only the Plan's own loop runs, not dispatched children.

## 6. The rename

Hard cut in place, no alias layer, done in KM5 on 2026-11-30 with AP-MT's two
existing rename routes (the workflow rename rewrites `Run.source_slug`, the
Plan rename keeps the row, so iterations, memory and the steward session
followed).

Renamed: Plan slug and name, Workflow slug and name, the `plan_slug` in the
workflow's sweep body, `PlanSlug` on the 6 open cards, the Plan's follow-up
workflow, and the follow-up agent (now `project-manager`).

**Deliberately not renamed**: runners config keys `kanban_sweep_enabled` and
`kanban_sweep_interval_s`, route names (`/kanban/sweep-attention`), finding
keys, the `kanban-sweep` card tag, and the Plan memory ring `kanban-sweeper`.
They are persisted identifiers with no user-facing value. "Sweep" stays the
word for one attention pass. 14 Done or Not-Needed cards keep the old
`PlanSlug` as history.

Resuming a paused Plan sets `next_fire_at` to now, so the cadence phase moves.
After KM5 it re-anchored by about 35 minutes.

Legacy trap, unchanged: `aw-app-maintenance-agents` still declares the
contributed task "Kanban sweep - stale In Progress / Need Human", and the
seeding dedup ignores hidden rows, so deleting the seeded copy only seeds a
new one. Every copy arrives `enabled=false` with no next fire time, so none can
fire. The Plan is the only thing that sweeps. See the Plan's `needs_strategy`
text for the mechanism.

## 7. Rejected alternatives

1. **Implement the loop only in `work_loop`.** Nothing on the cadence calls
   `work_loop`, so it would never fire. The engine is in `kanban_dispatch` and
   `work_loop` only wraps it.
2. **Attach `plan-motion` (the Product Owner picker).** An LLM run every tick
   even with nothing eligible, and it reads only one `PlanSlug`. Runner-up if
   fixed rules prove too blunt: a Product Owner node that ranks candidates
   intake already filtered.
3. **Let the Project Manager driver fan out children.** Its old brief said
   dispatch every open child: 14 coder runs in one tick on a 14-child epic.
4. **Dispatch all children of a pulled parent at once.** Children share a repo;
   parallel coders on one repo is the worktree race already on record.
5. **A slug alias table in AP-MT.** Touches every slug lookup for a one-time
   rename.
6. **A second Plan for intake**, to get a separate budget. Two Plans and two
   cadences to keep in step.
7. **Stamp every pulled card with the Kanban Motion `PlanSlug`.** It would take
   cards away from `productize-aw-workspace` on its own Plan page.
8. **Rename config keys and routes.** A migration with no visible gain.
9. **Detect "needs a decision" by parsing comments.** Rejected for the tag.

## 8. Where shipped behaviour differs from the design

1. **`planned_intake_live` is still off** and cannot be set through the config
   route. See section 9.
2. **The repo-busy rule was not built.** The design deferred a child while
   another card with the same `Repo` is In Progress with a run in flight. KM4
   shipped the `Repo` property (aw-app-notion v0.60.0, additive, no backfill),
   but no `Repo` reference exists in `kanban_dispatch.py`. Intake does not read
   it. Only one child in flight *per parent* is enforced.
3. **Budget source.** The design said the iteration ledger. It reads intake's
   own dispatch journal, because AP-MT shows no ledger row for a card that was
   not a gate candidate.
4. **Workflow shape.** The design said the `intake` node itself becomes the
   POST. Shipped: `intake` stays the gate and a new `planned` node needs it.
5. **Rename order.** The design said rename the workflow, then the Plan.
   Renaming the Plan first returned 409 (follow-up workflow must exist), so the
   Plan's follow-up and texts were updated on the old slug before its rename.
6. **First dry run vs paper preview.** The eligibility set shipped as
   designed, but the live board differed from the paper preview: the CI secrets
   and Manager v2 cards were skipped by the `decision` tag, and the signed
   rollout card by a pending `ask_human`, where the preview expected pulls.
7. **Restamp scope.** Only the 6 open cards were restamped to `kanban-motion`.

**The six open questions.** The design closed with six questions for Frederico:
the `decision` tag with untagged meaning go; the caps; pulling Planned cards
with no children; pulling cards that belong to another Plan; the hard-cut
rename; tagging CI secrets, Manager v2 and the parent card with `decision`
before shipping. I found no recorded answer text in the card comments I read.
What is on record is the behaviour approved into production, which matches the
Architect's recommendation on all six: the `decision` tag is the marker and
untagged means go; the caps are 1 parent, 3 dispatches, 1 child in flight per
parent, 100M per 24h; childless parents are pulled and routed by the Project
Manager; cards on another Plan are pulled unless that Plan is active with
`plan-motion`; the rename is a hard cut with internal names kept; the three
cards carry the `decision` tag. Treat this as the shipped state, not as a
quoted answer, and correct it here if Frederico's answers differ.

## 9. Known gap: `planned_intake_live`

The workspace setting `planned_intake_live` (constant
`PLANNED_INTAKE_LIVE_SETTING` in `kanban_dispatch.py`) is read by **one place
only**: the `/kanban/sweep-attention` route in `routes.py`, which passes it to
`sweep_attention` as `intake_live`. It is **not in the app's `config_schema`**
(`aw-app.json`), so the config route cannot set it. It is **off today**. This
doc does not give a way to set it, because none was verified.

What it controls, when true:

- `sweep_attention` skips an In Progress epic that intake manages
  (`epic-managed-by-intake`);
- the Project Manager driver brief changes so the driver does not dispatch the
  epic's children.

What that means while it is off: the attention sweep does not leave intake's
epics alone, and the driver keeps the old brief that tells it to dispatch open
children. Intake's continuation dispatches children of In Progress parents at
the same time. Intake's one-child-in-flight rule is checked on intake's side
only. Treat the overlap as unverified, not as a confirmed fault. The first live
tick (iteration seq 150, run `69cff09026dd41dda7e86c23c67bb73b`, intake cost 0
tokens) did not exercise this.

A KM6 comment on the parent card already records "planned_intake_live is still
off ... I have not set it". Closing the gap needs a code change (add the key
to the config schema) or a decision from the owner on how it should be set. It
is not a documentation fix.

## 10. What this makes harder later

- **Creation order of child cards is delivery order.** There is no
  "blocked by" field. Whoever slices a design must create children in
  dependency order, and keep dependent work out of intake.
- **The `decision` tag is load-bearing.** A design parked in Planned with an
  untagged open question will be pulled. `mark_as_planned` has a
  `needs_decision` flag that adds it; a human can add or remove it in Notion.
- **Planned no longer means "waiting for approval".** It means next in line
  unless tagged.
- **Epic children have two owners by rule**: intake dispatches, the Project
  Manager closes the parent and handles children that need a decision. A
  change to one must read the other (`_parent_skip` is shared for this reason).
- **Old links and notes that say `kanban-sweep` no longer resolve.** Reading
  either record under the old slug returns 404.
- **Caps are code constants.** Changing a cap is a runners release.

## 11. Operating notes

Preview without writing (the default for the route):

```bash
# POST /api/apps/agents-platform-runners/kanban/sweep-planned  {}        -> dry run
# POST .../kanban/sweep-planned  {"dry_run": false, "iteration_plan_slug": "kanban-motion"}
#   -> live; 409 outside a running iteration or while another live tick runs
```

The dry-run report has one row per Planned card (`would-pull` with the child
and agent, or `skipped` with a reason), one `would-continue` row per In
Progress parent, and `this_tick` marking what the caps let through.

Pause the Plan to stop intake and the attention sweep together. To stop only
intake, restore the workflow from `.tmp/km6/workflow_before.json` (no `planned`
node). Disabling `planned_intake_gate_enabled` does not stop intake: it only
turns off the gate's brake (the in-function WIP check still applies).
