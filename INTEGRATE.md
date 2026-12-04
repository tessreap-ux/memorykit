# memorykit 6.0: integration brief (read this first)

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
`python3 test_v61_miso.py` runs the 6.1 capture-doc and inline-upkeep checks.

## Files
memorykit.py (engine) · schema.sql · config.example.json · install.sh ·
uninstall.sh · pyproject.toml · test_memorykit.py · templates/ ·
test_v5.py · test_v6.py · adapters/ · README.md · DESIGN.md · INTEGRATE.md (this file) ·
UPGRADE.md · CHANGELOG.md · LICENSE
