# Updating memorykit in place (6.2.2 -> 6.5.0)

No schema change and no migration: replace the engine file
(`<prefix>/lib/memorykit.py` for an install.sh install). Copy the new
`adapters/` if you want them.

- New captures are linked and may auto-supersede a same-lane restatement from
  now on. Connect what is already stored with
  `memorykit --db <db> link --backfill` (dry run) then `--apply`.
- `search` / `pre-turn` lines may include hop neighbours, marked `(via <id>)`.
  `MEMORYKIT_EXPAND=0` restores 6.2 output.
- `health` JSON gains `graph`; `doctor` gains a `graph:` line.
- `reindex` prints two more lines (`relinked:`, `repair:`).
- To wire recall in automatically, see README "Hooking it in" (`hook pre` /
  `hook post`).
- Rollback: put the 6.2.2 `memorykit.py` back. 6.2.2 reads a 6.5 store
  (edges are ordinary rows; auto supersessions replay as plain supersessions).

# Updating memorykit in place (6.2.1 -> 6.2.2)

No schema change and no migration: replace the engine file
(`<prefix>/lib/memorykit.py` for an install.sh install).
`memorykit --db <db> upgrade` is safe and changes nothing on a 6.2.1 store.

- New, optional: `brief PATHS --query X` reads files and directories with no
  store. `brief --db` output is unchanged. `brief PATHS` together with an
  explicit `--db` exits 2, so a wrapper that always passes `--db` (e.g. an
  `hmk`-style alias) must call plain `memorykit brief PATHS ...` for files.
- `coverage` human text: over PATHS, `N rows` became `N units (1 per file)` and
  the query lines say `files`; over a store, `N rows` became `N stored rows`.
  If a script parsed that line, switch it to `--json`. JSON keeps every 6.2.1
  field and adds `unit`, `units`, `query.units`, `query.of_units`, `query.unit`.
- `brief`'s no-hit sentence over PATHS says `(0 of N files)`; over a store it
  still says `(0 of N rows)`. `coverage PATHS --query` says `files` too.
- Rollback: put the 6.2.1 `memorykit.py` back. The store is unchanged.

# Updating memorykit in place (6.2.0 -> 6.2.1)

No schema change and no migration: replace the engine file
(`<prefix>/lib/memorykit.py` for an install.sh install).

- `coverage --query X` now exits 1 when X is absent (was 0) and 2 with no
  database (was 1). If a script ran it under `set -e`, or treated any non-zero
  as an error, handle exit 1 as "absent". Plain `coverage` is unchanged.
- Its human output gains one `present:` / `absent:` line after the count line.
- Rollback: put the 6.2.0 `memorykit.py` back. The store is unchanged.

# Updating memorykit in place (6.1.0 -> 6.2.0)

No schema change and no migration: replace the engine file
(`<prefix>/lib/memorykit.py` for an install.sh install) and you are done.
`memorykit --db <db> upgrade` is safe to run and changes nothing on a 6.1 store.

- New, optional: `brief --query X` (read-only recall, no attach needed) and
  `coverage`. Nothing a host already calls changes its stdout.
- Rows mirrored from now on store their line number; rows mirrored by 6.1 get
  theirs from the live file when `brief` shows them.
- `watch-file` of a new file, a name's first `capture-doc`, `reindex` and
  `backfill` print one `memorykit coverage:` line on stderr. If a wrapper treats
  any stderr as an error, set `MEMORYKIT_COVERAGE=0`.
- Rollback: put the 6.1.0 `memorykit.py` back. The store is unchanged.

# Updating memorykit in place (6.0.0 -> 6.1.0)

No schema change and no migration: replace the engine file
(`<prefix>/lib/memorykit.py` for an install.sh install) and you are done.

- If you used `--pin-pattern`: core no longer auto-pins marked lines. Run
  `adapters/pin_marker.py --db <db> --file <file> [--pattern RE]` instead, from
  your pre-turn wrapper or cron (it is idempotent; `--dry-run` shows what it
  would pin). Existing pins are kept, including every line 6.0.0 auto-pinned.
- The stored pattern is ignored with one stderr warning per run. To clear the
  warning, re-register the file: `memorykit --db <db> watch-file <file>`.
- `attach` / `watch-file` / `install` given `--pin-pattern` now exit 2 with a
  message; drop the flag from scripts.
- Rollback: put the 6.0.0 `memorykit.py` back. The store is unchanged.

# Updating memorykit in place (5.0.8 -> 6.0.0)

Your data stays where it is. Nothing is exported, moved, or re-imported, and
6.0 changes nothing for a host that does not opt in: with no `attach` or
`watch-file`, pre-turn and post-turn behave exactly as in 5.0.8.

1. Back up the engine file, then replace it (`<prefix>/lib/memorykit.py` for an
   `install.sh` install; `head -5 $(which memorykit)` shows the path).
2. Migrate the database where it lives:

       memorykit --db <your memory.db> upgrade

   This writes `<db>.pre-v6-<timestamp>.bak` first, then adds the
   `memory_item.pinned` and `memory_item.source_present` columns and the
   `memory_mirror` table, and sets `schema_version` 6. Additive only: no row is
   rewritten or moved. Running it again is harmless (no second backup). If any
   other 6.x command touches a 5.x store first, it makes the same backup before
   adding the columns (stderr says where).
3. Check: `memorykit --db <your memory.db> health` should print `"problems": []`.
4. Optional, to make memorykit the primary memory: pick a file the host already
   injects every turn (often MEMORY.md) and run

       memorykit --db <your memory.db> install --primary --context-file <that file>

   then make the host call `pre-turn --pins --query "<user message>"` BEFORE it
   reads its context files, and `post-turn` after the answer. See INTEGRATE.md.

To roll back: `memorykit detach --all --unwatch` (removes the blocks), put the
5.0.8 `memorykit.py` back, and copy the `.bak` over the database. 5.0.8 also
runs on the migrated database as is (it ignores the new columns and table);
pins and mirror flags are then simply not acted on.

# Updating memorykit in place (4.x -> 5.0)

Your data stays where it is. Nothing is exported, moved, or re-imported.

1. Replace the engine file. For an `install.sh` install that is
   `<prefix>/lib/memorykit.py` (check `head -5 $(which memorykit)` for the
   path); for a folder copy, overwrite `memorykit.py`. Copy `adapters/` beside
   it if you want the ready-made hooks.
2. Migrate the database where it lives:

       memorykit --db <your memory.db> upgrade

   This writes `<db>.pre-v5-<timestamp>.bak` first, adds the v5 state, switches
   SQLite to WAL, and checks integrity. Running it again is harmless.
3. Wire the two hooks into the agent loop (see README "The hook contract"):
   `pre-turn` before answering, `post-turn` after.
4. Remove any cron job or end-of-day call to `sleep`, `end-session`, `gc --apply`
   or `dedup --apply`. They still work by hand, but v5 does that work a slice
   per turn.
5. Check: `memorykit --db <your memory.db> health` should print `"problems": []`.

To roll back: put the 4.5 `memorykit.py` back and copy the `.bak` file over
the database. The markdown log in `memory-log/` is unchanged by the upgrade.

## Logs touched by 5.0.2 `repair --apply`

5.0.2 repair re-logged distilled rows as captures. 5.0.3 and later rebuild correctly anyway: `reindex` skips the copies and names each one. To clear them from the log:

    memorykit --db <your memory.db> repair --dedupe-log            # dry run: every id, and why any is kept
    memorykit --db <your memory.db> repair --dedupe-log --apply    # backs up memory-log/ first

Only exact copies of a row that still exists are removed. Anything else stays and is named.

## 5.0.5

Replace `memorykit.py`; no migration. `repair --dedupe-log` now also compares the visible half of each log line with its record, so a line someone edited by hand is kept and named (`visible line differs from the record (hand edit?)`) instead of being removed as a copy. 5.0.4 added `repair --dedupe-log` itself, named skipped duplicates in `reindex`, and the opt-in pre-turn repair (`MEMORYKIT_REPAIR_EVERY`, default 0 = never; or `pre-turn --repair`), which logs a `repair_run` record naming every id it touched. Nothing changes until you use them.

## 5.0.6

1. Replace `memorykit.py` (and `adapters/` if you use the chatlog adapter).
2. Run `memorykit --db <your memory.db> upgrade`. On an existing v5 store it backs nothing up and moves no data. It only sets the tail check's baseline at your newest row (`tail check: baseline set at the newest row`). If you skip this step, the first pre-turn sets the baseline instead.
3. Check that your host calls post-turn on **every** turn, including turns with nothing to store (send an empty batch), and pre-turn **once** per turn. Use `pre-turn --no-tail` for any extra recall call inside a turn. Otherwise the tail check records `unfinished_turn` notes.
4. `health` may now show a `notes` field. Notes never change the exit code. To see tail findings, run `memorykit --db <db> tail`; to clear them after a look, run `tail --ack`. The tail check never repairs anything. If it finds a missing row or log line, `repair --drift` (dry run first) is still the tool for that.
5. If a backlog has built up (`settled turns piling up`), upkeep now works it down a bigger slice per turn (up to 16) and logs `reconcile` records. Nothing else is needed; `MEMORYKIT_UPKEEP_CATCHUP=0` restores the old fixed slice of 2.

Switches: `MEMORYKIT_TAIL_CHECK=0` (off), `MEMORYKIT_TAIL_DEPTH` (receipts checked, default 2), `MEMORYKIT_EXPECTED_INTERVAL` (seconds, default 0 = off), `MEMORYKIT_UPKEEP_CATCHUP` (default 16).

To roll back to 5.0.5: put its `memorykit.py` back. The tail and reconcile records stay in the log, and 5.0.5 `reindex` passes over them; the state keys (`tail_*`) are ignored.

## 5.0.6 -> 5.0.7

Replace `memorykit.py`; no migration. If a script reads `tail --ack` output, `"acked"` is now the list of cleared findings (was a count) and `"unacked"` is `[]`.

## 5.0.7 -> 5.0.8

Replace `memorykit.py`; no migration. `writer_lock` now also serializes threads within one process, not just processes.

## 6.5.0 -> 6.6.0

Replace `memorykit.py`; no schema change, no migration. Nothing changes in
recall until you add entities or mark constraints, except two things you
may notice: `search` and `pre-turn` now append to `query-log.jsonl` next to
the database (`MEMORYKIT_QUERY_LOG=off` to stop it, or a path to move it),
and ranking tilts slightly toward a user's standing rules and away from
status notices (`MEMORYKIT_RULE_TILT=1 MEMORYKIT_STANDING_TILT=1
MEMORYKIT_CHATTER_TILT=1` restores 6.5.0 ranking). Entity and constraint
records in the log are ignored by 6.5.0's `reindex`, so rolling back loses
only those marks, never rows.

## 6.6.0 -> 6.6.1

Replace `memorykit.py`; no migration.
