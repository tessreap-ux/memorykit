#!/usr/bin/env python3
"""memorykit 6.5.0: the graph builds itself, and one host-hook entrypoint.

1. Every capture / post-turn / watch-file / distill links the new node to its
   top-k neighbours (`similar` edges, weight = similarity); keyword mode uses
   token Jaccard. Near-restatements in the same lane are auto-superseded,
   logged, reversible (`unsupersede`), and survive reindex.
2. Recall (search, pre-turn, brief, attach) takes one weighted hop.
3. `link --backfill` connects existing stores: dry run by default, idempotent.
4. `hook pre` / `hook post`: recall for the tail of the prompt; the attached
   file stays byte-identical across turns while pins and core do not change
   (prompt-cache safe). Claude Code JSON, transcript deferred capture.
5. Adapters: Claude Code settings, generic wrapper, Python helper.

    python3 test_v65.py                          # keyword mode
    MEMORYKIT_TEST_VECTOR=1 python3 test_v65.py  # with the embedder
    MEMORYKIT_LEGACY622=/path/to/6.2.2/memorykit.py  # optional: backfill a 6.2.2 store

Prints one PASS/FAIL line per check.
"""
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
MK = os.path.join(HERE, "memorykit.py")
RESULTS = []
VECTOR = os.environ.get("MEMORYKIT_TEST_VECTOR") == "1"
MODE = "vector" if VECTOR else "keyword"
TIMINGS = {}


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""),
          flush=True)


def env(**kw):
    e = dict(os.environ)
    for k in ("MEMORYKIT_MD_DIR", "MEMORYKIT_TAIL_CHECK", "MEMORYKIT_AUTO", "MEMORYKIT_DB",
              "MEMORYKIT_LINK", "MEMORYKIT_AUTO_SUPERSEDE", "MEMORYKIT_EXPAND"):
        e.pop(k, None)
    if not VECTOR:
        e["MEMORYKIT_NO_EMBED"] = "1"
    e["MEMORYKIT_REPAIR_EVERY"] = "0"
    e["PYTHONDONTWRITEBYTECODE"] = "1"
    e.update({k: str(v) for k, v in kw.items()})
    return e


def run(*args, stdin=None, script=MK, cwd=None, **kw):
    p = subprocess.run([sys.executable, script, *args], capture_output=True, text=True,
                       input=stdin, env=env(**kw), cwd=cwd)
    return p.returncode, p.stdout, p.stderr


def store(init=True):
    d = tempfile.mkdtemp(prefix="mk65-")
    db = os.path.join(d, "m.db")
    if init:
        run("--db", db, "init")
    return db


def q(db, sql, *a):
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def cap(db, text, speaker="user", *extra, **kw):
    rc, out, err = run("--db", db, "capture", "--speaker", speaker, "--text", text,
                       "--json", *extra, **kw)
    try:
        return json.loads(out.strip().splitlines()[-1])["id"]
    except Exception:
        raise AssertionError(f"capture failed rc={rc} out={out} err={err}")


def autosup(db, eid):
    """Who auto-superseded eid (None if nothing did). Dedup merges, an older
    mechanism with its own gates, are not counted here."""
    return q(db, "SELECT json_extract(metadata,'$.auto_superseded.by') FROM memory_item "
                 "WHERE id=?", eid)[0][0]


def links(db, a=None):
    sql = ("SELECT subject_id, object_id, weight FROM memory_edge WHERE predicate='similar' "
           "AND source_id='auto'")
    rows = q(db, sql)
    if a:
        rows = [r for r in rows if a in (r[0], r[1])]
    return rows


def linked(db, a, b):
    return any({a, b} == {s, o} for s, o, _ in links(db))


LISBON_A = "Dana booked the Lisbon flat with the balcony for the March trip."
LISBON_B = "Dana says the Lisbon flat balcony faces the river for the March trip."
SHED = "The shed roof needs fixing before the winter rains start."


def load_mk():
    spec = importlib.util.spec_from_file_location("mk65", MK)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


# ------------------------------------------------------------------ 1. linking

def t_capture_links():
    db = store()
    run("--db", db, "init")
    a = cap(db, LISBON_A)
    b = cap(db, LISBON_B)
    c = cap(db, SHED)
    check(f"capture links related nodes with a weighted similar edge [{MODE}]",
          linked(db, a, b) and all(0 < w <= 1.0001 for _, _, w in links(db, b)), links(db))
    check("unrelated node is not linked to them", not linked(db, a, c) and not linked(db, b, c),
          links(db, c))
    e = [r for r in q(db, "SELECT project, source_id FROM memory_edge WHERE predicate='similar'")]
    check("auto edges are tagged (project graph, source_id auto)",
          e and all(r == ("graph", "auto") for r in e), e)
    # post-turn path links too
    turns = "\n".join(json.dumps({"speaker": "user", "session": "s1", "turn": str(i), "text": t})
                      for i, t in enumerate([
                          "Priya owns the Atlas budget for the spring quarter planning.",
                          "Priya says the Atlas budget for spring quarter planning is tight."]))
    rc, out, _ = run("--db", db, "post-turn", "--jsonl", stdin=turns)
    ids = [r[0] for r in q(db, "SELECT id FROM memory_item WHERE content LIKE '%Atlas%' "
                                "ORDER BY learned_at")]
    check("post-turn (journal path) links its turns", rc == 0 and len(ids) == 2
          and linked(db, ids[0], ids[1]), f"{out} {links(db)}")
    # MEMORYKIT_LINK=0 turns linking off
    db2 = store()
    run("--db", db2, "init")
    cap(db2, LISBON_A, MEMORYKIT_LINK=0)
    cap(db2, LISBON_B, MEMORYKIT_LINK=0)
    check("MEMORYKIT_LINK=0 adds no edges", not links(db2), links(db2))
    # watch-file mirror path links new lines
    d = os.path.dirname(db)
    mem = os.path.join(d, "MEMORY.md")
    with open(mem, "w") as fh:
        fh.write("- Dana booked the Lisbon flat with a balcony for March.\n"
                 "- Dana's Lisbon flat balcony faces the river in March.\n")
    rc, out, err = run("--db", db, "watch-file", mem)
    mids = [r[0] for r in q(db, "SELECT id FROM memory_item WHERE project='mirror'")]
    check("watch-file mirrors and links the new lines", rc == 0 and len(mids) == 2
          and any(m in (s, o) for s, o, _ in links(db) for m in mids), f"{err[-200:]} {mids}")


def t_quarantine_ignores_auto():
    db = store()
    run("--db", db, "init")
    a = cap(db, LISBON_A)
    b = cap(db, LISBON_B)
    rc, out, _ = run("--db", db, "quarantine", "--id", a, "--degrees", "2")
    check("quarantine by degrees does not walk auto similar edges",
          linked(db, a, b) and b[:10] not in out, out.strip()[-300:])


# ------------------------------------------------------------- 2. supersession

def t_auto_supersede():
    db = store()
    run("--db", db, "init")
    old = cap(db, "Sam prefers dark roast coffee in the morning before work.", "user",
              "--session", "a")
    new = cap(db, "Sam prefers dark roast coffee in the morning before work!", "user",
              "--session", "b")
    r = q(db, "SELECT superseded_by, status, json_extract(metadata,'$.auto_superseded.by') "
              "FROM memory_item WHERE id=?", old)[0]
    check(f"same-lane near-restatement is auto-superseded by the newer row [{MODE}]",
          r[0] == new and r[2] == new, r)
    rc, out, _ = run("--db", db, "get", "--id", old, "--text")
    check("the superseded row is kept and readable with get",
          rc == 0 and "dark roast" in out, out)
    rc, out, _ = run("--db", db, "search", "--query", "dark roast coffee", "--limit", "5")
    check("search shows only the newer row", new[:10] in out and old[:10] not in out, out)
    logd = os.path.join(os.path.dirname(db), "memory-log")
    recs = []
    for f in sorted(os.listdir(logd)):
        for ln in open(os.path.join(logd, f)):
            if '"op": "supersede"' in ln:
                recs.append(json.loads(ln.split("<!-- mk:", 1)[1].rsplit(" -->", 1)[0]))
    check("the supersession is logged with auto=true and its scores",
          any(x.get("auto") and x["old"] == old and x["new"] == new and "txt" in x
              for x in recs), recs)
    # reindex reproduces it
    shutil_db = db + ".copy"
    os.rename(db, shutil_db)
    rc, out, err = run("--db", db, "reindex")
    r2 = q(db, "SELECT superseded_by FROM memory_item WHERE id=?", old)[0][0]
    check("reindex replays the auto supersession", rc == 0 and r2 == new, f"{out}{err}")
    check("reindex ends with a relink and a drift repair",
          "relinked:" in out and "repair:" in out, out)
    # unsupersede
    rc, out, err = run("--db", db, "unsupersede", "--id", old[:10])
    r3 = q(db, "SELECT superseded_by, status FROM memory_item WHERE id=?", old)[0]
    check("unsupersede puts it back in recall (logged)", rc == 0 and r3 == (None, "confirmed"),
          f"{r3} {out}{err}")
    os.remove(db)
    run("--db", db, "reindex")
    r4 = q(db, "SELECT superseded_by, status FROM memory_item WHERE id=?", old)[0]
    check("the undo survives reindex", r4 == (None, "confirmed"), r4)
    rc, out, _ = run("--db", db, "link", "--apply")
    r5 = q(db, "SELECT superseded_by FROM memory_item WHERE id=?", old)[0][0]
    check("an undone pair is never auto-superseded again (link --apply)", r5 is None, out)


def t_supersede_guards():
    db = store()
    run("--db", db, "init")
    pairs = {
        "changed number": ("The ferry ticket to the island costs 40 euros each way.",
                           "The ferry ticket to the island costs 55 euros each way.", ()),
        "flipped negation": ("Priya will join the Atlas review meeting on site.",
                             "Priya will not join the Atlas review meeting on site.", ()),
        "other source": ("Lee keeps the spare house key under the blue stone.",
                         "Lee keeps the spare house key under the blue stone.",
                         ("--source", "other")),
        "distinct ids": ("reconcile turn 3: the 3th fact about project lark-3",
                         "reconcile turn 4: the 4th fact about project lark-4", ()),
    }
    for name, (x, y, extra) in pairs.items():
        a = cap(db, x, "user")
        b = cap(db, y, "user", *extra)
        st = autosup(db, a)
        check(f"no auto-supersession: {name}", st is None, f"{a[:10]} -> {st}")
    a = cap(db, "Mo always waters the fern on the north windowsill.", "agent")
    b = cap(db, "Mo always waters the fern on the north windowsill.", "user")
    st = autosup(db, a)
    check("no auto-supersession across provenance (agent note vs user fact)", st is None, st)
    a = cap(db, "Pinned: the gate code for the allotment is kept in the shed.", "user")
    run("--db", db, "pin", a)
    b = cap(db, "Pinned: the gate code for the allotment is kept in the shed.", "user")
    st = autosup(db, a)
    check("a pinned row is never auto-superseded", st is None, st)
    db2 = store()
    run("--db", db2, "init")
    a = cap(db2, "Ravi prefers window seats on short flights to Porto.", MEMORYKIT_AUTO_SUPERSEDE=0)
    cap(db2, "Ravi prefers window seats on short flights to Porto.", MEMORYKIT_AUTO_SUPERSEDE=0)
    st = autosup(db2, a)
    check("MEMORYKIT_AUTO_SUPERSEDE=0 turns it off", st is None, st)


# ---------------------------------------------------------------- 3. recall hop

def t_expand():
    m = load_mk()
    db = store()
    m.init_db_quiet(db)
    os.environ["MEMORYKIT_MD_DIR"] = os.path.join(os.path.dirname(db), "memory-log")
    try:
        c = m.connect(db)
        now = m.now_iso()
        for i, t in (("a" * 24, "Orla keeps the canoe paddles in the garage loft."),
                     ("b" * 24, "The loft ladder is folded behind the workbench."),
                     ("c" * 24, "Unrelated: the library closes early on Sundays.")):
            c.execute("INSERT INTO memory_item (id, project, type, content, salience, confidence,"
                      " metadata, valid_from, learned_at, last_accessed_at) VALUES "
                      "(?, 'turns', 'fact', ?, 5, 1.0, '{}', ?, ?, ?)",
                      (i, "[turn provenance=user-said]\n" + t, now, now, now))
        c.execute("INSERT INTO memory_edge (id, project, subject_id, predicate, object_id,"
                  " source_id, weight) VALUES ('e1', 'graph', ?, 'similar', ?, 'auto', 0.9)",
                  ("a" * 24, "b" * 24))
        c.commit()
        ra = c.execute("SELECT * FROM memory_item WHERE id=?", ("a" * 24,)).fetchone()
        out = m.expand_hits(c, [(ra, 1.0, 0.8)], 5)
        ids = [(r["id"][0], round(s, 3), via[:1]) for r, s, _, via in out]
        check("expand_hits: one hop, scored hit x weight x damp, via names the hit",
              ids == [("a", 1.0, ""), ("b", round(0.9 * m.EXPAND_DAMP, 3), "a")], ids)
        c.execute("UPDATE memory_item SET status='rejected' WHERE id=?", ("b" * 24,))
        out = m.expand_hits(c, [(ra, 1.0, 0.8)], 5)
        check("expand_hits: a retired neighbour is never shown", len(out) == 1, len(out))
        c.close()
    finally:
        os.environ.pop("MEMORYKIT_MD_DIR", None)
    # CLI: keyword mode reaches a node that shares no query word
    if not VECTOR:
        db = store()
        run("--db", db, "init")
        a = cap(db, LISBON_A)
        b = cap(db, LISBON_B)
        rc, out, _ = run("--db", db, "search", "--query", "booked", "--limit", "5")
        check("search: a linked neighbour with no query word arrives via the hit",
              a[:10] in out and f"(via {a[:6]})" in out and b[:10] in out, out)
        rc, out, _ = run("--db", db, "search", "--query", "booked", "--limit", "5",
                         MEMORYKIT_EXPAND=0)
        check("MEMORYKIT_EXPAND=0: no hop", b[:10] not in out, out)
        rc, out, _ = run("--db", db, "pre-turn", "--query", "booked", "--budget", "40",
                         "--no-attach")
        toks = sum(len(x) // 4 + 1 for x in out.strip().splitlines())
        check("pre-turn: the hop stays inside the token budget", toks <= 40 or
              len(out.strip().splitlines()) == 1, f"~{toks} tokens: {out!r}")
        rc, out, _ = run("--db", db, "brief", "--query", "booked")
        check("brief: the hop's neighbour qualifies through its parent",
              rc == 0 and "faces the river" in out, out)


# ------------------------------------------------------------------ 4. backfill

def t_backfill():
    db = store()
    run("--db", db, "init")
    texts = [LISBON_A, LISBON_B, SHED, "The shed gutter leaks and the roof needs fixing soon.",
             "Kai prefers aisle seats on long flights to Tokyo.",
             "Kai prefers aisle seats on long flights to Tokyo."]
    ids = [cap(db, t, MEMORYKIT_LINK=0, MEMORYKIT_AUTO_SUPERSEDE=0, MEMORYKIT_AUTO=0)
           for t in texts]
    check("a store built with linking off has no edges", not links(db))
    size0 = q(db, "SELECT COUNT(*) FROM memory_edge")[0][0]
    rc, out, _ = run("--db", db, "link", "--backfill", "--json")
    j = json.loads(out) if rc == 0 else {}
    check(f"link --backfill is a dry run by default and writes nothing [{MODE}]",
          j.get("dry_run") and j.get("edges_added", 0) > 0
          and q(db, "SELECT COUNT(*) FROM memory_edge")[0][0] == size0, out)
    check("dry run reports the restatement it would supersede",
          j.get("superseded") == 1 and j["supersessions"][0]["old"] == ids[4], out)
    rc, out, _ = run("--db", db, "link", "--backfill", "--apply", "--json")
    k = json.loads(out) if rc == 0 else {}
    check("--apply adds what the dry run said",
          k.get("edges_added") == j.get("edges_added") and len(links(db)) == k["edges_added"]
          and k.get("superseded") == 1, out)
    check("backfill links the related pairs", linked(db, ids[0], ids[1]), links(db))
    rc, out, _ = run("--db", db, "link", "--backfill", "--apply", "--json")
    k2 = json.loads(out) if rc == 0 else {}
    check("backfill is idempotent (second run adds nothing)",
          k2.get("edges_added") == 0 and k2.get("superseded") == 0, out)
    rc, out, _ = run("--db", db, "health")
    h = json.loads(out)
    g = h.get("graph", {})
    check("health reports edge and supersession counts",
          g.get("auto_links") == len(links(db)) and g.get("auto_superseded") == 1
          and g.get("superseded") >= 1 and "linked_live" in g, g)
    rc, out, _ = run("--db", db, "doctor")
    check("doctor has a graph line", "graph:" in out and "auto similar" in out, out)
    legacy = os.environ.get("MEMORYKIT_LEGACY622")
    if not legacy or not os.path.exists(legacy):
        print("SKIP  6.2.2 store backfill (set MEMORYKIT_LEGACY622)")
        return
    db = store()
    run("--db", db, "init", script=legacy)
    for t in texts:
        run("--db", db, "capture", "--speaker", "user", "--text", t, script=legacy)
    n0 = q(db, "SELECT COUNT(*) FROM memory_item")[0][0]
    rc, out, _ = run("--db", db, "link", "--apply", "--json")
    k = json.loads(out) if rc == 0 else {}
    n1 = q(db, "SELECT COUNT(*) FROM memory_item")[0][0]
    rc2, hout, _ = run("--db", db, "health")
    check("a 6.2.2 store: link --apply connects it, no row lost, health ok",
          k.get("edges_added", 0) > 0 and n0 == n1 and rc2 == 0, f"{out} {hout[-300:]}")


# ---------------------------------------------------------------------- 5. hook

def t_hook_text():
    db = store()
    cap(db, "Dana moved to Lisbon in March and works at the harbour office.")
    cap(db, "The shed roof needs fixing before the winter rains start.")
    t0 = time.time()
    rc, out, err = run("--db", db, "hook", "pre", "--user-source", "dana",
                       stdin="Where does Dana work these days?")
    TIMINGS["hook pre (cold, subprocess)"] = round(time.time() - t0, 2)
    check(f"hook pre prints a recall block for the tail [{MODE}]",
          rc == 0 and out.startswith("memorykit recall") and "harbour office" in out, out + err)
    row = q(db, "SELECT json_extract(metadata,'$.provenance'), json_extract(metadata,'$.source')"
                " FROM memory_item WHERE content LIKE '%Where does Dana work%'")
    check("hook pre captures the message as the user's, after recall",
          row == [("user-said", "dana")] and "Where does Dana work" not in out, row)
    t0 = time.time()
    rc, out, err = run("--db", db, "hook", "post", "--agent-source", "agent",
                       stdin="Dana works at the harbour office in Lisbon since March.")
    TIMINGS["hook post (cold, subprocess)"] = round(time.time() - t0, 2)
    row = q(db, "SELECT json_extract(metadata,'$.provenance') FROM memory_item "
                "WHERE content LIKE '%Dana works at the harbour office%'")
    check("hook post captures the output as the agent's", rc == 0 and row == [("agent-said",)]
          and out.strip() == "stored 1", out + err)
    empty = store()
    rc, out, err = run("--db", empty, "hook", "pre", "--format", "claude",
                       stdin=json.dumps({"prompt": "is there anything stored yet?",
                                         "session_id": "s9"}))
    check("hook pre --format claude prints nothing when nothing is recalled",
          rc == 0 and out.strip() == "", repr(out))
    rc, out, err = run("--db", "/proc/nope/m.db", "hook", "pre", stdin="anything at all here")
    check("hook never blocks the host: a broken store still exits 0",
          rc == 0 and "skipped" in err, f"rc={rc} {err[-200:]}")
    rc, out, err = run("--db", db, "hook", "pre", "--no-capture",
                       stdin="Where does Dana work these days, again?")
    n = q(db, "SELECT COUNT(*) FROM memory_item WHERE content LIKE '%these days, again%'")[0][0]
    check("hook pre --no-capture stores nothing", rc == 0 and n == 0, n)


def t_hook_claude():
    db = store()
    d = os.path.dirname(db)
    cap(db, "Nia's allergy: she cannot eat peanuts or tree nuts at all.")
    tr = os.path.join(d, "transcript.jsonl")
    reply = "Noted: no peanuts or tree nuts for Nia, so the satay is out."
    with open(tr, "w") as fh:
        for o in ({"type": "user", "message": {"role": "user", "content": "plan dinner for Nia"}},
                  {"type": "assistant", "message": {"role": "assistant", "content": [
                      {"type": "tool_use", "id": "t1", "name": "x", "input": {}}]}},
                  {"type": "user", "message": {"role": "user", "content": [
                      {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}},
                  {"type": "assistant", "message": {"role": "assistant", "content": [
                      {"type": "text", "text": reply}]}}):
            fh.write(json.dumps(o) + "\n")
    ev = {"session_id": "sess-1", "transcript_path": tr, "hook_event_name": "UserPromptSubmit",
          "prompt": "What can Nia not eat at dinner?"}
    rc, out, err = run("--db", db, "hook", "pre", "--format", "claude", stdin=json.dumps(ev))
    try:
        j = json.loads(out)
        ctx = j["hookSpecificOutput"]["additionalContext"]
        ok = j["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    except Exception:
        ctx, ok = "", False
    check(f"claude: UserPromptSubmit JSON with additionalContext [{MODE}]",
          rc == 0 and ok and "peanuts" in ctx, out + err)
    rows = q(db, "SELECT id, session_key FROM memory_item WHERE content LIKE '%satay is out%'")
    check("claude: pre captures the previous reply from the transcript (deferred)",
          len(rows) == 1 and rows[0][1] == "sess-1", rows)
    stop = {"session_id": "sess-1", "transcript_path": tr, "hook_event_name": "Stop",
            "stop_hook_active": False}
    rc, out, err = run("--db", db, "hook", "post", "--format", "claude", stdin=json.dumps(stop))
    rows2 = q(db, "SELECT id FROM memory_item WHERE content LIKE '%satay is out%'")
    check("claude: Stop captures the same reply once (idempotent with the deferred copy)",
          rc == 0 and out.strip() == "" and rows2 == [(rows[0][0],)], f"{rows2} {out}{err}")
    stop["last_assistant_message"] = "A different final reply about Nia's menu tonight."
    rc, out, err = run("--db", db, "hook", "post", "--format", "claude", stdin=json.dumps(stop))
    n = q(db, "SELECT COUNT(*) FROM memory_item WHERE content LIKE '%final reply about Nia%'")
    check("claude: Stop prefers last_assistant_message when the host sends it", n == [(1,)], n)
    with open(tr, "a") as fh:
        fh.write(json.dumps({"type": "user", "message": {"role": "user",
                                                         "content": "What next for Nia?"}}) + "\n")
    m = load_mk()
    check("transcript reader: a prompt with no reply after it gives no previous reply",
          m.transcript_last_reply(tr) == "", "")
    check("transcript reader: skips the prompt being answered, finds the reply before it",
          m.transcript_last_reply(tr, skip_prompt="What next for Nia?") == reply, "")


def t_cache_safe():
    db = store()
    d = os.path.dirname(db)
    ctx = os.path.join(d, "CLAUDE.md")
    with open(ctx, "w") as fh:
        fh.write("# Project rules\n\nUse tabs.\n")
    for t in ("Dana moved to Lisbon in March and works at the harbour office.",
              "The shed roof needs fixing before the winter rains start.",
              "Kai prefers aisle seats on long flights to Tokyo."):
        cap(db, t)
    pid = cap(db, "Always answer Dana in Portuguese when she writes in Portuguese.")
    run("--db", db, "pin", pid)
    run("--db", db, "attach", "--context-file", ctx)
    msgs = ["Where does Dana work?", "What needs fixing before winter?",
            "Which seat does Kai like?", "Tell me about Lisbon in March."]
    snaps = []
    for i, msg in enumerate(msgs):
        rc, out, err = run("--db", db, "hook", "pre", stdin=msg)
        snaps.append(open(ctx, "rb").read())
        run("--db", db, "hook", "post",
            stdin=f"Answer {i}: here is what I found about {msg.lower()} for you.")
    check(f"cache-safe: the attached file is byte-identical across turns while pins are "
          f"unchanged [{MODE}]", len(set(snaps)) == 1, [len(s) for s in snaps])
    body = snaps[-1].decode()
    check("cache-safe: the block holds pins, never per-turn recall or timestamps",
          "Portuguese" in body and "Recall for this turn" not in body
          and "harbour office" not in body and "seats" not in body
          and not re.search(r"\d{4}-\d{2}-\d{2}|\d{1,2}:\d{2}|\[mk ", body), body)
    check("cache-safe: per-turn recall went to stdout (the tail) instead",
          "harbour office" in run("--db", db, "hook", "pre", "--no-capture",
                                  stdin="Where does Dana work?")[1])
    p2 = cap(db, "Never book Kai on a flight that leaves before 7 in the morning.")
    run("--db", db, "pin", p2)
    run("--db", db, "hook", "pre", stdin="Anything new about Kai?")
    after = open(ctx, "rb").read()
    check("cache-safe: a new pin does change the block (content changed)",
          after != snaps[-1] and b"before 7 in the morning" in after, "")
    run("--db", db, "hook", "pre", stdin="One more question about Dana?")
    check("cache-safe: and it is stable again on the next turn", open(ctx, "rb").read() == after)
    # the legacy pre-turn still writes per-turn recall (unchanged behaviour)
    run("--db", db, "pre-turn", "--query", "aisle seats Tokyo")
    legacy = open(ctx, "rb").read()
    check("pre-turn without --stable keeps its 6.x per-turn block", b"Recall for this turn"
          in legacy, "")
    # attach --stable makes pre-turn stable too
    run("--db", db, "attach", "--stable", "--context-file", ctx)
    run("--db", db, "pre-turn", "--query", "aisle seats Tokyo")
    s1 = open(ctx, "rb").read()
    run("--db", db, "pre-turn", "--query", "shed roof winter")
    check("attach --stable: pre-turn keeps the block stable as well",
          s1 == open(ctx, "rb").read() and b"Recall for this turn" not in s1, "")
    with open(ctx, "rb") as fh:
        data = fh.read()
    check("the host's own lines outside the block are untouched",
          b"# Project rules\n\nUse tabs.\n" in data, "")


# ------------------------------------------------------------------ 6. adapters

def t_adapters():
    sj = os.path.join(HERE, "adapters", "claude-code", "settings.json")
    try:
        s = json.load(open(sj))
        cmds = [h["command"] for ev in ("UserPromptSubmit", "Stop") for g in s["hooks"][ev]
                for h in g["hooks"]]
        ok = "hook pre --format claude" in cmds[0] and "hook post --format claude" in cmds[1]
    except Exception as e:
        ok, cmds = False, repr(e)
    check("adapters/claude-code/settings.json: UserPromptSubmit -> hook pre, Stop -> hook post",
          ok, cmds)
    db = store()
    cap(db, "Kai prefers aisle seats on long flights to Tokyo.")
    wrap = os.path.join(HERE, "adapters", "generic", "mk-wrap.sh")
    agent = ("import sys; d=sys.stdin.read(); "
             "print('AGENT SAW RECALL' if 'memorykit recall' in d else 'AGENT SAW NONE'); "
             "print('Kai gets an aisle seat on the Tokyo flight as usual.')")
    p = subprocess.run(["sh", wrap, "--", sys.executable, "-c", agent], capture_output=True,
                       text=True, input="Which seat should I book for Kai to Tokyo?",
                       env=env(MK_DB=db, MEMORYKIT=f"{sys.executable} {MK}"))
    rows = q(db, "SELECT json_extract(metadata,'$.provenance') FROM memory_item "
                 "WHERE content LIKE '%as usual%'")
    check("adapters/generic/mk-wrap.sh: recall reaches the agent at the tail; output captured",
          p.returncode == 0 and "AGENT SAW RECALL" in p.stdout and rows == [("agent-said",)],
          f"{p.stdout}{p.stderr} {rows}")
    code = ("import sys; sys.path.insert(0, %r); from mk_hook import MemoryHooks; "
            "m = MemoryHooks(%r, memorykit_py=%r); r = m.pre('Which seat for Kai to Tokyo?'); "
            "print('PRE', 'aisle' in r); print('POST', len(m.post('Booked Kai an aisle seat "
            "to Tokyo again.')))") % (os.path.join(HERE, "adapters", "python"), db, MK)
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env())
    check("adapters/python/mk_hook.py: in-process pre/post", "PRE True" in p.stdout
          and "POST 1" in p.stdout, p.stdout + p.stderr[-300:])


def t_meta():
    rc, out, _ = run("version")
    v = tuple(int(x) for x in out.strip().split("."))
    check("version 6.5.0 or later", v >= (6, 5, 0), out)
    ch = open(os.path.join(HERE, "CHANGELOG.md")).read()
    check("CHANGELOG has a 6.5.0 entry", "## 6.5.0" in ch)
    rd = open(os.path.join(HERE, "README.md")).read()
    check("README has 'Hooking it in' with the cache-safe placement",
          "## Hooking it in" in rd and "cache" in rd.split("## Hooking it in", 1)[1][:6000])
    rc, out, _ = run("hook", "--help")
    check("hook --help lists pre and post", rc == 0 and "pre" in out and "post" in out)


def main():
    t0 = time.time()
    for t in (t_capture_links, t_quarantine_ignores_auto, t_auto_supersede, t_supersede_guards,
              t_expand, t_backfill, t_hook_text, t_hook_claude, t_cache_safe, t_adapters, t_meta):
        try:
            t()
        except Exception as e:
            import traceback
            traceback.print_exc()
            check(f"{t.__name__} raised", False, repr(e))
    for k, v in TIMINGS.items():
        print(f"TIME  {k}: {v}s [{MODE}]")
    bad = [n for n, ok in RESULTS if not ok]
    print(f"{len(RESULTS) - len(bad)}/{len(RESULTS)} passed ({time.time() - t0:.0f}s, {MODE} mode)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
