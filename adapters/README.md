# memorykit adapters

Optional pieces that wire memorykit into a particular host. None of them is
needed by core; install.sh does not copy them. Use what fits your host.

| Adapter | What it does |
|---|---|
| `claude-code/` | 6.5: `settings.json` for Claude Code: UserPromptSubmit -> `hook pre --format claude`, Stop -> `hook post`. |
| `generic/mk-wrap.sh` | 6.5: wraps any CLI agent's turn: `hook pre`, the agent (message + recall at the tail on stdin), `hook post`. |
| `python/mk_hook.py` | 6.5: `MemoryHooks(db).pre(message)` / `.post(output)` in-process for a custom loop. |
| `generic/hooks.sh` | Two shell functions (`memorykit_pre`, `memorykit_post`) for any agent loop. |
| `chatlog/chatlog_turn.py` | Feeds a chat log into `post-turn --jsonl`. |
| `ilands-runner/` | Notes and a patch check for one runner's integration. |
| `pin_marker.py` | Pins every line of a file that matches a marker regex (below). |

## pin_marker.py (optional)

For hosts that mark "always show this" lines inside a memory file, e.g. a
`[PIN]` tag. memorykit core does not read markers (6.0.0's `--pin-pattern`
was removed in 6.1.0); this script turns marked lines into memorykit pins.

    python3 adapters/pin_marker.py --db memory.db --file MEMORY.md \
        [--pattern '\[PIN\]'] [--unit line|paragraph] [--dry-run] [--memorykit PATH]

- Default pattern: `\[PIN\]`. Any Python regex; matched per line (or per
  paragraph with `--unit paragraph`; default is the file's watch-file unit).
- If the file is watched (`watch-file` / `install --primary`), the line's own
  mirrored node is pinned, mirroring the line first if needed. Otherwise the
  line becomes a new pinned entry (`pin --text`).
- Idempotent: lines already pinned are skipped, so it is safe to run every
  turn from the host's pre-turn wrapper (before `pre-turn`) or from cron.
- `--dry-run` opens the store read-only and prints what it would pin.
- The managed block is never scanned. Removing the marker later does not unpin
  the entry; use `memorykit unpin ID`.
- Finds memorykit.py via `--memorykit`, `$MEMORYKIT_PY`, `../memorykit.py`, or
  the `memorykit` wrapper on PATH. Exit 0 ok, 1 a line could not be pinned
  (e.g. superseded), 2 usage error.
