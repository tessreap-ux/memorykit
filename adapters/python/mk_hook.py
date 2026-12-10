"""memorykit hooks for a custom agent loop, in-process (no daemon, no
subprocess; the embedding model loads once per process, not once per turn).

    from mk_hook import MemoryHooks
    mem = MemoryHooks("memory.db", user_source="user", agent_source="agent")
    for message in inbox:
        prompt = message + mem.pre(message)   # recall goes at the TAIL
        reply = my_model(system_prompt, prompt)
        mem.post(reply)

memorykit.py is found via the `memorykit_py` argument, $MEMORYKIT_PY,
../../memorykit.py (this repo's layout), or an importable `memorykit` module.
Every call swallows memory errors (to stderr): the loop never stops for them.
"""
import importlib.util
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))


def load_memorykit(memorykit_py=None):
    for p in (memorykit_py, os.environ.get("MEMORYKIT_PY"),
              os.path.join(_HERE, "..", "..", "memorykit.py")):
        if p and os.path.isfile(p):
            spec = importlib.util.spec_from_file_location("memorykit", p)
            mod = importlib.util.module_from_spec(spec)
            sys.modules.setdefault("memorykit", mod)
            spec.loader.exec_module(mod)
            return mod
    import memorykit  # installed with pip
    return memorykit


class MemoryHooks:
    def __init__(self, db, session="", user_source="", agent_source="", budget=250,
                 limit=6, chars=220, memorykit_py=None):
        self.mk = load_memorykit(memorykit_py)
        self.db = db
        self.session = session
        self.user_source = user_source
        self.agent_source = agent_source
        self.budget, self.limit, self.chars = budget, limit, chars

    def pre(self, message, previous=""):
        """Recall for `message`, as "\\n\\n<block>" to append after it ("" when
        nothing qualifies). Captures `previous` (the last reply) first if the
        loop never calls post(), and the message itself after recall."""
        try:
            out = self.mk.hook_pre(self.db, message, session=self.session, previous=previous,
                                   user_source=self.user_source,
                                   agent_source=self.agent_source, budget=self.budget,
                                   limit=self.limit, chars=self.chars)
            block = self.mk.format_recall(out, "text")
            return "\n\n" + block if block else ""
        except Exception as e:
            print(f"memorykit: pre skipped: {e}", file=sys.stderr)
            return ""

    def post(self, output):
        """Store the agent's output and run one bounded upkeep step."""
        try:
            return list(self.mk.hook_post(self.db, output, session=self.session,
                                          agent_source=self.agent_source))
        except Exception as e:
            print(f"memorykit: post skipped: {e}", file=sys.stderr)
            return []
