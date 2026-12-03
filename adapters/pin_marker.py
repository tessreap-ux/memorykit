#!/usr/bin/env python3
"""pin_marker.py: OPTIONAL adapter. Pins every line of a file that matches a
marker regex (default '\\[PIN\\]'). Not part of memorykit core.

memorykit 6.0.0 had this built in as `--pin-pattern`; 6.1.0 moved it here,
because marking pins inside a host file is one host's convention, not a
memory feature. Core keeps `pin` / `unpin` and the pinned flag.

    python3 pin_marker.py --db memory.db --file MEMORY.md [--pattern RE]
                          [--unit line|paragraph] [--dry-run] [--memorykit PATH]

Idempotent: a line already pinned is left alone, so it is safe to run from a
host's pre-turn wrapper or from cron. For each matching unit:
  * if the file is watched (`watch-file`), the mirrored node for that line is
    pinned (`pin ID`), exactly what --pin-pattern did in 6.0.0; a line not
    mirrored yet is mirrored first;
  * otherwise the line is captured as a new pinned entry (`pin --text`),
    unless a pinned entry with the same text already exists.
--dry-run opens the store read-only and writes nothing anywhere.
The managed block is never scanned (its pin lines are memorykit's output).
Exit: 0 ok, 1 some line could not be pinned, 2 usage / setup error.
"""
import argparse
import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import sqlite3
import sys


def find_memorykit(explicit):
    """memorykit.py: --memorykit, $MEMORYKIT_PY, the repo copy beside
    adapters/, or the file the `memorykit` wrapper on PATH executes."""
    cands = [explicit, os.environ.get("MEMORYKIT_PY"),
             os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "memorykit.py")]
    w = shutil.which("memorykit")
    if w:
        try:
            m = re.search(r'(\S*memorykit\.py)', open(w, errors="replace").read())
            if m:
                cands.append(m.group(1).strip('"\''))
        except OSError:
            pass
    for c in cands:
        if c and os.path.isfile(c):
            return os.path.abspath(c)
    return None


def load(path):
    spec = importlib.util.spec_from_file_location("memorykit", path)
    mk = importlib.util.module_from_spec(spec)
    sys.modules["memorykit"] = mk
    spec.loader.exec_module(mk)
    return mk


def main(argv=None):
    ap = argparse.ArgumentParser(description="Pin every line of a file that "
                                 "matches a marker regex (optional memorykit adapter).")
    ap.add_argument("--db", required=True)
    ap.add_argument("--file", required=True)
    ap.add_argument("--pattern", default=r"\[PIN\]")
    ap.add_argument("--unit", choices=["line", "paragraph"], default=None,
                    help="default: the file's watch-file unit, else line")
    ap.add_argument("--dry-run", action="store_true", help="report only; write nothing")
    ap.add_argument("--memorykit", default="", help="path to memorykit.py")
    a = ap.parse_args(argv)

    try:
        pat = re.compile(a.pattern)
    except re.error as e:
        print(f"pin_marker: ERROR: bad --pattern: {e}", file=sys.stderr)
        return 2
    mkpath = find_memorykit(a.memorykit)
    if not mkpath:
        print("pin_marker: ERROR: memorykit.py not found (give --memorykit PATH)",
              file=sys.stderr)
        return 2
    mk = load(mkpath)
    db_path = os.path.abspath(a.db)
    if not os.path.exists(db_path):
        print(f"pin_marker: ERROR: no database at {db_path}", file=sys.stderr)
        return 2
    path = mk._abs(a.file)
    try:
        with open(os.path.realpath(path), "rb") as fh:
            data = fh.read()
    except FileNotFoundError:
        print(f"pin_marker: {path} missing; nothing to do")
        return 0

    if a.dry_run:
        db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
    else:
        db = mk.connect(db_path)
    try:
        row = db.execute("SELECT value FROM memorykit_state WHERE key='v6_watch'").fetchone()
        watches = json.loads(row[0]) if row and row[0] else {}
        if not isinstance(watches, dict):
            watches = {}
    except sqlite3.OperationalError:
        watches = {}
    wcfg = watches.get(path)
    unit = a.unit or (wcfg or {}).get("unit") or "line"
    units = mk.file_units(data, unit)
    hits = [(h, t) for h, t in units.items() if pat.search(t)]

    def lookup():
        items = {}
        for h, _ in hits:
            r = db.execute("SELECT id, pinned, superseded_by FROM memory_item WHERE id=?",
                           (mk.mirror_id(path, h),)).fetchone()
            if r:
                items[h] = (r["id"], r["pinned"], r["superseded_by"])
        pinned_text = {}
        for r in db.execute("SELECT id, content FROM memory_item WHERE pinned=1 AND "
                            "status != 'rejected' AND superseded_by IS NULL"):
            pinned_text.setdefault(mk._flat(r["content"]), r["id"])
        return items, pinned_text

    if wcfg is not None and not a.dry_run and hits:
        # mirror first, so the line's own node is the one pinned (as in 6.0.0)
        items, _ = lookup()
        if any(h not in items for h, _ in hits):
            db.close()
            with mk.writer_lock(db_path):
                mk.ingest_file(db_path, path, wcfg)
            db = mk.connect(db_path)
    items, pinned_text = lookup()
    db.close()

    n_new = n_have = n_fail = 0
    for h, t in hits:
        it = items.get(h)
        if it and it[1]:
            n_have += 1
            continue
        if it and it[2]:
            print(f"pin_marker: skip {mk.short(it[0])}: superseded by "
                  f"{mk.short(it[2])} (pin the correction instead): {t[:80]}",
                  file=sys.stderr)
            n_fail += 1
            continue
        if not it and mk._flat(t) in pinned_text:
            n_have += 1
            continue
        if a.dry_run:
            print(f"would pin {'node ' + mk.short(it[0]) if it else '(new entry)'}: {t[:100]}")
            n_new += 1
            continue
        out = io.StringIO()
        with mk.writer_lock(db_path), contextlib.redirect_stdout(out):
            if it:
                rc = mk.cmd_pin(argparse.Namespace(db=db_path, id=it[0], text="", list=False,
                                                   speaker="agent", source=""))
            else:
                rc = mk.cmd_pin(argparse.Namespace(
                    db=db_path, id="", text=t, list=False, speaker="agent",
                    source="pin_marker:" + os.path.basename(path)))
        if rc:
            n_fail += 1
            print(f"pin_marker: could not pin: {t[:80]}", file=sys.stderr)
        else:
            n_new += 1
            pinned_text[mk._flat(t)] = "x"  # a duplicate line in the file pins once
            print(out.getvalue().strip() + f": {t[:100]}")
    verb = "would pin" if a.dry_run else "pinned"
    print(f"pin_marker: matched={len(hits)} {verb}={n_new} already={n_have} "
          f"failed={n_fail}" + (" (dry run, nothing written)" if a.dry_run else ""))
    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())
