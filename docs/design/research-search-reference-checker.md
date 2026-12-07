# research-search: Reference Checker (AP-MT LLM legs + per-reference pipeline run)

**Card:** `42f5bf3b-9510-81e8-89ea-fc2f63ad8b3d` · **Target:** `reference-checker-dag-apmt`
**Repo:** `repos/aw-app-research-search` (read at `b4d20e1`, v0.107.0). **No AP-MT change.**
**Builds on:** `docs/design/research-search-literature-review-dag.md` (the AP-MT
dag the app drives) and the research pipeline engine (`pipeline_engine.py`,
slices S1 to S6).

## 1. The decision

The Reference Checker is **one research-search pipeline run** (new template
`reference-check`) whose three model steps run **in AP-MT**:

* a new `kind: "dag"` workflow **`reference-checker`** contributed through the
  manifest, with two independent agent nodes: `references` (the reference
  section) and `citations` (in-text citations from the body);
* a new agent **`research-reference-verifier`**, called once per reference to
  check the body's claims against the downloaded full text.

Everything that decides a verdict is **deterministic app code**: the
reference ledger, the cross-match, find/download/index, the metadata
comparison, quote checks, the status of each reference and the report. A
model never states that a source was downloaded and never writes the report.

The per-reference fan-out is the engine's existing per-item mechanism (one
`pipeline_items` row per reference, retry of failed items only), not AP-MT
nodes.

**Deviation from the card, stated plainly:** the card asks for the whole flow
as an AP-MT dag and says "the workflow exists in AP-MT, runs on the test
paper, and its report lists each of the 12 references". With this design the
AP-MT workflow `reference-checker` exists and runs, but run on its own it
returns only the two extractions. The report comes from the pipeline run
(`start_pipeline_run(template_key="reference-check")`, or the Pipelines tab).
Section 3 says why, and section 3.1 is the additive follow-up that would give
a single AP-MT entry point if the owner wants one.

## 2. Why the AP-MT dag cannot hold the whole flow today (read, not assumed)

* **No per-item fan-out.** `run_dag` executes a static node list
  (`agents-platform-multitenant/backend/app/core/orchestrators/__init__.py:964`);
  there is no map/for-each node kind. Twelve references cannot become twelve
  nodes at run time.
* **Transforms cannot cross-match.** `KNOWN_OPS = {"get", "parse_json",
  "dedup"}` (`orchestrators/transforms.py:17`).
* **Dag agent nodes cannot reach the library.** AP-MT structured-completion
  nodes have no network path to this workspace's MCP gateway
  (`docs/design/research-search-neo4j-graph.md` section 3.7, live finding).
  They cannot call `download_with_fallback` or `index_paper`.
* **The `http` node cannot carry data out.** Its `body` is static JSON; only
  `{callback_url}` and `{run_id}` are substituted
  (`orchestrators/http_connections.py:70`, `_validate_body_placeholders`
  at `:179`). Neither `{input}` nor an upstream node's value can be sent to
  the app. An `aw-workspace` http node also needs a literal `workspace`
  (`http_connections.py:222`), which a public app manifest cannot hard-code.

The repo already solved the same shape twice: `literature-review` is an AP-MT
dag the app calls, and the per-paper fan-out around it lives in the pipeline
engine's `generate` node (`pipeline_handlers.py:661`, `run_map` at
`pipeline_engine.py:789`).

## 3. What was rejected

1. **Whole flow as an AP-MT dag with a new generic `map` node, runner-backed
   agents doing download/index through MCP.** Rejected: "downloaded" would
   then be a model's account of its own tool calls. The hard rule (verified
   only when the source is really in the library) needs a code path that
   returns the real `document_id`. Also one runner session per reference, and
   an engine change in AP-MT for one workflow.
2. **AP-MT dag on top, one `http` + `await_callback` node handing the
   fan-out to the app.** This is the runner-up. It needs: an AP-MT engine
   change (http body carrying `{input}` or upstream values), a way to fill
   `workspace` for a manifest-contributed http node (third repo:
   `aw-app-agents-platform-runners` provisioner), and it still needs every
   app-side piece of this design underneath. Three repos and an ordering
   constraint for an entry point, not for a capability.
3. **Everything app-side with one-shot model calls, no AP-MT workflow.**
   Rejected: the owner asked for the flow in AP-MT, and the two extractions
   are exactly what a dag is good at (independent legs, visible per-node
   runs).
4. **A model-written final report.** Rejected: a model can drop or soften a
   row. The report is rendered from the ledger.
5. **Deterministic-only extraction (regex).** `citations.py` already parses
   parenthetical author-year citations (`_manual`, `citations.py:228`) and
   finds the References section (`_references_section`, `:272`), but
   narrative citations ("Turkle (2015) argued") and messy reference entries
   need a model. Used here as the **floor and the anchor**, not as the
   extractor (section 4.2).

### 3.1 Follow-up if a single AP-MT entry point is wanted (not in this card)

Add `{input}` as an allowed placeholder in an `await_callback` http body in
AP-MT, let the runners provisioner fill `workspace` on contributed http
nodes, then contribute a three-node wrapper dag: http `POST
/api/apps/research-search/pipeline/runs` (template `reference-check`,
callback on finish), callback, sink. Purely additive to this design.

## 4. Where it lands

All paths under `repos/aw-app-research-search/`.

### 4.1 Manifest: `aw-app.json` (`contributes.agents`)

* Workflow **`reference-checker`**, `kind: "dag"`, two agent nodes with no
  `needs` between them, both fed `{input}`:
  * `references`: reuse agent `research-lit-references`, new
    `input_template`. One entry per reference: `raw` (exactly as printed,
    required), `authors` (list), `year`, `title`, `venue`, `volume`, `issue`,
    `pages`, `doi`, `url`, `type` (article, book, thesis, web, other). Empty
    string, never a guess.
  * `citations`: new agent `research-ref-citations`. One entry per in-text
    citation: `authors_text`, `year`, `sentence` (the full sentence, verbatim),
    `quote` (verbatim quoted text when the sentence quotes the source, else
    empty), `locator` (page or section when printed), `section` (heading it
    sits under). It must not read the reference list to decide what counts.
  * **Sink ids `references` and `citations` are an app-side contract**, same
    rule as the literature-review sinks.
* Agent **`research-reference-verifier`** (structured completion,
  temperature 0.2, same family as `research-cross-paper-analyst`).
* Mirror `tests/test_literature_review_workflow_manifest.py` in a new
  `tests/test_reference_checker_workflow_manifest.py`: slug constants, sink
  ids, both templates carry the never-invent sentence, node independence
  (`needs` empty on both).

### 4.2 Credential scope: `research_search_app/apmt_credential.py`

`_mint` sends a flat `agent_slugs` allowlist (`apmt_credential.py:167`). Add
constants for `reference-checker` and `research-reference-verifier` and put
both in the list. A cached key minted before this change does not carry them:
follow whatever the last addition did to force a re-mint (see how
`DRAFT_WORKFLOW_SLUG` was rolled out, and `remint` at `:211`).

### 4.3 Template: `research_search_app/pipeline_templates/reference-check.json`

Params: `paper_path` (string), `paper_text` (string), `verify_claims`
(boolean, default true), `token_budget`, `max_minutes`. Exactly one of
`paper_path` / `paper_text`.

| node | kind | needs | what it does |
|---|---|---|---|
| `extract` | `ref_extract` | | read the paper, call `workflow/reference-checker`, build the anchored ledger |
| `crossmatch` | `ref_crossmatch` | extract | citations vs references, both ways, no model |
| `acquire` | `ref_acquire` | extract | per reference: resolve, reuse or download + index, title check |
| `verify` | `ref_verify` | acquire, crossmatch | per reference with a document: identity, metadata comparison, quote checks. No model, no budget gate |
| `claims` | `ref_claims` | verify | per reference with a document: one model call, budget-gated |
| `report` | `ref_report` | verify, claims, crossmatch | deterministic report + completeness assertion |

`acquire`, `verify`, `claims`, `report` carry `on_upstream: "run"`; `acquire`,
`verify` and `claims` use `min_success: 0`. A run where every reference is missed is a
correct result, not a failed node.

### 4.4 Handlers: new module `research_search_app/pipeline_refcheck.py`

Register the six kinds in `HANDLERS` (`pipeline_handlers.py:1778`). Keep the
pure functions (ledger building, matching, status rule, report render)
separate from I/O so they are tested without a database, as
`pipeline_engine.py` does for its state machine.

**`ref_extract`**
* Paper source: `paper_path` must resolve (realpath) inside
  `<AW_WORKSPACE_HOME>/data/` or `<workspace>/.tmp/`, be a regular UTF-8 text
  file, at most 500 KB. `paper_text` is written to
  `<AW_WORKSPACE_HOME>/data/research-search/reference-check/<sha256>.md` at
  run creation and the run keeps only the path (a 19 KB text in `params`
  would ride on every poll of `GET /pipeline/runs/{id}`).
* One AP-MT call through `review_generate._call_llm_apmt_with_remint`
  (pattern: `_call_analyst`, `pipeline_handlers.py:1225`), parsed per leg the
  way `parse_dag_response` does.
* **Anchoring, the anti-fabrication step for extraction.** Split the
  References section body (`citations._references_section`) into entries
  deterministically. An entry starts at a non-blank line that follows a
  blank line **or** opens with a list marker (`1.`, `1)`, `[1]`, `-`, `*`,
  `•`); other lines continue the entry above them. So a numbered or bulleted
  list with no blank lines splits per item, and a hard-wrapped entry stays
  whole. The **ledger is that list**, keys `R01..Rnn` in document order. A model entry attaches its
  structured fields to the paragraph its `raw` matches (whitespace and
  markdown-emphasis normalized). A model entry matching no paragraph is
  dropped and listed under `extraction_notes.not_in_paper`. A paragraph no
  model entry matched stays in the ledger as `parse: "raw_only"` (DOI and
  year still regex-recovered). So the model can neither add a reference nor
  lose one.
* **Boundary check, before any key is issued.** The split is only trusted
  when nothing contradicts it. The node fails with
  `ambiguous_reference_boundaries`, naming the paragraphs, and issues no
  ledger when any of these holds:
  * two or more model entries have a `raw` that is a proper substring of the
    same split entry (the split merged several references);
  * one model entry's `raw` spans two or more split entries (the split cut a
    reference);
  * a split entry carries more than one DOI, or more than one
    `(YYYY)` / `(YYYY, Month)` year group at an author-list position
    (start of a line inside the entry).

  The last test needs no model, so it also guards the `raw_only` path. A
  merged pair must never reach the report as one row: the completeness
  assertion counts ledger keys and cannot see a reference that never got
  one. `extraction_notes` records the split entry count and the model entry
  count side by side.
* Citations: keep a model citation only when its `sentence` is found verbatim
  in the body (same normalization); drop and list the others. Add every
  `citations._manual` parenthetical hit the model did not cover.
* If the references leg fails, the run continues on the `raw_only` ledger. If
  the paper has no References section, the node fails with that message.

**`ref_crossmatch`** (no model)
* Match on first-author surname(s) + year, reusing the normalization in
  `citations.py` (`_norm_authors` `:244`, `_match_manual` `:252`). Output:
  `citations_without_reference`, `references_never_cited`, and per reference
  the citing sentences with their quotes and locators. Ambiguous matches
  (same surname and year twice) are listed as ambiguous, never resolved by
  guess.

**`ref_acquire`** (per-item, concurrency 2)
* Resolve, in order, stopping at the first hit:
  1. a document a human attached to this reference (section 4.6);
  2. DOI: already in the library (`VectorStore.find_indexed`, `store.py:517`,
     as `_existing_document` does at `pipeline_handlers.py:383`), else
     Crossref record for the DOI (`source="crossref"`, `paper_id=<doi>`);
  3. no DOI: catalogue search by title (`catalogue_search_core`,
     `api/catalogue.py:176`), accepting a candidate only when title token
     overlap is at least 0.9 both ways and the year matches when both are
     known;
  4. library title match under the same rule (finds Connolly 2020, which has
     a URL and no DOI).
* Download + index: `index_job.run_index(..., auto_generate=False)`
  (`index_job.py:34`). When the entry has a URL and step 2/3 gave no PDF,
  try `upstream_client.download_paper_from_url` with `expected_title` and
  `expected_doi` (`upstream_client.py:141`). `run_index` only takes that
  branch for `URL_FALLBACK_SOURCES`, so call it directly or pass through,
  coder's call.
* Title guard: `title_check` (`pipeline_handlers.py:357`) on the converted
  text, both for fresh downloads and reused documents; below
  `TITLE_CHECK_MIN` the item fails with `title_mismatch` and the document is
  not attached.
* Item `done`: `{document_id, md_path, reused, resolved: {source, paper_id,
  doi}, title_match}`. Item `failed` with one of: `not_found`,
  `no_downloadable_source` (book, HTML-only, Project Gutenberg),
  `download`, `scanned_pdf`, `index`, `title_mismatch`. These codes, plus
  `identity_unconfirmed` from the status rule, are the report's MISSED
  reasons.
* Record the reference on the run's paper ledger (`pipeline_papers`,
  `paper_key = R01...`) so `document_id` and human attachment have a home.
  `origin` has a CHECK of `('catalogue', 'corpus')`
  (`migrations/0017`, line 117): new migration `0022` widens it with
  `'reference'` and `'manual'`.

**`ref_verify`** (per-item over references that have a document; no model.
`run_map` is called with `unit_tokens` 0 and no `token_budget`, so no item
is ever refused for budget)
* Metadata. Compare the entry against (a) the Crossref record when
  the DOI resolved and (b) the document's own head text. Per field (authors'
  surnames, year, title, venue, volume, issue, pages, DOI): `match`,
  `mismatch` (with both values) or `not_checkable`.
* Direct quotes, no model: every `quote` from the citing sentences through
  `pipeline_compare.verify_quote` (`pipeline_compare.py:44`) against the
  document markdown: `found` / `not_found`.
* **Identity, the positive evidence a `verified` needs.** `title_check`
  counts title tokens anywhere in the first 4,000 characters
  (`pipeline_handlers.py:357`), so a document that merely discusses the
  cited work passes it. `identity` is `confirmed` only when the document's
  **own** text supports it:
  * the entry's DOI is printed in the document's head text; or
  * the entry's title appears in the document's head as one contiguous
    normalized phrase (not a bag of tokens), and the first author's surname
    or the year is also `match` against the head.

  A Crossref record agreeing with the entry shows the citation is real, not
  that this file is that work: it never sets `identity`. Anything else is
  `identity: "unconfirmed"`.

**`ref_claims`** (per-item over references that have a `verify` result;
skipped as a whole when `verify_claims` is false)
* One call to `agent/research-reference-verifier`: the reference, its citing sentences, the document text
  (full markdown up to `llm_max_input_chars`; above that, head plus the top
  chunks per citing sentence from the vector store, filtered to this
  document). Answer per sentence: `supported` / `not_supported` /
  `not_addressed`, with an `evidence_quote`. **The app keeps a `supported`
  only when `verify_quote` finds that evidence quote in the document;
  otherwise the claim is recorded as `unverified_evidence`.**
* Budget: `run_map(token_budget=..., unit_tokens=<estimate per reference>,
  count_usage=True)`. `unit_tokens` must be a positive estimate: the gate
  admits or skips a whole item before its handler starts, and a unit costing
  0 is never refused (`pipeline_engine.py:808-815`, `admit` at `:835`). That
  all-or-nothing gate is why the claim call is its own node: in one node, an
  exhausted budget would skip the metadata and quote checks too.
* A failed or budget-skipped item touches only the claims: the reference
  keeps its `verify` result and status, and its claims read `not_checked`
  with the reason (`budget`, or the call's error).

**Status rule** (one pure function, the only place a status is decided):

* `verified`: a library document is attached, the title guard passed,
  `identity` is `confirmed`, and no compared field is `mismatch`.
* `mismatch`: a library document is attached, `identity` is `confirmed`, and
  at least one field differs (listed with both values).
* `missed`: no document, with the acquire error code and a "what to upload"
  hint; **or** a document is attached but `identity` is `unconfirmed`
  (code `identity_unconfirmed`, document id shown). All fields
  `not_checkable` is therefore `missed`, never `verified`. This holds for
  downloads and manual attachments alike.

Claim and quote results are reported per reference beside the status. They do
not turn a real, correctly cited reference into a missed one.

**`ref_report`** (no model)
* Output `{markdown, report}`. Sections: summary counts; **Verified** (DOI
  URL, library link `#/doc/<document_id>`, document id, markdown path,
  reused or downloaded); **Missed** (reason, needs manual upload);
  **Mismatches**; **Citations vs references** (both directions, ambiguous);
  **Quote and claim checks**; extraction notes.
* **Completeness assertion:** every ledger key appears exactly once, and
  `len(ledger) == verified + mismatch + missed`. If not, the node is
  `failed` with the offending keys in `error`. No report is produced in that
  case.

### 4.5 Engine and API touch points

* `pipeline_engine.py:75` `FULL_OUTPUT_KINDS`: add `ref_extract`,
  `ref_crossmatch`, `ref_report` (their output is the product; the 200 KB
  preview cap would silently cut a ledger).
* `pipeline_engine.create_run` (`:1105`) requires a `topic`: derive it from
  the paper's first heading, else the file name.
* `pipeline_engine.estimate` (`:1315`) and `LLM_KINDS`: must return a sane
  estimate for the new kinds (one extraction call in `ref_extract` + at most
  one call per reference in `ref_claims`; `ref_verify` is not an LLM kind).
* `pipeline_handlers.report_markdown` (`:1671`) and `compose_result`
  (`:1453`) assume a matrix node. For a `reference-check` run, `GET
  /pipeline/runs/{id}/report` returns the `ref_report` markdown and `/result`
  its `report` JSON.
* `mcp_pipelines.py`: `start_pipeline_run` accepts the new params (pasted
  text is persisted to a file as in 4.4); `get_pipeline_run` returns the
  report for this template.
* UI: the Pipelines trigger form is built from template params
  (`ui/src/views/Pipelines.jsx:173`); the run page must show the markdown
  report and the per-reference items for this template. No new view.

### 4.6 Missed references: manual source and re-check

New `POST /pipeline/runs/{run_id}/references/{ref_key}/source` and MCP tool
`attach_reference_source`, body one of:

* `{"document_id": "..."}`: a document already in the library;
* `{"pdf_path": "..."}`: a PDF placed in the downloads folder
  (`paths.is_within_downloads`, `paths.py:108`), indexed through
  `ingest.index_paper` (`ingest.py:53`) with `source="manual"`.

The existing `pipeline_engine.retry(run_id, "acquire")` (`:1178`) cannot be
used for this: it requeues **every** failed item of the node, and `run_map`
re-runs every item that is not `done` (`todo`, `pipeline_engine.py:898`), so
attaching R01 would re-download R02. It also only returns a driver id; the
API starts the driver separately (`_start_driver`, `api/pipelines.py:102`).

New engine function `recheck_reference(db, run_id, ref_key) -> driver_id`,
in this order:

1. `store.claim(run_id, driver_id, from_states=("done", "failed",
   "cancelled"))` **first**; on failure raise the same `conflict` as `retry`.
   No row is changed before the claim is won.
2. Write `document_id` and `origin='manual'` on the reference's ledger row.
3. Set the `ref_key` item to `queued` in `acquire`, `verify` and `claims`,
   whatever its state (a `done` verdict must not survive a new source). No
   other item is touched.
4. Queue the `acquire`, `verify`, `claims` and `report` node rows.
5. Record the target on the run (`recheck_keys: [ref_key]`, coder picks the
   column). While it is set, the three per-item handlers pass **only** those
   keys to `run_map`; node totals still come from all item rows. An ordinary
   `retry` clears it; the next attachment overwrites it.

The route and the MCP tool validate the body, index a `pdf_path` **before**
step 1 (indexing does not need the run), then go through `_start_driver`
(`eng._spawn`) so a driver actually runs. A manually attached document goes through the same title guard and metadata comparison;
it is not trusted more than a download. Browser upload button: not in this
card.

## 5. What this makes harder later

* The report's home is the pipeline run, so a caller that only knows AP-MT
  sees a workflow that extracts and nothing else. Section 3.1 is the cost of
  changing that.
* The engine allows **one running pipeline run** for the whole app
  (`running_run_id`, `pipeline_engine.py:455`). A reference check and a topic
  review cannot overlap; the second gets a 409.
* The reference ledger reuses `pipeline_papers`, a table shaped for catalogue
  papers. A future field specific to references (edition, translator) means
  another migration or a move to its own table.
* PDF-only ingestion stays. Books, Gutenberg HTML and web pages are reported
  as missed until someone uploads a PDF. Ingesting HTML or plain text is a
  separate piece of work.
* Three statuses are an API contract once the Telegram agent and the UI read
  them.

## 6. Risks for the Coder

1. **`min_success` and skip semantics.** A node that ends `failed` skips its
   dependents unless they carry `on_upstream: "run"`. With all 12 references
   missed, `acquire` must still end `done` and `report` must still run. Test
   that case.
2. **Retry does not requeue done items.** `retry` requeues failed, skipped,
   cancelled and running items (`pipeline_engine.py:1197`) and `reset_nodes`
   (`:663`) resets node rows only. After a manual attachment that replaces a
   `mismatch`, the old `verify` item is still `done` with the old verdict
   unless 4.6 requeues it explicitly. The reverse trap: `run_map` re-runs
   every non-`done` item it is handed, so a node re-run without
   `recheck_keys` retries all missed references.
3. **AP-MT answers 200 for a failed run.** Use the remint wrapper and check
   `aw_status`, as `_call_analyst` does (`pipeline_handlers.py:1245`).
4. **API key scope.** Without 4.2 every call to the new workflow and agent
   is refused, and the failure looks like a model failure in the item rows.
5. **`title_check` reads only the first 4,000 characters**
   (`TITLE_CHECK_CHARS`). A thesis or a book with long front matter can fail
   it. For documents attached by hand, widen the window before refusing.
6. **Normalization is where "verbatim" breaks**: curly quotes, en dashes,
   markdown asterisks around journal names, soft hyphens from PDF conversion.
   Anchoring, quote checks and evidence checks must share one normalizer, and
   the test paper's reference list (italic venue names, `–` in page ranges) is
   a good fixture.
7. **The existing `report` kind and `PipelineResults.jsx` are topic-review
   specific.** Do not reuse the `report` kind name.
8. **Crossref titles differ from printed titles** (subtitle punctuation,
   capitalization). Compare on normalized tokens, and report a field as
   `mismatch` only above a clear threshold; a borderline value is
   `not_checkable` with both strings shown, never silently `match`.
9. **Release CI for this repo is intermittent** (sqlalchemy / edge-tts on the
   runner): re-run before debugging.

## 7. Acceptance checks

Run against
`/opt/aw-workspace/.aw-workspace/data/papers/lost-art-of-conversation/final-paper.md`
(12 references) after release and `aw-workspace-cli marketplace install
research-search --update`:

1. `get_workflow("reference-checker")` returns the dag with nodes
   `references` and `citations`; agents `research-ref-citations` and
   `research-reference-verifier` exist in AP-MT.
2. `start_pipeline_run(template_key="reference-check", params={"paper_path":
   ...})` reaches `done`; AP-MT shows a `reference-checker` workflow run and
   verifier agent runs for it.
3. The report lists exactly 12 references, each once, and `verified +
   mismatch + missed == 12`.
4. Every `verified` row has a `document_id` that `get_indexed_paper`
   resolves, and a DOI URL when the reference has a DOI. Connolly 2020,
   Courtright and Caplan 2020 and Lutz and Knop 2020 are `reused`.
5. Every reference with no library document, or whose document's identity
   is unconfirmed, is `missed` with a reason code.
   Turkle 2015 and Zomorodi 2017 (books, no DOI) and Mahaffy 2021 (Gutenberg)
   are expected there unless a PDF is attached.
6. The cross-match section lists citations without a reference and
   references never cited (either list may be empty, both must be present).
7. `attach_reference_source` on one missed reference, then the run finishes
   again with that reference re-evaluated and the other 11 `acquire` items
   untouched (no new download attempts for them). Endpoint test with two
   missed references: attach one, assert the run goes `running` (a driver
   started) and the other item's `attempts` and `state` are unchanged.
8. Unit tests: ledger anchoring (a fabricated model entry is dropped, an
   unmatched paragraph is kept); a numbered list with entries on adjacent
   lines yields one ledger row each and both reach the report; a merged pair
   fails with `ambiguous_reference_boundaries`; status rule, including a
   document with every field `not_checkable` ending `missed`
   (`identity_unconfirmed`); completeness assertion failing on a dropped
   key; all-missed run still reports; with the budget exhausted, every
   acquired reference still has metadata and quote results and its claims
   read `not_checked: budget`.
