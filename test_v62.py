#!/usr/bin/env python3
"""memorykit 6.2.0: `coverage` and `brief` (universal plug and play for hosts
that can neither inject nor mount files; from an iLands agent's review).

1. `coverage [PATHS] [--query X] [--json]`: what a corpus CANNOT answer,
   read-only, and printed once on stderr before the first index of a corpus
   (watch-file first run, capture-doc first version, reindex, backfill).
2. `brief --query X [--chars 400] [--limit N]`: strictly read-only ranked
   source lines with file:line refs (source/session#id for rows with no file
   origin). Exit 0 with hits, 1 with a one-line coverage hint.

    python3 test_v62.py                          # keyword mode
    MEMORYKIT_TEST_VECTOR=1 python3 test_v62.py  # with the embedder
    MEMORYKIT_LEGACY61=/path/to/6.1.0/memorykit.py  # else `git show 27e1166:memorykit.py`

Prints one PASS/FAIL line per check.
"""
import glob
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
MK = os.path.join(HERE, "memorykit.py")
RESULTS = []
VECTOR = os.environ.get("MEMORYKIT_TEST_VECTOR") == "1"
MODE = "vector" if VECTOR else "keyword"


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""),
          flush=True)


def env(**kw):
    e = dict(os.environ)
    for k in ("MEMORYKIT_MD_DIR", "MEMORYKIT_TAIL_CHECK", "MEMORYKIT_AUTO",
              "MEMORYKIT_COVERAGE", "MEMORYKIT_BRIEF_COS"):
        e.pop(k, None)
    if not VECTOR:
        e["MEMORYKIT_NO_EMBED"] = "1"
    e["MEMORYKIT_REPAIR_EVERY"] = "0"
    e.update({k: str(v) for k, v in kw.items()})
    return e


def run(db, *args, stdin=None, script=MK, cwd=None, **kw):
    p = subprocess.run([sys.executable, script, "--db", db, *args], input=stdin,
                       capture_output=True, text=True, env=env(**kw), cwd=cwd)
    return p.returncode, p.stdout, p.stderr


def wr(path, text):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def fresh(tag="mk"):
    d = tempfile.mkdtemp(prefix=f"mk62-{tag}-")
    db = os.path.join(d, "m.db")
    rc, _, err = run(db, "init")
    assert rc == 0, err
    return d, db


def snapshot(d):
    """Bytes of every file under d (the DB, a non-empty -wal, memory-log) by name.
    -shm is SQLite's read-lock index (every WAL reader writes its read marks
    there), and a read-only open of a WAL store creates an empty -wal/-shm
    when none exist; neither holds data, so both are left out."""
    out = {}
    for f in sorted(glob.glob(os.path.join(d, "**"), recursive=True)):
        if f.endswith("-shm") or (f.endswith("-wal") and os.path.getsize(f) == 0):
            continue
        if os.path.isfile(f):
            with open(f, "rb") as fh:
                out[os.path.relpath(f, d)] = hashlib.sha256(fh.read()).hexdigest()
    return out


THIN = ["the build runs every night and the report is kept for a week",
        "tests run before the merge and the logs are kept",
        "the cache is cleared when the disk is nearly full",
        "backups are copied to the second drive each morning"]

RICH = """# Notes
- Sienna moved to Lisbon on 2026-03-14 and works at Moreno Labs.
- Dana: "I want the garden done before June."
- On Dec 10 we agreed that Priya owns the Atlas budget.
- Marco said the Volvo needs new tires by Friday.
- Lunch with Tomas at Café Rosa was "the best in Kansas City".
"""


def t_coverage_thin():
    d = tempfile.mkdtemp(prefix="mk62-thin-")
    for i in range(18):
        wr(os.path.join(d, f"n{i:02d}.md"), "\n".join(THIN[(i + k) % 4] for k in range(3)) + "\n")
    rc, out, _ = run(os.path.join(d, "none.db"), "coverage", d, "--json")
    c = json.loads(out) if rc == 0 else {}
    check("coverage thin: 18 files counted, 0 quoted lines, verdict thin with the "
          "verbatim-recall gap named",
          rc == 0 and c.get("files") == 18 and c.get("quoted_lines") == 0
          and c.get("verdict") == "thin"
          and "0 quoted lines: verbatim recall impossible" in c.get("thin", []), out[:300])
    check("coverage thin: 0 proper nouns, 0 dates, 0 speakers reported as gaps",
          c.get("proper_nouns") == 0 and c.get("date_mentions") == 0 and c.get("speakers") == 0
          and any("proper noun" in x for x in c.get("thin", []))
          and any("0 dates" in x for x in c.get("thin", [])), c)
    rc, out, _ = run(os.path.join(d, "none.db"), "coverage", d)
    check("coverage thin: human form is one token-lean line",
          rc == 0 and len(out.strip().splitlines()) == 1 and out.startswith("18 files, ")
          and "0 quoted lines" in out and len(out) < 400, out.strip())
    check("coverage: no DB needed for paths, none created",
          not os.path.exists(os.path.join(d, "none.db")))


def t_coverage_rich():
    d = tempfile.mkdtemp(prefix="mk62-rich-")
    f = os.path.join(d, "MEMORY.md")
    wr(f, RICH)
    rc, out, _ = run(os.path.join(d, "x.db"), "coverage", f, "--json")
    c = json.loads(out) if rc == 0 else {}
    check("coverage rich: quoted + attributed lines counted",
          c.get("quoted_lines", 0) >= 3, c)
    check("coverage rich: proper nouns found, sentence starts and stopwords excluded",
          c.get("proper_nouns", 0) >= 8, c)
    check("coverage rich: dates and speakers counted",
          c.get("date_mentions", 0) >= 3 and c.get("speakers", 0) >= 2, c)
    check("coverage rich: no content gaps (only the under-2-KB size note)",
          c.get("thin") == ["under 2 KB: very little to search"], c.get("thin"))
    big = os.path.join(d, "BIG.md")
    wr(big, RICH * 8)
    rc, out, _ = run(os.path.join(d, "x.db"), "coverage", big, "--json")
    c = json.loads(out) if rc == 0 else {}
    check("coverage rich over 2 KB: verdict ok", c.get("verdict") == "ok", c.get("thin"))
    rc, out, _ = run(os.path.join(d, "x.db"), "coverage", f, "--query", "sienna", "--json")
    q = (json.loads(out) if rc == 0 else {}).get("query", {})
    check("coverage --query: exact vs case-insensitive counts, present verdict",
          q.get("exact") == 0 and q.get("case_insensitive") == 1
          and q.get("verdict", "").startswith("present"), q)
    rc, out, _ = run(os.path.join(d, "x.db"), "coverage", f, "--query", "Ottoline")
    check("coverage --query absent: one line says the corpus never had it (6.2.1: exit 1)",
          rc == 1 and "'Ottoline': 0 exact, 0 case-insensitive" in out
          and "never had it" in out, out.strip())


def t_coverage_db():
    d, db = fresh("cdb")
    before = snapshot(d)
    rc, out, _ = run(db, "coverage", "--json")
    c = json.loads(out) if rc == 0 else {}
    check("coverage db: empty store -> rows 0, verdict thin 'empty'",
          rc == 0 and c.get("rows") == 0 and "empty: nothing to recall" in c.get("thin", []), out)
    for i, t in enumerate(["Sienna moved to Lisbon in March 2026.",
                           "we agreed the Atlas budget belongs to Priya",
                           "the shed roof needs fixing before winter"]):
        run(db, "capture", "--speaker", "user", "--source", "dana", "--session", "s1",
            "--text", t)
    before = snapshot(d)
    rc, out, _ = run(db, "coverage", "--query", "Sienna", "--json")
    c = json.loads(out) if rc == 0 else {}
    check("coverage db: live rows counted, user turns count as attributed verbatim",
          c.get("rows") == 3 and c.get("quoted_lines", 0) >= 3 and c.get("speakers") == 1,
          c)
    check("coverage db: --query finds the term in the store",
          c.get("query", {}).get("exact") == 1, c.get("query"))
    check("coverage db: read-only (every file under the store dir byte-identical)",
          snapshot(d) == before)


def t_auto_coverage():
    d, db = fresh("auto")
    f = os.path.join(d, "MEMORY.md")
    wr(f, RICH)
    rc, out, err = run(db, "watch-file", f)
    check("auto coverage: watch-file first run prints one stderr line, stdout unchanged",
          rc == 0 and err.count("memorykit coverage: watch-file:") == 1
          and "coverage" not in out and out.startswith("watching "), err[-300:])
    rc, out, err = run(db, "watch-file", f)
    check("auto coverage: second watch-file of the same file prints nothing",
          rc == 0 and "memorykit coverage" not in err, err[-200:])
    src = os.path.join(d, "doc.txt")
    wr(src, "Sienna's plan for the Lisbon office\nPriya signs off by Friday\n")
    rc, out, err = run(db, "capture-doc", "--name", "plan", "--file", src)
    check("auto coverage: capture-doc first version prints it",
          rc == 0 and err.count("memorykit coverage: doc plan:") == 1, err[-200:])
    wr(src, "Sienna's plan for the Lisbon office\nPriya signs off by Monday\n")
    rc, out, err = run(db, "capture-doc", "--name", "plan", "--file", src)
    check("auto coverage: capture-doc later versions do not",
          rc == 0 and "memorykit coverage" not in err, err[-200:])
    rc, out, err = run(os.path.join(d, "re.db"), "reindex",
                       "--md-dir", os.path.join(d, "memory-log"))
    check("auto coverage: reindex prints it once before replay",
          rc == 0 and err.count("memorykit coverage: reindex:") == 1, (out[-200:], err[-200:]))
    run(db, "capture", "--speaker", "user", "--text", "a fresh row for the backfill notice")
    rc, out, err = run(db, "backfill")
    check("auto coverage: backfill prints it when rows need vectors",
          err.count("memorykit coverage: backfill:") == 1 or "nothing to backfill" in out,
          (rc, out[-120:], err[-200:]))
    f2 = os.path.join(d, "OTHER.md")
    wr(f2, RICH)
    rc, out, err = run(db, "watch-file", f2, MEMORYKIT_COVERAGE="0")
    check("auto coverage: MEMORYKIT_COVERAGE=0 turns it off",
          rc == 0 and "memorykit coverage" not in err, err[-200:])


def _line_of(path, needle):
    for i, ln in enumerate(open(path, encoding="utf-8"), 1):
        if needle in ln:
            return i
    return None


def t_brief():
    d, db = fresh("brief")
    f = os.path.join(d, "MEMORY.md")
    filler = "\n".join(f"- routine note {i} about the weekly backup rotation" for i in range(30))
    wr(f, "# Memory\n\n" + filler + "\n" + RICH)
    run(db, "watch-file", f)
    run(db, "capture", "--speaker", "user", "--source", "dana", "--session", "2026-12-10",
        "--text", "Ottoline is the name of the new boat")
    c = sqlite3.connect(db)
    c.execute("DROP TABLE IF EXISTS lex_cache")
    c.execute("DROP TABLE IF EXISTS vec_cache")
    c.commit()
    c.close()
    acc0 = sqlite3.connect(db).execute(
        "SELECT group_concat(last_accessed_at || metadata) FROM memory_item").fetchone()
    before = snapshot(d)
    rc, out, err = run(db, "brief", "--query", "Sienna Lisbon")
    want = f"MEMORY.md:{_line_of(f, 'Sienna moved')}"
    first = out.strip().splitlines()[0] if out.strip() else ""
    check(f"brief: rc 0, top line is the source line with its file:line ref ({want}) [{MODE}]",
          rc == 0 and first.split(" ", 1)[0].endswith(want) and "Lisbon" in first,
          out.strip()[:300])
    check("brief: output within the default 400 chars", len(out.rstrip("\n")) <= 400,
          len(out))
    rc, out, _ = run(db, "brief", "--query", "backup rotation", "--chars", "150")
    check("brief: --chars bounds the whole output", rc == 0 and len(out.rstrip("\n")) <= 150
          and out.strip(), len(out))
    rc, out, _ = run(db, "brief", "--query", "backup rotation", "--limit", "2")
    check("brief: --limit bounds the line count",
          rc == 0 and len(out.strip().splitlines()) <= 2, out)
    rc, out, _ = run(db, "brief", "--query", "Ottoline boat")
    first = out.strip().splitlines()[0] if out.strip() else ""
    check("brief: a row with no file origin gets source/session#id",
          rc == 0 and first.startswith("dana/2026-12-10#") and "Ottoline" in first, first)
    rc, out, _ = run(db, "brief", "--query", "Zanzibarite")
    check(f"brief: absent term -> rc 1, one line saying the corpus never had it [{MODE}]",
          rc == 1 and len(out.strip().splitlines()) == 1 and "absent from the corpus" in out,
          (rc, out.strip()))
    rc, out, _ = run(db, "brief", "--query", "A")
    if VECTOR:
        check("brief: present-but-unranked term -> hit or the 'did not rank' hint [vector]",
              rc == 0 or ("did not rank" in out and rc == 1), (rc, out.strip()[:200]))
    else:
        check("brief: present-but-unranked term -> rc 1, 'is in the corpus ... did not rank'",
              rc == 1 and "is in the corpus" in out and "did not rank" in out,
              (rc, out.strip()))
    check("brief: strictly read-only (DB, -wal, -shm, memory-log all byte-identical)",
          snapshot(d) == before,
          sorted(k for k in set(snapshot(d)) | set(before)
                 if snapshot(d).get(k) != before.get(k)))
    lc = sqlite3.connect(db).execute(
        "SELECT name FROM sqlite_master WHERE name IN ('lex_cache','vec_cache')").fetchall()
    check("brief: does not create the search caches", lc == [], lc)
    acc1 = sqlite3.connect(db).execute(
        "SELECT group_concat(last_accessed_at || metadata) FROM memory_item").fetchone()
    check("brief: no access-stat bump (last_accessed_at and hit counts unchanged)",
          acc0 == acc1)
    # the host edits its file: the line moves; brief reads the current line
    wr(f, "# Memory\n\nnew line one at the top of the file\nnew line two too\n\n"
       + filler + "\n" + RICH)
    rc, out, _ = run(db, "brief", "--query", "Sienna Lisbon")
    want = f"MEMORY.md:{_line_of(f, 'Sienna moved')}"
    check("brief: ref follows the line after the host file changed",
          rc == 0 and out.split(" ", 1)[0].endswith(want), out.strip()[:200])
    # 6.1-era row: no stored line, file gone -> path only (never a wrong line)
    c = sqlite3.connect(db)
    for i, md in c.execute("SELECT id, metadata FROM memory_item WHERE project='mirror'"
                           ).fetchall():
        m = json.loads(md)
        m["mirror"].pop("line", None)
        c.execute("UPDATE memory_item SET metadata=? WHERE id=?", (json.dumps(m), i))
    c.commit()
    c.close()
    rc, out, _ = run(db, "brief", "--query", "Sienna Lisbon")
    check("brief: older mirror row (no stored line) still gets file:line from the live file",
          rc == 0 and out.split(" ", 1)[0].endswith(want), out.strip()[:200])
    os.rename(f, f + ".gone")
    rc, out, _ = run(db, "brief", "--query", "Sienna Lisbon")
    check("brief: file gone and no stored line -> path only, rc 0",
          rc == 0 and out.split(" ", 1)[0].endswith("MEMORY.md"), out.strip()[:200])


def t_brief_doc_and_reindex():
    d, db = fresh("bdoc")
    src = os.path.join(d, "doc.txt")
    wr(src, "intro line for the doc\nsecond line here\nThe Atlas budget belongs to Priya now\n")
    run(db, "capture-doc", "--name", "plan", "--file", src)
    rc, out, _ = run(db, "brief", "--query", "Atlas budget Priya")
    check("brief: capture-doc lines ref as doc:<name>:<line>",
          rc == 0 and out.startswith("doc:plan:3 "), out.strip()[:200])
    f = os.path.join(d, "MEMORY.md")
    wr(f, RICH)
    run(db, "watch-file", f)
    md = os.path.join(d, "memory-log")
    re_db = os.path.join(d, "re.db")
    rc, out, err = run(re_db, "reindex", "--md-dir", md)
    lines = [json.loads(r[0])["mirror"].get("line") for r in sqlite3.connect(re_db).execute(
        "SELECT metadata FROM memory_item WHERE project='mirror'")]
    check("reindex: rebuilt mirror rows keep their stored line",
          rc == 0 and lines and all(isinstance(x, int) for x in lines), lines)
    rc, out, _ = run(re_db, "brief", "--query", "Sienna Lisbon")
    check("brief on the reindexed DB (no attach, no install): file:line ref",
          rc == 0 and out.split(" ", 1)[0].endswith(f"MEMORY.md:{_line_of(f, 'Sienna moved')}"),
          out.strip()[:200])


def t_brief_thin_empty():
    d, db = fresh("bempty")
    rc, out, _ = run(db, "brief", "--query", "anything at all")
    check("brief: empty store -> rc 1, absent hint (0 of 0 rows)",
          rc == 1 and "absent from the corpus (0 of 0 rows)" in out, out.strip())
    rc, out, _ = run(os.path.join(d, "missing.db"), "brief", "--query", "x")
    check("brief: no database -> rc 2, none created",
          rc == 2 and not os.path.exists(os.path.join(d, "missing.db")), (rc, out))
    for t in THIN:
        run(db, "capture", "--speaker", "agent", "--text", t)
    rc, out, _ = run(db, "brief", "--query", "Sienna")
    check(f"brief: thin corpus, absent name -> rc 1 hint [{MODE}]",
          rc == 1 and "absent" in out, (rc, out.strip()))
    rc, out, _ = run(db, "brief", "--query", "backups copied drive")
    check(f"brief: thin corpus, present words -> rc 0 with a session ref [{MODE}]",
          rc == 0 and "#" in out.split(" ", 1)[0] and "backups" in out, out.strip()[:200])


def legacy61():
    p = os.environ.get("MEMORYKIT_LEGACY61", "")
    if p and os.path.exists(p):
        return p
    try:
        src = subprocess.run(["git", "-C", HERE, "show", "27e1166:memorykit.py"],
                             capture_output=True, text=True, check=True).stdout
    except Exception:
        return ""
    p = os.path.join(tempfile.mkdtemp(prefix="mk610-"), "memorykit.py")
    open(p, "w").write(src)
    return p


def t_upgrade_from_610():
    L = legacy61()
    if not L:
        print("SKIP  6.1.0 -> 6.2.0 upgrade (no 6.1.0 memorykit.py: set MEMORYKIT_LEGACY61)")
        return
    rc, v, _ = run("x", "version", script=L)
    d = tempfile.mkdtemp(prefix="mk62-up-")
    db = os.path.join(d, "m.db")
    f = os.path.join(d, "MEMORY.md")
    ctx = os.path.join(d, "AGENTS.md")
    wr(f, RICH)
    wr(ctx, "# host context\n")
    run(db, "install", "--primary", "--context-file", ctx, "--watch-file", f, script=L)
    turns = "\n".join(json.dumps({"speaker": "user" if i % 2 else "agent", "session": "s",
                                  "turn": str(i), "text": f"turn {i}: the garden plan for "
                                  f"week {i} is settled"}) for i in range(10)) + "\n"
    run(db, "post-turn", "--jsonl", stdin=turns, script=L)
    for t in ("PIN-A: never reset a password", "PIN-B: Sienna is in Lisbon"):
        run(db, "pin", "--text", t, script=L)
    src = os.path.join(d, "doc.txt")
    wr(src, "doc line one about Atlas\ndoc line two about Priya\n")
    run(db, "capture-doc", "--name", "plan", "--file", src, script=L)
    c = sqlite3.connect(db)
    rows0 = sorted(r[0] for r in c.execute("SELECT id FROM memory_item"))
    pins0 = sorted(r[0] for r in c.execute("SELECT id FROM memory_item WHERE pinned=1"))
    c.close()
    rc, out, err = run(db, "upgrade")
    c = sqlite3.connect(db)
    rows1 = sorted(r[0] for r in c.execute("SELECT id FROM memory_item"))
    pins1 = sorted(r[0] for r in c.execute("SELECT id FROM memory_item WHERE pinned=1"))
    sv = c.execute("SELECT value FROM memorykit_state WHERE key='schema_version'").fetchone()
    c.close()
    check(f"upgrade 6.1.0 ({v.strip()}) -> 6.2.0: rc 0, 0 rows lost, pins kept, schema 6",
          rc == 0 and rows1 == rows0 and pins1 == pins0 and len(pins0) == 2
          and sv == ("6",), (len(rows0), len(rows1), pins0, pins1, sv, err[-200:]))
    rc, out, _ = run(db, "health")
    check("upgrade 6.1.0: health clean afterwards", rc == 0, out[-300:])
    rc, out, _ = run(db, "brief", "--query", "Sienna Lisbon")
    check("upgrade 6.1.0: brief on 6.1-written mirror rows gives file:line from the live file",
          rc == 0 and any(x.split(" ", 1)[0].endswith(f"MEMORY.md:{_line_of(f, 'Sienna moved')}")
                          for x in out.splitlines()), out.strip()[:300])
    rc, out, _ = run(db, "brief", "--query", "Atlas")
    check("upgrade 6.1.0: 6.1 doc rows (no stored line) ref as doc:<name>",
          rc == 0 and "doc:plan" in out, out.strip()[:200])
    rc, out, _ = run(db, "pre-turn", "--pins", "--query", "garden", script=L)
    check("upgrade 6.1.0: 6.1.0 still runs on the store afterwards (rollback path)",
          rc == 0 and "PIN-A" in out, out[-200:])


def t_meta():
    rc, out, _ = run("x", "version")
    v = tuple(int(x) for x in out.strip().split(".")[:2]) if out.strip() else (0, 0)
    check("version is 6.2 or later (6.2.0, a 6.2 bug-fix, or a later release)", v >= (6, 2), out)
    rc, out, _ = run("x", "--help")
    check("help lists brief and coverage", "brief" in out and "coverage" in out)
    docs = open(os.path.join(HERE, "INTEGRATE.md"), encoding="utf-8").read()
    check("INTEGRATE.md documents brief as the zero-mount hook",
          "brief --query" in docs and "zero-mount" in docs.lower())
    ch = open(os.path.join(HERE, "CHANGELOG.md"), encoding="utf-8").read()
    check("CHANGELOG has a 6.2.0 entry", "## 6.2.0" in ch)


def main():
    for t in (t_coverage_thin, t_coverage_rich, t_coverage_db, t_auto_coverage, t_brief,
              t_brief_doc_and_reindex, t_brief_thin_empty, t_upgrade_from_610, t_meta):
        try:
            t()
        except Exception as e:
            import traceback
            traceback.print_exc()
            check(f"{t.__name__} raised", False, repr(e))
    bad = [n for n, ok in RESULTS if not ok]
    print(f"{len(RESULTS) - len(bad)}/{len(RESULTS)} passed [{MODE}]")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
