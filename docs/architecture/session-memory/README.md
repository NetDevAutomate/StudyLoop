# Session-memory & knowledge architecture — decision record

**Decided:** 2026-09-06 (PoC measurement) · **Corrected against source:** 2026-09-09 ·
**Status:** the storage decision stands; the retrieval claims are restated below at
the strength the receipts support; **every ontology, OKF and concept-sidecar claim is
RETIRED** (2026-09-10, [ADR-0011](../../adr/0011-retire-okf-ontology-and-concept-sidecar.md)).
**Fed:** Phase 2 — [PR #18](https://github.com/NetDevAutomate/StudyLoop/pull/18) — **closed
2026-09-10**: its non-OKF half landed on `main` (`48900c3d`); its ontology/sidecar half was dropped.
**Companion repo:** `~/code/personal/tools/session_weaver` (PoC code, benchmark
harness, gold set, raw results).

Every claim here carries one of four labels. **SHIPPED** is on `main`.
**RETIRED** was built on a branch, measured, and removed by ADR-0011 — kept here as
history, never as a description of the product. **PoC** was measured once in the
companion repo and has no production surface. (**IN-FLIGHT** no longer applies:
PR #18 is closed.) The 2026-09-06 version of this document did not make that
distinction, and several of its headline numbers turned out to be conflations of
separate measurements; the corrections are listed at the end so the record shows
what changed and why.

## The decision, in one paragraph

StudyLoop's session memory stays on **one SQLite file** as system of record —
`~/.config/studyloop/sessions.db`, schema v47 — holding the conversation archive,
the StudyLoop learning tier and the evidence tier as table families, not separate
databases (**SHIPPED**). No measurement justified a storage migration. Phase 2 built
beside it a **concept sidecar** (JSON at wind-down, quote-bound by trigger), a
**deterministic tier-1 ontology** (rebuilt from the archive, never a recall input) and a
one-way **OKF import** of the PoC's frozen Markdown corpus. All three are **RETIRED**:
no serving path read them, the value gates were never reached, and the ontology moved
recall by +0.00 — see ADR-0011 and the removal inventory receipt. What remains is the
one file, the archive's FTS read path, the StudyLoop learning tier and the evidence tier.

## Interactive diagram (archify)

- `verified-architecture.architecture.json` (**tracked**) — the architecture as
  verified on 2026-09-09: one file, three tiers, the shipped read path, and the
  in-flight boundary. Regenerate the HTML from it with the archify skill:
  `node bin/archify.mjs deliver architecture verified-architecture.architecture.json verified-architecture.html --quality showcase`.
  The 718 KB HTML is gitignored (the repo's large-file hook caps at 500 KB).
  Delivery receipt: showcase pass, 9/9 artifact checks, 0 composition errors,
  spec SHA-256 `d69def5d…` (5,904 B), artifact SHA-256 `344db3be…` (718,127 B).
  Browser `visual-check` could not run in the authoring sandbox (Chrome sandbox
  init refused); no perceptual review is claimed for this artifact.
- `final-architecture.*` and `knowledge-pipeline.*` are the 2026-09-06 PoC
  diagrams (local, untracked). They depict the *intended* Phase 2 design and
  carry the superseded numbers below; keep them as history, do not cite them as
  current.

## What is where — and what reads it

| Layer | Tables / files | Written by | Read by | Label |
|---|---|---|---|---|
| Conversation archive | `sessions`, `messages`, `messages_fts` (FTS5) | seven per-harness exporters via `session-export`; launchd sweep every 4 h | `session_search`, `session_context`, struggle extraction | SHIPPED |
| Learning tier | `study_progress`, `study_sessions`, `card_reviews`, `parked_topics` (= the backlog), `teach_back_scores`, `study_plans` (cache of the plan Markdown, ADR-0010) | CLI wind-down, `log_topic`/`log_struggle`, web routes | `now` decision engine, review, mastery, backlog board, plan interview | SHIPPED |
| Evidence tier | 60 `context_*` tables; `context_evidence` sha256-bound, re-verified on every read | `capture_batch` on every export; `memory_propose`/`relate`/`review` | `memory_search`, `memory_assess`, `memory_decide`, `get_concept_context` | SHIPPED |
| Concept sidecar (v49) | `context_concepts`, `context_concept_fts`, `context_concept_events` — **never shipped**; derived rows in the live DB pending owner-gated `DROP` | was `memory_winddown` | was `memory_recall` | RETIRED |
| Tier-1 ontology (v48) | six `ontology_*` tables — **never shipped**; derived rows pending owner-gated `DROP` | was a post-export rebuild hook | was `ontology status` (CLI) | RETIRED |

Two derived caches sit beside the file and are safe to delete: `explorer_fts.db`
(lesson search) and `<content.base_path>/content_index.db` (course discovery).

**Search on `main` is FTS5 keyword only (2026-09-09 state).** `hybrid_search`
(RRF) existed with a single reference — its own definition — and both
embedding tables held 0 rows. Multi-word queries are wrapped as a *phrase*, so
they get stricter, not looser.

**2026-09-14 addendum (SHIPPED):** the `hybrid_search` symbol above no longer
exists; schema 48 shipped the mainline embedding substrate (`message_embeddings`,
chunked/hashed, trigger-swept, with an optional `sqlite-vec` sidecar) and the
fusion path is `retrieval.py`'s `resolve_mode()` / `search()` / `_fuse()`
(Reciprocal Rank Fusion, unweighted). Whether a given call runs hybrid or
lexical is decided **per surface** — see the addendum immediately below. The
"0 rows" claim above is stale: once `session-maint embed` has run,
`message_embeddings` holds tens of thousands of rows. See the [Stage 4
record](receipts/semantic-layer/stage4-record-2026-09-12.md) for the fusion
design and gate.

**2026-09-15 addendum (lane A1, council D-1/D-2/D-3):** `semantic_search.hybrid`
is a tri-state config key, not a plain boolean. Its schema default is the
sentinel `None` ("unset") — `config_loader.load_config()` deep-merges user
YAML over the schema default, so a boolean default made "the key was never
set" and "the user explicitly wrote `false`" produce the identical merged
value, and a per-surface default could never actually take effect (council
D-1, verified blocking). Resolution order, in `retrieval.resolve_mode()`:

1. An explicit argument to the call (`mode=...`) — always wins.
2. `STUDYLOOP_RETRIEVAL_MODE` — a per-process override.
3. `semantic_search.hybrid: true`/`false` in `config.yaml` — honoured on
   every surface once set, regardless of the surface default below. This is
   also the upgrade path for a config written before this addendum.
4. The calling surface's own default (`retrieval.SURFACE_DEFAULTS`), when
   none of the above applies.

| Surface | Default | Why | Force the other mode |
|---|---|---|---|
| `cli` (`session-query search`) | lexical | a one-shot process pays the encoder's cold-load cost per invocation; stays lexical until the fast ONNX query-side load (lane A2) has its own receipts | `hybrid: true` in `config.yaml`, or `STUDYLOOP_RETRIEVAL_MODE=hybrid` |
| `mcp` (`session_search` tool) | **hybrid** (SEALED outcome recorded, below) | a long-lived process pre-warms the query encoder once at boot (below) and pays only the ~55 ms/query resident cost (E-A5) | `hybrid: false` in `config.yaml`, or `STUDYLOOP_RETRIEVAL_MODE=lexical` |
| `web` (the study web server) | **hybrid** (SEALED outcome recorded, below) | same reasoning as `mcp` | same as `mcp` |

**The `mcp`/`web` hybrid default: SEALED has been run (once, by the owner,
2026-09-15) and the outcome is recorded.** G2 (K-stratum non-inferiority)
PASSED (`upper_at_least_zero=true`, point +0.042); G1 (established lift,
CI95 lower ≥ +0.05) was NOT met on the 84-question sealed set — point
+0.015, CI95 [−0.045, +0.085], an interval that contains both zero and the
census's established +0.082 (n=5,435, CI95 [+0.063, +0.104]): consistent
with the census, under-powered to confirm it independently. Under the Stage
5 registration's re-open clause (O-2) the owner ruled on 2026-09-15 to KEEP
the hybrid default, resting its evidentiary basis on the census + DEV +
latency receipts, with this paragraph as the honest record — see the
SEALED-outcome addendum in
`receipts/semantic-layer/stage5-preregistration-2026-09-15.md` and the
aggregates-only receipt `receipts/semantic-layer/stage5-sealed-bge-gold.json`
(the full receipt, containing the sealed questions, stays private and
sha256-pinned). An explicit `hybrid: false` in `config.yaml` still wins on
every surface.

**Encoder pre-warm.** `mcp`/`web` start a background warm at server boot
(never at import time, never on first search) through the same
single-flight factory `retrieval._encoder()` uses, so a search racing the
warm shares one construction. `retrieval.encoder_warm_status()` reports
`cold`/`warming`/`warm`/`failed`/`disabled` + model + elapsed; lane A4 renders
it as a phase indicator. The warm runs only when the live database's sidecar
can answer a KNN (`embedding_store.index_available`: `sessions.vec.db`
exists and its `vec0` table holds at least one vector). Without one the
semantic arm can never run, so the warm reports `disabled` with the reason
instead of loading ~300 MB of weights per process; the semantic arm makes the
same check before constructing the encoder, so lexical search on an
un-indexed database runs with no encoder in memory. `session-maint embed`
builds the index; the next server start warms.

**2026-09-15 addendum (lane A4, council D-8/D-10): what the load indicator
means.** When a load makes you wait, the tooling says which PHASE it is in —
`runtime_import` (importing the backend), `weights` (constructing the
encoder, which is the slow one), then either `warmup` (a throwaway encode
ran) or `disabled` (warm-up was NOT requested for this load — this does
*not* mean the semantic layer is off; `ready` still follows it, same as
`warmup` would), then `ready` — plus the elapsed time, ticking. `failed` is
the one phase that really is terminal: any exception during the load emits
it instead of whatever phase came next, and the load stopped. Both encoders
emit the same `query_encoders.LoadPhase` vocabulary: the query-side factory
and the corpus-side `embedding_store._load_encoder()`.

**There is no percentage bar, and there never will be.** Nothing in a model
load reports its own completion fraction, so any percentage would be a number
the tool made up. A bar that fills at an invented rate is worse than silence:
it teaches you to distrust every other number the tool shows you.

**Where "last load" comes from.** `load_indicator` persists the duration of
each completed load under `get_state_dir()`
(`encoder-load-durations.json`), keyed by `(model, backend, revision)` *and* a
coarse hardware fingerprint, with the last cold and last warm load stored
separately. The next load quotes that one measurement — `last load: 2.9s` —
never "usually ~2.9s", because one sample is not a distribution. A key with no
sample says `first load on this machine may take a few seconds`, and a key whose
only sample is of the other kind names that kind (`last cold load: 2.9s`)
instead of passing it off as comparable. Cold versus warm is decided by
recency (a load within `WARM_WINDOW_SECONDS` of the previous one is warm): a
documented heuristic for choosing which measured number applies, not a
prediction. That record is also the load-duration receipt the acceptance tier
regression-checks; CI checks the machine-independent lazy-import contract
instead, because a wall clock in CI measures the runner.

Where each surface renders it:

| Surface | How it appears | Suppressed when |
|---|---|---|
| `cli` | a line on **stderr**, first drawn at 300 ms and updated on a timer while a phase blocks: `loading semantic model (bge-small-en-v1.5): weights ... 1.2s (last load: 2.9s)` | stderr is not a TTY, unless `STUDYLOOP_LOAD_INDICATOR=1` forces it (`=0` forces it off) |
| `mcp` | nothing on the protocol stream — stdout carries JSON-RPC and stderr is a log; the duration is still recorded | always, in practice (a server's stderr is not a TTY) |
| `web` | the `#encoder-warm-chip` status chip, polling `GET /api/retrieval/health` (the exact fields of `retrieval.EncoderWarmStatus`) | the warm is `cold` or `warm` — the chip speaks up for `warming`/`failed`/`disabled` |

**Suppression off a TTY is a courtesy, not a readiness signal.** Silence means
"this stream is a pipe or a log", never "nothing is loading". A caller that
needs to know sets `STUDYLOOP_LOAD_INDICATOR=1`, or reads
`retrieval.encoder_warm_status()` / the web endpoint.

## Why each claim is believed — restated at receipt strength

| Claim | Evidence | Label |
|---|---|---|
| SQLite suffices at this scale | Full-corpus FTS rebuild 0.7–1.0 s; queries ~15 ms; cutover+merge with zero retrieval regression (`RESULTS-final.md`) | PoC → SHIPPED |
| Cleaning beats engine choice | 86,108 noise rows removed → 100 % searchable coverage, FTS lag 0 (`RESULTS-final.md`) | PoC → SHIPPED |
| Extraction *fidelity* is the variable, not architecture | Same corpus, same 25 questions: 0.24 recall@5 under cheap truncated extraction vs 0.64 under full-text frontier extraction (`RESULTS-final.md:174-176`) | PoC |
| Concept fusion out-scores raw text — **point estimate only** | PoC: T2H 0.68 vs 0.48 via RRF over three arms incl. a vector arm (`bench-t2.py:138`). Current gate A6 on `fb606468`: **0.60 recall@5, Wilson 95 % CI [0.41, 0.77]** vs raw-text control 0.48; target 0.64 not met; verdict **INVESTIGATE**. The control lies *inside* the CI, so at n = 25 the lift is **not statistically established**. The A6 table exists only as Markdown in `~/.agents/skills/session-weaver/SKILL.md:140-158`; no machine receipt for it was found. | IN-FLIGHT |
| Paraphrase recall | 0.25 at PoC; **0 / 40** on the corpus-verified directional set | PoC / IN-FLIGHT |
| Quote binding is real, and the legacy corpus fails it | Trigger `context_concepts_bound_proof` re-checks `substr(body, start, end) == quote`. Import receipt `legacy-okf-import-report.json`: **2,035 scanned · 2,033 parsed · 0 bound · 2,033 legacy_unbound** (no_exact_match 1,559 · body_description_mismatch 764 · no_visible_evidence 429 · oversized 45; counters overlap). The PoC writer paraphrased; nothing was ever citation-bound. | RETIRED |
| Tier-1 ontology is free and deterministic | `ontology-tier1-baseline.json` (2026-09-08, 5,813 sessions): 7 classes, 6 properties, 13,528 individuals, 29,475 relations; **3.42 s cold, 3.28 s second full, 1.12 s incremental**; one identical `logical_hash` across all three runs; `domain_range_violations 0`, FK violations 0, coverage 1.0. Zero model-provider references in 1,663 lines → $0. | RETIRED |
| Tier-1 ontology does not improve recall | PoC arm **O** (graph only) 0.32 overall, 0.00 paraphrase; **OH = RRF(O, A2, B) 0.48 = H 0.48 — adding it moved recall +0.00** (`RESULTS-final.md:85-110`). Excluded from shipped recall by design in three places (`memory_recall` docstring: "No embedding or ontology store participates"; `recall.py:24-25`; `claims-audit.md:28`). On the live DB, single-path lookup via `touched` edges was slower than an FTS phrase query in 3/3 cases and found equal-or-fewer sessions. | PoC / RETIRED |
| What the ontology *does* answer that FTS cannot | Typed, relational questions at $0 on the live graph: harness mix over 5,818 sessions (claude_code 60.9 %, kiro_cli 10.6 %, …), 424 `childOf` subagent-lineage edges, per-class inventory, artifacts ranked by *distinct sessions*. A capability difference, not a measured recall gain. | RETIRED |
| Multi-machine sync is safe | Two-Mac runbook 4/4; deleted rows cannot be resurrected (`sync.py:610-625` anti-resurrection filter); divergent merge fails closed | SHIPPED |
| Multi-agent lineage survives | Fixed exporter verified at 99.8 % capture; 424 `childOf` edges on the live graph | SHIPPED / IN-FLIGHT |

Full method, scoring legend and threats to validity: `RESULTS-final.md` and
`GLOSSARY.md` in this directory. The 2026-09-09 quantification with every query
inline: `reviews/evidence/173-okf-ontology-value.md` (gitignored, local).

## How the ontology was built — and what "from the data" meant (RETIRED 2026-09-10)

The **schema (T-Box) is hand-written**: seven classes (`Project`, `Harness`,
`Session`, `SubagentSession ⊂ Session`, `Artifact`, `Command`, `TestRun`) and six
properties (`ranIn`, `conductedBy`, `childOf`, `touched`, `executed`, `produced`)
are literal tuples, frozen, inserted verbatim on every build. Every property has
`Session` as its domain — the graph is a star, with no Project↔Artifact,
Command↔Artifact or session-to-session edge.

Only the **instances (A-Box) are derived**, by one column and four regexes over
canonicalised message *text*: `Project` from `sessions.project_path`, `Artifact`
from any absolute macOS path *mentioned*, `Command` from a `$ `-prefixed line or
fenced bash block keyed on its first token, `TestRun` from a *quoted* pytest
summary. Nothing reads tool-call metadata; the graph records what was said, not
what was done, and entity resolution is exact-string equality. "Incremental" only
skips re-running the regexes on unchanged sessions — all six tables are rebuilt
and swapped every time, and any inconsistency falls back to a full rebuild with a
named reason.

**Tier-2 concepts do not enter the ontology.** Decision, Finding, Problem,
Preference and Procedure are a string-enum `type` column in `context_concepts`;
there is no `Decision` class and no property whose range is a concept, so a
concept cannot be typed against or linked to a `Session` individual. The
concept-authoring modules contain zero references to the ontology.

## How context reaches an agent

Two MCP servers, ~26 tools. As of 2026-09-09 every harness definition, both
shared protocol docs and the `studyloop-session-memory` skill instruct the same
three calls at session start: `session_search` (where a topic was discussed),
`memory_search` (what was previously decided or disputed — quote-bound assertions
with attributed reviews and `contradicts`/`corrects` relations, plus explicit
`coverage` limits), and `get_concept_context` (the topic's prerequisite edges).
Kiro's `allowedTools` and the repo-owned MCP configs register what they instruct;
pi's MCP registration path is unverified, so pi uses the CLI fallbacks. Before
that date the `memory_*` family and `get_concept_context` were named by no agent
file at all.

The `memory_*` family separates *evidence* (immutable, hash-bound) from
*assertions* (an agent's reading, bound to 1–8 exact quotes — "a quote match
establishes binding, not entailment") from *reviews* (attributed verdicts, never
certification) from *relations* (both histories kept). Retrieval is biased toward
conflict; absence of a contrary edge in a response is never evidence of its
absence. `memory_decide` refuses branch names as identities and states in its own
payload that a matching execution record does not establish correctness or
permission to ship.

The plan interview (`GET /plans/interview`) reads only the learning tier: it
sees what the learner struggled with, not what was decided about it nor what it
depends on.

## What Phase 2 implemented — and what it did not (PR #18 closed 2026-09-10)

1. **`memory_recall`** (IN-FLIGHT): authorised concepts first, then deduplicated
   raw sessions. Concatenation with dedup — **not** RRF fusion, no embeddings, no
   ontology. The 2026-09-06 record's "fusion retrieval (OKF + FTS planner +
   embeddings)" describes the PoC bench, not this code.
2. **`memory_winddown`** (IN-FLIGHT): 0–8 evidence-cited concepts per session,
   atomic, JSON → SQLite. The skill is linked into Claude and Kiro.
3. **Ontology MCP tools (`ontology_query`, `neighborhood`, `provenance`)** — **do
   not exist** in any branch. The ontology is reachable only via the
   `session-weaver ontology status` CLI. This item was a plan, recorded here as one.
4. Validity dashboard in doctor — not yet started.
5. Backlog: `reviews/sessionweaver-plans/BACKLOG-phase-2.md`.

## Open measurements

The point estimates favour the concept store; the receipts do not yet establish
it. To move any claim above from "point estimate" to "established": a gold set of
**n ≥ 100** authored without LIKE-pattern selection; re-scoring A6 on *bound*
concepts after fixing the 1,559 `no_exact_match` / 764 mismatch records
(**moot** — the concept store is RETIRED); an embedded store to attack the
paraphrase floor (the semantic-layer question); and the
measurement nobody has taken — token cost and task-completion quality for an
agent consuming these stores. Recall@5 is a proxy for that, not the thing itself.

## Retirement of the knowledge layers (2026-09-10)

Everything above labelled **RETIRED** was removed on 2026-09-10 by
[ADR-0011](../../adr/0011-retire-okf-ontology-and-concept-sidecar.md), on the evidence in
`receipts/okf-removal-inventory-2026-09-10.md`: no serving path on `main` read the ontology,
the OKF import or the concept sidecar; 0 of 2,033 imported concepts were citation-bound; the
ontology moved fused recall by +0.00; the value gates (G3a/G3b) were never reached. The text is
kept, not deleted, so the record shows what was tried and what the measurements said. The
derived `ontology_*` / `context_concept*` rows in the live database are dropped only on the
owner's explicit confirmation after a rehearsed backup (`receipts/council-plan-2026-09-10.md`,
Stage 6). The one retrieval result that survives — the +0.142 recall@5 from the phrase-token
OR planner — belongs to the learning-memory work, not to any knowledge layer
(`receipts/council-stage4-2026-09-10.md`).

## Census files removed from the tree

Eleven census files under `receipts/` (`paraphrase-census*.json` and the
`semantic-layer/stage*-census-*` runs other than the attribution, transition and paired
files) were removed from the tree because each row quoted text from real conversations.
The Markdown records that cite them keep the measured numbers; the file names in those
records now refer to history only.

## Gold set redacted (2026-12-16)

`receipts/gold-v2-dev.json` was redacted on 2026-12-16: a login name in seven places (five in two
questions and their quotes, two in quoted paths) became `learner`. Items, ids, gold sessions,
clusters and strata are unchanged. Its sha256 is now
`69d592012339801326f2f909b89e378dfe32d6c60a38a4817acc3a0c560738bb` (58,837 bytes). Every receipt in
`receipts/` that records sha256 `5632cd2b02a77dbd…` for the gold set, including
`semantic-layer/stage1-freeze.md` and the `gold` block of each JSON receipt, describes the file
as it was measured, before the redaction. The JSON receipts are left as written. Two questions
named the login as their key term, so a rerun of those two items on the original corpus will not
reproduce the recorded rows.

Kept receipts also show every home directory as `/Users/learner` (redacted the same day); digests
that other records quote for those receipts describe the bytes before that edit.

## Corrections to the 2026-09-06 record

| It said | Verified | Source |
|---|---|---|
| Ontology "$0, 0.2 s, 13,384 individuals / 28,698 relations" | The counts and the timing come from different runs. `0.2 s` was a 357-session structural extraction or an OKF index build, never an A-Box rebuild. Authoritative: **3.42 s cold / 1.12 s incremental**, 13,528 / 29,475 at 5,813 sessions. The 13,384 / 28,698 pair is attributed to two corpora 191 sessions apart; no receipt arbitrates it. | `ontology-tier1-baseline.json`; `DAY1-cutover.md:15`; `RESULTS-final.md:88-89`; v48 receipt |
| "Agent-authored OKF knowledge store written at session wind-down" | Wind-down writes JSON to SQLite. OKF is a frozen import-only legacy format; the skill says "never hand-write OKF files". | `okf_import.py:1`; `concept_cli.py`; `SKILL.md:108` |
| "Fusion … 0.68 recall@5" | Superseded. Current gate 0.60 [0.41, 0.77], INVESTIGATE; raw control 0.48 inside the CI. The 0.68 included a vector arm the shipped path does not have. | `SKILL.md:140-162`; `bench-t2.py:138` |
| "Ontology MCP tools (`ontology_query`, `neighborhood`, `provenance`)" as an implemented item | Not present in any branch; plan item only. | grep of `packages/`, worktree `mcp_server.py` |
| Diagrams "visual-check pass" | True for the 2026-09-06 PoC diagrams. The 2026-09-09 diagram has a deliver receipt only; browser check was environmentally blocked. | this file |
| Implicit: a multi-tier ontology | Tier-2 never enters the graph; single-tier today. | `okf_import.py`, `concepts.py`, `winddown.py`: 0 references to "ontology" |
