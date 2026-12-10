#!/bin/sh
# Wrap any agent's turn with memorykit's two hooks. No daemon: memorykit runs
# twice per turn, inside the turn, and exits.
#
#   echo "what did Dana say about Lisbon?" | MK_DB=~/mem.db mk-wrap.sh -- my-agent --flag
#
# The agent gets on stdin: the message, then (if anything was recalled) a blank
# line and the recall block. Recall goes at the TAIL of the prompt, after the
# message, so a cached prompt prefix is never changed by it. The agent's stdout
# is printed and then captured with `hook post`. Exit code is the agent's.
#
# Env: MK_DB (store), MK_SESSION, MK_USER / MK_AGENT (source tags),
#      MEMORYKIT (the command, default `memorykit`; e.g. "python3 /path/memorykit.py").
set -u
MK="${MEMORYKIT:-memorykit}"
MK_DB="${MK_DB:-$HOME/.local/share/memorykit/memory.db}"
[ "${1:-}" = "--" ] && shift
[ $# -gt 0 ] || { echo "usage: mk-wrap.sh -- AGENT [ARGS...]   (message on stdin)" >&2; exit 2; }
TMP=$(mktemp -d) || exit 1
trap 'rm -rf "$TMP"' EXIT INT TERM
cat > "$TMP/msg"
$MK --db "$MK_DB" hook pre --session "${MK_SESSION:-}" --user-source "${MK_USER:-user}" \
    --agent-source "${MK_AGENT:-agent}" < "$TMP/msg" > "$TMP/recall" 2>> "$TMP/err" || :
{ cat "$TMP/msg"; if [ -s "$TMP/recall" ]; then printf '\n\n'; cat "$TMP/recall"; fi; } > "$TMP/prompt"
"$@" < "$TMP/prompt" > "$TMP/out"
rc=$?
cat "$TMP/out"
$MK --db "$MK_DB" hook post --session "${MK_SESSION:-}" --agent-source "${MK_AGENT:-agent}" \
    < "$TMP/out" > /dev/null 2>> "$TMP/err" || :
[ -s "$TMP/err" ] && sed 's/^/mk-wrap: /' "$TMP/err" >&2
exit $rc
