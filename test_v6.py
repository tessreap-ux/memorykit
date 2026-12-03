#!/usr/bin/env python3
"""memorykit 6.x tests: primary mode (attach, pins, watch-file, upgrade), and
6.1: --pin-pattern removed from core, adapters/pin_marker.py.

    python3 test_v6.py                            # keyword mode (fast, stdlib only)
    MEMORYKIT_TEST_VECTOR=1 python3 test_v6.py    # with the embedder
    MEMORYKIT_LEGACY5=/path/to/5.0.8/memorykit.py # else `git show 3fb0842:memorykit.py`
    MEMORYKIT_STORE_COPY=/path/to/copy/of/a/5.x.db  # optional: upgrade a real store copy
    MEMORYKIT_LEGACY6=/path/to/6.0.0/memorykit.py # else `git show 8754434:memorykit.py`

Every scenario runs the real CLI in a subprocess. Prints one PASS/FAIL line per
check and an E2E line with the measured numbers.
"""
import glob
import hashlib
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
MK = os.path.join(HERE, "memorykit.py")
PIN_MARKER = os.path.join(HERE, "adapters", "pin_marker.py")
RESULTS = []
BEGIN = b"<!-- memorykit:begin v6 -->"
END = b"<!-- memorykit:end -->"


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""),
          flush=True)


def env(**kw):
    e = dict(os.environ)
    if os.environ.get("MEMORYKIT_TEST_VECTOR") != "1":
        e["MEMORYKIT_NO_EMBED"] = "1"
    e.update({k: str(v) for k, v in kw.items()})
    return e


def run(db, *args, stdin=None, script=MK, **kw):
    p = subprocess.run([sys.executable, script, "--db", db, *args], input=stdin,
                       capture_output=True, text=True, env=env(**kw))
    return p.returncode, p.stdout, p.stderr


def sha(b):
    return hashlib.sha256(b).hexdigest()


def rd(path):
    with open(path, "rb") as fh:
        return fh.read()


def wr(path, data):
    with open(path, "wb") as fh:
        fh.write(data)


def outside(data):
    """The file with the managed block (and the one newline after it) cut out."""
    b, e = data.find(BEGIN), data.find(END)
    assert b >= 0 and e > b, "no balanced block"
    z = e + len(END)
    if data[z:z + 1] == b"\n":
        z += 1
    return data[:b] + data[z:]


def block(data):
    b, e = data.find(BEGIN), data.find(END)
    return data[b:e + len(END)].decode() if b >= 0 and e > b else ""


def recall_part(blk):
    """The lines under the recall/core heading (what --budget-chars caps)."""
    m = re.search(r"### (?:Recall for this turn|Core memory[^\n]*)\n(.*)\n<!-- memorykit:end",
                  blk, re.S)
    return m.group(1) if m else ""


def counts(blk):
    return blk.count("BEGIN"), blk.count("END")


def fresh():
    d = tempfile.mkdtemp(prefix="mk6-")
    return d, os.path.join(d, "memory.db")


def q1(db, sql, *a):
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, a).fetchone()
    finally:
        c.close()


HOST = (b"# MEMORY\n\nHost-owned notes. memorykit must never change these bytes.\n\n"
        b"- The garage code changed in March; the new one is on the fridge.\n"
        b"- Carson prefers blunt answers with the uncertainty marked.\n"
        b"- Netbook lubuntu runs all compute; the sandbox is chat only.\n"
        + "- unicode stays intact: café, naïve, 東京, emoji \u2713\n".encode()
        + b"trailing line with no bullet but long enough to count\n")


# ---------------------------------------------------------------- 1. attach

def t_attach_outside_bytes():
    for pos in ("top", "bottom"):
        d, db = fresh()
        f = os.path.join(d, "MEMORY.md")
        wr(f, HOST)
        os.chmod(f, 0o640)
        st0 = os.stat(f)
        run(db, "init")
        run(db, "pin", "--text", "Always mark guesses as guesses.")
        rc, out, err = run(db, "attach", "--context-file", f, "--position", pos)
        rc2, out2, err2 = run(db, "pre-turn", "--query", "garage code")
        data = rd(f)
        st1 = os.stat(f)
        check(f"attach[{pos}]: block inserted once, bytes outside it identical (sha256)",
              rc == 0 and rc2 == 0 and data.count(BEGIN) == 1 and data.count(END) == 1
              and sha(outside(data)) == sha(HOST),
              f"rc={rc},{rc2} outside={sha(outside(data))[:12]} host={sha(HOST)[:12]} {err[-200:]}")
        check(f"attach[{pos}]: block at the {pos}, pin rendered",
              (data.startswith(BEGIN) if pos == "top" else data.rstrip(b"\n").endswith(END))
              and "Always mark guesses as guesses." in block(data))
        check(f"attach[{pos}]: mode and owner kept",
              (st1.st_mode & 0o7777) == 0o640 and st1.st_uid == st0.st_uid
              and st1.st_gid == st0.st_gid, oct(st1.st_mode))
        # idempotent: same turn again writes nothing (bytes and inode unchanged)
        run(db, "pre-turn", "--query", "garage code")
        data2, st2 = rd(f), os.stat(f)
        check(f"attach[{pos}]: idempotent (same query: no rewrite)",
              data2 == data and st2.st_ino == st1.st_ino and st2.st_mtime_ns == st1.st_mtime_ns)
        leftovers = [x for x in os.listdir(d) if ".mk-" in x]
        check(f"attach[{pos}]: no temp files left", not leftovers, leftovers)
        rc, out, _ = run(db, "detach", "--context-file", f)
        check(f"detach[{pos}]: block removed, file byte-identical to the original",
              rc == 0 and rd(f) == HOST, out.strip())
        rc, out, _ = run(db, "pre-turn", "--query", "garage code")
        check(f"detach[{pos}]: registration gone (next pre-turn writes nothing)", rd(f) == HOST)


def t_recreate():
    d, db = fresh()
    f = os.path.join(d, "MEMORY.md")
    wr(f, HOST)
    run(db, "init")
    run(db, "pin", "--text", "Pinned: Tess runs on the netbook.")
    run(db, "attach", "--context-file", f)
    run(db, "pre-turn", "--query", "netbook")
    # host deletes the block entirely
    wr(f, outside(rd(f)))
    run(db, "pre-turn", "--query", "netbook")
    data = rd(f)
    check("recreate: block re-created after the host deleted it",
          data.count(BEGIN) == 1 and "Tess runs on the netbook" in block(data)
          and sha(outside(data)) == sha(HOST))
    # host trims the block from the middle (markers kept): plain rewrite
    blk = block(data).encode()
    lines = blk.split(b"\n")
    wr(f, data.replace(blk, b"\n".join([lines[0], lines[-1]])))
    run(db, "pre-turn", "--query", "netbook")
    data = rd(f)
    check("recreate: block emptied inside the markers is refilled",
          "Tess runs on the netbook" in block(data) and sha(outside(data)) == sha(HOST))
    # head truncation into the block (block at top, first 40 bytes cut)
    wr(f, rd(f)[40:])
    rc, _, err = run(db, "pre-turn", "--query", "netbook")
    data = rd(f)
    check("recreate: head-truncated block (begin marker gone) is provably ours and repaired",
          data.count(BEGIN) == 1 and data.count(END) == 1 and sha(outside(data)) == sha(HOST),
          err[-200:])
    # tail truncation inside a bottom block
    d2, db2 = fresh()
    f2 = os.path.join(d2, "MEMORY.md")
    wr(f2, HOST)
    run(db2, "init")
    run(db2, "pin", "--text", "Pinned: bottom block survives a cut.")
    run(db2, "attach", "--context-file", f2, "--position", "bottom")
    data = rd(f2)
    wr(f2, data[:len(data) - 60])
    run(db2, "pre-turn", "--query", "anything")
    data = rd(f2)
    check("recreate: tail-truncated block (end marker gone) is provably ours and repaired",
          data.count(BEGIN) == 1 and data.count(END) == 1 and sha(outside(data)) == sha(HOST)
          and "bottom block survives" in block(data))


def t_unbalanced():
    cases = {
        "begin only, not ours": HOST + BEGIN + b"\nsomeone else's text after a stray marker\n",
        "end only, not ours": b"host text\n" + END + b"\n" + HOST,
        "two begins": BEGIN + b"\n" + END + b"\n" + HOST + BEGIN + b"\n",
        "end before begin": END + b"\n" + HOST + BEGIN + b"\n",
    }
    for name, content in cases.items():
        d, db = fresh()
        f = os.path.join(d, "MEMORY.md")
        wr(f, content)
        run(db, "init")
        run(db, "pin", "--text", "Pinned line that must not be written here.")
        st0 = os.stat(f)
        rc, out, err = run(db, "attach", "--context-file", f)
        rc2, out2, err2 = run(db, "pre-turn", "--query", "pinned")
        st1 = os.stat(f)
        check(f"unbalanced[{name}]: file untouched, warned",
              rd(f) == content and st1.st_mtime_ns == st0.st_mtime_ns
              and "unbalanced" in (err + err2), (err + err2)[-160:])
        rc3, h, _ = run(db, "health")
        check(f"unbalanced[{name}]: logged once, shown in health notes",
              "unbalanced" in h and _count_log(db, "attach_warn") == 1, h[-200:])


def _count_log(db, op):
    n = 0
    for p in glob.glob(os.path.join(os.path.dirname(db), "memory-log", "*.md")):
        n += sum(1 for line in open(p, encoding="utf-8") if f'"op": "{op}"' in line)
    return n


# ---------------------------------------------------------------- 2. pins

def _id(out):
    m = re.search(r"(?:pinned|saved id=)\s*(?:id=)?([0-9a-f]{6,})", out)
    return m.group(1) if m else ""


def t_pins():
    real_run = globals()["run"]

    def run(db, *a, **kw):  # no per-capture upkeep: each step below is explicit
        kw.setdefault("MEMORYKIT_AUTO", "0")
        return real_run(db, *a, **kw)
    d, db = fresh()
    f = os.path.join(d, "AGENTS.md")
    wr(f, HOST)
    run(db, "init")
    rc, out, _ = run(db, "pin", "--text", "PIN-A: never reset a password without permission")
    a = _id(out)
    for i in range(12):
        run(db, "capture", "--speaker", "user", "--text",
            f"filler fact number {i} about tomatoes and the weather in Prairie Village")
    run(db, "attach", "--context-file", f)
    run(db, "pre-turn", "--query", "tomatoes weather")
    blk = block(rd(f))
    check("pins: render with an unrelated query", "PIN-A" in blk and "tomatoes" in blk)
    rc, out, _ = run(db, "pre-turn", "--pins", "--query", "tomatoes")
    check("pins: --pins puts pins on stdout ahead of hits",
          out.splitlines()[0].startswith("pin ") and "PIN-A" in out.splitlines()[0])
    # gc: make the pin and a control row ancient and worthless
    rc, out, _ = run(db, "capture", "--speaker", "agent", "--provenance", "agent-inferred",
                     "--salience", "1", "--text", "CONTROL-GC: a throwaway guess to decay")
    ctl = _id(out)
    rc, out, _ = run(db, "capture", "--speaker", "agent", "--provenance", "agent-inferred",
                     "--salience", "1", "--text", "PIN-GC: an old guess that is pinned")
    pg = _id(out)
    run(db, "pin", pg)
    c = sqlite3.connect(db)
    c.execute("UPDATE memory_item SET learned_at='2001-01-01T00:00:00+00:00', "
              "last_accessed_at='2001-01-01T00:00:00+00:00' WHERE id LIKE ? OR id LIKE ?",
              (ctl + "%", pg + "%"))
    c.commit()
    c.close()
    rc, out, err = run(db, "gc", "--apply")
    st = lambda i: q1(db, "SELECT status, superseded_by FROM memory_item WHERE id LIKE ?", i + "%")
    check("pins: gc quarantines the control but not the pin",
          st(ctl)[0] == "rejected" and st(pg) == ("confirmed", None), f"{st(ctl)} {st(pg)}")
    # dedup: an agent-said note normally beats an agent-inferred copy
    # (higher confidence); pinning the inferred copy makes it the keeper
    rc, out, _ = run(db, "capture", "--speaker", "agent", "--text",
                     "DUP: the shed key is under the blue pot")
    ds = _id(out)
    rc, out, _ = run(db, "capture", "--speaker", "agent", "--provenance", "agent-inferred",
                     "--text", "DUP: the shed key is under the blue pot")
    dn = _id(out)
    run(db, "pin", dn)
    rc, out, _ = run(db, "dedup", "--apply")
    check("pins: dedup keeps the pinned copy (and did merge the pair)",
          st(dn) == ("confirmed", None) and st(ds)[1] is not None, f"{st(dn)} {st(ds)} {out.strip()[:160]}")
    # both pinned: no merge at all
    rc, o1, _ = run(db, "pin", "--text", "TWIN: identical pinned twin text here")
    rc, o2, _ = run(db, "capture", "--speaker", "agent", "--text",
                    "TWIN: identical pinned twin text here")
    t2 = _id(o2)
    run(db, "pin", t2)
    run(db, "dedup", "--apply")
    check("pins: two pinned duplicates are both kept", st(_id(o1)) == ("confirmed", None)
          and st(t2) == ("confirmed", None))
    # merge refuses to drop a pin
    rc, out, _ = run(db, "capture", "--speaker", "user", "--text", "MERGE-KEEP: a plain row")
    mk = _id(out)
    rc, out, err = run(db, "merge", "--keep", mk, "--drop", a)
    check("pins: merge refuses to drop a pinned entry", rc == 2 and "pinned" in err
          and st(a) == ("confirmed", None), err.strip())
    # quarantine holds a pin, even at hop 0
    rc, out, err = run(db, "quarantine", "--id", a, "--apply")
    check("pins: quarantine holds a pinned entry", st(a) == ("confirmed", None)
          and "held" in out, out.strip())
    # sleep never distills/wipes a pinned turn
    for i in range(10):
        run(db, "capture", "--speaker", "user", "--text",
            f"settling filler {i}: the quick brown fox jumps over the dog")
    run(db, "sleep", "--apply")
    check("pins: sleep leaves a pinned raw turn live", st(a) == ("confirmed", None))
    # supersede carries the pin
    rc, out, _ = run(db, "capture", "--speaker", "user", "--supersedes", a, "--text",
                     "PIN-A2: never reset a password without explicit permission")
    a2 = _id(out)
    pinned = q1(db, "SELECT pinned FROM memory_item WHERE id LIKE ?", a2 + "%")[0]
    check("pins: an explicit correction retires the pin and inherits it", pinned == 1
          and st(a)[1] is not None)
    run(db, "pre-turn", "--query", "completely unrelated aardvark")
    blk = block(rd(f))
    check("pins: after gc/dedup/merge/quarantine/sleep every live pin still renders",
          all(x in blk for x in ("PIN-A2", "PIN-GC", "TWIN", "DUP")), blk[:400])
    rc, out, _ = run(db, "unpin", a2)
    run(db, "pre-turn", "--query", "completely unrelated aardvark")
    check("pins: unpin drops it from the block, entry stays live",
          "PIN-A2" not in block(rd(f)).split("### Recall")[0] and st(a2) == ("confirmed", None))
    rc, out, _ = run(db, "health")
    check("pins: health clean", rc == 0, out[-300:])


# ---------------------------------------------------------------- 3. watch-file

def t_watch():
    d, db = fresh()
    f = os.path.join(d, "MEMORY.md")
    wr(f, HOST)
    run(db, "init")
    rc, out, _ = run(db, "watch-file", f)
    n_units = q1(db, "SELECT COUNT(*) FROM memory_mirror")[0]
    check("watch: lines ingested as nodes (short/heading lines skipped)", rc == 0
          and n_units == 6, f"{n_units} {out.strip()}")
    rc, out, _ = run(db, "watch-file", f)
    check("watch: re-ingest is idempotent", q1(db, "SELECT COUNT(*) FROM memory_item")[0] == 6)
    wr(f, HOST.replace(b"- The garage code changed in March; the new one is on the fridge.\n", b""))
    rc, out, _ = run(db, "pre-turn", "--query", "garage code fridge")
    row = q1(db, "SELECT i.source_present, i.status, i.superseded_by FROM memory_mirror m "
                 "JOIN memory_item i ON i.id=m.item_id WHERE i.content LIKE '%garage code%'")
    check("watch: a line the host removed is kept, flagged source_present=0",
          row == (0, "confirmed", None), row)
    check("watch: the removed line is still recalled", "garage code" in out, out.strip())
    wr(f, HOST)
    run(db, "pre-turn", "--query", "x")
    row = q1(db, "SELECT source_present FROM memory_item WHERE content LIKE '%garage code%'")
    check("watch: line put back is flagged present again", row == (1,))
    # attached + watched: the managed block is never mirrored back in
    run(db, "pin", "--text", "ECHO-GUARD: this pin lives only in memorykit")
    run(db, "attach", "--context-file", f)
    run(db, "pre-turn", "--query", "pin")
    run(db, "pre-turn", "--query", "pin")
    n = q1(db, "SELECT COUNT(*) FROM memory_item WHERE content LIKE '%ECHO-GUARD%'")[0]
    check("watch: the managed block is skipped (no echo of memorykit's own output)", n == 1, n)
    with open(f, "ab") as fh:  # someone copies a block line out into the body
        fh.write(b"- ECHO-GUARD: this pin lives only in memorykit\n")
    run(db, "pre-turn", "--query", "pin")
    n = q1(db, "SELECT COUNT(*) FROM memory_item WHERE content LIKE '%ECHO-GUARD%'")[0]
    check("watch: a block line copied into the body is not re-ingested", n == 1, n)
    # reindex from markdown keeps pins, mirror rows and present flags
    wr(f, rd(f).replace(b"- Carson prefers blunt answers with the uncertainty marked.\n", b""))
    run(db, "pre-turn", "--query", "blunt")
    before = _snapshot(db)
    db2 = os.path.join(d, "rebuilt.db")
    rc, out, err = subprocess.run([sys.executable, MK, "--db", db2, "reindex", "--md-dir",
                                   os.path.join(d, "memory-log")], capture_output=True,
                                  text=True, env=env()).returncode, "", ""
    after = _snapshot(db2)
    check("reindex: pins, mirror rows and trimmed flags rebuild from markdown",
          rc == 0 and before == after, f"{before} vs {after}")


def _snapshot(db):
    c = sqlite3.connect(db)
    try:
        return (sorted(r[0] for r in c.execute("SELECT id FROM memory_item WHERE pinned=1 "
                                                "AND status!='rejected'")),
                sorted(c.execute("SELECT item_id, present FROM memory_mirror").fetchall()),
                sorted(c.execute("SELECT id, source_present FROM memory_item WHERE "
                                 "project='mirror'").fetchall()))
    finally:
        c.close()


# ---------------------------------------------------------------- 4. upgrade

def legacy5():
    p = os.environ.get("MEMORYKIT_LEGACY5", "")
    if p and os.path.exists(p):
        return p
    try:
        src = subprocess.run(["git", "-C", HERE, "show", "3fb0842:memorykit.py"],
                             capture_output=True, text=True, check=True).stdout
    except Exception:
        return ""
    p = os.path.join(tempfile.mkdtemp(prefix="mk508-"), "memorykit.py")
    open(p, "w").write(src)
    return p


def table_dump(db):
    """Every row of every 5.x table, as comparable tuples (v6 columns excluded)."""
    c = sqlite3.connect(db)
    out = {}
    try:
        for t in ("memory_item", "memory_edge", "memory_feedback", "memorykit_state"):
            try:
                cols = [r[1] for r in c.execute(f"PRAGMA table_info({t})")
                        if r[1] not in ("pinned", "source_present")]
                out[t] = sorted(tuple(map(str, r)) for r in c.execute(
                    f"SELECT {','.join(cols)} FROM {t}"))
            except sqlite3.Error:
                out[t] = []
    finally:
        c.close()
    return out


def t_upgrade():
    L = legacy5()
    if not L:
        print("SKIP  upgrade tests (no 5.0.8 memorykit.py: set MEMORYKIT_LEGACY5)")
        return
    d, db = fresh()
    rc, v, _ = run(db, "version", script=L)
    turns = []
    for i in range(40):
        turns.append(json.dumps({"speaker": "user" if i % 2 else "agent", "session": "s1",
                                 "turn": str(i), "text": f"legacy turn {i}: we decided the "
                                 f"{['shed', 'car', 'boat', 'garden'][i % 4]} plan number {i}"}))
    run(db, "post-turn", "--jsonl", stdin="\n".join(turns) + "\n", script=L)
    rc, out, _ = run(db, "capture", "--speaker", "user", "--text", "legacy fact: boat is Wren",
                     script=L)
    old = _id(out)
    run(db, "capture", "--speaker", "user", "--supersedes", old, "--text",
        "legacy fact: boat is named Wren II", script=L)
    run(db, "feedback", "--id", old, "--rating", "+1", script=L)
    rc, o1, _ = run(db, "capture", "--speaker", "user", "--text", "legacy relate one aa", script=L)
    rc, o2, _ = run(db, "capture", "--speaker", "user", "--text", "legacy relate two bb", script=L)
    run(db, "relate", "--a", _id(o1), "--b", _id(o2), "--predicate", "supports", script=L)
    run(db, "sleep", "--apply", script=L)
    cp = os.path.join(d, "copy.db")
    shutil.copy(db, cp)
    for ext in ("-wal", "-shm"):
        if os.path.exists(db + ext):
            shutil.copy(db + ext, cp + ext)
    shutil.copytree(os.path.join(d, "memory-log"), os.path.join(d, "copy-log"))
    before = table_dump(cp)
    n0 = len(before["memory_item"])
    rc, out, err = run(cp, "upgrade", MEMORYKIT_MD_DIR=os.path.join(d, "copy-log"))
    after = table_dump(cp)
    lost = {t: len(set(before[t]) - set(after[t])) for t in before if t != "memorykit_state"}
    check(f"upgrade: 5.0.8 store ({v.strip()}, {n0} rows) -> 6.0.0 loses 0 rows, "
          "every 5.x column unchanged", rc == 0 and sum(lost.values()) == 0
          and len(after["memory_item"]) == n0, f"lost={lost} {out.strip()[-160:]} {err[-200:]}")
    baks = glob.glob(cp + ".pre-v*.bak")
    check("upgrade: backup made first and it is the untouched 5.0.8 store",
          len(baks) == 1 and table_dump(baks[0])["memory_item"] == before["memory_item"]
          and "pinned" not in [r[1] for r in sqlite3.connect(baks[0]).execute(
              "PRAGMA table_info(memory_item)")], baks)
    cols = [r[1] for r in sqlite3.connect(cp).execute("PRAGMA table_info(memory_item)")]
    sv = q1(cp, "SELECT value FROM memorykit_state WHERE key='schema_version'")
    check("upgrade: pinned + source_present columns, memory_mirror table, schema 6",
          "pinned" in cols and "source_present" in cols and sv == ("6",)
          and q1(cp, "SELECT COUNT(*) FROM memory_mirror") == (0,), f"{cols[-3:]} {sv}")
    rc, out, _ = run(cp, "upgrade", MEMORYKIT_MD_DIR=os.path.join(d, "copy-log"))
    check("upgrade: idempotent (second run, no second backup)",
          rc == 0 and len(glob.glob(cp + ".pre-v*.bak")) == 1)
    rc, out, _ = run(cp, "pre-turn", "--query", "boat named", MEMORYKIT_MD_DIR=os.path.join(d, "copy-log"))
    check("upgrade: old data recalled through v6 pre-turn", "Wren II" in out, out.strip()[:200])
    rc, out, _ = run(cp, "health", MEMORYKIT_MD_DIR=os.path.join(d, "copy-log"))
    check("upgrade: health clean afterwards", rc == 0, out[-300:])
    # rollback path: 5.0.8 still runs on the migrated store
    ce = dict(MEMORYKIT_MD_DIR=os.path.join(d, "copy-log"))
    r1 = run(cp, "post-turn", "--speaker", "user", "--text", "rollback turn: 5.0.8 on a v6 store",
             script=L, **ce)
    r2 = run(cp, "pre-turn", "--query", "rollback turn", script=L, **ce)
    r3 = run(cp, "health", script=L, **ce)
    check("upgrade: 5.0.8 still runs on the migrated store (rollback path)",
          r1[0] == 0 and r2[0] == 0 and "rollback turn" in r2[1] and r3[0] == 0,
          f"{r1[0]} {r2[0]} {r3[0]} {r3[1][-200:]}")
    # first contact without `upgrade` (a v6 search on a 5.0.8 store) still backs up
    cp2 = os.path.join(d, "copy2.db")
    shutil.copy(db, cp2)
    for ext in ("-wal", "-shm"):
        if os.path.exists(db + ext):
            shutil.copy(db + ext, cp2 + ext)
    rc, out, err = run(cp2, "search", "--query", "boat")
    check("upgrade: first v6 contact without `upgrade` backs up before migrating",
          len(glob.glob(cp2 + ".pre-v6-*.bak")) == 1 and "backup first" in err
          and len(table_dump(cp2)["memory_item"]) == n0, err.strip()[-200:])
    real = os.environ.get("MEMORYKIT_STORE_COPY", "")
    if real and os.path.exists(real):
        rd_ = tempfile.mkdtemp(prefix="mk6real-")
        cpr = os.path.join(rd_, "store.db")
        src = sqlite3.connect(f"file:{real}?mode=ro", uri=True)
        dst = sqlite3.connect(cpr)
        src.backup(dst)
        dst.close()
        src.close()
        logd = os.path.join(os.path.dirname(real), "memory-log")
        if os.path.isdir(logd):
            shutil.copytree(logd, os.path.join(rd_, "memory-log"))
        b = table_dump(cpr)
        t0 = time.time()
        rc, out, err = run(cpr, "upgrade")
        dt = time.time() - t0
        a = table_dump(cpr)
        lost = {t: len(set(b[t]) - set(a[t])) for t in b if t != "memorykit_state"}
        check(f"upgrade: real store copy ({len(b['memory_item'])} rows, "
              f"{len(b['memory_edge'])} edges) loses 0 rows in {dt:.1f}s",
              rc == 0 and sum(lost.values()) == 0, f"lost={lost} {out.strip()[-200:]}")


# ---------------------------------------------------------------- 5. budget

def t_budget():
    d, db = fresh()
    f = os.path.join(d, "MEMORY.md")
    wr(f, HOST)
    run(db, "init")
    lines = [json.dumps({"speaker": "user", "text": f"budget row {i}: the lighthouse keeper "
                         f"logged ship number {i} passing at dawn with cargo {'x' * (i % 50)}"})
             for i in range(80)]
    run(db, "post-turn", "--jsonl", "--no-upkeep", stdin="\n".join(lines) + "\n")
    run(db, "pin", "--text", "BUDGET-PIN: pins are never cut by the budget, even if long. " * 3)
    for budget in (300, 1200):
        run(db, "attach", "--context-file", f, "--budget-chars", str(budget))
        run(db, "pre-turn", "--query", "lighthouse keeper ship cargo dawn")
        blk = block(rd(f))
        rp = recall_part(blk)
        used = len(rp) + 1 if rp else 0
        n = rp.count("\n- ") + 1 if rp else 0
        check(f"budget: recall part <= {budget} chars (got {used}, {n} hits) and the pin is whole",
              0 < used <= budget and n >= 1 and blk.count("BUDGET-PIN") == 3)
        run(db, "pre-turn", "--query", "")
        rp = recall_part(block(rd(f)))
        check(f"budget[{budget}]: no-query core also capped", 0 < len(rp) + 1 <= budget)


# ---------------------------------------------------------------- 6. concurrency

def t_concurrency():
    d, db = fresh()
    f = os.path.join(d, "MEMORY.md")
    wr(f, HOST)
    run(db, "init")
    run(db, "pin", "--text", "CONC-PIN: survives concurrent turns")
    run(db, "attach", "--context-file", f, "--ingest")
    qs = ["garage", "netbook compute", "blunt answers", "unicode café", "fridge", "sandbox chat",
          "CONC", "trailing line"]
    procs = [subprocess.Popen([sys.executable, MK, "--db", db, "pre-turn", "--query", q],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                              env=env()) for q in qs]
    rcs = [p.wait() for p in procs]
    errs = [p.stderr.read() for p in procs]
    data = rd(f)
    leftovers = [x for x in os.listdir(d) if ".mk-" in x]
    check(f"concurrency: {len(qs)} simultaneous pre-turns leave one balanced block, "
          "outside bytes identical, no temp files",
          all(r == 0 for r in rcs) and data.count(BEGIN) == 1 and data.count(END) == 1
          and sha(outside(data)) == sha(HOST) and "CONC-PIN" in block(data) and not leftovers,
          f"rcs={rcs} {[e[-120:] for e in errs if e.strip()][:2]}")
    n = q1(db, "SELECT COUNT(*) FROM memory_item WHERE project='mirror'")[0]
    check("concurrency: mirror ingested once (no duplicate nodes)", n == 6, n)
    # informational: a host appending while pre-turns run (no cooperation from the host)
    import threading
    stop = threading.Event()
    appended = []

    def appender():
        i = 0
        while not stop.is_set():
            line = f"- host append {i} written during memorykit turns\n".encode()
            with open(f, "ab") as fh:
                fh.write(line)
            appended.append(line)
            i += 1
            time.sleep(0.01)
    th = threading.Thread(target=appender)
    th.start()
    procs = [subprocess.Popen([sys.executable, MK, "--db", db, "pre-turn", "--query", q],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env())
             for q in qs]
    [p.wait() for p in procs]
    stop.set()
    th.join()
    data = rd(f)
    lost = sum(1 for x in appended if x not in data)
    check(f"concurrency: host appending during {len(qs)} pre-turns: file stays balanced "
          f"(informational: {lost}/{len(appended)} host appends lost)",
          data.count(BEGIN) == 1 and data.count(END) == 1)
    print(f"INFO  host-append race: {lost} of {len(appended)} appends lost", flush=True)


# ---------------------------------------------------------------- 7. end to end

WORDS = ("alpha amber anchor apple arch atlas autumn badger bamboo banjo beacon birch bison "
         "bramble bronze cactus canal canyon cedar cello cherry cinder cobalt comet copper "
         "coral cricket cypress dahlia delta dune ember falcon fern fjord flint fossil garnet "
         "geyser ginger glacier granite harbor hazel heron hickory indigo iris ivory jasper "
         "juniper kelp kestrel lagoon lantern larch lemon lilac linen lotus lynx magnet maple "
         "marble meadow mesa mint monsoon moss nectar nickel nutmeg oak oasis obsidian olive "
         "onyx orchid otter oyster paddle pebble pepper pine plum poppy prairie quartz quill "
         "raven reef ripple river saffron sage sequoia shale sierra slate sorrel spruce "
         "summit tamarack thistle thunder tide timber topaz tulip tundra umber valley velvet "
         "violet walnut willow wren yarrow zephyr zinc").split()


def t_e2e():
    rnd = random.Random(6)
    d, db = fresh()
    f = os.path.join(d, "MEMORY.md")
    pins = [f"[PIN] rule {k}: {' '.join(rnd.sample(WORDS, 6))} must always hold" for k in range(7)]
    body, i = [], 0
    pin_at = sorted(rnd.sample(range(50, 700), 7))
    size = 0
    while size < 77 * 1024:
        if pin_at and i == pin_at[0]:
            line = f"- {pins[7 - len(pin_at)]}"
            pin_at.pop(0)
        else:
            line = (f"- 2026-11-{1 + i % 28:02d} note {i}: {' '.join(rnd.sample(WORDS, 9))} "
                    f"ref-{i:04d} decided with the team")
        body.append(line)
        size += len(line) + 1
        i += 1
    assert not pin_at, "file too short for the pins"
    text = "# MEMORY.md\n\n" + "\n".join(body) + "\n"
    wr(f, text.encode())
    size0 = os.path.getsize(f)
    run(db, "init")
    t0 = time.time()
    rc, out, err = run(db, "install", "--primary", "--context-file", f)
    t_install = time.time() - t0
    check("e2e: install --primary attaches, mirrors and prints the host calls",
          rc == 0 and "pre-turn --pins --query" in out and "post-turn --jsonl" in out,
          (out + err)[-300:])
    # 6.1: the 7 rules are pinned by the optional adapter, not by core
    rc, pout, perr = pin_marker(db, f)
    npins = q1(db, "SELECT COUNT(*) FROM memory_item WHERE pinned=1")[0]
    npins_mirror = q1(db, "SELECT COUNT(*) FROM memory_item WHERE pinned=1 "
                          "AND project='mirror'")[0]
    check(f"e2e: pin_marker pinned the 7 rule lines' own mirror nodes ({npins_mirror}/7)",
          rc == 0 and npins == 7 and npins_mirror == 7, (pout + perr)[-300:])
    nmirror = q1(db, "SELECT COUNT(*) FROM memory_mirror")[0]
    # host compactor: delete 3 pin lines, >= 20 KB of other lines, and the managed block
    data = outside(rd(f)).decode()  # the compactor drops the block too
    lines = data.split("\n")
    pin_idx = [k for k, ln in enumerate(lines) if ln.startswith("- [PIN]")]
    drop = set(rnd.sample(pin_idx, 3))
    others = [k for k, ln in enumerate(lines) if ln.startswith("- 2026-")]
    rnd.shuffle(others)
    cut = 0
    victims = []
    for k in others:
        if cut >= 20 * 1024:
            break
        drop.add(k)
        victims.append(lines[k])
        cut += len(lines[k]) + 1
    kept = [ln for k, ln in enumerate(lines) if k not in drop]
    trimmed = "\n".join(kept)
    assert sum(1 for ln in kept if ln.startswith("- [PIN]")) == 4
    wr(f, trimmed.encode())
    host_after_trim = trimmed.encode()
    size1 = len(host_after_trim)
    target = victims[len(victims) // 2]
    m = re.search(r"note (\d+): (.*) ref-(\d+)", target)
    query = " ".join(m.group(2).split()[:5])
    t0 = time.time()
    rc, out, err = run(db, "pre-turn", "--pins", "--query", query)
    t_turn = time.time() - t0
    data = rd(f)
    blk = block(data)
    shown = sum(1 for p in pins if p in blk)
    ref = f"ref-{m.group(3)}"
    hit_rank = next((k + 1 for k, ln in enumerate(
        [x for x in out.splitlines() if not x.startswith("pin ")]) if ref in ln), None)
    in_block = ref in blk
    present0 = q1(db, "SELECT COUNT(*) FROM memory_mirror WHERE present=0")[0]
    rows_lost = nmirror - q1(db, "SELECT COUNT(*) FROM memory_item WHERE project='mirror' "
                                 "AND status!='rejected' AND superseded_by IS NULL")[0]
    check(f"e2e: all 7 pins visible in the block after the compactor deleted 3 "
          f"(shown {shown}/7)", shown == 7, blk[:300])
    check(f"e2e: deleted non-pin line recalled (stdout rank {hit_rank}, in block: {in_block})",
          hit_rank is not None and in_block, f"query={query!r}")
    check("e2e: bytes outside the block are exactly the compactor's file",
          sha(outside(data)) == sha(host_after_trim))
    check(f"e2e: trimmed lines kept as nodes ({present0} flagged not present, "
          f"{rows_lost} mirror rows lost)", rows_lost == 0 and present0 == len(drop))
    print(f"E2E  file={size0}B mirrored_units={nmirror} pins_adapter={npins} "
          f"compactor_cut={size0 - size1}B({len(drop)} lines: 3 pins + "
          f"{len(drop) - 3} others, {cut}B non-pin) block={len(blk)}B "
          f"pins_shown={shown}/7 deleted_line_rank={hit_rank} in_block={in_block} "
          f"trimmed_kept={present0} rows_lost={rows_lost} install={t_install:.2f}s "
          f"pre_turn={t_turn:.2f}s", flush=True)


# ---------------------------------------------------------------- 8. 6.1: --pin-pattern out of core

def pin_marker(db, f, *a, **kw):
    p = subprocess.run([sys.executable, PIN_MARKER, "--db", db, "--file", f,
                        "--memorykit", MK, *a], capture_output=True, text=True, env=env(**kw))
    return p.returncode, p.stdout, p.stderr


def _logsig(db):
    """Every memory-log file and its sha256: proof nothing was logged."""
    out = {}
    for p in sorted(glob.glob(os.path.join(os.path.dirname(db), "memory-log", "*.md"))):
        out[os.path.basename(p)] = sha(rd(p))
    return out


def _dbsig(db):
    c = sqlite3.connect(db)
    try:
        return (sorted(tuple(map(str, r)) for r in c.execute(
                    "SELECT id, pinned, status, updated, source_present FROM memory_item")),
                sorted(tuple(map(str, r)) for r in c.execute(
                    "SELECT * FROM memorykit_state")),
                sorted(tuple(map(str, r)) for r in c.execute("SELECT * FROM memory_mirror")))
    finally:
        c.close()


def t_cli_rejects_pin_pattern():
    d, db = fresh()
    f = os.path.join(d, "MEMORY.md")
    wr(f, HOST)
    run(db, "init")
    before = _dbsig(db)
    for args in (("attach", "--context-file", f, "--ingest", "--pin-pattern", r"\[PIN\]"),
                 ("watch-file", f, "--pin-pattern", r"\[PIN\]"),
                 ("install", "--primary", "--context-file", f, "--pin-pattern", r"\[PIN\]")):
        rc, out, err = run(db, *args)
        check(f"6.1: `{args[0]} --pin-pattern` is refused, pointing to the adapter",
              rc == 2 and "removed in memorykit 6.1.0" in err
              and "adapters/pin_marker.py" in err, (rc, err[-200:]))
    check("6.1: a refused --pin-pattern registers nothing and changes no row nor file",
          _dbsig(db) == before and rd(f) == HOST)
    rc, out, err = run(db, "attach", "--help")
    check("6.1: --pin-pattern is gone from attach --help", "pin-pattern" not in out, out[-200:])
    p = subprocess.run(["sh", os.path.join(HERE, "install.sh"), "--pin-pattern", "x"],
                       capture_output=True, text=True)
    check("6.1: install.sh --pin-pattern exits 2 naming the adapter",
          p.returncode == 2 and "pin_marker.py" in p.stderr, (p.returncode, p.stderr[-200:]))


def _marked_file(n_pins, n_other, tag="[PIN]", seed=61):
    rnd = random.Random(seed)
    pins = [f"{tag} rule {k}: {' '.join(rnd.sample(WORDS, 6))} must always hold"
            for k in range(n_pins)]
    lines = [f"- note {i}: {' '.join(rnd.sample(WORDS, 8))} ref-{i:04d}" for i in range(n_other)]
    for k, p in enumerate(pins):
        lines.insert(2 + k * 5, f"- {p}")
    return pins, ("# MEMORY.md\n\n" + "\n".join(lines) + "\n").encode()


def t_pin_marker():
    # (a) file not watched: each matching line becomes a new pinned entry
    d, db = fresh()
    f = os.path.join(d, "notes.md")
    pins, data = _marked_file(5, 30)
    wr(f, data)
    run(db, "init")
    run(db, "capture", "--speaker", "user", "--text", "an unrelated fact about the canal boat")
    db0, log0 = _dbsig(db), _logsig(db)
    rc, out, err = pin_marker(db, f, "--dry-run")
    check("pin_marker: --dry-run reports 5 lines it would pin",
          rc == 0 and "would pin=5" in out and out.count("would pin (new entry)") == 5,
          (out + err)[-300:])
    check("pin_marker: --dry-run writes nothing (rows, state, memory-log, the file)",
          _dbsig(db) == db0 and _logsig(db) == log0 and rd(f) == data)
    rc, out, err = pin_marker(db, f)
    np = q1(db, "SELECT COUNT(*) FROM memory_item WHERE pinned=1")[0]
    rc2, lst, _ = run(db, "pin", "--list")
    check("pin_marker: pins every matching line (5/5, all in pin --list)",
          rc == 0 and "pinned=5" in out and np == 5 and all(p in lst for p in pins),
          (out + err)[-300:])
    sig = _dbsig(db)
    rc, out, err = pin_marker(db, f)
    check("pin_marker: a second run is a no-op (idempotent)",
          rc == 0 and "pinned=0 already=5" in out and _dbsig(db) == sig, out[-200:])
    rc, out, err = pin_marker(db, f, "--dry-run")
    check("pin_marker: --dry-run after pinning would pin nothing", "would pin=0" in out, out)
    # a custom pattern; non-matching lines stay unpinned
    with open(f, "ab") as fh:
        fh.write(b"- KEEP: the spare key is under the blue flowerpot by the shed\n")
    rc, out, err = pin_marker(db, f, "--pattern", r"^- KEEP:")
    np2 = q1(db, "SELECT COUNT(*) FROM memory_item WHERE pinned=1")[0]
    check("pin_marker: --pattern picks only its own marker", rc == 0 and np2 == 6
          and "matched=1" in out, (out + err)[-200:])
    rc, out, err = pin_marker(db, f, "--pattern", "([")
    check("pin_marker: a bad --pattern exits 2", rc == 2 and "bad --pattern" in err, err)

    # (b) file watched: the line's own mirror node is pinned (as 6.0.0 did)
    d, db = fresh()
    f = os.path.join(d, "MEMORY.md")
    pins, data = _marked_file(4, 20, seed=62)
    wr(f, data)
    run(db, "init")
    run(db, "watch-file", f)
    rc, out, err = pin_marker(db, f)
    nm = q1(db, "SELECT COUNT(*) FROM memory_item WHERE pinned=1 AND project='mirror'")[0]
    nall = q1(db, "SELECT COUNT(*) FROM memory_item WHERE pinned=1")[0]
    check("pin_marker: on a watched file it pins the mirrored nodes, no duplicates",
          rc == 0 and nm == 4 and nall == 4, (nm, nall, (out + err)[-200:]))
    # a new marked line not yet mirrored: mirrored first, then its node pinned
    with open(f, "ab") as fh:
        fh.write(b"- [PIN] rule new: always lock the shed before the storm\n")
    rc, out, err = pin_marker(db, f)
    nm = q1(db, "SELECT COUNT(*) FROM memory_item WHERE pinned=1 AND project='mirror'")[0]
    check("pin_marker: a new marked line in a watched file is mirrored, then pinned",
          rc == 0 and nm == 5 and q1(db, "SELECT COUNT(*) FROM memory_item WHERE "
                                         "pinned=1")[0] == 5, (out + err)[-200:])
    rc, out, err = run(db, "pre-turn", "--query", "shed")
    check("pin_marker: no stored-pattern warning on a 6.1 store", "pin_pattern" not in err, err)


def legacy6():
    p = os.environ.get("MEMORYKIT_LEGACY6", "")
    if p and os.path.exists(p):
        return p
    p = os.path.join(HERE, "legacy600.py")
    if os.path.exists(p):
        return p
    try:
        src = subprocess.run(["git", "-C", HERE, "show", "8754434:memorykit.py"],
                             capture_output=True, text=True, check=True).stdout
    except Exception:
        return ""
    p = os.path.join(tempfile.mkdtemp(prefix="mk600-"), "memorykit.py")
    open(p, "w").write(src)
    return p


def t_upgrade_from_600():
    L = legacy6()
    if not L:
        print("SKIP  6.0.0 -> 6.1.0 upgrade (no 6.0.0 memorykit.py: set MEMORYKIT_LEGACY6)")
        return
    rc, v, _ = run("x", "version", script=L)
    d, db = fresh()
    f = os.path.join(d, "MEMORY.md")
    pins, data = _marked_file(7, 60, seed=600)
    wr(f, data)
    rc, out, err = run(db, "install", "--primary", "--context-file", f,
                       "--pin-pattern", r"\[PIN\]", script=L)
    turns = "\n".join(json.dumps({"speaker": "user" if i % 2 else "agent", "session": "s",
                                  "turn": str(i), "text": f"turn {i}: the {WORDS[i]} plan "
                                  f"is settled for week {i}"}) for i in range(12)) + "\n"
    run(db, "post-turn", "--jsonl", stdin=turns, script=L)
    pinned0 = sorted(r[0] for r in sqlite3.connect(db).execute(
        "SELECT id FROM memory_item WHERE pinned=1"))
    rows0 = sorted(r[0] for r in sqlite3.connect(db).execute("SELECT id FROM memory_item"))
    check(f"upgrade6: 6.0.0 ({v.strip()}) made 7 auto-pins with --pin-pattern",
          rc == 0 and len(pinned0) == 7, (len(pinned0), err[-200:]))
    # 6.1.0 opens the store: the stored pin_pattern is ignored with ONE warning
    rc, out, err = run(db, "pre-turn", "--pins", "--query", "plan")
    warns = err.count("ignoring pin_pattern")
    check("upgrade6: 6.1.0 pre-turn on a 6.0.0 pin_pattern config runs (rc 0, no error)",
          rc == 0 and "Traceback" not in err and "ERROR" not in err, err[-300:])
    check(f"upgrade6: exactly one stderr warning per run, naming adapters/pin_marker.py "
          f"({warns})", warns == 1 and "adapters/pin_marker.py" in err, err[-300:])
    pinned1 = sorted(r[0] for r in sqlite3.connect(db).execute(
        "SELECT id FROM memory_item WHERE pinned=1"))
    rows1 = {r[0] for r in sqlite3.connect(db).execute("SELECT id FROM memory_item")}
    lost = [r for r in rows0 if r not in rows1]
    blk = block(rd(f))
    shown = sum(1 for p in pins if p in blk)
    check(f"upgrade6: pins kept {len(set(pinned0) & set(pinned1))}/7, block shows "
          f"{shown}/7, rows lost {len(lost)}",
          pinned1 == pinned0 and shown == 7 and not lost, (len(pinned1), shown, len(lost)))
    rc, out, err = run(db, "health")
    check("upgrade6: health has no problems", rc == 0 and '"problems": []' in out, out[-300:])
    # the stored pattern really is ignored: a new [PIN] line is NOT auto-pinned ...
    with open(f, "ab") as fh:
        fh.write(b"- [PIN] rule 8: the porch light stays on when anyone travels\n")
    rc, out, err = run(db, "pre-turn", "--query", "porch")
    n = q1(db, "SELECT COUNT(*) FROM memory_item WHERE pinned=1")[0]
    m = q1(db, "SELECT COUNT(*) FROM memory_item WHERE content LIKE '%porch light%'")[0]
    check("upgrade6: a new marked line is mirrored but not auto-pinned by core",
          n == 7 and m == 1, (n, m))
    # ... the adapter picks it up, and leaves the 7 alone
    rc, out, err = pin_marker(db, f)
    n = q1(db, "SELECT COUNT(*) FROM memory_item WHERE pinned=1")[0]
    check("upgrade6: pin_marker.py pins the new line (8) and finds 7 already pinned",
          rc == 0 and n == 8 and "pinned=1 already=7" in out, (out + err)[-200:])
    # re-registering the file clears the stored pattern and the warning
    run(db, "watch-file", f)
    rc, out, err = run(db, "pre-turn", "--query", "plan")
    check("upgrade6: re-running watch-file clears the stored pattern and the warning",
          rc == 0 and "pin_pattern" not in err and q1(
              db, "SELECT COUNT(*) FROM memory_item WHERE pinned=1")[0] == 8, err[-200:])
    # reindex from markdown (6.0.0 records with pin_pattern included) keeps the pins
    db2 = os.path.join(d, "rebuilt.db")
    p = subprocess.run([sys.executable, MK, "--db", db2, "reindex", "--md-dir",
                        os.path.join(d, "memory-log")], capture_output=True, text=True, env=env())
    pinned2 = sorted(r[0] for r in sqlite3.connect(db2).execute(
        "SELECT id FROM memory_item WHERE pinned=1"))
    pinned3 = sorted(r[0] for r in sqlite3.connect(db).execute(
        "SELECT id FROM memory_item WHERE pinned=1"))
    check(f"upgrade6: reindex of the 6.0.0+6.1.0 log rebuilds all pins ({len(pinned2)}/8)",
          p.returncode == 0 and pinned2 == pinned3, p.stderr[-300:])
    print(f"UPGRADE6  from={v.strip()} pins_before=7 pins_after={len(pinned1)} "
          f"rows_before={len(rows0)} rows_lost={len(lost)} block_pins={shown}/7 "
          f"warnings_per_run={warns}", flush=True)


def main():
    t = time.time()
    for fn in (t_attach_outside_bytes, t_recreate, t_unbalanced, t_pins, t_watch,
               t_upgrade, t_budget, t_concurrency, t_e2e,
               t_cli_rejects_pin_pattern, t_pin_marker, t_upgrade_from_600):
        try:
            fn()
        except Exception as e:
            import traceback
            traceback.print_exc()
            check(f"{fn.__name__}: raised {type(e).__name__}: {e}", False)
    ok = sum(1 for _, c in RESULTS if c)
    print(f"\n{ok}/{len(RESULTS)} passed ({time.time() - t:.0f}s, "
          f"{'vector' if os.environ.get('MEMORYKIT_TEST_VECTOR') == '1' else 'keyword'} mode)")
    return 0 if ok == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
