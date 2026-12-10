#!/usr/bin/env python3
"""memorykit 6.2.1: `coverage --query` exit codes.

`coverage --query X` exits 0 when X is in the corpus, 1 when it is absent
(0 of N rows), 2 with no database; human and --json output carry the same
absent vs present wording as `brief`, and --json adds query.present (bool),
query.status ("present"/"absent"), query.message and a top-level "exit".
Plain `coverage` (no --query) keeps its 6.2.0 exit codes. Also checks the
6.2.0 -> 6.2.1 in-place upgrade loses no rows.

    python3 test_v621.py                          # keyword mode
    MEMORYKIT_TEST_VECTOR=1 python3 test_v621.py  # with the embedder
    MEMORYKIT_LEGACY62=/path/to/6.2.0/memorykit.py  # else `git show 36f9075:memorykit.py`

Prints one PASS/FAIL line per check.
"""
import json
import os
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


def run(db, *args, script=MK, **kw):
    p = subprocess.run([sys.executable, script, "--db", db, *args],
                       capture_output=True, text=True, env=env(**kw))
    return p.returncode, p.stdout, p.stderr


def wr(path, text):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


TEXTS = ["Sienna moved to Lisbon in March 2026.",
         "we agreed the Atlas budget belongs to Priya",
         "the shed roof needs fixing before winter"]


def store(tag, script=MK):
    d = tempfile.mkdtemp(prefix=f"mk621-{tag}-")
    db = os.path.join(d, "m.db")
    rc, _, err = run(db, "init", script=script)
    assert rc == 0, err
    for t in TEXTS:
        run(db, "capture", "--speaker", "user", "--source", "dana", "--session", "s1",
            "--text", t, script=script)
    return d, db


def t_db_present_absent():
    d, db = store("db")
    rc, out, _ = run(db, "coverage", "--query", "Sienna")
    check(f"db present: --query Sienna -> rc 0, 'present:' line with brief's in-the-corpus wording [{MODE}]",
          rc == 0 and "\npresent: 'Sienna' is in the corpus (1 mentions in 1 rows)" in out
          and "ranking is the gap" in out, (rc, out.strip()))
    rc, out, _ = run(db, "coverage", "--query", "sienna")
    check("db present: case-insensitive match counts as present -> rc 0", rc == 0, (rc, out.strip()))
    rc, out, _ = run(db, "coverage", "--query", "zzqnonexistent")
    check(f"db absent: --query zzqnonexistent -> rc 1, brief's absent wording (0 of 3 rows) [{MODE}]",
          rc == 1 and "\nabsent: 'zzqnonexistent' is absent from the corpus (0 of 3 rows); "
          "the corpus never had it" in out, (rc, out.strip()))
    rc2, bout, _ = run(db, "brief", "--query", "zzqnonexistent")
    check("db absent: coverage and brief print the same absent sentence",
          rc2 == 1 and bout.strip().startswith("no hits: ")
          and bout.strip()[len("no hits: "):] in out, (bout.strip(), out.strip()))


def t_json():
    d, db = store("json")
    rc, out, _ = run(db, "coverage", "--query", "Atlas", "--json")
    c = json.loads(out) if out.strip() else {}
    q = c.get("query", {})
    check(f"--json present: rc 0, query.present true, status present, exit 0 [{MODE}]",
          rc == 0 and q.get("present") is True and q.get("status") == "present"
          and c.get("exit") == 0 and q.get("of_rows") == 3
          and "is in the corpus" in q.get("message", ""), (rc, q))
    rc, out, _ = run(db, "coverage", "--query", "Ottoline", "--json")
    c = json.loads(out) if out.strip() else {}
    q = c.get("query", {})
    check(f"--json absent: rc 1, query.present false, status absent, exit 1 [{MODE}]",
          rc == 1 and q.get("present") is False and q.get("status") == "absent"
          and c.get("exit") == 1 and "absent from the corpus (0 of 3 rows)" in q.get("message", ""),
          (rc, q))
    check("--json absent: 6.2.0 fields kept (exact, case_insensitive, rows, verdict)",
          q.get("exact") == 0 and q.get("case_insensitive") == 0 and q.get("rows") == 0
          and q.get("verdict", "").startswith("absent"), q)
    rc, out, _ = run(db, "coverage", "--json")
    c = json.loads(out) if out.strip() else {}
    check("--json without --query: rc 0, no query or exit field (6.2.0 shape)",
          rc == 0 and "query" not in c and "exit" not in c, c)


def t_paths():
    d = tempfile.mkdtemp(prefix="mk621-paths-")
    f = os.path.join(d, "MEMORY.md")
    wr(f, "- Sienna moved to Lisbon on 2026-03-14.\n- Marco said the Volvo needs tires.\n")
    nodb = os.path.join(d, "none.db")
    rc, out, _ = run(nodb, "coverage", f, "--query", "Volvo")
    check("paths present -> rc 0", rc == 0 and "\npresent: " in out, (rc, out.strip()))
    rc, out, _ = run(nodb, "coverage", f, "--query", "Zanzibarite")
    check("paths absent -> rc 1", rc == 1 and "\nabsent: " in out, (rc, out.strip()))
    rc, out, _ = run(nodb, "coverage", f)
    check("paths, no --query: rc 0, one line (unchanged)",
          rc == 0 and len(out.strip().splitlines()) == 1, (rc, out.strip()))
    check("paths: no DB created", not os.path.exists(nodb))


def t_plain_and_missing():
    d, db = store("plain")
    rc, out, _ = run(db, "coverage")
    check("plain coverage on a store -> rc 0 (unchanged)", rc == 0, (rc, out.strip()))
    d2 = tempfile.mkdtemp(prefix="mk621-empty-")
    e = os.path.join(d2, "e.db")
    run(e, "init")
    rc, out, _ = run(e, "coverage")
    check("plain coverage on an empty store -> rc 0 (thin, not an error)", rc == 0, rc)
    rc, out, _ = run(e, "coverage", "--query", "anything")
    check("--query on an empty store -> rc 1 absent (0 of 0 rows)",
          rc == 1 and "(0 of 0 rows)" in out, (rc, out.strip()))
    miss = os.path.join(d2, "missing.db")
    rc, _, err = run(miss, "coverage")
    check("plain coverage, no database -> rc 1 (6.2.0 code kept)",
          rc == 1 and "no database" in err, (rc, err.strip()))
    rc, _, err = run(miss, "coverage", "--query", "x")
    check("--query, no database -> rc 2 (not confused with absent), none created",
          rc == 2 and "no database" in err and not os.path.exists(miss), (rc, err.strip()))
    rc, out, _ = run(db, "coverage", "--query", "  ")
    check("blank --query is plain coverage -> rc 0, no query line",
          rc == 0 and len(out.strip().splitlines()) == 1, (rc, out.strip()))


def legacy62():
    p = os.environ.get("MEMORYKIT_LEGACY62", "")
    if p and os.path.exists(p):
        return p
    try:
        src = subprocess.run(["git", "-C", HERE, "show", "36f9075:memorykit.py"],
                             capture_output=True, text=True, check=True).stdout
    except Exception:
        return ""
    p = os.path.join(tempfile.mkdtemp(prefix="mk621-l62-"), "memorykit.py")
    wr(p, src)
    return p


def t_upgrade_from_620():
    L = legacy62()
    if not L:
        print("SKIP  6.2.0 -> 6.2.1 upgrade (no 6.2.0 memorykit.py: set MEMORYKIT_LEGACY62)")
        return
    rc, v, _ = run("x", "version", script=L)
    d, db = store("up", script=L)
    f = os.path.join(d, "MEMORY.md")
    wr(f, "# Memory\n- Dana wants the garden done before June.\n")
    run(db, "watch-file", f, script=L)
    c = sqlite3.connect(db)
    first = c.execute("SELECT id FROM memory_item ORDER BY id LIMIT 1").fetchone()[0]
    c.close()
    run(db, "pin", first, script=L)
    c = sqlite3.connect(db)
    rows0 = sorted(r[0] for r in c.execute("SELECT id FROM memory_item"))
    pins0 = sorted(r[0] for r in c.execute("SELECT id FROM memory_item WHERE pinned=1"))
    c.close()
    rc0, _, _ = run(db, "coverage", "--query", "zzqnonexistent", script=L)
    rc, out, err = run(db, "upgrade")
    c = sqlite3.connect(db)
    rows1 = sorted(r[0] for r in c.execute("SELECT id FROM memory_item"))
    pins1 = sorted(r[0] for r in c.execute("SELECT id FROM memory_item WHERE pinned=1"))
    c.close()
    check(f"upgrade 6.2.0 ({v.strip()}) -> 6.2.1: rc 0, 0 rows lost, pins kept",
          rc == 0 and rows1 == rows0 and pins1 == pins0 and len(rows0) >= 4,
          (len(rows0), len(rows1), pins0, pins1, err[-200:]))
    rc, out, _ = run(db, "health")
    check("upgrade 6.2.0: health clean afterwards", rc == 0, out[-300:])
    a, _, _ = run(db, "coverage", "--query", "garden")
    b, _, _ = run(db, "coverage", "--query", "zzqnonexistent")
    check("upgrade 6.2.0: same store, 6.2.0 exited 0 on absent, 6.2.1 exits 0 present / 1 absent",
          rc0 == 0 and a == 0 and b == 1, (rc0, a, b))
    rc, out, _ = run(db, "pre-turn", "--query", "garden", script=L)
    check("upgrade 6.2.0: 6.2.0 still runs on the store afterwards (rollback path)", rc == 0,
          out[-200:])


def t_meta():
    rc, out, _ = run("x", "version")
    check("version is 6.2.x with x >= 1 (6.2.1 or a later 6.2 bug-fix)",
          out.strip().startswith("6.2.") and out.strip() not in ("6.2.0",), out)
    rc, out, _ = run("x", "coverage", "--help")
    flat = " ".join(out.split())  # argparse wraps help text
    check("coverage --help names the exit codes", "1 absent" in flat and "2 no database" in flat,
          flat[-200:])
    for doc in ("README.md", "INTEGRATE.md", "CHANGELOG.md"):
        t = open(os.path.join(HERE, doc), encoding="utf-8").read()
        check(f"{doc} documents the coverage --query exit codes",
              "coverage" in t and "exit 1" in t.lower() and "6.2.1" in t, doc)


def main():
    for t in (t_db_present_absent, t_json, t_paths, t_plain_and_missing,
              t_upgrade_from_620, t_meta):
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
