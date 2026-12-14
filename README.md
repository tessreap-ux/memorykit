# memorykit

**Long-term memory for any agent, in one file, with no nightly job.**

memorykit gives an agent a memory that survives its context window: it
stores every turn with provenance, recalls what matters at the start of the
next turn within a token budget, and keeps itself tidy a little at a time.
One SQLite file, an append-only markdown log, Python standard library only.
Vectors are optional; without them it runs on BM25 keyword search.

```
            ┌─────────────────────────── one turn ───────────────────────────┐
            │                                                                │
 user msg ──►  pre_turn(query)                      post_turn(turns)         │
            │   1. replay journal  (finish any       1. append to journal    │
            │      write a crash left half-done)        + fsync              │
            │   2. hybrid search  (BM25 + cosine)    2. store, idempotent    │
            │   3. trim to token budget                 (novelty, dedup id,  │
            │          │                                 supersede, edges)   │
            │          ▼                              3. ONE bounded upkeep  │
            │   inject ≤ N tokens ──► agent answers ──►  step:               │
            │                                            • distill ≤2 turns  │
            │                                            • GC-score 25 rows  │
            │                                            • dedup-check 8 rows│
            └────────────────────────────────────────────────────────────────┘
                 memory.db (SQLite, WAL)   memory-log/*.md (source of truth)
```

## Rules that win (6.6)

A standing rule ("skip jobs on that campus until they decide") has to show
up when it matters, even when the new item never uses the rule's words.
Three pieces do that:

```sh
# 1. names and how they connect
memorykit entity add "Larkfield Plant campus" --alias "Larkfield campus" --kind site
memorykit entity add "B&W Works" --alias "Brindle Works" --link "4400 Quarry Rd" \
                                 --link "Larkfield Plant campus"
memorykit entity add "Orvane" --link "Larkfield Plant campus"
memorykit entity expand --query "B & W Works opening"   # hop 0 B&W Works, hop 1 campus...

# 2. mark the user's rule (an existing row) as a constraint
memorykit constraint 4eafaae4bb --scope "Larkfield Plant campus" --expires 2026-12-15 \
                                --note "until Orvane decides"
memorykit constraint --list

# 3. recall now leads with it
memorykit search --query "Brindle Works Production Operator"
# 4eafaae4bb fact@user [constraint until 2026-12-15; scope: Larkfield Plant campus] ...
```

- A constraint is shown first by `search`, `pre-turn`/`hook pre` and `brief`
  whenever the query overlaps its scope, an entity linked to it, or an
  entity its text names. It is held like a pin and carried by `supersede`.
- Past `--expires` it is still shown, tagged STALE, so the agent confirms it
  with the user; `constraint ID --clear` ends it.
- Even unmarked, a user's standing rule tilts above notices about the same
  thing (rules x1.3, the user's own "skip ... / take it off the list" x1.15,
  chatter x0.9).
- Every `search` / `pre-turn` query lands in `query-log.jsonl` beside the DB
  with the ids it returned; `memorykit query-log --grep TEXT` traces a miss.

## Zero-mount recall (6.2)

The one hook every host can make, with nothing attached, installed or mounted:

```sh
memorykit --db memory.db brief --query "where did Sienna move?"
# MEMORY.md:14 Sienna moved to Lisbon on 2026-03-14 and works at Moreno Labs.
# dana/2026-12-10#9d3e6a37de Sienna's new number is in the shared contacts
```

No store at all? `memorykit brief ./notes --query "Sienna"` (6.2.2) reads files
and directories directly, writes nothing, and gives `path:line` refs.
Strictly read-only, at most `--chars` (400) of ranked source lines with
`file:line` refs (`source/session#id` when a row has no file). Exit 1 with one
line saying whether the term is absent from the corpus or present but unranked.
`memorykit coverage [PATHS] [--query X] [--json]` says what a corpus cannot
answer (no quotes, no names, no dates) before you blame the index. With
`--query X` it exits 0 when X is in the corpus, exit 1 when it is absent (0 of N
rows) and 2 with no database (6.2.1; `--json` adds `query.present`); plain
`coverage` exits 0. See INTEGRATE.md. `attach` / `install --primary` below are optional, for hosts
that inject files.

## Hooking it in (6.5)

Memory only works if it runs every turn without the agent remembering to call
it. 6.5 gives every host one stable entrypoint and runs it **inside the host's
own turn**: two short-lived commands, no daemon, no schedule, nothing left
running between turns.

```sh
echo "$USER_MESSAGE" | memorykit --db memory.db hook pre    # start of turn
echo "$AGENT_OUTPUT" | memorykit --db memory.db hook post   # end of turn
```

- `hook pre` reads the incoming message on stdin (plain text, or a host event
  as JSON). It captures the previous reply if the host has no post hook
  (`--previous TEXT`, `--previous-file F`, or the host's transcript), prints the
  recall block for this message, refreshes any attached file in stable mode,
  then stores the message as the user's (after recall, so it never recalls
  itself). `--format claude` prints Claude Code's `UserPromptSubmit` JSON;
  `--no-capture` only recalls.
- `hook post` reads the agent's output (or a host `Stop` event), stores it as
  the agent's, and runs one bounded upkeep step.
- Both always exit 0. A memory problem goes to stderr and never blocks a turn.
- Cold path: one Python process. Keyword mode is a few hundred ms; vector mode
  adds loading the embedding model once per call (see the release notes for
  measured numbers). A custom loop that imports memorykit pays that once.

### Cache-safe placement

Hosts cache the prompt prefix (system prompt, injected files). Anything that
changes every turn near the top of the prompt throws that cache away, every
turn. So:

- **Per-turn recall goes at the tail**: `hook pre` prints it for the host to put
  next to the user's message (Claude Code `additionalContext`, the wrapper
  below appends it after the message). It is never written into a file the host
  injects at the top.
- **The attached file holds only slow-changing content.** `hook pre` renders
  attached blocks in stable mode: pins plus core entries (salience >=
  `MEMORYKIT_ATTACH_CORE_SALIENCE`, default 9) in a fixed order, no per-turn
  recall, no timestamps. The file is byte-identical from turn to turn and is
  rewritten only when a pin or a core entry actually changes.
  `attach --stable` makes plain `pre-turn` render the same way. Without
  `--stable`, `pre-turn` keeps its 6.x behaviour (recall in the block).

### Per host

**Claude Code.** Merge `adapters/claude-code/settings.json` into
`~/.claude/settings.json`:

```json
{"hooks": {
  "UserPromptSubmit": [{"hooks": [{"type": "command", "command":
    "memorykit --db \"$HOME/.memorykit/claude.db\" hook pre --format claude --user-source user --agent-source claude"}]}],
  "Stop": [{"hooks": [{"type": "command", "command":
    "memorykit --db \"$HOME/.memorykit/claude.db\" hook post --format claude --agent-source claude"}]}]}}
```

Optional pins/core in CLAUDE.md: `memorykit --db ~/.memorykit/claude.db attach
--stable --context-file ~/.claude/CLAUDE.md`.

**Any CLI agent.** Wrap its turn:

```sh
echo "what did Dana say about Lisbon?" | MK_DB=~/mem.db adapters/generic/mk-wrap.sh -- my-agent --flag
```

The agent gets the message, then the recall block, on stdin; its stdout is
printed and captured. `MEMORYKIT="python3 /path/memorykit.py"` if memorykit is
not on PATH.

**A custom agent loop (Python).**

```python
from mk_hook import MemoryHooks          # adapters/python/mk_hook.py
mem = MemoryHooks("memory.db", user_source="user", agent_source="agent")
prompt = message + mem.pre(message)      # recall appended at the tail
reply = model(system_prompt, prompt)
mem.post(reply)
```

In-process, so the embedding model loads once per process, not once per turn.

**A host with no hooks at all.** The honest fallback, still no daemon: the
agent runs one command at the start of each turn, passing the previous reply,
which captures it late but loses nothing:

```sh
memorykit --db memory.db hook pre --upkeep --previous-file last_reply.txt <<< "$MESSAGE"
```

and, if the host injects a fixed file every turn, `attach --stable
--context-file THAT_FILE` keeps pins and core there without busting its cache.
If the host can neither run a command per turn nor inject a file, memorykit
cannot recall automatically; `brief --query` is the one-call manual hook.

## The graph builds itself (6.5)

Memories are nodes in a weighted graph, and from 6.5 the graph is built by the
same calls that store the nodes:

- **Links.** Every capture, post-turn, watch-file line and distilled entry is
  linked to its top-k neighbours above a cutoff with an undirected `similar`
  edge whose weight is the similarity (cosine with vectors, token Jaccard
  without). Defaults: `MEMORYKIT_LINK_K=3`, `MEMORYKIT_LINK_COS=0.80`,
  `MEMORYKIT_LINK_LEX=0.30` (and at least 3 shared words); `MEMORYKIT_LINK=0`
  turns it off. These edges are derived data, like the vector cache: tagged
  `source_id=auto`, not logged, rebuilt by `reindex`.
- **Supersession, conservatively.** A new row that restates an older one in the
  same lane (same project, type, provenance and source; cosine >= 0.97 and text
  similarity >= 0.92, or text >= 0.97 without vectors; no changed number, id or
  negation; never pinned, protected, mirrored or doc rows) retires the older
  row: `superseded_by` plus the reversible quarantine status, no cascade.
  Nothing is deleted (`get` still reads it). Each one is a logged `supersede`
  record with `auto: true` and its scores, survives `reindex`, and is undone
  with `unsupersede --id OLD` (that pair is never auto-retired again).
  `MEMORYKIT_AUTO_SUPERSEDE=0` turns it off.
- **Recall takes one hop.** `search`, `pre-turn`, `hook pre`, `brief` and the
  attach block add neighbours of their hits: score = hit x edge weight x
  `MEMORYKIT_EXPAND_DAMP` (0.6), competing for the same slots and the same
  token budget. A hop line says `(via <id>)`. `MEMORYKIT_EXPAND=0` turns it off.
- **Existing stores.** `memorykit --db memory.db link --backfill` is a dry run
  that says what it would add; `--apply` writes. Running it twice adds nothing.
- `health` (`graph`) and `doctor` report edge and supersession counts.
  `quarantine --degrees` never walks auto `similar` edges.

## Primary mode (6.0)

5.x printed recall on stdout and trusted the host to put it in front of the
model. Many hosts never do: they inject a **fixed list of files** every turn
(AGENTS.md, USER.md, MEMORY.md, ...), so recall never reached the model, the
agent kept everything in MEMORY.md, and a host-side compactor trimming
MEMORY.md deleted the lines the agent most wanted in view. 6.0 makes memorykit the
agent's primary memory by writing into a file the host already injects.

```sh
memorykit --db ~/agent/memory.db install --primary \
    --context-file ~/agent/MEMORY.md
```

That one step creates or upgrades the store, mirrors MEMORY.md, attaches it,
and prints the two calls the host must make each turn (`pre-turn --pins
--query "<user message>"` before the model, `post-turn --jsonl` after).

* **`attach --context-file F`**: every pre-turn rewrites ONE managed block in
  F, between `<!-- memorykit:begin v6 -->` and `<!-- memorykit:end -->`:
  every pinned entry, always, then the turn's recall within `--budget-chars`
  (default 4000; pins are never cut). The write is atomic (temp file + rename,
  mode and owner kept), never changes a byte outside the block, and is skipped
  when nothing changed. If someone deletes the block it comes back next turn;
  if someone truncates it (head or tail cut into it) it is repaired when the
  remnant provably matches the last block memorykit wrote. Any other stray or
  unbalanced marker leaves the file untouched, logs once, and shows in
  `health` notes. `--position top|bottom` (bottom keeps a prompt-cache prefix
  stable). `detach` removes the block and the registration.
* **`pin <id>` / `pin --text "..."` / `unpin <id>` / `pin --list`**: pinned
  entries are exempt from gc, dedup removal, merge, quarantine and sleep's
  distill-and-wipe. Only an explicit correction (`--supersedes`, `supersede`)
  retires a pin, and the correction inherits it. A host compactor that trims
  the block is harmless: it is back next turn.
* **`watch-file F`** (or `attach --ingest`): every pre-turn mirrors F unit by
  unit (`--unit line|paragraph`), keyed by content hash, skipping the managed
  block. A unit the host removes keeps its node, flagged `source_present=0`,
  and stays recallable; the block labels it "trimmed from F". memorykit never
  deletes, asks for, or performs truncation of host files.
* **`capture-doc --name DOC`** (6.1): for an agent that edits a document
  through a tool (`update_doc` and the like), call it with the new full text
  (stdin or `--file`) right BEFORE the doc-write tool runs. The first capture
  stores a full snapshot; later ones store a unified diff against the previous
  version, with a fresh snapshot every 20 versions (`--snapshot-every N`,
  `MEMORYKIT_DOC_SNAPSHOT_EVERY`) or whenever the diff would be larger than the
  text. Identical text is a no-op that returns the existing id. The doc's lines
  are mirrored as nodes like `watch-file`, so recall finds doc content, and a
  line a later version removed stays recallable. `doc-restore --name DOC
  [--version N | --at ID] [--out PATH] [--from-log]` rebuilds any version byte
  for byte from the DB, or from the markdown log alone, with a sha256 check at
  every step; `doc-list` lists docs. Versions survive `reindex`.
  Python: `memorykit.capture_doc(db_path, name, text, speaker="agent", source="", session="")`.
* Optional: `adapters/pin_marker.py` pins every line of a file that matches a
  marker regex, for hosts that mark pins in the file itself (not part of core).

Recall in the block skips lines still present in an attached file (the host
already shows them) and pins (already shown), so the budget goes to what the
model would not otherwise see. Upgrading from 5.x: see UPGRADE.md.

## Why v5

Earlier versions leaned on end-of-session passes: `sleep`, `end-session`,
`gc --apply`, `dedup --apply`. If the agent crashed, went offline, or simply
never sent "end of day", the work never ran. v5 removes that dependency.

* **Every bit of upkeep happens inside the turn.** Each `post_turn` runs one
  small, bounded slice of maintenance from a rolling cursor. The cost is the
  same whether the last call was a minute or a month ago.
* **Decay is never "run".** Scores are computed from timestamps when a row is
  looked at, so there is nothing to catch up on.
* **Crash-safe.** Turns are written to a fsynced journal before the database.
  Kill the process at any point and the next call, whatever it is, finishes
  the write exactly once. Turn ids are deterministic, so a retried turn never
  duplicates.
* **One writer at a time, no stale locks.** Writes take a kernel `flock` on
  `<db>.lock`, which the OS releases if the process dies.
  `writer_lock` covers both threads and processes: threads in one process
  queue on a per-DB lock before the flock.
* **Nothing waits for a session to end.** A raw turn settles after 8 newer
  turns or 6 hours, whichever comes first. `end-session` still exists; it is
  only a hint.

## Quickstart

```sh
# clone this repo, or just download memorykit.py: it is the whole engine
python3 memorykit.py --db memory.db init          # stdlib only: BM25 mode
pip install fastembed numpy                        # optional: semantic search
```

Wire two hooks into your agent loop:

```sh
# start of turn: what should I remember about this?
python3 memorykit.py --db memory.db pre-turn --query "$USER_MSG" --budget 250 --prefer-source user

# end of turn: store what was said (batch, one process, one model load)
printf '%s\n' \
  '{"speaker":"user","source":"user","text":"I moved the standup to 9:30"}' \
  '{"speaker":"agent","text":"Noted, standup is 9:30 now."}' \
| python3 memorykit.py --db memory.db post-turn --jsonl
```

Or in Python:

```python
import memorykit as mk
context = mk.pre_turn("memory.db", user_msg, budget=250, prefer_source="user")
# ... the agent answers, with `context` in its prompt ...
mk.post_turn("memory.db", [
    {"speaker": "user", "source": "user", "text": user_msg},
    {"speaker": "agent", "text": reply},
])
```

Ready adapters live in `adapters/`: Claude Code hooks (`claude-code/`), a
wrapper for any CLI agent (`generic/mk-wrap.sh`), an in-process Python helper
(`python/mk_hook.py`), a generic shell pair (`generic/hooks.sh`)
and a batch adapter that turns a chat-log export (JSON lines of
`{id, role, time, text}`) into one `post_turn` call (`chatlog/`).

## The hook contract

| Hook | When | Input | Output | Guarantees |
|---|---|---|---|---|
| `pre_turn` | before the agent answers | query, token budget, optional preferred speaker | terse lines, one per memory, ≤ budget | read-mostly; repairs any interrupted write first; checks the previous turn's tail (records, never repairs) |
| `post_turn` | after the agent answers | list of turns: `speaker` (user/agent/tool), `text`, optional `source`, `session`, `turn`, `provenance`, `salience`, `supersedes`, `supersession_key`, `protected` | stored ids | journaled + fsynced first; idempotent; one bounded upkeep step (bigger, capped, when a backlog built up); leaves a receipt for the next tail check |

**The tail check (5.0.6).** No daily rechecks: each pre-turn checks the last
two post-turns' receipts. Are their rows still in the DB and their lines still
in the log? Did a turn start and never finish? (Optionally: did
`MEMORYKIT_EXPECTED_INTERVAL` seconds pass?) A finding is logged once
(`tail_miss` / `tail_drift`), shown in `health` under `notes`, and kept until
`tail --ack`. Nothing is repaired or re-written. `MEMORYKIT_TAIL_CHECK=0` turns
it off. Call pre-turn once per turn (`--no-tail` for extra recall calls), and
call post-turn even when a turn has nothing to store, so the turn counts as
finished. Details: DESIGN.md, "The next-turn tail check".

**Upkeep inside a call is reported (6.1).** When `capture` or `post-turn`
runs its bounded upkeep slice, the slice's `distilled`, `wiped`,
`quarantined`, `merged` and their `ids` come back in the return value
(`post_turn(...).upkeep`, `capture(...)["upkeep"]`, and `--json` output). A
slice that changed anything also writes one stderr line and an `upkeep_inline`
log record naming every id (reindex ignores it). `upkeep` and `health` show the
last inline slice, so an `upkeep` that says 0 right after rows were distilled
is explained.

Provenance is enforced, not advisory: an agent cannot store its own words as
`user-said` or `tool-observed`.

## Upgrading an existing install

```sh
memorykit --db path/to/memory.db upgrade
```

Backs up the database next to itself, adds what v5 needs, switches SQLite to
WAL, and finishes any pending journal. Rows are not moved or rewritten, and
running it twice is harmless. Then delete any cron or end-of-day call to
`sleep` / `end-session`; nothing depends on them any more.

## Commands

| Command | What it does |
|---|---|
| `entity` | 6.6: names with aliases and links (`add`, `link`, `unlink`, `unalias`, `rm`, `list`, `show`, `expand --query`); recall expands a query to rows naming linked entities. |
| `constraint` | 6.6: mark a row as a standing rule (`--scope`, `--expires`, `--note`, `--pin`; `--clear`, `--list`): held like a pin, surfaced first when a query overlaps its scope, STALE past expiry (never dropped). |
| `query-log` | 6.6: read `query-log.jsonl` (every search / pre-turn query with the ids it returned): `--tail`, `--grep`, `--id`, `--json`. |
| `brief` | 6.2: strictly read-only recall in one call, no attach/install: ≤ `--chars` (400) of ranked source lines with `file:line` (or `source/session#id`) refs; exit 1 + a one-line absent-vs-unranked hint. The universal zero-mount hook. 6.2.2: `brief PATHS` reads files/dirs with no store (BM25, `path:line`, nothing written; exit 2 for a missing path or PATHS with `--db`); `--json`. |
| `coverage` | 6.2: read-only report of what a corpus (files, dirs, or the DB) cannot answer: files, bytes, units (6.2.2: `N units (1 per file)` over paths, `N stored rows` over the DB), proper nouns, quoted lines, dates, speakers, `thin:` gaps; `--query X` says if X is in the corpus at all and exits 0 present / 1 absent / 2 no DB (6.2.1); `--json` (adds `query.present`, `query.status`). Also printed once on stderr before a corpus's first index. |
| `hook pre`, `hook post` | 6.5: the one host-hook entrypoint (message / output on stdin, `--format text\|claude\|json`); recall for the tail of the prompt, stable attach, deferred capture. Always exits 0. See "Hooking it in". |
| `link --backfill` | 6.5: connect an existing store (similar edges + restatement supersession); dry run unless `--apply`; idempotent. |
| `unsupersede` | 6.5: put a superseded entry back in recall (logged; the pair is never auto-retired again). |
| `pre-turn` | Start-of-turn tail check, mirror watched files, recall within `--budget` tokens, rewrite attached blocks; `--prefer-source NAME` reserves two slots for that speaker; `--pins` prints pins first; `--no-tail` skips the tail check; `--no-attach` skips mirroring and block writes. |
| `install --primary` | 6.0: upgrade/create, `watch-file` + `attach` in one step, print the host's per-turn calls. |
| `attach`, `detach` | 6.0: keep (or remove) the managed block in a file the host injects. 6.5: `attach --stable` keeps only pins and core there, rewritten only when they change. |
| `pin`, `unpin` | 6.0: always-in-view entries, exempt from gc/dedup/merge/quarantine. |
| `watch-file` | 6.0: mirror a host memory file; trimmed lines are kept (`--stop` to stop). |
| `capture-doc`, `doc-restore`, `doc-list` | 6.1: version a document before a doc-write tool writes it (snapshot + unified diffs); restore any version byte for byte from the DB or the log alone. |
| `post-turn` | End-of-turn store. `--jsonl` reads a batch on stdin; or `--speaker/--text`. `--no-upkeep` skips the upkeep slice. |
| `tail` | The tail check's last run and unacknowledged findings. `--ack` clears them (logged). |
| `upgrade` | In-place migration from any 4.x or 5.x database (backs up first). |
| `upkeep` | Run N upkeep slices now. Never required. Prints counts, `ids`, and `last_inline`: what the last slice inside a capture or post-turn did (6.1). |
| `init`, `capture`, `search`, `get` | The lower-level primitives the hooks are built on. |
| `supersede`, `feedback`, `promote`, `relate`, `weigh`, `merge`, `quarantine` | Corrections and graph operations; all reversible. |
| `gc`, `dedup`, `sleep`, `end-session` | Full-table passes from 4.x. Kept for manual audits; never required. |
| `health`, `doctor`, `bench` | Read-only checks: backlog, journal, log/DB drift, deps, recall@k. |
| `reindex`, `backfill`, `correlate` | Rebuild from markdown (6.5: then relink and `repair --apply`), add vectors later, audit curated notes. |

## Benchmarks

Measured on an 8-thread Linux netbook (7.6 GB RAM), a real 845-row store,
bge-small-en-v1.5 via fastembed:

| Operation | v4.5 | v5 |
|---|---|---|
| store 10 turns (CLI) | 13.3 s (10 processes) | 3.1 s (one `post-turn --jsonl`) |
| store 1 turn, in-process | — | 0.12 s |
| recall, in-process (250-token budget) | — | 0.20 s |
| one upkeep slice | full-table `sleep` + `gc` + `dedup` | 0.55 s, bounded |
| `upgrade` of the 845-row store | — | 0.22 s |

Test suites, all passing in keyword and vector mode: 22 v5 checks
(kill-mid-turn, kill-before-log, torn journal, retry, missed session,
amortized GC and dedup, token budget, provenance firewall, in-place upgrade,
concurrent replay by three processes, Python API) plus the 89 carried-over
4.x checks.

## Design

* Markdown is the source of truth; the database is a disposable index
  (`reindex` rebuilds it).
* Soft-delete only. Automation never hard-deletes; quarantine is reversible.
* Salience and recency tilt ranking; they never outrank relevance.
* No server, no network except the one-time model download, no telemetry.

See `DESIGN.md` for the failure modes this guards against and why each rule
exists, and `CHANGELOG.md` for what changed.

## Contact

Developer: carson.wendler1990@gmail.com

## License

MIT
