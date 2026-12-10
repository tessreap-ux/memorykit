# memorykit 6.2: integration brief (read this first)

This file is for whoever (human or AI) is wiring memorykit into an agent,
CLI, chatbot, or VM. README.md is the command reference; DESIGN.md explains
why each rule exists. Read DESIGN.md before changing any default.

## What it is
A local, single-file long-term memory layer for an agent.
- Source of truth: an append-only markdown log (`memory-log/YYYY-MM-DD.md`)
  plus any curated markdown you keep (templates/ has starters).
- Index: a SQLite file (`memory.db`) with vectors + BM25. Disposable;
  `reindex` rebuilds it from the markdown log.
- Engine: `memorykit.py`, Python stdlib only. Optional `fastembed` + `numpy`
  for semantic search (model BAAI/bge-small-en-v1.5, ~130 MB, downloads once).
  Without them it runs in keyword (BM25) mode.
- No server, no network calls except the one-time model download, no keys,
  no telemetry.

## Install
```sh
sh install.sh                 # full (vector) install, asks before apt-get
sh install.sh --keyword-only  # no ML deps, BM25 only (tiny, works anywhere)
memorykit doctor              # verify
```
Or with no installer at all: `python3 memorykit.py <command>` from this folder.
Or: `pip install .` / `pip install .[vector]` (console script `memorykit`).

Point it at a database with `--db PATH` or `MEMORYKIT_DB=PATH`.
One database per agent identity is the intended use.

## The integration contract (2 hooks, no session end)
Any host works if it can run a shell command (or import the module) at
these two points. There is no third hook and no nightly job.

1. PRE-TURN (recall). Before the model answers:
   `memorykit pre-turn --query "<the user's message>" --budget 250 --prefer-source <user name>`
   Inject stdout as "Relevant memory:". One terse line per hit with a short
   id. Make it automatic, not a tool the model may skip.

2. POST-TURN (capture + upkeep). After the model answers, send both sides
   as JSON lines in one call:
   `printf '%s\n' '{"speaker":"user","source":"<name>","session":"S","turn":"N","text":"..."}' '{"speaker":"agent","session":"S","turn":"N","text":"..."}' | memorykit post-turn --jsonl`
   Tool results: `"speaker":"tool"`. The model's own guesses:
   `"provenance":"agent-inferred"`. Third-party pasted text: `"quote":"...","quote_source":"NAME"`.
   Python: `memorykit.pre_turn(db, q, budget)` / `memorykit.post_turn(db, turns)`.

Since 5.0.6 pre-turn also checks the previous turn's tail (its rows and log
lines are still there, no turn was left unfinished) and records what it finds;
it never repairs. Call pre-turn once per turn (`--no-tail` for extra recall
calls) and post-turn on every turn, an empty batch included, or the next
pre-turn notes the turn as unfinished. `memorykit tail` shows findings;
`tail --ack` clears them. `MEMORYKIT_TAIL_CHECK=0` turns it off.

`end-session` still exists as an optional hint; nothing depends on it.

Corrections: capture the new fact with `--supersedes <old-id>` (or a shared
`--supersession-key state:<name>`). Never edit SQLite directly; changes
outside the commands are lost on rebuild.

Maintenance runs a bounded slice inside every post-turn (MEMORYKIT_AUTO=1,
the default). Manual audits, dry-run by default: `gc`, `dedup`,
`quarantine --scan`, `correlate --markdown MEMORY.md`, `health`.

## The universal hook (6.2): `brief`, one shell call, nothing mounted

If your host can run one shell command and read its stdout, that is enough.
No attach, no install, no injected or mounted file:

    memorykit --db PATH brief --query "<the user's message>" [--chars 400] [--limit 8]

- Strictly read-only: no repair, no capture, no upkeep, no writes, no lock
  beyond a read (the DB is opened `mode=ro`). Safe to call any number of times,
  from any process, on a store another process is writing.
- Prints at most `--chars` (default 400) of source lines, ranked by the same
  hybrid search as `pre-turn`, one per line, each prefixed by a ref:
  `path/to/MEMORY.md:42 <line>` for lines mirrored from a file (`watch-file`,
  `install --primary`), `doc:<name>:<line>` for `capture-doc` lines, and
  `<source>/<session>#<id>` for turns with no file origin (`get --id <id>`
  reads the whole entry).
- Exit 0 with hits. Exit 1 with no hits and ONE line that tells the two
  failures apart: the term is absent from the corpus (the corpus never had it)
  vs present but not ranked (try other words or `search`). Exit 2: no database.
- A vector-only match (no query word in the row) needs cosine >= 0.75
  (`MEMORYKIT_BRIEF_COS`), so an unknown name returns exit 1 instead of the
  nearest unrelated row.

This makes `brief` the zero-mount hook: the one thing every host can do.
`attach` / `install --primary` (below) are optional, for hosts that inject a
fixed list of files and want recall written into one of them. Capture still
needs a writer (`post-turn`, `watch-file`, `capture-doc`); `brief` only reads.

### Check the corpus first: `coverage`

    memorykit --db PATH coverage [FILE|DIR ...] [--query TERM] [--json]

Read-only. Reports what a corpus CANNOT answer, not just what matched: file
count, bytes, rows, distinct proper nouns (capitalized tokens that are not a
sentence start or a function word), quoted lines (quotes, `Name:` lines,
"X said"; in a DB, verbatim user turns too), date mentions, speakers and
sources, then a `thin:` verdict naming the gaps, e.g.

    18 files, 120 KB, 412 rows, 1 proper noun, 0 quoted lines, 9 dates, 0 speakers, 18 sources; thin: 0 quoted lines: verbatim recall impossible; ...

With no paths it reads the DB's live rows. `--query Sienna` adds the exact and
case-insensitive counts and one `present:` / `absent:` line (the same wording as
`brief`), so "the index can't find Sienna" and "the corpus never had Sienna" are
told apart in one call.

Exit codes (6.2.1), so a wrapper branches on `$?` instead of parsing text:

| command | 0 | 1 | 2 |
|---|---|---|---|
| `coverage --query X` | X is in the corpus | X is absent (0 of N rows) | no database |
| `coverage` (no `--query`) | report printed | no database | - |
| `brief --query X` | hits printed | no hits (absent or unranked; one line says which) | no database / bad `--chars` |

    if memorykit --db "$DB" coverage --query "$TERM" >/dev/null; then
        echo "in the corpus"; else [ $? -eq 1 ] && echo "absent"; fi

`--json` with `--query` carries `query.present` (true/false), `query.status`
(`present`/`absent`), `query.message` and `exit`. The same report
prints once on stderr (never stdout) before the first index of a corpus:
`watch-file` of a new file, the first `capture-doc` of a name, `reindex`,
`backfill`. `MEMORYKIT_COVERAGE=0` turns that off.

## Primary mode (6.0): make recall reach the model

Recall only helps if it is in the model's context. Pick the recipe that matches
how your host builds context.

### Recipe A: host injects a FIXED list of context files
The runtime loads a fixed set of files every turn (e.g. AGENTS.md, CLAUDE.md,
MEMORY.md) and ignores anything printed by a hook. A host-side compactor may
trim those files when they grow.

1. Once: `memorykit --db DB install --primary --context-file /path/MEMORY.md`
   (MEMORY.md is attached AND mirrored, line by line.)
2. Every turn, BEFORE the runtime reads its files:
   `memorykit --db DB pre-turn --query "<user message>"`
   (Python: `memorykit.pre_turn(DB, user_message)`; a runtime that already calls
   pre_turn needs no change: attached files are rewritten inside that call.)
   If the runtime reads its files before the hook, the block lags one turn
   (pins are still there; the recall part is the previous turn's).
3. Every turn, after the answer: `post-turn --jsonl` as above.
4. Pins go in memorykit (`pin --text "..."` or `pin <id>`). The block shows
   them every turn, so a compactor trimming MEMORY.md (block included) is
   harmless, and every line it trims stays recallable. Optional: if your host
   marks pins inside the file, run `adapters/pin_marker.py` before each turn.
5. A compactor must leave the markers balanced or delete the whole block; a
   stray single marker makes memorykit stop writing that file (logged, in health).

### Recipe B: host runs a shell call and reads stdout (Hark-style)
No runtime hook; the agent (or its wrapper) runs a command every turn.

1. Once: `memorykit --db DB install --primary --context-file /path/memory-notes.md --no-watch`
   (or attach a file the agent reads anyway; `--watch-file` its memory files).
2. Every turn, first thing: `memorykit --db DB pre-turn --pins --query "<user message>"`
   and put stdout in context: pins first, then the hits, one terse line each.
3. Every turn, last thing: `post-turn --jsonl`, both sides of the turn.

### Agents that write documents through a tool (6.1)
If the agent edits a document with a tool (`update_doc`, `write_file` to a
doc, a CMS call), call capture-doc with the new full text immediately BEFORE
that tool runs, every time:

    printf '%s' "$NEW_TEXT" | memorykit --db DB capture-doc --name "<stable doc id>" \
        --speaker agent --source <agent> --session <session>

`--name` is the doc's stable identity (not a file path that may move). The
first capture is a full snapshot, later ones unified diffs (a snapshot every 20
or when the diff is bigger than the text); identical text is a no-op. Capture
rows of turns are summaries and cannot rebuild a doc; this can:
`doc-restore --name DOC [--version N | --at ID] --out PATH` (add `--from-log`
to use the markdown log alone). Python: `memorykit.capture_doc(db, name, text, speaker="agent")`.

### Rules for both
- One DB per attached file (one block per file). Several files per DB are fine.
- memorykit never deletes or truncates host files. It writes only between its
  markers, and only with the file's own mode and owner.
- The block is rewritten atomically by rename: a host that holds the file open
  across turns, or a hardlink to it, keeps the old copy. Re-open by path.
- `detach --all --unwatch` undoes it all (mirrored nodes stay in memory).

## Host-specific notes
- Python host: `import memorykit` works, but the CLI is the stable
  interface; prefer `subprocess.run(["memorykit", ...], capture_output=True)`.
- Function-calling / tool-use agents (OpenAI, Gemini, Claude, local LLMs):
  expose `memory_search(query)` and `memory_capture(speaker, provenance, text)`
  as tools that shell out to the CLI, BUT still run hook 1 automatically.
- MCP: wrap the same two commands as MCP tools; no MCP server is bundled.
- Containers/VMs: mount the db + memory-log folder on a persistent volume;
  set the model cache dir (`install.sh --model-dir`) persistent too.
- Sandboxes without network: use `--keyword-only`.

## Binding rules (do not weaken)
- Never capture credentials, codes, keys, or private identifiers.
- Provenance firewall: agent-originated text cannot become a fact on its
  own; `promote` needs independent user-said or tool-observed evidence.
  The CLI refuses speaker=agent with provenance=user-said.
- No automated hard deletes. Quarantine is reversible; eviction is a human call.
- Contradictions are surfaced, never auto-resolved.

## Verify
`python3 test_memorykit.py` runs the suite in vector mode (if fastembed is
installed) then keyword mode; `python3 test_v5.py` runs the per-turn,
crash and upgrade checks; `python3 test_v6.py` runs the primary-mode checks
(attach, pins, watch-file, 5.0.8 upgrade, concurrency, a 77 KB end-to-end);
`python3 test_v61_miso.py` runs the 6.1 capture-doc and inline-upkeep checks;
`python3 test_v62.py` runs the 6.2 `brief` and `coverage` checks (and a 6.1.0
upgrade); `python3 test_v621.py` runs the 6.2.1 `coverage --query` exit-code checks
(present, absent, `--json`, no database, and a 6.2.0 -> 6.2.1 upgrade).
Set `MEMORYKIT_TEST_VECTOR=1` for vector mode.

## Files
memorykit.py (engine) · schema.sql · config.example.json · install.sh ·
uninstall.sh · pyproject.toml · test_memorykit.py · templates/ ·
test_v5.py · test_v6.py · adapters/ · README.md · DESIGN.md · INTEGRATE.md (this file) ·
UPGRADE.md · CHANGELOG.md · LICENSE
