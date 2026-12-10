#!/usr/bin/env python3
"""memorykit 6.2.2: `brief PATHS --query X` with no store at all.

brief takes files and directories (the same discovery as `coverage PATHS`),
ranks lines in-process with BM25 and prints path:line refs within --chars.
It writes nothing: no DB, no cache, no file anywhere. Exit 0 hits, 1 absent
or present-but-unranked (the same sentence as coverage --query), 2 for a
missing path, no input files, or PATHS together with --db. brief with --db
keeps its 6.2.1 output byte for byte.

Also 6.2.2: coverage over PATHS counted one row per whole file but printed
"N rows", which read as chunks. Path mode now says "N files, N units (1 per
file)" and "0 of N files"; --db mode says "N stored rows". JSON keeps every
6.2.1 field and adds `unit` and `units` (and query.units/of_units/unit).

    python3 test_v622.py                          # keyword mode
    MEMORYKIT_TEST_VECTOR=1 python3 test_v622.py  # with the embedder
    MEMORYKIT_LEGACY621=/path/to/6.2.1/memorykit.py  # else `git show a551239:memorykit.py`

Prints one PASS/FAIL line per check.
"""
import json
import os
import re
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
              "MEMORYKIT_COVERAGE", "MEMORYKIT_BRIEF_COS", "MEMORYKIT_DB"):
        e.pop(k, None)
    if not VECTOR:
        e["MEMORYKIT_NO_EMBED"] = "1"
    e["MEMORYKIT_REPAIR_EVERY"] = "0"
    e["PYTHONDONTWRITEBYTECODE"] = "1"
    e.update({k: str(v) for k, v in kw.items()})
    return e


def run(*args, cwd=None, script=MK, **kw):
    p = subprocess.run([sys.executable, script, *args], capture_output=True, text=True,
                       env=env(**kw), cwd=cwd)
    return p.returncode, p.stdout, p.stderr


def wr(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def snapshot(*roots):
    out = {}
    for r in roots:
        for root, dirs, fs in os.walk(r):
            for x in dirs + fs:
                p = os.path.join(root, x)
                st = os.stat(p)
                out[p] = (st.st_size, st.st_mtime_ns)
    return out


def corpus():
    d = tempfile.mkdtemp(prefix="mk622-")
    wr(os.path.join(d, "notes", "people.md"),
       "# People\n\n- Dana moved to Lisbon in March 2026.\n"
       "- Priya owns the Atlas budget.\n\n- Dana prefers aisle seats on long flights.\n")
    wr(os.path.join(d, "notes", "deep", "house.txt"),
       "shed roof needs fixing before winter\n\nthe gutter on the shed leaks too\n")
    wr(os.path.join(d, "skip.py"), "Dana = 'not a markdown file'\n")
    wr(os.path.join(d, "log.markdown"),
       "[turn provenance=user-said]\nDana said the Lisbon flat has a balcony.\n")
    return d


def t_dir_hits():
    d = corpus()
    rc, out, err = run("brief", d, "--query", "Lisbon", cwd=d)
    lines = out.strip().splitlines()
    check(f"dir with hits -> rc 0 [{MODE}]", rc == 0, f"rc={rc} err={err.strip()[:200]}")
    refs = [ln.split(" ", 1)[0] for ln in lines]
    check("refs are path:line (relative to cwd) and point at the right lines",
          "notes/people.md:3" in refs and "log.markdown:2" in refs, repr(refs))
    check("recursive discovery of .md/.txt/.markdown, .py ignored",
          not any(r.startswith("skip.py") for r in refs), repr(refs))
    ok = True
    for ln in lines:
        m = re.match(r"^(\S+):(\d+) (.*)$", ln)
        if not m:
            ok = False
            break
        path, no = os.path.join(d, m.group(1)), int(m.group(2))
        with open(path, encoding="utf-8") as fh:
            src = fh.read().splitlines()[no - 1]
        ok = ok and "lisbon" in src.lower()
    check("every ref line in the file really holds the term", ok and lines, repr(lines))
    check("provenance header lines are never shown", "provenance" not in out, out)
    rc, out, _ = run("brief", d, "--query", "shed roof winter", cwd=d)
    first = out.strip().splitlines()[0] if out.strip() else ""
    check("BM25 ranks the line with more query words first",
          rc == 0 and first.startswith("notes/deep/house.txt:1 "), repr(out))
    rc, out, _ = run("brief", d, "--query", "Dana", "--limit", "2", cwd=d)
    check("--limit caps the lines", rc == 0 and len(out.strip().splitlines()) == 2, repr(out))
    other = tempfile.mkdtemp(prefix="mk622-cwd-")
    rc, out, _ = run("brief", d, "--query", "gutter", cwd=other)
    ref = out.split(" ", 1)[0]
    check("outside the cwd the ref is the absolute path:line",
          rc == 0 and ref == os.path.join(d, "notes", "deep", "house.txt") + ":3", repr(out))


def t_absent_and_unranked():
    d = corpus()
    rc, out, _ = run("brief", d, "--query", "zzqnonexistent", cwd=d)
    check(f"absent term -> rc 1 with coverage's absent sentence [{MODE}]",
          rc == 1 and out.strip() == "no hits: 'zzqnonexistent' is absent from the corpus "
          "(0 of 3 files); the corpus never had it", repr(out))
    # a substring that is in the corpus but is no query word of any line:
    # present, did not rank (the same sentence brief --db prints)
    rc, out, _ = run("brief", d, "--query", "isbo", cwd=d)
    check("present-but-unranked -> rc 1, 'is in the corpus ... but did not rank'",
          rc == 1 and "'isbo' is in the corpus (" in out and "but did not rank" in out, repr(out))
    rc, cov, _ = run("coverage", d, "--query", "zzqnonexistent", cwd=d)
    check("brief and coverage agree on absent (both rc 1, same message)",
          rc == 1 and out and "is absent from the corpus (0 of 3 files)" in cov, repr(cov))


def t_bad_paths():
    d = corpus()
    missing = os.path.join(d, "nope")
    rc, out, err = run("brief", missing, "--query", "Dana")
    check("nonexistent path -> rc 2, says which", rc == 2 and "nope" in err and not out, err)
    rc, _, err = run("brief", d, missing, "--query", "Dana")
    check("one good + one missing path -> rc 2 (no partial answer)", rc == 2, err)
    empty = tempfile.mkdtemp(prefix="mk622-empty-")
    wr(os.path.join(empty, "x.py"), "Dana\n")
    rc, _, err = run("brief", empty, "--query", "Dana")
    check("dir with no .md/.txt files -> rc 2 'no input'", rc == 2 and "no input" in err, err)
    rc, _, err = run("brief", "--query", "Dana", cwd=empty)
    check("no PATHS and no store -> rc 2 (as 6.2.1)", rc == 2 and "no database" in err, err)
    rc, _, err = run("--db", os.path.join(empty, "m.db"), "brief", d, "--query", "Dana")
    check("PATHS together with --db -> rc 2, documented error",
          rc == 2 and "not both" in err and not os.path.exists(os.path.join(empty, "m.db")), err)
    rc, out, _ = run("brief", d, "--query", "Dana", cwd=d,
                     MEMORYKIT_DB=os.path.join(empty, "m.db"))
    check("MEMORYKIT_DB alone is only a default: PATHS still win", rc == 0, out)


def t_single_file():
    d = corpus()
    f = os.path.join(d, "notes", "people.md")
    rc, out, _ = run("brief", f, "--query", "aisle", cwd=d)
    check("single file -> rc 0, path:line ref", rc == 0 and
          out.startswith("notes/people.md:6 ") and len(out.strip().splitlines()) == 1, repr(out))
    rc, out, _ = run("brief", os.path.join(d, "skip.py"), "--query", "markdown", cwd=d)
    check("a named file is read whatever its extension (as coverage PATHS)",
          rc == 0 and out.startswith("skip.py:1 "), repr(out))


def t_chars():
    d = tempfile.mkdtemp(prefix="mk622-chars-")
    body = "\n".join(f"Dana noted item {i}: " + "the ferry timetable changes in spring " * 6
                     for i in range(30))
    wr(os.path.join(d, "long.md"), body + "\n")
    for cap in (400, 120, 60):
        rc, out, _ = run("brief", d, "--query", "ferry timetable", "--chars", str(cap),
                         "--limit", "20", cwd=d)
        text = out.rstrip("\n")
        check(f"--chars {cap} caps the whole output", rc == 0 and 0 < len(text) <= cap,
              f"len={len(text)}")
    rc, _, err = run("brief", d, "--query", "ferry", "--chars", "10")
    check("--chars under 40 -> rc 2", rc == 2, err)


def t_json():
    d = corpus()
    rc, out, _ = run("brief", d, "--query", "Lisbon", "--json", cwd=d)
    try:
        j = json.loads(out)
    except ValueError:
        j = {}
    h = (j.get("hits") or [{}])[0]
    check(f"--json hits: corpus files, exit 0, ref/path/lineno/text/score [{MODE}]",
          rc == 0 and j.get("corpus") == "files" and j.get("exit") == 0 and j.get("files") == 3
          and h.get("ref") == f"{os.path.relpath(h.get('path', ''), d)}:{h.get('lineno')}"
          and "Lisbon" in h.get("text", "") and isinstance(h.get("score"), float), out)
    rc, out, _ = run("brief", d, "--query", "zzqnonexistent", "--json", cwd=d)
    j = json.loads(out) if out.strip().startswith("{") else {}
    check("--json absent: exit 1, status absent, present false, same message",
          rc == 1 and j.get("exit") == 1 and j.get("hits") == [] and j.get("status") == "absent"
          and j.get("present") is False and "is absent from the corpus" in j.get("message", ""), out)


def t_writes_nothing():
    d = corpus()
    cwd = tempfile.mkdtemp(prefix="mk622-cwd-")
    home = tempfile.mkdtemp(prefix="mk622-home-")
    before = snapshot(d, cwd, home, HERE)
    for q in ("Lisbon", "zzqnonexistent", "Dana aisle"):
        for extra in ((), ("--json",)):
            run("brief", d, "--query", q, *extra, cwd=cwd, HOME=home)
    after = snapshot(d, cwd, home, HERE)
    new = sorted(set(after) - set(before))
    changed = sorted(p for p in before if p in after and before[p] != after[p])
    check("brief PATHS creates and changes no file (corpus, cwd, HOME, kit dir)",
          not new and not changed, repr(new + changed))
    check("no DB appears anywhere in the corpus", not any(
        f.endswith((".db", ".db-wal", ".db-shm", ".jsonl")) for f in new))


def t_db_mode_unchanged():
    """brief --db prints exactly what 6.2.1 printed."""
    legacy = os.environ.get("MEMORYKIT_LEGACY621", "")
    if not legacy:
        try:
            src = subprocess.run(["git", "-C", HERE, "show", "a551239:memorykit.py"],
                                 capture_output=True, text=True, check=True).stdout
            legacy = os.path.join(tempfile.mkdtemp(prefix="mk621leg-"), "memorykit.py")
            wr(legacy, src)
        except (subprocess.CalledProcessError, FileNotFoundError):
            print("SKIP  brief --db vs 6.2.1 (set MEMORYKIT_LEGACY621)")
            return
    d = tempfile.mkdtemp(prefix="mk622-db-")
    db = os.path.join(d, "m.db")
    run("--db", db, "init")
    for t in ("Sienna moved to Lisbon in March 2026.",
              "we agreed the Atlas budget belongs to Priya",
              "the shed roof needs fixing before winter"):
        run("--db", db, "capture", "--speaker", "user", "--source", "dana",
            "--session", "s1", "--text", t)
    same = True
    for args in (("--query", "Lisbon"), ("--query", "zzqnonexistent"),
                 ("--query", "shed roof", "--chars", "60"), ("--query", "Atlas", "--limit", "1")):
        new = run("--db", db, "brief", *args, cwd=d)
        old = run("--db", db, "brief", *args, cwd=d, script=legacy)
        if new != old:
            same = False
            print(f"   diff {args}: new={new!r} old={old!r}")
    check(f"brief --db output and exit codes identical to 6.2.1 [{MODE}]", same)
    rc, out, _ = run("--db", db, "brief", "--query", "Lisbon", "--json", cwd=d)
    j = json.loads(out) if out.strip().startswith("{") else {}
    check("brief --db --json: corpus db, exit 0, hits with ref/text/id",
          rc == 0 and j.get("corpus") == "db" and j["hits"] and
          {"ref", "text", "id"} <= set(j["hits"][0]), out)
    rc, _, err = run("--db", os.path.join(d, "missing.db"), "brief", "--query", "x")
    check("brief --db missing store -> rc 2 (as 6.2.1)", rc == 2, err)


def t_coverage_wording():
    d = corpus()
    rc, out, _ = run("coverage", d, cwd=d)
    check("coverage PATHS text says files and units, never rows",
          rc == 0 and out.startswith("3 files, ") and "3 units (1 per file)" in out
          and " rows" not in out, out.strip())
    rc, out, _ = run("coverage", d, "--query", "Lisbon", cwd=d)
    check("coverage PATHS --query lines count files, not rows",
          rc == 0 and "case-insensitive in 2 files" in out
          and "(2 mentions in 2 files)" in out and " rows" not in out, out.strip())
    rc, out, _ = run("coverage", d, "--json", cwd=d)
    j = json.loads(out) if rc == 0 else {}
    check("coverage PATHS --json: explicit files and units, old rows kept",
          j.get("files") == 3 and j.get("units") == 3 and j.get("unit") == "file"
          and j.get("rows") == 3, out)
    rc, out, _ = run("coverage", d, "--query", "zzqnonexistent", "--json", cwd=d)
    j = json.loads(out) if out.strip().startswith("{") else {}
    q = j.get("query", {})
    check("coverage PATHS --json --query: units/of_units added, rows/of_rows kept",
          rc == 1 and q.get("of_units") == 3 and q.get("of_rows") == 3 and q.get("units") == 0
          and q.get("unit") == "file" and "(0 of 3 files)" in q.get("message", ""), out)
    s = tempfile.mkdtemp(prefix="mk622-cov-db-")
    db = os.path.join(s, "m.db")
    run("--db", db, "init")
    for t in ("Dana moved to Lisbon in March 2026.", "the shed roof leaks"):
        run("--db", db, "capture", "--speaker", "user", "--source", "dana",
            "--session", "s1", "--text", t)
    rc, out, _ = run("--db", db, "coverage")
    check("coverage --db text says stored rows",
          rc == 0 and "2 stored rows," in out and "units" not in out, out.strip())
    rc, out, _ = run("--db", db, "coverage", "--json")
    j = json.loads(out) if rc == 0 else {}
    check("coverage --db --json: rows kept, units == rows, unit row",
          j.get("rows") == 2 and j.get("units") == 2 and j.get("unit") == "row"
          and "files" in j, out)


def t_meta():
    rc, out, _ = run("version")
    v = tuple(int(x) for x in out.strip().split(".")) if rc == 0 else ()
    check("version 6.2.2 or later", v >= (6, 2, 2), out)


def main():
    for t in (t_dir_hits, t_absent_and_unranked, t_bad_paths, t_single_file, t_chars,
              t_json, t_writes_nothing, t_db_mode_unchanged, t_coverage_wording, t_meta):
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
