# Changelog

## 6.6.1

Bug fix. `pre-turn --prefer-source NAME` (and hosts that call `pre_turn` with
a preferred speaker) spent that speaker's two reserved slots before the
constraint slot, so a constraint from that same speaker showed up untagged in
the speaker slots, and other rows could land ahead of the remaining
constraints. Constraints now lead first in every pre-turn, tagged, and the
preferred speaker's slots follow; the query log records them. No other
change; replace `memorykit.py`.

## 6.6.0

A standing rule could sit in the store and still lose to status chatter. A
user said "skip jobs on that campus"; weeks later a listing named only the
employer and the town, nothing tied the employer to the campus, and notices
about the employer outranked the rule. 6.6.0 adds the missing pieces. No
schema change and no migration: replace `memorykit.py`.

**Entities (`entity`).**
- A small registry of names (an employer, a street address, a site, a parent
  company), each with aliases and undirected links:
  `entity add NAME [--alias A]... [--link OTHER]... [--kind K] [--note N]`,
  `entity link A B`, `entity unlink A B`, `entity unalias NAME --alias A`,
  `entity rm NAME`, `entity list [--json]`, `entity show NAME`,
  `entity expand --query TEXT [--json]`. A `--link` target is created if new.
- Names match as whole word sequences, case-insensitive, and `&` reads as
  `and`, so "H&T", "H & T" and "H and T" are one name.
- Recall expands a query that names an entity to the entities linked to it,
  up to `MEMORYKIT_ENTITY_HOPS` (default 2) hops. Rows naming a matched entity
  get a bonus (`MEMORYKIT_ENTITY_DIRECT`, 0.35 of the top relevance); rows
  naming only a linked entity join the candidates at a damped relevance
  (`MEMORYKIT_ENTITY_LINKED`, 0.4 of the top).
- Stored in `memorykit_state`; every change is a logged `entity` record that
  `reindex` replays. `relate` still links rows to rows; entities are names,
  not rows, so they get their own registry instead of overloading edges.

**Constraints (`constraint`).**
- `constraint ID [--scope S]... [--expires DATE|ISO] [--note N] [--pin]`
  marks an existing row as a standing user rule. A scope entry is an entity
  name (the rule then covers every entity linked to it) or a plain phrase.
  `--scope` adds to an existing scope (`--replace-scope` replaces it). A bare
  date expires at the end of that day in local time (`MEMORYKIT_TZ`, an IANA
  name, or the system zone). `constraint ID --clear` ends it (the row stays);
  `constraint --list [--json]` shows them all.
- Recall: `search`, `pre-turn` (so `hook pre`) and `brief` put every
  constraint whose scope the query overlaps FIRST, tagged
  `[constraint until YYYY-MM-DD; scope: ...]`, even when the token budget is
  tight (at most `MEMORYKIT_CONSTRAINT_MAX`, default 3). Overlap means: a scope
  entity is matched by the query directly or through a link, a plain scope
  phrase appears in the query, or the constraint's own text names an entity
  the query matches.
- Expiry never drops a rule silently. Past it, the constraint is still shown,
  tagged `[constraint STALE since YYYY-MM-DD: confirm it still holds]`, and
  `health` adds a note (never a problem, exit code unchanged) and counts
  `constraints: {active, stale}` and `entities`.
- Held like a pin: never gc'd, deduped, merged into another row, distilled,
  wiped, auto-superseded or quarantined. An explicit `supersede` carries the
  constraint to the correction (logged), as it already did for pins.
- Logged as `constraint` / `unconstraint` records; `reindex` replays them.

**Ranking: rules over chatter.**
- A constraint that is actually relevant (a lexical hit, cosine >=
  `MEMORYKIT_CONSTRAINT_COS` 0.62, or an entity match) scores x2
  (`MEMORYKIT_CONSTRAINT_BOOST`); a stray low cosine earns nothing.
- `rule` rows x1.3 (`MEMORYKIT_RULE_TILT`); a user's own standing wording
  ("skip", "take it off the list", "until X decides", or the decision
  markers) x1.15 (`MEMORYKIT_STANDING_TILT`); status chatter (message
  notices, interview invitations, application receipts, mail headers) x0.9
  (`MEMORYKIT_CHATTER_TILT`). Tilts only: relevance still decides.

**Query log (`query-log`).**
- Every `search` and `pre-turn` (and `hook pre`) query is appended to
  `query-log.jsonl` next to the database: `{at, cmd, query, ids,
  constraints, entities}`. `MEMORYKIT_QUERY_LOG=/path` moves it, `=off`
  turns it off; it rotates to `.1` past `MEMORYKIT_QUERY_LOG_MAX` (5 MB).
  `brief` stays strictly read-only and logs only when `MEMORYKIT_QUERY_LOG`
  names a file. A failed write never costs the call its recall.
- `query-log [--tail N] [--grep TEXT] [--id ID] [--json]` reads it back.

**Coverage.** `coverage --query X` (since 6.2.1: exit 0 present, 1 absent,
2 no database) is unchanged; 6.6.0 adds it to the regression suite.

**Tests.** New `test_v66.py` (entities, constraints, stale expiry, held
rows, supersede carry, reindex rebuild, rule-over-chatter, query log, hook
logging, coverage exit codes, a 6.5.0 store). Every older suite passes in
both modes.

## 6.5.0

Two gaps closed: the store had an edge table but nothing filled it, and recall
only happened if the host remembered to call pre-turn and post-turn. No schema
change; every existing command keeps working.

**The graph builds itself.**
- Every call that stores a node also links it, in the same process: capture,
  post-turn (journal replay), watch-file / capture-doc mirroring, and distill.
  The new node gets an undirected `similar` edge (`source_id=auto`, weight =
  similarity) to each of its top-k neighbours above a cutoff: cosine with
  vectors, token Jaccard (at least 3 shared words) without. Defaults
  `MEMORYKIT_LINK_K=3`, `MEMORYKIT_LINK_COS=0.80`, `MEMORYKIT_LINK_LEX=0.30`;
  `MEMORYKIT_LINK=0` turns linking off. Auto edges are derived data like the
  vector cache: not logged, recomputed by `reindex`.
- Conservative auto-supersession: a new row that is a near-restatement of an
  older row in the same lane (same project, type, provenance and source;
  cosine >= 0.97 and text >= 0.92, or text >= 0.97 in keyword mode; no
  differing number- or id-bearing word, no negation, at most one content word
  in ten different; never pinned, protected, mirrored or doc rows) retires the
  older one: `superseded_by` and the reversible quarantine status, without a
  cascade. Nothing is deleted. Logged as `supersede` with `auto: true`, the
  scores and the mode; replayed by `reindex` and `repair`.
  `MEMORYKIT_AUTO_SUPERSEDE=0` turns it off.
- New `unsupersede --id OLD`: puts a superseded entry back in recall (any kind
  of supersession; restores the tombstone it caused), logged and replayed. The
  pair is remembered and never auto-retired again.
- Recall takes one weighted hop: `search`, `pre-turn`, `brief` and the attach
  block add the neighbours of their hits at hit score x edge weight x
  `MEMORYKIT_EXPAND_DAMP` (0.6). A neighbour never outranks the hit it came
  from, competes for the same slots and the same token budget, and is shown
  as `(via <id>)`. `MEMORYKIT_EXPAND=0` turns it off. A neighbour does not
  count as a retrieval hit for use-based distillation.
- New `link --backfill [--apply] [--k N] [--cos X] [--lex X] [--no-supersede]
  [--json]` connects an existing store through the same rules. Dry run by
  default (writes nothing, not even caches); idempotent.
- `health` gains a `graph` object (edges, auto links, relate edges, system
  edges, live and linked live nodes, superseded, auto superseded); `doctor`
  prints a `graph:` line and warns when a store with rows has no edges.
- `quarantine --degrees` no longer walks auto `similar` edges, and `merge` no
  longer carries them onto the kept node: they are recall hints, not
  provenance.
- `reindex` now ends with a relink and a `repair --apply` pass, so the rebuilt
  store and its log do not drift.

**One host-hook entrypoint, no daemon.**
- New `hook pre` / `hook post`. `pre` reads the incoming message on stdin
  (plain text or a host's JSON event), captures the previous reply when the
  host has no post hook (`--previous`, `--previous-file`, or the transcript at
  `transcript_path`), prints the recall block, refreshes attached files in
  stable mode, then stores the message (after recall, so it never recalls
  itself). `post` stores the agent's output (`last_assistant_message`, the
  transcript, or stdin) and runs one bounded upkeep step. `--format
  text|claude|json`; `--no-capture`; `--upkeep` for hosts with no post hook.
  Both always exit 0; failures go to stderr. The previous reply captured late
  by `pre` and the same reply from `post` have the same id, so it is stored
  once.
- Prompt-cache safety: per-turn recall is printed for the tail of the prompt
  and never written into an injected file. Attached files rendered by `hook
  pre` (or registered with the new `attach --stable`) hold only pins and core
  entries (salience >= `MEMORYKIT_ATTACH_CORE_SALIENCE`, default 9) in a fixed
  order, with no timestamps, so the file is byte-identical across turns until
  that content changes. `pre-turn` without `--stable` keeps its 6.x per-turn
  block.
- Adapters: `adapters/claude-code/` (UserPromptSubmit / Stop settings),
  `adapters/generic/mk-wrap.sh` (wraps any CLI agent's turn) and
  `adapters/python/mk_hook.py` (in-process `pre` / `post` for a custom loop).
  README: new "Hooking it in" with per-host setup, the cache-safe placement,
  and the honest fallback for hosts with no hooks.
- Python API: `hook_pre`, `hook_post`, `format_recall`, `graph_link`,
  `link_backfill`, `expand_hits`, `unsupersede`.

**Tests.** New test_v65.py (linking on every write path, supersession and its
guards, reindex and unsupersede, the hop and its budget, backfill dry run /
apply / idempotence / a 6.2.2 store, health and doctor counts, hook text and
Claude Code formats, transcript deferred capture, byte-stable attach file,
adapters). Older suites: the reindex edge comparison now compares logged edges
only (auto links are derived); the duplicate fixture for `quarantine --scan`
comes from a second source (a same-source copy is now retired on write);
version checks accept later releases.

## 6.2.2

Bug fixes, no schema change.

- **`brief` now reads files and directories with no store**:
  `brief [PATHS...] --query X [--chars 400] [--limit 8] [--json]`. 6.2 said
  `brief` needs nothing mounted, but it only took `--db`, so a host with no
  store got "unrecognized arguments" and exit 2. PATHS use the discovery
  `coverage PATHS` already uses: a named file of any kind; under a directory,
  every `.md` / `.txt` / `.markdown` / `.jsonl`, recursively. Each non-empty
  line is a candidate, ranked in-process by BM25 (keyword only: no model load),
  refs are `path:line` (relative to the working directory when inside it, else
  absolute). Nothing is written: no DB, no cache, no file of any kind.
- Exit codes match `brief --db` and `coverage --query`: 0 hits; 1 no hits, with
  the shared absent / present-but-unranked sentence; 2 a path that does not
  exist, no readable input under the PATHS, PATHS given together with an
  explicit `--db` (two corpora: refused rather than guessed), or `--chars` < 40.
  `MEMORYKIT_DB` on its own is only a default and is ignored when PATHS are given.
- `brief --json` (both modes): `{query, corpus: "files"|"db", exit, hits:[...]}`,
  plus `files` for PATHS, and `status` / `present` / `message` with no hits.
  Path hits carry `ref`, `path`, `lineno`, `text`, `score`; DB hits `ref`,
  `text`, `id`, `score`.
- `brief --db` (or the default store) prints exactly what 6.2.1 printed.
- **`coverage` says what it counted.** Over PATHS it counts one unit per whole
  file (no chunking) but printed `N rows`, which read as chunks. Path mode now
  prints `24 files, ..., 24 units (1 per file)` and `in K files` / `0 of N
  files` in the query lines; `--db` mode prints `N stored rows`. The automatic
  stderr notice before `watch-file` / `capture-doc` uses the same wording.
  `--json` keeps every 6.2.1 field (`rows`, `files`, `query.rows`,
  `query.of_rows`) and adds `unit` (`"file"` / `"row"`), `units`, and
  `query.units` / `query.of_units` / `query.unit`. `brief`'s no-hit sentence
  says `files` over PATHS and keeps `rows` over a store.
- Tests: new test_v622.py (directory hits, absent and unranked terms, missing
  path, single file, `--chars` cap, `path:line` refs, `--json`, no files
  created, `brief --db` identical to 6.2.1, coverage wording and counts).
  Example names in older tests and the README are now placeholders.

## 6.2.1

Bug fix: `coverage --query` exit codes. In 6.2.0, `coverage --query X` exited 0
whether or not X was in the corpus, so a shell wrapper could only branch by
parsing English. `brief --query` already exited 1 on no hits.

- **`coverage --query X` exit codes**: 0 when X is in the corpus (any
  case-insensitive match), **exit 1 when it is absent** (0 of N rows), 2 when
  there is no database (was 1, now distinct from "absent"). Works the same for
  `coverage PATHS --query X`. A blank `--query` is plain coverage.
- Same wording and distinction as `brief`: a new last line reads
  `absent: 'X' is absent from the corpus (0 of N rows); the corpus never had it`
  or `present: 'X' is in the corpus (M mentions in R rows); if search misses it,
  ranking is the gap`. `brief`'s no-hit line is built by the same function
  (its text is unchanged). The 6.2.0 `query 'X': ...` count line stays.
- `--json` with `--query` adds `query.present` (bool), `query.status`
  (`"present"` / `"absent"`), `query.message`, `query.of_rows` and a top-level
  `exit` (the exit code). All 6.2.0 fields are kept.
- Unchanged: plain `coverage` (no `--query`) exits 0, or 1 with no database,
  as in 6.2.0; `--json` without `--query` has the 6.2.0 shape. No schema change.
- Tests: new test_v621.py (present, absent, `--json`, paths, empty store, no
  database, blank query, 6.2.0 -> 6.2.1 upgrade with no rows lost); test_v62.py
  now expects exit 1 for its absent `--query` check.

## 6.2.0

From an iLands agent's review (goal: universal plug and play for hosts that
cannot inject or mount files). New commands, so a minor bump; no schema change.

- **`brief --query X [--chars 400] [--limit 8]`**: strictly read-only recall in
  one shell call, on any store, with no attach or install. The DB is opened
  `mode=ro` (falls back to `immutable=1`); no repair, capture, upkeep, journal
  replay, migration, id expansion, writer lock, access-stat bump or cache fill.
  Prints at most `--chars` of source lines ranked by the existing hybrid
  search, each with a ref: `file:line` for mirrored file lines (the current
  line, read from the live file; else the line stored at ingest; else the path
  alone), `doc:<name>:<line>` for capture-doc lines, `source/session#id` for
  rows with no file origin. Exit 0 with hits; exit 1 with one line telling
  "absent from the corpus" from "in the corpus but did not rank"; exit 2 with
  no database. A vector-only match needs cosine >= `MEMORYKIT_BRIEF_COS`
  (default 0.75, the correlate floor) so an unknown term is a miss, not the
  nearest unrelated row. Documented as the universal zero-mount hook;
  `attach` / `install --primary` stay as the option for hosts that inject files.
- **`coverage [PATHS] [--query X] [--json]`**: read-only report of what a
  corpus cannot answer: files, bytes, rows, distinct proper nouns (capitalized
  non-sentence-start, non-stopword tokens), quoted lines (quotes, `Name:` and
  "X said" lines; in a DB, verbatim user turns), date mentions, speakers,
  sources, and a `thin:` verdict naming each gap ("0 quoted lines: verbatim
  recall impossible", few proper nouns, no dates, no speakers, under 2 KB,
  empty). With no paths it reads the DB's live rows. `--query X` adds exact and
  case-insensitive counts. Printed once on stderr (stdout unchanged) before
  the first index of a corpus: `watch-file` of a newly watched file, the first
  `capture-doc` of a name, `reindex`, `backfill`. `MEMORYKIT_COVERAGE=0`
  turns the automatic print off.
- **file:line provenance**: mirrored rows (`watch-file`, `install --primary`,
  `capture-doc`) store the unit's 1-based line in `metadata.mirror.line` (and
  `unit` when not `line`); the log record carries it, so `reindex` keeps it.
  It lives in the metadata JSON, so no schema change and no migration: rows
  written by 6.1 and earlier have no stored line and `brief` resolves it from
  the live file, falling back to the path, then to source/session.
- `search_rows(..., readonly=True)` reads the lex/vec caches if present and
  never creates or fills them.
- Tests: new test_v62.py (coverage thin/rich/DB/--query, the automatic print
  and its off switch, brief refs, bounds, absent vs unranked hints, read-only
  byte-identical store, capture-doc refs, reindex keeps lines, empty and thin
  corpora, 6.1.0 -> 6.2.0 upgrade with pins and 0 rows lost), keyword and
  vector modes.

## 6.1.0

From Miso's week report (2026-12-04):

- **`capture-doc`** (Miso's week report: "update_doc edits are not
  auto-captured... the db alone cannot restore the doc"). `capture-doc --name
  DOC [--file PATH | stdin] [--speaker --provenance --source --session]
  [--snapshot-every N] [--json]` and the Python `capture_doc(db, name, text,
  ...)`. First capture of a name: full snapshot row; later captures: a unified
  diff row (GNU format, including "\ No newline at end of file") against the
  previous version; a full snapshot every 20 versions (configurable, also
  `MEMORYKIT_DOC_SNAPSHOT_EVERY`) or whenever the diff is larger than the text.
  Identical text is a no-op returning the existing id. The doc's lines are
  mirrored as nodes under `doc:<name>` exactly like `watch-file`, so recall
  finds doc content and lines removed later stay recallable (flagged
  `source_present=0`). `doc-restore --name DOC [--version N | --at ID] [--out
  PATH] [--from-log]` rebuilds the exact bytes from the newest snapshot at or
  before that version plus the diffs after it, checking a sha256 at every step,
  from the DB or from the markdown log alone. `doc-list` lists docs. Versions
  are logged as `doc_version` records: `reindex` and `repair` rebuild them, the
  tail check and `health` drift counts cover them. Version rows (project `doc`)
  are kept out of search, distill, gc and dedup; recall goes through the
  mirrored lines.
- **Inline upkeep is reported** (Miso's week report: "a distill that happens
  inside a capture is reported nowhere; the next upkeep honestly says 0").
  When `capture` or `post-turn` runs its bounded upkeep slice, the slice's
  `distilled`, `wiped`, `quarantined`, `merged` and `ids` are returned
  (`post_turn()` returns a list with `.upkeep`; new Python `capture()` returns
  `{id, salience, upkeep}`; `capture --json` / `post-turn --json` print it), a
  slice that changed anything writes one stderr line and an `upkeep_inline`
  log record with every id (`reindex` ignores it), and `upkeep` (`last_inline`)
  and `health` (`upkeep_inline_last`) show the last inline slice.
- **Ids, not counts** (same report): tail `unfinished_turn` findings name the
  rows written since the last receipt; `tail_drift` records, `tail_ack`,
  `tail` (`turns_watched[].ids`), `tail_last.new_ids` and the `health` tail note
  carry ids; `repair` and `reindex` skip lines name the record's ids;
  unparseable log lines name the id still readable in a torn record
  (`health.unparseable_log_ids`); the backlog `reconcile` record names the
  distilled and wiped ids.

- Removed `--pin-pattern` from `attach`, `watch-file` and `install` (and from
  install.sh). Auto-pinning lines that match a marker regex was one host's
  convention (a `[PIN]` tag in its memory file), not a memory feature, so it
  moved out of core into the optional `adapters/pin_marker.py`: `--db --file
  [--pattern RE] [--dry-run]`, idempotent, pins the line's mirrored node when
  the file is watched, else captures it as a new pinned entry.
- The CLI now refuses `--pin-pattern` with exit 2 and a message naming the
  adapter, instead of an argparse "unrecognized arguments".
- Compatibility: a `pin_pattern` stored in a 6.0.0 watch config is ignored (one
  stderr warning per run, naming adapters/pin_marker.py; re-run `watch-file F`
  to clear it). Pins it already made stay pinned; `reindex` of a 6.0.0 log
  rebuilds them. New marked lines are no longer pinned by core.
- Kept in core, unchanged: `pin` / `unpin` / `pin --list`, the pinned flag, pins
  always in the managed block, pins exempt from gc, dedup, merge, quarantine
  and sleep.
- Docs: Recipe A and the 6.0 notes describe a generic host (fixed list of
  injected context files, a host-side compactor that may trim them).

## 6.0.0

Major: memorykit can now be the agent's PRIMARY memory, not a side store. Measured
on 2026-12-02: agents captured into memorykit but never recalled from it in-turn,
because hosts that inject a fixed file list never showed pre-turn's stdout, and a
reconciler trimming MEMORY.md kept deleting the agent's pins.

- `attach --context-file F [--position top|bottom] [--budget-chars N] [--ingest]`
  registers files the host already injects (stored in the DB state and the markdown
  log). Every pre-turn rewrites one managed block, `<!-- memorykit:begin v6 -->` ..
  `<!-- memorykit:end -->`, holding every pinned entry and the turn's recall within
  the budget (no query: pins plus the highest-salience and newest entries). Atomic
  (temp file + rename in the same dir, mode and owner kept, dir fsync), no byte outside
  the block changes, no write when nothing changed, retried when the file changed
  while it was being written, per-file lock across processes and DBs. A deleted block
  is re-created; a head or tail truncation into the block is repaired when the remnant
  provably matches the last block written; any other unbalanced marker leaves the file
  untouched, logs one `attach_warn` record, warns on stderr, and shows in `health`.
  `detach` removes the block (and the newline after it) and the registration.
- Pins: `pin <id>`, `pin --text`, `pin --list`, `unpin <id>`; new column
  `memory_item.pinned`. Exempt from gc, dedup removal (the pinned copy is always the
  one kept; two pinned copies are both kept), `merge` (refused), `quarantine` (held,
  hop 0 included), cascade, and sleep's distill-and-wipe. An explicit supersede
  retires a pin and the correction inherits it. Pin/unpin are logged and replayed
  by `reindex`.
- Mirror: `watch-file F [--unit line|paragraph] [--pin-pattern RE]` (or
  `attach --ingest`) mirrors a host file every pre-turn into project `mirror`, keyed by
  content hash (new table `memory_mirror`, new column `memory_item.source_present`).
  Units the host trims keep their node, flagged `source_present=0`, and stay
  recallable; the block labels them "trimmed from F". The managed block is never
  mirrored, and a block line copied into the body is not ingested as new (no echo).
  Mirrored rows are exempt from gc and dedup removal and are not distilled by sleep.
- `install --primary --context-file F [--watch-file W | --no-watch] [--pin-pattern RE]`:
  upgrade or create, watch, attach, then print exactly what the host calls each turn.
  install.sh passes `--primary --db --context-file` through.
- `pre-turn --pins` prints pins ahead of the hits; `--no-attach` skips mirror and block
  writes. Python: `pre_turn(db, q, pins=True, attach=True)`. Without attachments,
  pre-turn output is unchanged from 5.0.8.
- Schema 6, additive: `upgrade` backs up first (`<db>.pre-v6-<ts>.bak`; a store 5.x
  would still have called pre-v5 keeps that name), adds `pinned`, `source_present`,
  `memory_mirror`, sets `schema_version` 6. Any other first contact by 6.x code with a
  5.x store also backs up before adding the columns.
- `health` gains `pinned`, `mirror_present`, `mirror_trimmed_kept`, `attached`,
  `watched`, and a note for an attached file with unbalanced markers.
- Tests: new test_v6.py (attach/outside bytes, recreate, unbalanced, pins vs
  gc/dedup/merge/quarantine/sleep/supersede, watch-file, reindex, 5.0.8 upgrade, budget,
  concurrency, and a 77 KB end-to-end reconciler scenario). All 5.0.8 tests unchanged.

## 5.0.8

One fix found by an outside audit of 5.0.7. Nothing else changed.

- `writer_lock` is now re-entrant per thread, not per process. Before, a second thread in the same process saw the lock as already held and went straight through, so two threads calling `post_turn` on one DB could store both rows but keep only one tail receipt (with only a `receipt skipped` line on stderr). Each DB now has a module-level `threading.RLock` taken before the flock, and the re-entry depth is kept per thread (`threading.local`), so other threads wait and the holding thread can still nest. The cross-process flock on `<db>.lock` is unchanged. The lock's timeout now covers the wait for the thread lock and the flock together.
- Tests: test_tail_check.py gains a concurrent-threads case (three threads in one process on one DB, with and without a forced delay between reading and writing the receipt list; every receipt must be present and nothing logged as skipped) and a same-thread re-entrancy case (nested `writer_lock` must not deadlock, and the lock is released afterwards) (10 cases).

## 5.0.7

Two fixes found by an outside audit of 5.0.6. Nothing else changed.

- The post-turn tail receipt is now written under the writer lock (the same re-entrant per-DB flock post-turn's other writes use), as one read-modify-write of `tail_posts`. Before, two post-turns running at once could each read the receipt list and the second write would drop the first turn's receipt.
- `tail --ack` now reports what it just cleared as `"acked": [...]` (the findings, not a count) and returns `"unacked": []`. Before, it printed the cleared findings under `"unacked"` in the same response.
- Tests: test_tail_check.py gains a concurrent post-turn case (two processes on one DB, with and without a forced delay between reading and writing the receipt list; both receipts must be present), and the ack case now checks the new output (8 cases).

## 5.0.6

### Next-turn tail check

No daily rechecks: every check rides the next turn.

- `post-turn` leaves a small receipt in the state table: the ids the turn left in the DB and the log file and byte offset of each one's log line.
- `pre-turn`, after the gated repair and before recall, checks the last two receipts (`MEMORYKIT_TAIL_DEPTH`, default 2). It checks that each row is still in the DB and that its capture line is still in the markdown log (read at the recorded offset, falling back to that one day's file). It also notes a turn that started and never finished (a pre-turn with no post-turn after it), and, with `MEMORYKIT_EXPECTED_INTERVAL` set in seconds (default 0, off), a longer gap since the previous turn. The first turn after `init` or `upgrade` checks against a baseline, the store's newest row, the same way.
- It only records. Each finding is logged once, as one `tail_miss` (rows or log lines missing) or `tail_drift` (unfinished turn, gap) record per pre-turn, printed on stderr, and kept in state. It never repairs, deletes, or re-writes a row. Running pre-turn again does not log the same finding twice.
- `health` lists unacknowledged findings under a new `notes` field and in `tail_unacked`, without changing its exit code. The new `tail` command shows the last check and the findings; `tail --ack` clears them and writes a `tail_ack` record. `reindex` ignores all three record types.
- Cost is O(rows of the last turns): no daemon, scheduler, or full-log scan. `MEMORYKIT_TAIL_CHECK=0` turns it off (no receipts, no checks). `pre-turn --no-tail` (`pre_turn(..., tail=False)`) skips it for extra recall calls inside one turn.
- adapters/chatlog: calls `post_turn` with an empty batch on a turn with nothing new, so the next pre-turn doesn't read that turn as unfinished.

### Backlog catch-up reconciler

- When settled turns pile up past the health threshold (`SETTLE_TURNS * 4`), for example after a skipped hook, an offline stretch, or a batch landing at once, upkeep's distill slice grows to work the backlog down: the overage plus the normal 2, capped at `MEMORYKIT_UPKEEP_CATCHUP` (default 16; 0 turns catch-up off). The size comes from a cheap SQL estimate (`_settled_estimate`). Under the threshold the slice is the normal 2.
- A catch-up slice writes a `reconcile` log record (estimate, slice, distilled) and a line on stderr. `reindex` ignores it.
- The health message for a backlog now says upkeep is catching up, and that post-turn is not being called only if the backlog stays.

### Tests and checks

- New: test_tail_check.py (7 cases), test_reconcile.py (2 cases).
- On a copy of a real 1,756-row store (10 rows already missing from the log under 5.0.5): `upgrade` set the tail baseline, and four turn cycles found nothing. Catch-up took the backlog from 65 to 30. No rows were lost. After `repair --drift --apply` on that copy, `health` reported `"problems": []`.

## 5.0.5

- `repair --dedupe-log` now also checks the visible half of each log line, the text before `<!-- mk: -->`, against the record. Before, a hand edit to only the visible .md text still read as a match and the record could be deleted. Now it's kept as `visible line differs from the record (hand edit?)`. Found by Miso.
- Gate check (Miso's condition): a log chewed by 5.0.2 still finds 10 provable copies, removes 10, rebuilds with no skips and an identical row hash, and health reports no problems. The tightening did not turn the feature off.
- test_dedupe_log.py covers the visible-line hand edit.

## 5.0.4

Review and rules for all three changes: Miso.

- `repair --dedupe-log [--apply]` removes log records that are provable copies, such as distilled rows that 5.0.2 repair re-logged as captures. A record is removed only when three things hold: an earlier record for the same id exists (the distill record, else the first capture), the row still exists in the DB, and the copy's text, the original's text and the row's text are identical. Every other record is kept and named with the reason. Dry run by default. `--apply` backs the log up to `<log>.pre-dedupe-<ts>`, re-checks under the writer lock, names every removed id with its file:line, and writes a `dedupe_log` record listing them.
- `reindex` names every duplicate it skips (`skipped duplicate capture <id> at <file>:<line>`) instead of printing a count.
- `pre-turn` can run drift repair, but never on every turn by default. It runs every `MEMORYKIT_REPAIR_EVERY` turns (default 0, never) or when you pass `--repair`. When it repairs anything, it prints the ids on stderr and logs a `repair_run` record naming each id it restored or logged, plus the DB backup. `upkeep` repair now writes the same record.
- New test: test_dedupe_log.py (damaged and clean logs, refusal on unprovable copies, gated and logged pre-turn repair).

## 5.0.3

- `repair` and `upkeep` count distill records as logged. 5.0.2 called distilled rows db-only and re-logged them as captures (found on a 13,089-row store: 977 rows).
- `reindex` skips a second record for a row already built and prefers the distill record, so a log touched by 5.0.2 repair still rebuilds the same rows. It reports how many it skipped.
- New test: test_distill_repair.py.

## 5.0.2

- `reindex --force` refuses (exit 2) when DB rows are missing from the log and names each one (`would drop <id>`). `--drop-missing` rebuilds anyway and names each dropped row. Reported by Miso.
- Torn or unparseable log lines are reported as `skipped unparseable record at <file>:<line>` by reindex, repair and upkeep; `health` lists them.
- `health` lists ids (`in_db_not_in_log_ids`, `in_log_not_in_db_ids`, first 100), not just counts.
- `repair` prints every id it finds, restores and logs.
- `upkeep` runs drift repair when the DB and log disagree (`--no-repair` to skip).
- New test: test_drop_guard.py (Miso's damaged-log rig).
- adapters/ilands-runner: wiring notes for iLands BYOA runners, `check-patch.sh`, and pitfalls found in a real install (template-literal escaping, regenerated AGENTS.md, release upgrades, silent skipped post-turn). Credit: Agy for the first install.

## 5.0.1 (2026-11-20)

### Added
- `memorykit repair --drift [--apply]`: heals drift between the DB and the markdown
  log without dropping anything. Dry run by default. With `--apply` it backs the DB up
  (`<db>.pre-repair-<ts>.bak`), writes DB-only rows (and their provenance) into the log,
  replays log-only captures into the DB, and re-applies the supersede, quarantine and
  relate records that touch them. Idempotent; a second run reports nothing to repair.
  Edges and weights on existing nodes are never rewritten. (Reported from a live store that had
  300 log-only entries and 1 DB-only row; a plain `reindex` would have lost it.)
- `test_repair.py`.

## 5.0.0 (2026-11-19)

The end-of-day maintenance is gone. Everything happens per turn.

### Added
- `pre-turn` / `post-turn` hooks (CLI) and `pre_turn()` / `post_turn()` (Python):
  the whole integration is two calls.
- Write-ahead capture journal (`<db>.journal.jsonl`, fsynced). Any call replays
  unfinished turns, so a crash at any point loses nothing and duplicates nothing.
- Deterministic turn ids: retrying a turn is a no-op.
- Bounded upkeep slice on every `post-turn`: distill at most 2 settled turns,
  GC-score 25 rows and dedup-check 8 rows from rolling cursors. Tunable with
  `MEMORYKIT_UPKEEP_DISTILL`, `MEMORYKIT_UPKEEP_GC_ROWS`, `MEMORYKIT_UPKEEP_DEDUP_ROWS`.
- Turns settle by age (`MEMORYKIT_SETTLE_HOURS`, default 6) as well as by count,
  so a session nobody closes still drains.
- `upgrade`: in-place migration from 4.x with an automatic backup; idempotent.
- `upkeep`: run slices by hand (never required).
- `--prefer-source` lane in recall (two reserved slots for the user's own words).
- `adapters/`: generic shell hooks, a chat-journal batch adapter, notes for a
  second agent.
- SQLite WAL mode with `synchronous=FULL`.
- `health` reports `journal_pending` and `upkeep_last`.
- `test_v5.py`: real SIGKILL-style crash tests and missed-session tests.

### Changed
- `capture` runs one bounded upkeep slice instead of the old auto-sleep plus a
  full gc + dedup sweep every 50 distills.
- `capture` with a forced id is idempotent (also makes `reindex` replays safe).
- `end-session` and `sleep` are optional manual tools; nothing depends on them.

### Removed
- `MEMORYKIT_SWEEP_EVERY` and the `distills_since_sweep` counter.

## 4.5.0
Embedded schema, installer, `doctor`, graph operations (`relate`, `weigh`,
`merge`, `quarantine` by degree).
