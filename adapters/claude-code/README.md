# Claude Code

Two hooks, no daemon. Merge `settings.json` into `~/.claude/settings.json`
(all projects) or `.claude/settings.json` (one project).

- **UserPromptSubmit** runs `memorykit hook pre --format claude`. It reads the
  event JSON on stdin (`prompt`, `session_id`, `transcript_path`), captures the
  previous reply from the transcript if the Stop hook missed it, recalls for the
  prompt, and returns the recall as `additionalContext`. Claude Code adds that
  next to the prompt, at the tail of the context, so the cached prefix (system
  prompt, CLAUDE.md) is untouched.
- **Stop** runs `memorykit hook post --format claude`. It captures the final
  reply (`last_assistant_message`, or the last assistant message in the
  transcript) and runs one bounded upkeep step. It prints nothing.

Both always exit 0: a memory problem never blocks a prompt or a stop.

Optional: keep pinned and core memory in CLAUDE.md with
`memorykit --db ~/.memorykit/claude.db attach --stable --context-file ~/.claude/CLAUDE.md`.
The block is rewritten only when a pin or a core entry changes, so the prompt
cache survives ordinary turns. Per-turn recall never goes into that file.

Check it: `memorykit --db ~/.memorykit/claude.db health` shows rows and
`graph` counts growing after a few prompts.
