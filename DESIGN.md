# Vector-memory map design

The design in one sentence: **markdown is the territory, the vector
index is a disposable map of it, and every entry carries the metadata
needed to keep the map from corrupting the territory.**

## Layers

1. **Curated markdown (source of truth).** A `MEMORY.md` plus dated daily
   logs plus per-person / per-group pages. Human- and agent-readable,
   hand-edited, never auto-rewritten. If every other layer burns, this
   one rebuilds them.
2. **Daily logs.** Raw day-to-day detail lives here; only durable facts
   get promoted into `MEMORY.md`. This keeps the curated layer tight.
3. **Vector index (the map).** A SQLite file holding embedded turns and
   facts. It exists to answer "what did we already know about X?" by
   meaning, not keyword. It is rebuildable from layer 1 at any time:
   delete the database, re-index the markdown. Nothing in it is
   authoritative on its own.
4. **Working memory (optional, group use).** A shared scratch document
   for a group's live thinking — findings, hypotheses, open questions,
   decisions — so the thinking doesn't have to live in anyone's
   personal memory. See `templates/WORKING-MEMORY.md`.

## The problem: cascade memory failure

A memory system that writes every turn corrupts itself unless each
entry carries metadata defending against five failure modes:

1. **Write-back corruption** — a slightly-wrong summary is re-ingested
   as ground truth; the error compounds every retrieval cycle.
2. **Echo reinforcement** — a retrieved memory shapes the response,
   the response is indexed, the same content is reinforced; the record
   drifts from truth.
3. **Repetition-as-confirmation** — confidence inflates through
   self-repetition instead of independent evidence.
4. **Contradiction pile-up** — stale entries contradict fresh ones;
   retrieval returns both as "fact".
5. **Trivia drowning** — uniform indexing buries signal in noise.

## The defenses (binding on capture and retrieval)

### Provenance is mandatory
Every entry is stamped `user-said`, `tool-observed`, `agent-said`, or
`agent-inferred`. Provenance travels with the entry at retrieval time:
an `agent-inferred` memory is cited as inference, never as fact.

### Provenance firewall
`agent-said` / `agent-inferred` entries are stored as `note`, never
`fact`. They can only be promoted by *independent* evidence: the user
restating it, or a tool observing it. The agent's own repetition is
not evidence.

### Store the text, not a clever summary
Light structuring is fine. Aggressive summarization is where
corruption enters (failure mode 1).

### Confidence starts honest
`user-said` / `tool-observed` = 1.0, `agent-said` = 0.7,
`agent-inferred` = 0.4. Confidence rises ONLY on independent evidence
— never because the entry was retrieved and repeated (modes 2, 3).

### Corrections supersede, never silently overwrite
A correction points at the entry IDs it replaces (`superseded_by`).
The old row stays as an audit trail but is filtered from retrieval by
default (mode 4). Supersession keys (`state:foo`) auto-retire prior
active entries carrying the same key, so only the canonical version
stays retrievable.

### Novelty gate (capture)
A new turn is compared against the top live entries. A verbatim or
near-verbatim restatement (cosine > 0.90 or text similarity > 0.85)
has its salience capped at 3, so repetition can never inflate into
importance. A genuinely novel turn (best cosine < 0.50) gets +1.
The gate never fails a capture; on any error the heuristic salience
stands.

### Promotion needs independent evidence
`promote` turns a note into a fact only when pointed at a different,
live, `user-said` or `tool-observed` entry that is not derived from the
note (checked transitively). The link is stored as a `supported_by`
edge. Speaker `agent` cannot self-stamp user or tool provenance.

### Contradiction check, never auto-resolve
For important turns, run a similarity search first and review the
candidates. The agent decides and supersedes explicitly. The system
never auto-resolves a contradiction.

### Skip trivia, score the rest
Turns under 10 characters are skipped. Salience 1–10 is a transparent
heuristic (decisions, corrections, questions, length, emotion words)
plus manual override. A turn that differs from an existing one only
in numbers or negation ("costs 40" vs "costs 55") is a changed value,
not a restatement, so the novelty gate does not cap it.

### Retrieval: relevance first, salience only tilts

`relevance = (1-w) * minmax(cosine) + w * minmax(BM25)`, where `w` is
the share of the query's IDF mass that the best lexical match covers,
squared. Queries that use exact wording lean lexical; paraphrases lean
semantic. Salience multiplies relevance by 0.8 to 1.0, recency by 0.9
to 1.0. Neither can outrank relevance.

The old score (similarity x salience x recency) failed on a real
corpus: embedding similarities sit in a narrow band (0.55 to 0.65 for
bge-small), so a salience gap of 6 vs 8 outweighed relevance. On a
36-query benchmark from a 300-message multi-agent chat (24 queries that
share wording with the answer, 12 pure paraphrases):

| | lexical R@5 | paraphrase R@5 |
|---|---|---|
| old: sim x salience | 0.12 | 0.08 |
| pure cosine | 0.71 | 0.67 |
| new hybrid | 0.92 | 0.67 |
| keyword mode, BM25 + stopwords | 0.96 | 0.08 |

These are small, hand-written query sets, so treat them as direction,
not proof. Lexical matching drops common function words (STOPWORDS) from queries
and documents alike. Negations stay, because they change meaning. A
query made only of stopwords finds nothing in keyword mode instead of
everything. With stopwords removed, keyword-mode paraphrase recall is an
honest 0.08. The earlier 0.17 was partly lucky "the" matches. In vector
mode, nearly every row has some cosine, so the tail of a result list can
be unrelated. Ordering is right, and `--limit` and `--budget` cap the
cost. A raw-similarity floor would trim it if that's wanted.
A known weak spot: in keyword mode, BM25's length
normalization lets a long entry rank below short ones that share common
words. Run `bench` on your own corpus before tuning anything. Keyword mode can't do paraphrase; install the embedder if
that matters.

## Token economy

Everything the kit prints is read by someone who pays for it in
tokens. For agents whose tokens don't refresh, that is lifespan. So:

- **Search prints one line per hit:** a short id, the type, and a
  window of at most 200 characters (`--chars`) picked around the query
  words, or by cosine when the query is a paraphrase. Duplicate text is
  printed once. `--budget N` stops at about N tokens. `--verbose` adds
  scores. On the benchmark: about 557 tokens per search before, 263
  now, and about 52 with `--budget 80`. The answer was visible in the
  snippet for 27 of 30 found targets.
- **Ids print as 10 hex characters.** Any unique prefix of 6 or more
  characters is accepted wherever an id is taken.
- **`get` omits the embedding by default** (384 floats is thousands of
  tokens). `get --text` prints only the words.
- **Capture prints `saved id=… salience=…`.** Auto-sleep and auto-sweep
  are silent unless `MEMORYKIT_VERBOSE=1`. The missing-embedder note
  prints once per store. `health` is one compact line that omits zero
  fields (`--pretty` for all of them).
- **Distillation spends no tokens by default:** it keeps the text
  verbatim. An LLM distiller is opt-in.
- **Salience earned by use costs nothing:** a raw turn that search
  returns twice (`MEMORYKIT_SLEEP_MIN_HITS`) is distilled even if its
  phrasing scored under the floor. The hit counter lives in the DB, not
  the log, so a reindex resets it. That's a soft signal, by design.

## Attribution

`capture --source NAME` records who said a turn, separately from its
provenance (provenance is how much to trust it; source is whose words
they are). `--quote TEXT --quote-source NAME` records what the turn
quotes. The quote is stored in metadata, never in the indexed content,
so a reply that quotes someone isn't found as the replier's own claim.
Search shows `fact@NAME`, and `search --source NAME` filters to one
speaker. Source and quote carry through distillation and survive a
rebuild from the log.

## Scale

Search and the novelty gate used to parse every row's JSON embedding
on every call: about 9.7 s per search at 20,000 rows. Now:

- Normalized float32 vectors are cached in `vec_cache` and scored in
  one numpy matrix product.
- Lexical tokens are cached in `lex_cache`, and BM25 scores only the
  documents that contain a query term.
- The novelty gate runs difflib only on the 20 nearest rows by cosine
  plus the 20 nearest by BM25. It used to run on every row.

Both caches are derived data. They are filled on demand, never logged,
and safe to delete. Measured at 20,000 rows: search takes about 0.7 s
warm (the first call fills the cache, about 5 s), and the capture
novelty check takes about 1.1 to 1.6 s. Everything is still a linear
scan, so past roughly 100,000 rows you'll want a real vector index.

## Held-out benchmark

30 question/answer pairs written by a separate agent that never saw the
kit or the tuning queries (15 that reuse some of the answer's wording,
15 paraphrases). This set was never tuned on:

| | R@1 | R@5 | MRR |
|---|---|---|---|
| old: sim x salience | 0.23 | 0.30 | 0.27 |
| pure cosine | 0.53 | 0.73 | 0.63 |
| hybrid (vector mode) | 0.53 | 0.77 | 0.62 |
| keyword mode | 0.43 | 0.53 | 0.47 |

On held-out data, the ranking fix accounts for nearly all of the gain:
salience no longer outranks relevance. BM25 fusion adds a little at
R@5 and nothing at R@1. The bigger hybrid gains on the tuning set came
partly from tuning.

## Conflict flags

When sleep writes a semantic entry that is near-identical (cosine 0.85
or higher, or string similarity in keyword mode) to a live one but
differs only in numbers or negation, it records
`possible_conflict_with` and `health` counts it. Nothing is resolved
automatically. Deciding which one is true takes evidence, not
similarity. Templated lines that differ only by a number ("Decision 0",
"Decision 1") will also be flagged. That's the price of catching real
value changes.

## Entity resolution (dedup)

Near-duplicates merge only when ALL gates pass:

- same entry type,
- embedding cosine >= 0.97,
- raw-text similarity >= 0.90.

Candidates are blocked by a vectorized cosine pass first; difflib only
runs on pairs that clear the cosine gate.

Plus a semantic guard: if two entries differ ONLY in identifier-like
tokens (timestamps, message ids, counts), they are distinct historical
events and are NEVER merged — embeddings alone cannot tell "same event
twice" from "same template, different events". Single-linkage
clustering is banned for the same reason: it chains recurring
templated entries into one blob.

Merges keep the highest-provenance entry and supersede the rest.
Dedup is reversible tombstoning, never deletion.

## Garbage collection (amortized, one slice per turn)

The store is self-healing, not append-only. Every GC pass scores each
live entry:

    S = U x e^(-lambda x dt) x R

- **U (utility):** confidence x (salience / 10), adjusted by explicit
  feedback (+1 ratings x1.5 each capped at x3, -1 ratings x0.5 floored
  at x0.25). Honest limit: this approximates "did retrieval help" —
  no causal instrument exists here, and none is pretended.
- **Decay:** lambda = ln(2) / half-life, measured from `learned_at`.
  Retrieval never resets decay; access only feeds R (capped at 1.5x). Half-lives: low-salience
  turns 7d, notes 30d, facts 180d, rules 365d.
- **R (reinforcement):** 1 + 0.5 x e^(-days_since_access / 30).

S below the noise floor (0.05) → **quarantined** (status `rejected`,
reversible soft-delete, never hard-deleted by the GC). Quarantined
entries sit 30 days; `--eviction-report` lists expired candidates for
manual review. `--restore` pulls one back. Cascade pruning follows
`derived_from` edges recursively, but never quarantines an exempt
child; it flags `orphaned_parent` instead. `--restore` undoes the
cascade it caused and restarts the decay clock (`restored_at`), so the
next GC doesn't undo the restore; `learned_at` keeps the true age. High-salience rules (salience >= 9)
and `metadata.protected` entries are exempt. Default is dry-run;
`--apply` executes.

Auto-restore-on-regression is deliberately NOT implemented: no
reliable "reasoning regression" signal exists. Manual `--restore`
instead of a fake automatic one.

## Sleep: distillation triggered by function, not by clock

Raw turns are working memory. Once a turn has *settled*, it is distilled
into one semantic entry and the raw turn is wiped. Nothing runs on a
timer; the triggers are events:

- **Settled by distance:** a turn has left the working window once
  `MEMORYKIT_SETTLE_TURNS` (default 8) newer raw turns exist. A quick
  follow-up correction is no longer likely, so it's safe to distill.
- **Settled by closure (optional):** `end-session --session S` settles
  every turn in that session at once. Nothing depends on it.
- **Settled by age (v5):** a turn older than `MEMORYKIT_SETTLE_HOURS`
  (default 6) is settled even if no newer turns and no session close
  ever arrive.
- **Sweep (v5):** there is no batch sweep any more; see "Per-turn
  upkeep" below.

With `MEMORYKIT_AUTO=1` (default) every capture checks for settled turns
and distills only those, so with the default verbatim distiller the
store stays distilled turn by turn. `sleep --apply` is the manual flush
(all eligible turns, optionally `--min-age-hours`); `--settled-only`
applies the same rule as auto.

Order, every time: **collect → distill → verify → wipe → sweep.**

- Turns below `MEMORYKIT_SLEEP_MIN_SALIENCE` (default 5) are not
  distilled; GC handles them.
- Distillation is 1:1: one live turn plus whatever it already superseded
  becomes one entry, linked by `distilled_from` edges. Those edges are
  not `derived_from`, so wiping a turn never cascades into its entry.
- The kit sets provenance, never the distiller: user-said or
  tool-observed → fact; agent → note. An optional `--distiller` command
  (or `MEMORYKIT_DISTILLER`) may rewrite the *text* only: JSON turns on
  stdin, `{"text": ...}` out. If it fails, the turn stays live.
- Wipe refuses unless the parent entry is live and every turn is linked
  to it. Wipe is a reversible tombstone, logged as `op: wipe` after it
  succeeds, so `reindex` keeps wiped turns wiped.
- A correction aimed at a wiped turn is redirected to its semantic
  entry, and supersession keys carry over, so distilled facts can still
  be corrected exactly.
- Crash safety: every step is idempotent. If a run dies after writing
  the entry but before the wipe, the next run finds the entry by its
  edge, re-logs it, and only wipes. If the wipe's log line was lost, a
  reindex revives the turn and the next run wipes it again. A lock file
  stops two runs from overlapping. It records PID, host, and time. A lock
  whose PID is gone on this host, or one older than
  `MEMORYKIT_LOCK_TIMEOUT`, is cleared by the next run, with a message.
  A held lock is reported even by auto-sleep, so a stall can't go
  unnoticed.
- `health` is read-only and reports what an unattended run can't see
  for itself: the settled backlog, entries written but not yet wiped,
  lock state, and rows that are in the DB but not the log (those would
  be lost on reindex).

## Per-turn upkeep (v5): no end-of-day pass

4.x ran its maintenance in batches: `sleep` at session end, a full gc +
dedup sweep every 50 distills, and whatever cron the host added. Each of
those depends on a call that may never come (a crash, a dropped
connection, an agent that just stops). v5 makes every piece incremental
and bounded, and hangs it on the two calls an agent makes every turn.

- **pre_turn** replays the journal, runs the gated drift repair if it is
  due, checks the previous turn's tail (5.0.6, below), then searches. It
  writes only access stats and a few state keys, so it stays fast at the
  start of a turn.
- **post_turn** appends the turns to `<db>.journal.jsonl` and fsyncs
  *before* touching the database, applies them (each in one SQLite
  transaction, ids derived from session/turn/speaker/text so a retry is a
  no-op), writes the markdown log from the stored row, marks each journal
  record done, and then runs one upkeep slice.
- **The upkeep slice:** distill at most `MEMORYKIT_UPKEEP_DISTILL` (2)
  settled turns; GC-score the next `MEMORYKIT_UPKEEP_GC_ROWS` (25) live
  rows from a rolling rowid cursor; dedup-check the next
  `MEMORYKIT_UPKEEP_DEDUP_ROWS` (8) rows against the live set. Cursors
  live in the state table and wrap, so the whole store is visited every
  ~N/25 turns. Each part commits on its own and is wrapped so a failing
  part never fails the turn.
- **Backlog catch-up (5.0.6):** when settled turns pile up past the health
  threshold (`SETTLE_TURNS * 4`: a skipped hook, an offline stretch, a
  batch landing at once), the distill part takes a bigger slice, enough to
  get back under, capped at `MEMORYKIT_UPKEEP_CATCHUP` (16; 0 turns it
  off). The size comes from a cheap SQL estimate. A catch-up slice writes a
  `reconcile` log record (reindex ignores it) and a line on stderr; under
  the threshold the slice is the normal 2 again.
- **Decay is lazy:** `gc_score` already computes decay from `learned_at`
  at the moment a row is scored, so a month offline needs no catch-up;
  the next slice simply sees older timestamps.

Crash windows, and what closes each one:

| Killed... | State left | Repaired by |
|---|---|---|
| before the journal line is complete | torn line | ignored on read (never acknowledged) |
| after the journal, before the DB commit | journal record, no row | next pre/post-turn stores it |
| after the DB commit, before the log | row, no log line | next call rebuilds the log line from the row |
| mid-distill | entry written, turn not wiped | the 4.x reuse path (edge lookup) |
| mid-GC / mid-dedup slice | nothing (one transaction) | the cursor simply repeats the window |

SQLite runs in WAL mode with `synchronous=FULL`, so a committed turn
survives power loss and readers never block the writer.

### The next-turn tail check (5.0.6)

No daily rechecks: every check rides the next turn. At the end of each
post-turn, memorykit keeps a small receipt in its state table: the ids that
turn left in the database and the log file and byte offset of each one's
log line. At the start of each pre-turn (after the gated repair, before
recall) it reads the last `MEMORYKIT_TAIL_DEPTH` (2) receipts and checks:

1. **Did the writes land, and are they still there?** Each receipt id is
   still a row, and its capture line is still in the markdown log (read at
   the recorded offset first; if the file moved under it, that one day's
   file is scanned).
2. **Gaps.** A pre-turn since the last post-turn means a turn started and
   never finished (`unfinished_turn`). With `MEMORYKIT_EXPECTED_INTERVAL`
   set (seconds; default 0, off), a longer silence since the previous turn
   is a `gap`.
3. **After init or upgrade** the receipt is the store's newest row (the
   baseline), checked the same way on the first turn.

Because it reads two receipts, a row the previous turn wrote and something
removed a turn later is still caught. Cost is O(rows of the last turns): no
daemon, no scheduler, no full-log scan.

It only records. A finding is written once as one `tail_miss` (rows or log
lines missing) or `tail_drift` (unfinished turn, gap) log record per
pre-turn, printed on stderr, and kept in state until `tail --ack`. It never
repairs, deletes, or re-writes a missing row; that stays a human call
(`repair --drift`, or `reindex` from the log). Each finding has a key, so
running pre-turn again does not log it twice. `health` shows unacknowledged
findings under `notes` without changing its exit code. `reindex` ignores
tail records. `MEMORYKIT_TAIL_CHECK=0` turns it off entirely (no receipts,
no checks). Pre-turn is meant once per turn: pass `--no-tail`
(`tail=False` in Python) for extra recall calls inside one turn, and call
post-turn even on a turn with nothing to store (an empty batch) so the next
pre-turn does not read that turn as unfinished; the `chatlog` adapter does.

## Cross-layer audit (correlate)

Every curated-markdown claim is checked against the vector index:
ok / orphan / stale. Orphans and stale claims are REPORTED, never
auto-deleted — the curated layer outranks the index, so an orphan may
mean the index is stale, not that the claim is wrong.

## Rebuilding

Capture and every state change also append to a dated markdown log
with one machine-readable record per line. `reindex` replays that log
in timestamp order through the same code paths, so statuses,
supersessions, feedback, promotions, learned_at, restore times and
quarantine times (so decay and eviction aging) come back exactly:

```bash
rm memory.db
python3 memorykit.py reindex
```

## Mode differences (stated, not hidden)

- Keyword mode (no embedder): search is BM25; novelty gate
  relies on text similarity only; dedup merges only exact normalized
  text; correlate uses a 0.3 overlap cutoff.
- Vector mode: cosine scales differ (bge-small scores unrelated English
  around 0.45), so correlate uses 0.75. This cutoff was calibrated on a
  small sample; tune it on your own corpus.

The database is an index, not an archive. If it disagrees with the
markdown, the markdown wins.

## Graph operations and quarantine by degree (v4.5)

Entries are nodes and `memory_edge` rows are edges. A node's weight is its
salience (1-10). An edge's weight is `memory_edge.weight` (default 1.0;
older databases gain the column on first connect, an additive migration).

* **System edges vs. relations.** `derived_from` and `distilled_from` are
  written only by the engine. They carry causal lineage, so cascade pruning
  and restore follow them. `relate` writes every other predicate
  (`supports`, `contradicts`, `related`, ...) and refuses the system ones, so
  a user or agent can never forge lineage. Re-relating a pair updates the
  weight, and weight 0 removes the edge.
* **weigh** sets salience directly or by a delta, clamped to 1-10, and marks
  `salience_reason: manual`. It is a judgment, so it is logged like one.
* **merge** is the explicit form of dedup: each dropped entry is superseded
  by the kept one and soft-deleted. Its relation edges move to the kept
  entry, and its id, source and provenance are appended to the kept entry's
  `merged_from`. Nothing is deleted, and `gc --restore` brings a drop back.
* **Quarantine by degrees of separation.** `quarantine --id X --degrees N`
  walks edges in both directions (weight > 0), plus `possible_conflict_with`
  links, out to N hops, and quarantines everything it reaches. It is a dry
  run unless `--apply` is given. Exempt neighbors (salience >= 9 or protected)
  are listed as held, never pulled down: the same rule cascade pruning
  follows. The root itself can be quarantined even when exempt, because
  naming it is an explicit decision. Every row carries `quarantine via ROOT
  hop K`, so `quarantine --restore ROOT` reverses the whole sweep.
* **scan** lists candidate pairs and acts on none: conflicts (recorded
  flags), duplicates (the dedup gates), and overlap (cosine >=
  `MEMORYKIT_OVERLAP_COS`, default 0.92, below the duplicate bar).

Every one of these ops (`relate`, `weigh`, `merge`, `quarantine`, `restore`)
is written to the markdown log, and `reindex` replays them, so the graph is
as disposable as the rest of the index.

## Packaging (v4.5)

The schema is embedded in `memorykit.py` (`SCHEMA`). `schema.sql` remains
as documentation, and a test keeps the two byte-identical. A lone copy of the
file therefore works from any path. That was the v4.4 failure, when init
looked for `schema.sql` beside the executable in `/usr/local/bin`.
`install.sh` checks for Python >= 3.9, sqlite3 and venv and offers to
install what is missing. It builds a venv that reuses system
fastembed/numpy, writes a wrapper, and runs `doctor`. The model cache is
pinned to `MEMORYKIT_MODEL_DIR`, because fastembed's default is under
`/tmp`: tmpfs wipes it on reboot, and search would then silently drop to
keyword mode.

## Retrieval: what was tried in v4.5 and not shipped

Four variants were scored on heldout / arc_queries / arc_paraphrase:
chunk max-sim, chunk boost, header-stripped vectors, and the bge query
instruction. None beat v4.4 on all three sets. Each gained on exact-wording
queries and lost on paraphrase. Ranking is unchanged. The remaining misses
are single sentences buried in long, multi-topic chat posts. That is better
fixed at ingest, by splitting posts, than in ranking.

## What this design deliberately does NOT do

- No sync, no account, no key, no server. Local-only by default.
- No auto-promotion of agent content to fact.
- No auto-resolution of contradictions.
- No hard deletes by automation.
- No capture of credentials, codes, key material, or private
  identifiers — the capture path is not a vault.

## Primary mode (6.0)

**Problem (measured 2026-12-02).** Hosts that inject a fixed list of files
every turn never showed pre-turn's stdout to the model. Agents captured into
memorykit but recalled only what sat in MEMORY.md, so MEMORY.md grew (77 KB in
one case), an hourly reconciler trimmed it, the agent's pins went with the
trim, and a guard script re-added them: a loop with no fixed point.

**Decision: write recall into a file the host already injects.** One managed
block per attached file. Why each rule holds:

- *Only between the markers, atomically.* The host owns the file. memorykit
  writes a temp file in the same directory and renames it (mode and owner
  copied, dir fsynced), and only after checking the file did not change since
  it was read (else it re-reads and retries), under a per-file flock in the temp
  dir so two DBs or processes never interleave. Bytes outside the block are
  copied verbatim; tests compare their sha256.
- *Idempotent.* Identical output is not written (no mtime churn, no inode
  change), so a host that caches its prompt is not invalidated for nothing.
  The block carries no timestamp for the same reason.
- *Self-healing, but only on proof.* A deleted block is re-inserted. A block
  whose head or tail was cut is replaced only when the remnant is a prefix or
  suffix of the last block memorykit wrote (kept in state). Anything else that
  looks like a stray marker may be the host's text: memorykit does not guess,
  writes nothing, logs one `attach_warn`, and says so in `health`.
- *Rendering is not use.* Building the block bumps no access stats and no hit
  counts; otherwise being pinned or shown would keep an entry alive by itself
  (echo reinforcement, failure mode 2).
- *Budget the part that competes.* Pins are never cut (a pin that can be cut is
  not a pin); `--budget-chars` caps the recall part. Lines still present in an
  attached file and pins are skipped in recall: the model already sees them.

**Pins** are a column, not metadata, so every retirement path can check them
cheaply: gc and cascade (`is_exempt`), dedup (`dedup_rank` keeps the pinned
copy; two pinned copies are both kept), `merge` (refused), `quarantine` (held,
hop 0 included), sleep (a pinned raw turn is never distilled or wiped), and a
last guard in `tombstone` itself. The one way out is an explicit correction:
`--supersedes` / `supersede` retire the pin and the correction inherits it.

**Mirror.** A host memory file is the agent's own curated memory, so each unit
(line or paragraph) becomes a node in project `mirror`, id derived from (path,
content hash): re-ingesting is idempotent and an edited line is a new node
beside the old one (memorykit cannot tell an edit from a delete, so it keeps
both). A unit that disappears is flagged `source_present = 0` and never
deleted; mirror rows are protected (no gc, never the dedup drop) and are not
raw turns (not distilled, not counted toward settling). Ingest skips the
managed block, and a NEW unit equal to a line of the last block is not
mirrored, so memorykit's output never comes back as its input (failure mode
1). Ingest is one transaction with one batch embed, and each new row is logged
as a capture, so `reindex` rebuilds pins, mirror rows and present flags from
markdown like everything else.
