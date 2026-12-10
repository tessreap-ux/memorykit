#!/usr/bin/env python3
"""memorykit 6.1.0: the two fixes from Miso's week report (2026-12-04).

1. capture-doc / capture_doc(): a doc's versions as a snapshot plus unified
   diffs, restorable byte for byte from the DB or from the log alone, with the
   doc's lines mirrored so recall finds them (even after a later version
   removed them).
2. Upkeep that runs inside capture / post-turn is reported: return value,
   --json, one stderr line, an upkeep_inline log record (ignored by reindex),
   and `upkeep` / `health`. Tail and repair findings carry ids.

    python3 test_v61_miso.py                          # keyword mode
    MEMORYKIT_TEST_VECTOR=1 python3 test_v61_miso.py  # with the embedder

Prints one PASS/FAIL line per check.
"""
import glob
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
RESULTS = []
VECTOR = os.environ.get("MEMORYKIT_TEST_VECTOR") == "1"


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""),
          flush=True)


def env(**kw):
    e = dict(os.environ)
    for k in ("MEMORYKIT_MD_DIR", "MEMORYKIT_TAIL_CHECK", "MEMORYKIT_EXPECTED_INTERVAL",
              "MEMORYKIT_AUTO", "MEMORYKIT_SETTLE_TURNS", "MEMORYKIT_DOC_SNAPSHOT_EVERY"):
        e.pop(k, None)
    if not VECTOR:
        e["MEMORYKIT_NO_EMBED"] = "1"
    e["MEMORYKIT_REPAIR_EVERY"] = "0"
    e.update({k: str(v) for k, v in kw.items()})
    return e


def run(db, *args, stdin=None, binary=False, **kw):
    p = subprocess.run([sys.executable, MK, "--db", db, *args],
                       input=stdin, capture_output=True, text=not binary, env=env(**kw))
    return p.returncode, p.stdout, p.stderr


def py(code, *argv, **kw):
    """Run a snippet with `mk` imported; returns (rc, last stdout line as JSON, stderr)."""
    pre = ("import sys, json, os; sys.path.insert(0, %r); import memorykit as mk\n" % HERE)
    p = subprocess.run([sys.executable, "-c", pre + code, *argv], capture_output=True,
                       text=True, env=env(**kw))
    last = p.stdout.strip().splitlines()[-1] if p.stdout.strip() else "null"
    try:
        return p.returncode, json.loads(last), p.stderr
    except ValueError:
        return p.returncode, None, p.stdout + p.stderr


def fresh(tag="mk"):
    d = tempfile.mkdtemp(prefix=f"mk61-{tag}-")
    db = os.path.join(d, "m.db")
    rc, _, err = run(db, "init")
    assert rc == 0, err
    return d, db


def logrecs(db):
    out = []
    for f in sorted(glob.glob(os.path.join(os.path.dirname(db), "memory-log", "*.md"))):
        for ln in open(f, encoding="utf-8"):
            m = re.search(r"<!-- mk:(\{.*\}) -->\s*$", ln)
            if m:
                out.append(json.loads(m.group(1)))
    return out


def health(db):
    rc, out, err = run(db, "health", "--pretty")
    return rc, json.loads(out)


def restore_bytes(db, name, *extra, **kw):
    out = os.path.join(tempfile.mkdtemp(prefix="mk61-r-"), "doc.out")
    rc, _, err = run(db, "doc-restore", "--name", name, "--out", out, *extra, **kw)
    if rc != 0:
        return None, err
    with open(out, "rb") as fh:
        return fh.read(), err


def cap_doc(db, name, text, *extra, **kw):
    f = os.path.join(tempfile.mkdtemp(prefix="mk61-in-"), "in.txt")
    with open(f, "wb") as fh:
        fh.write(text.encode("utf-8"))
    rc, out, err = run(db, "capture-doc", "--name", name, "--file", f, "--json", *extra, **kw)
    return rc, (json.loads(out) if rc == 0 else None), err


# ------------------------------------------------- random docs

ALPH = ["alpha", "beta", "gamma", "Straße", "naïve", "日本語", "emoji 🎉", "ünïcödé",
        "tab\there", "@@ -1,2 +1,2 @@", "--- not a header", "+++ nor this",
        "\\ No newline at end of file", " leading space", "trailing space ",
        "carriage\r", "line sep\u2028inside", "zero\u200bwidth", "x", ""]


def rand_line(rng):
    k = rng.random()
    if k < 0.15:
        return ""
    if k < 0.3:
        return rng.choice(ALPH)
    return " ".join(rng.choice(ALPH) for _ in range(rng.randint(1, 6)))


def rand_doc(rng, n):
    return [rand_line(rng) for _ in range(n)]


def mutate(rng, lines):
    lines = list(lines)
    for _ in range(rng.randint(1, 4)):
        op = rng.random()
        if op < 0.35 and lines:
            lines[rng.randrange(len(lines))] = rand_line(rng)
        elif op < 0.6:
            lines.insert(rng.randint(0, len(lines)), rand_line(rng))
        elif op < 0.8 and lines:
            del lines[rng.randrange(len(lines))]
        else:
            i = rng.randint(0, len(lines))
            lines[i:i] = rand_doc(rng, rng.randint(1, 5))
    return lines


def join(rng, lines):
    sep = "\r\n" if rng.random() < 0.2 else "\n"
    t = sep.join(lines)
    return t + sep if rng.random() < 0.5 else t  # trailing newline, or none


# ------------------------------------------------- 1. first / diff / no-op

def t_basic():
    d, db = fresh("basic")
    v1 = ("# Plan\n\nThe launch checklist has twelve items.\nOwner: Miso\n"
          + "".join(f"Step {i}: a stable line of the plan that does not change.\n"
                    for i in range(1, 25)))
    rc, r1, err = cap_doc(db, "plan", v1, "--speaker", "agent", "--source", "miso",
                          "--session", "s1")
    check("capture-doc: first capture stores a full snapshot (v1)",
          rc == 0 and r1["kind"] == "snapshot" and r1["version"] == 1, f"{r1} {err[-200:]}")
    v2 = v1.replace("twelve", "thirteen") + "Review on Friday with the whole team.\n"
    rc, r2, err = cap_doc(db, "plan", v2, "--speaker", "agent", "--source", "miso")
    c = sqlite3.connect(db)
    row = c.execute("SELECT content FROM memory_item WHERE id=?", (r2["id"],)).fetchone()
    c.close()
    body = row[0].split("\n", 1)[1] if row else ""
    check("capture-doc: second capture stores a unified diff against v1",
          rc == 0 and r2["kind"] == "diff" and r2["version"] == 2 and "@@ -" in body
          and "-The launch checklist has twelve items." in body
          and "+The launch checklist has thirteen items." in body, body[:200])
    rc, r3, err = cap_doc(db, "plan", v2)
    c = sqlite3.connect(db)
    n = c.execute("SELECT COUNT(*) FROM memory_item WHERE project='doc'").fetchone()[0]
    c.close()
    check("capture-doc: identical text is a no-op returning the existing id",
          rc == 0 and r3["noop"] and r3["id"] == r2["id"] and n == 2, f"{r3} rows={n}")
    rc, out, _ = run(db, "capture-doc", "--name", "plan", stdin=v2 + "Added by stdin.\n")
    check("capture-doc: text from stdin works (v3)", rc == 0 and " v3 " in out, out)
    rc, out, _ = run(db, "doc-list", "--json")
    lst = json.loads(out) if rc == 0 else []
    check("doc-list: one doc, 3 versions, 1 snapshot",
          len(lst) == 1 and lst[0]["versions"] == 3 and lst[0]["snapshots"] == 1, out)
    rc, _, err = run(db, "capture-doc", "--name", "plan", "--speaker", "agent",
                     "--provenance", "user-said", stdin="forged\n")
    check("capture-doc: provenance firewall (agent cannot claim user-said)",
          rc == 2 and "REFUSED" in err, err)
    b, _ = restore_bytes(db, "plan", "--version", "1")
    b2, _ = restore_bytes(db, "plan", "--at", r2["id"][:10])
    check("doc-restore: --version and --at (id prefix) give the exact bytes",
          b == v1.encode() and b2 == v2.encode())
    rc, out, _ = run(db, "search", "--query", "launch checklist thirteen items", "--limit", "5")
    check("search: doc content is recalled through mirrored lines, version rows stay out",
          "thirteen" in out and "kind=snapshot" not in out and "@@" not in out, out[:300])
    rc, h = health(db)
    check("health: clean after capture-doc (versions logged, no drift)",
          rc == 0 and h["in_db_not_in_log"] == 0 and h["doc_versions"] == 3,
          json.dumps({k: h.get(k) for k in ("problems", "in_db_not_in_log",
                                            "doc_versions")}))


# ------------------------------------------------- 2. byte-exact over 30 versions

def t_exact30():
    d, db = fresh("exact")
    rng = random.Random(6100)
    lines = rand_doc(rng, 25)
    texts = []
    for k in range(30):
        if k:
            lines = mutate(rng, lines)
        t = join(rng, lines)
        if k == 17:
            t = ""  # an empty version
        if texts and t == texts[-1]:
            t += "\n"
        texts.append(t)
    code = ("texts = json.load(open(sys.argv[2], encoding='utf-8'))\n"
            "out = []\n"
            "for t in texts:\n"
            "    r = mk.capture_doc(sys.argv[1], 'rand', t, speaker='agent', source='t')\n"
            "    out.append([r['id'], r['version'], r['kind']])\n"
            "print(json.dumps(out))\n")
    tf = os.path.join(d, "texts.json")
    with open(tf, "w", encoding="utf-8") as fh:
        json.dump(texts, fh, ensure_ascii=False)
    rc, res, err = py(code, db, tf)
    ok = rc == 0 and res and [v for _, v, _ in res] == list(range(1, 31))
    check("capture_doc API: 30 random versions stored as v1..v30", ok, err[-300:])
    if not ok:
        return
    kinds = [k for _, _, k in res]
    feat = {"crlf": any("\r\n" in t for t in texts),
            "no_trailing_nl": any(t and not t.endswith("\n") for t in texts),
            "trailing_nl": any(t.endswith("\n") for t in texts),
            "empty_lines": any("\n\n" in t or "\r\n\r\n" in t for t in texts),
            "unicode": any(any(ord(ch) > 127 for ch in t) for t in texts),
            "empty_doc": "" in texts}
    check("random versions cover CRLF, empty lines, unicode, trailing newline and none, "
          "an empty doc", all(feat.values()), json.dumps(feat))
    bad = []
    for v in range(1, 31):
        b, err = restore_bytes(db, "rand", "--version", str(v))
        if b != texts[v - 1].encode("utf-8"):
            bad.append(v)
    check(f"doc-restore: all 30 versions byte-exact ({kinds.count('diff')} diffs, "
          f"{kinds.count('snapshot')} snapshots)", not bad, f"bad={bad}")
    b, _ = restore_bytes(db, "rand")
    check("doc-restore: default is the newest version", b == texts[-1].encode("utf-8"))
    # the stdout path is byte-exact too
    rc, out, _ = run(db, "doc-restore", "--name", "rand", "--version", "7", binary=True)
    check("doc-restore: stdout output is byte-exact", rc == 0 and out == texts[6].encode())

    # 3. restore after reindex from the log alone
    log = os.path.join(d, "memory-log")
    d2 = tempfile.mkdtemp(prefix="mk61-reidx-")
    db2 = os.path.join(d2, "r.db")
    rc, out, err = run(db2, "reindex", "--md-dir", log)
    c1, c2 = sqlite3.connect(db), sqlite3.connect(db2)
    q = "SELECT id, content, metadata FROM memory_item WHERE project='doc' ORDER BY id"
    a1 = [(i, c, json.loads(m)["doc"]) for i, c, m in c1.execute(q)]
    a2 = [(i, c, json.loads(m)["doc"]) for i, c, m in c2.execute(q)]
    m1 = c1.execute("SELECT path, hash, item_id, present FROM memory_mirror "
                    "ORDER BY path, hash").fetchall()
    m2 = c2.execute("SELECT path, hash, item_id, present FROM memory_mirror "
                    "ORDER BY path, hash").fetchall()
    c1.close()
    c2.close()
    check("reindex: doc version rows and mirrored lines rebuilt identically from the log",
          rc == 0 and a1 == a2 and len(a1) == 30 and m1 == m2,
          f"rc={rc} rows {len(a1)}/{len(a2)} mirror {len(m1)}/{len(m2)} {err[-200:]}")
    bad = []
    for v in range(1, 31):
        b, _ = restore_bytes(db2, "rand", "--version", str(v))
        if b != texts[v - 1].encode("utf-8"):
            bad.append(v)
    check("doc-restore after reindex from the log: all 30 versions byte-exact",
          not bad, f"bad={bad}")
    bad = []
    nodb = os.path.join(d2, "absent.db")
    for v in range(1, 31):
        b, _ = restore_bytes(nodb, "rand", "--version", str(v), "--from-log",
                             "--md-dir", log)
        if b != texts[v - 1].encode("utf-8"):
            bad.append(v)
    check("doc-restore --from-log with no DB at all: all 30 versions byte-exact",
          not bad and not os.path.exists(nodb), f"bad={bad}")


# ------------------------------------------------- 4. snapshot cadence

def t_cadence():
    d, db = fresh("cad")
    base = [f"line {i} of the cadence document, steady text" for i in range(40)]
    kinds = []
    for k in range(12):
        base[k] = base[k] + " edited"
        rc, r, err = cap_doc(db, "cad5", "\n".join(base) + "\n", "--snapshot-every", "5")
        kinds.append(r["kind"] if r else "ERR")
    snaps = [i + 1 for i, k in enumerate(kinds) if k == "snapshot"]
    check("cadence: --snapshot-every 5 snapshots at v1, v6, v11, diffs between",
          snaps == [1, 6, 11], f"{kinds}")
    code = ("base = [f'row {i} of a long and stable document body' for i in range(60)]\n"
            "kinds = []\n"
            "for k in range(22):\n"
            "    base[k] += ' changed'\n"
            "    kinds.append(mk.capture_doc(sys.argv[1], 'cad20', '\\n'.join(base))['kind'])\n"
            "print(json.dumps(kinds))\n")
    rc, kinds, err = py(code, db)
    snaps = [i + 1 for i, k in enumerate(kinds or []) if k == "snapshot"]
    check("cadence: default 20 snapshots at v1 and v21", snaps == [1, 21], f"{kinds} {err[-200:]}")
    rc, kinds, err = py("print(json.dumps([mk.capture_doc(sys.argv[1], 'cad20', 'x\\n')['kind']]))",
                        db, MEMORYKIT_DOC_SNAPSHOT_EVERY=3)
    check("cadence: env MEMORYKIT_DOC_SNAPSHOT_EVERY is honored", kinds == ["snapshot"],
          f"{kinds} {err[-200:]}")
    long = "\n".join(f"paragraph {i}: " + "words " * 12 for i in range(30)) + "\n"
    rc, r1, _ = cap_doc(db, "swap", long)
    rc, r2, _ = cap_doc(db, "swap", "completely different short text\n")
    rc, r3, _ = cap_doc(db, "swap", "completely different short text\nplus one line\n")
    check("cadence: a diff larger than the text is stored as a snapshot instead",
          r1["kind"] == "snapshot" and r2["kind"] == "snapshot",
          f"{r1['kind']} {r2['kind']} {r3['kind']}")
    b, _ = restore_bytes(db, "swap", "--version", "1")
    check("cadence: restore across snapshots stays exact", b == long.encode())


# ------------------------------------------------- 5. recall of a removed line

def t_recall_removed():
    d, db = fresh("recall")
    v1 = ("Project notes\n"
          "The zephyr quartz protocol needs nine brass keys to open the vault.\n"
          "Lunch is at noon on Tuesdays for the whole crew.\n")
    v2 = "Project notes\nLunch is at noon on Tuesdays for the whole crew.\n"
    cap_doc(db, "notes", v1)
    rc, r2, _ = cap_doc(db, "notes", v2)
    rc, out, _ = run(db, "search", "--query", "zephyr quartz protocol brass keys")
    c = sqlite3.connect(db)
    pres = c.execute("SELECT m.present FROM memory_mirror m JOIN memory_item i ON "
                     "i.id = m.item_id WHERE m.path='doc:notes' AND i.content LIKE "
                     "'%zephyr quartz%'").fetchall()
    c.close()
    check("recall: a line removed in v2 is still found by search",
          "zephyr quartz protocol" in out, out[:300])
    check("recall: the removed line's node is kept, flagged present=0",
          pres == [(0,)], f"{pres} removed={r2['mirror'].get('trimmed')}")
    rc, out, _ = run(db, "pre-turn", "--query", "zephyr quartz vault keys", "--no-tail")
    check("recall: pre-turn finds the removed doc line too", "zephyr" in out, out[:300])


# ------------------------------------------------- 6. concurrency

def t_concurrency():
    d, db = fresh("conc")
    code = (
        "import threading\n"
        "db = sys.argv[1]\n"
        "res, errs = [], []\n"
        "go = threading.Event()\n"
        "def w(tag):\n"
        "    go.wait()\n"
        "    for k in range(15):\n"
        "        t = f'shared doc\\nwritten by {tag} step {k}\\n' + 'body line\\n' * (k + 1)\n"
        "        try:\n"
        "            r = mk.capture_doc(db, 'shared', t, speaker='agent', source=tag)\n"
        "            res.append([r['id'], r['version'], t])\n"
        "        except Exception as e:\n"
        "            errs.append(repr(e))\n"
        "ts = [threading.Thread(target=w, args=(x,)) for x in ('A', 'B')]\n"
        "[t.start() for t in ts]; go.set(); [t.join(300) for t in ts]\n"
        "print(json.dumps({'res': res, 'errs': errs}))\n")
    rc, out, err = py(code, db)
    res = (out or {}).get("res", [])
    vers = sorted(v for _, v, _ in res)
    check("concurrent capture_doc, 2 threads x 15: no lost versions (v1..v30), no errors",
          rc == 0 and not out["errs"] and vers == list(range(1, 31)),
          f"{len(res)} {out and out['errs'][:2]} {err[-300:]}")
    bad = [v for i, v, t in res
           if restore_bytes(db, "shared", "--version", str(v))[0] != t.encode()]
    check("concurrent threads: every version restores to the exact text its call stored",
          res and not bad, f"bad={bad}")
    # two processes
    d, db = fresh("conc2")
    pcode = (
        "db, tag = sys.argv[1], sys.argv[2]\n"
        "out = []\n"
        "for k in range(15):\n"
        "    t = f'proc doc\\nfrom {tag} edit {k}\\n' + ('x' * k) + '\\nend'\n"
        "    r = mk.capture_doc(db, 'proc', t, speaker='agent', source=tag)\n"
        "    out.append([r['id'], r['version'], t])\n"
        "print(json.dumps(out))\n")
    pre = ("import sys, json, os; sys.path.insert(0, %r); import memorykit as mk\n" % HERE)
    ps = [subprocess.Popen([sys.executable, "-c", pre + pcode, db, tag],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                           env=env()) for tag in ("P1", "P2")]
    outs = [p.communicate(timeout=600) for p in ps]
    res = []
    for o, e in outs:
        try:
            res += json.loads(o.strip().splitlines()[-1])
        except (ValueError, IndexError):
            pass
    vers = sorted(v for _, v, _ in res)
    check("concurrent capture_doc, 2 processes x 15: no lost versions (v1..v30)",
          all(p.returncode == 0 for p in ps) and vers == list(range(1, 31)),
          f"{vers[:5]}.. n={len(res)} {outs[0][1][-200:]} {outs[1][1][-200:]}")
    bad = [v for i, v, t in res
           if restore_bytes(db, "proc", "--version", str(v))[0] != t.encode()]
    check("concurrent processes: every version restores exactly", res and not bad,
          f"bad={bad}")
    rc, h = health(db)
    check("concurrent processes: health clean, every version in the log",
          rc == 0 and h["in_db_not_in_log"] == 0 and h["in_log_not_in_db"] == 0,
          json.dumps(h.get("problems")))


# ------------------------------------------------- 7-8. inline upkeep

DECISIONS = [
    "Decision: the lighthouse booth must open before noon on Saturday.",
    "We agreed that refunds always go back to the original wallet.",
    "Rule: nobody posts a price card without a working checkout link.",
    "Going forward the treasurer must publish receipts every Sunday evening.",
    "Boundary: commissioned pieces are never resold, portfolio use only.",
    "From now on new members must read the charter before any vote.",
    "Standing order: low power grants are logged separately from sales.",
    "We must not merge two ledgers that disagree until both are audited.",
]


def t_inline_upkeep():
    d, db = fresh("inline")
    code = (
        "db = sys.argv[1]\n"
        "seen = []\n"
        "for k, t in enumerate(json.loads(sys.argv[2])):\n"
        "    ids = mk.post_turn(db, [{'speaker': 'user', 'source': 'u', 'session': 's',\n"
        "                             'turn': str(k), 'text': t}])\n"
        "    seen.append({'ids': list(ids), 'is_list': isinstance(ids, list),\n"
        "                 'upkeep': ids.upkeep})\n"
        "print(json.dumps(seen))\n")
    rc, seen, err = py(code, db, json.dumps(DECISIONS), MEMORYKIT_SETTLE_TURNS=2)
    ok = rc == 0 and seen
    hit = [s for s in (seen or []) if s["upkeep"] and s["upkeep"]["distilled"]]
    changed = [s for s in (seen or []) if s["upkeep"] and any(
        s["upkeep"][k] for k in ("distilled", "wiped", "quarantined", "merged"))]
    check("post_turn return: still a list of ids, with .upkeep on every call",
          ok and all(s["is_list"] and s["upkeep"] is not None for s in seen), err[-300:])
    check("post_turn return: an inline slice that distilled reports counts and ids",
          hit and all(len(h["upkeep"]["ids"]["distilled"]) == h["upkeep"]["distilled"]
                      and len(h["upkeep"]["ids"]["wiped"]) == h["upkeep"]["wiped"]
                      and h["upkeep"]["wiped"] >= 1 for h in hit),
          json.dumps(hit[:1])[:300])
    inl = [r for r in logrecs(db) if r.get("op") == "upkeep_inline"]
    dist_ret = sorted(i for h in hit for i in h["upkeep"]["ids"]["distilled"])
    wiped_ret = sorted(i for h in hit for i in h["upkeep"]["ids"]["wiped"])
    dist_log = sorted(i for r in inl for i in r["ids"]["distilled"])
    wiped_log = sorted(i for r in inl for i in r["ids"]["wiped"])
    check("upkeep_inline log record: one per slice that changed something, same ids "
          "as the return value", inl and len(inl) == len(changed) and dist_log == dist_ret
          and wiped_log == wiped_ret and all(r["trigger"] == "post-turn" for r in inl),
          f"records={len(inl)} changed={len(changed)}")
    c = sqlite3.connect(db)
    live = {r[0]: r[1] for r in c.execute("SELECT id, status FROM memory_item")}
    c.close()
    check("upkeep_inline ids are real: distilled ids live, wiped ids tombstoned",
          dist_ret and all(live.get(i) == "confirmed" for i in dist_ret)
          and all(live.get(i) == "rejected" for i in wiped_ret))
    check("stderr: one line per inline slice that changed something, naming the ids",
          err.count("upkeep inside post-turn") == len(changed) and dist_ret
          and dist_ret[0][:10] in err,
          err[-300:])
    rc, out, _ = run(db, "upkeep", "--no-repair")
    u = json.loads(out.strip().splitlines()[-1]) if rc == 0 else {}
    li = u.get("last_inline") or {}
    check("upkeep: shows last_inline, so a later 0 is explained",
          rc == 0 and li.get("trigger") == "post-turn" and "distilled" in li
          and "ids" in li and "ids" in u, json.dumps(u)[:300])
    rc, h = health(db)
    hi = h.get("upkeep_inline_last") or {}
    last_hit = [s for s in seen if s["upkeep"]][-1]["upkeep"]
    check("health: upkeep_inline_last is the last inline slice (counts and ids)",
          hi.get("trigger") == "post-turn" and hi.get("distilled") == last_hit["distilled"]
          and hi.get("ids", {}).get("distilled") == last_hit["ids"]["distilled"],
          json.dumps(hi)[:300])
    # CLI capture --json and the Python capture()
    d2, db2 = fresh("inline2")
    outs = []
    for k, t in enumerate(DECISIONS):
        rc, out, err = run(db2, "capture", "--speaker", "user", "--source", "u",
                           "--text", t, "--json", MEMORYKIT_SETTLE_TURNS=2)
        outs.append((rc, out, err))
    js = [json.loads(o.strip().splitlines()[-1]) for rc, o, _ in outs if rc == 0]
    hits = [j for j in js if j["upkeep"] and j["upkeep"]["distilled"]]
    errs = "".join(e for _, _, e in outs)
    check("capture --json: every call reports its inline slice; a distill names its ids",
          len(js) == len(DECISIONS) and all("upkeep" in j and "id" in j for j in js)
          and hits and all(j["upkeep"]["ids"]["distilled"] for j in hits),
          json.dumps(js[-1])[:300])
    check("capture: inline slice logged as upkeep_inline (trigger capture) + stderr line",
          any(r.get("op") == "upkeep_inline" and r.get("trigger") == "capture"
              for r in logrecs(db2)) and "upkeep inside capture" in errs)
    rc, res, err = py("r = mk.capture(sys.argv[1], 'Rule: the kiln is never left on "
                      "overnight, ever.', speaker='user', source='u')\nprint(json.dumps(r))",
                      db2, MEMORYKIT_SETTLE_TURNS=2)
    check("Python capture(): returns {id, salience, upkeep}",
          rc == 0 and res and res["id"] and "upkeep" in res
          and set(res["upkeep"] or {}) >= {"distilled", "wiped", "merged", "ids"},
          str(res)[:300])
    rc, out, _ = run(db2, "post-turn", "--speaker", "user", "--text",
                     "Plain chat turn about the weather today.", "--json")
    j = json.loads(out.strip().splitlines()[-1]) if rc == 0 else {}
    check("post-turn --json: {stored, ids, upkeep}",
          j.get("stored") == 1 and len(j.get("ids", [])) == 1 and "upkeep" in j, out[:200])

    # 8. reindex ignores upkeep_inline
    log = os.path.join(d, "memory-log")
    stripped = tempfile.mkdtemp(prefix="mk61-strip-")
    for f in glob.glob(os.path.join(log, "*.md")):
        with open(f, encoding="utf-8") as fh:
            keep = [ln for ln in fh if '"op": "upkeep_inline"' not in ln]
        with open(os.path.join(stripped, os.path.basename(f)), "w", encoding="utf-8") as fh:
            fh.writelines(keep)
    # plus a forged upkeep_inline naming a row id that exists nowhere
    with open(sorted(glob.glob(os.path.join(log, "*.md")))[-1], "a", encoding="utf-8") as fh:
        fh.write('- upkeep inside capture <!-- mk:{"op": "upkeep_inline", "at": '
                 '"2099-01-01T00:00:00+00:00", "trigger": "capture", "distilled": 1, '
                 '"wiped": 1, "quarantined": 0, "merged": 0, "ids": {"distilled": '
                 '["feedfacefeedfacefeedface"], "wiped": ["' + wiped_ret[0] + '"], '
                 '"quarantined": [], "merged": []}} -->\n')

    def dump(p):
        c = sqlite3.connect(p)
        a = sorted(c.execute("SELECT id, status, superseded_by, project, content "
                             "FROM memory_item"))
        b = sorted(c.execute("SELECT subject_id, predicate, object_id FROM memory_edge"))
        c.close()
        return a, b
    ra = os.path.join(tempfile.mkdtemp(), "a.db")
    rb = os.path.join(tempfile.mkdtemp(), "b.db")
    rc1, o1, e1 = run(ra, "reindex", "--md-dir", log)
    rc2, o2, e2 = run(rb, "reindex", "--md-dir", stripped)
    da, db_ = dump(ra), dump(rb)
    check("reindex ignores upkeep_inline: same rows/edges with or without those records "
          "(even a forged one)", rc1 == 0 and rc2 == 0 and da == db_ and da[0]
          and not any(r[0] == "feedfacefeedfacefeedface" for r in da[0]),
          f"{len(da[0])}/{len(db_[0])} {e1[-200:]}")
    orig = dump(db)
    check("reindex of the full log matches the live store (rows and statuses)",
          [r[:3] for r in da[0]] == [r[:3] for r in orig[0]],
          f"{len(da[0])} vs {len(orig[0])}")


# ------------------------------------------------- 9. ids in tail and repair findings

def t_ids():
    d, db = fresh("ids")
    base = dict(MEMORYKIT_AUTO="0")
    turn = lambda n: json.dumps({"speaker": "user", "source": "u", "session": "s",
                                 "turn": str(n), "text": f"turn {n}: heron fact {n}"}) + "\n"
    run(db, "post-turn", "--jsonl", stdin=turn(1), **base)
    run(db, "pre-turn", "--query", "heron", **base)
    # a turn starts and never posts; a row lands anyway (a direct capture)
    rc, out, _ = run(db, "capture", "--speaker", "user", "--text",
                     "an orphan write from a turn that never finished", "--no-auto", **base)
    cid = re.search(r"id=(\w+)", out).group(1)
    rc, _, err = run(db, "pre-turn", "--query", "heron", **base)
    rc, out, _ = run(db, "tail", **base)
    t = json.loads(out)
    unf = [f for f in t["unacked"] if f.get("what") == "unfinished_turn"]
    check("tail: unfinished_turn names the rows written since the last receipt",
          unf and any(i.startswith(cid) for i in unf[0].get("ids", []))
          and unf[0].get("last_post_ids"), json.dumps(unf)[:300])
    check("tail: stderr line names the ids", "ids=" in err and cid[:10] in err, err[-200:])
    rec = [r for r in logrecs(db) if r.get("op") == "tail_drift"]
    check("tail_drift log record carries ids",
          rec and any(i.startswith(cid) for i in rec[-1].get("ids", [])))
    check("tail: turns_watched lists ids, not only counts",
          all("ids" in w for w in t["turns_watched"]) and any(w["ids"] for w in t["turns_watched"]))
    rc, h = health(db)
    note = " ".join(h.get("notes", []))
    check("health: the tail note names the ids", cid[:10] in note, note[:300])
    # tail_miss: a row vanishes between turns
    rc, out, _ = run(db, "post-turn", "--jsonl", stdin=turn(2), **base)
    c = sqlite3.connect(db)
    gone = c.execute("SELECT id FROM memory_item WHERE content LIKE '%heron fact 2%'"
                     ).fetchone()[0]
    c.execute("DELETE FROM memory_item WHERE id=?", (gone,))
    c.commit()
    c.close()
    run(db, "pre-turn", "--query", "heron", **base)
    rc, out, _ = run(db, "tail", "--ack", **base)
    t = json.loads(out)
    check("tail: a missing row is named by id; tail_ack record lists the acked ids",
          any(f.get("id") == gone for f in t.get("acked", []))
          and any(gone in (r.get("ids") or []) for r in logrecs(db)
                  if r.get("op") == "tail_ack"))
    # repair: drift named by id, doc version restored, skip lines carry ids
    d2, db2 = fresh("repair")
    v1 = "repair doc first line here\nsecond line of the repair doc\n"
    rc, r1, _ = cap_doc(db2, "rd", v1)
    rc, r2, _ = cap_doc(db2, "rd", v1 + "third line added later on\n")
    rc, out, _ = run(db2, "capture", "--speaker", "user", "--text",
                     "a captured row that will go missing from the DB", "--no-auto", **base)
    lost = re.search(r"id=(\w+)", out).group(1)
    c = sqlite3.connect(db2)
    lost = c.execute("SELECT id FROM memory_item WHERE id LIKE ?", (lost + "%",)).fetchone()[0]
    c.execute("DELETE FROM memory_item WHERE id IN (?, ?)", (r2["id"], lost))
    c.commit()
    c.close()
    with open(sorted(glob.glob(os.path.join(d2, "memory-log", "*.md")))[-1], "a",
              encoding="utf-8") as fh:
        fh.write('- relate <!-- mk:{"op": "relate", "a": "' + lost + '", "b": '
                 '"0badc0de0badc0de0badc0de", "predicate": "derived_from", "weight": 1.0, '
                 '"at": "2099-01-01T00:00:00+00:00"} -->\n')
    rc, out, _ = run(db2, "repair", **base)
    check("repair dry run: names the missing doc version and capture by id",
          r2["id"] in out and lost in out, out[:300])
    rc, out, err = run(db2, "repair", "--apply", **base)
    check("repair --apply: restores the doc version (named) and the capture",
          rc == 0 and f"restored {r2['id']}" in out and f"restored {lost}" in out, out[-300:])
    check("repair: a skipped record is named by its ids, not counted",
          "repair: skipped relate " + lost + " 0badc0de0badc0de0badc0de" in err, err[-300:])
    b, _ = restore_bytes(db2, "rd")
    check("repair: doc restores exactly after its version row was repaired",
          b == (v1 + "third line added later on\n").encode())
    # torn log line: the id still readable in it is named
    f = sorted(glob.glob(os.path.join(d2, "memory-log", "*.md")))[-1]
    with open(f, "a", encoding="utf-8") as fh:
        fh.write('- torn <!-- mk:{"op": "capture", "id": "abcdef0123456789abcdef01", '
                 '"text": "cut off mid\n')
    rc, out, err = run(os.path.join(tempfile.mkdtemp(), "t.db"), "reindex",
                       "--md-dir", os.path.dirname(f))
    check("reindex: an unparseable line is named with the id it still carries",
          "id=abcdef0123456789abcdef01" in err, err[-300:])
    rc, h = health(db2)
    check("health: unparseable_log_ids maps the line to its id",
          "abcdef0123456789abcdef01" in (h.get("unparseable_log_ids") or {}).values(),
          json.dumps(h.get("unparseable_log_ids")))


def t_meta():
    rc, out, _ = run(os.path.join(tempfile.mkdtemp(), "v.db"), "version")
    log = open(os.path.join(HERE, "CHANGELOG.md"), encoding="utf-8").read()
    sec = log.split("## 6.1.0", 1)[1].split("\n## ", 1)[0]
    ver = tuple(int(x) for x in out.strip().split(".")[:3]) if out.strip() else ()
    check("version is 6.1.0 or later and CHANGELOG 6.1.0 credits Miso's week report for both fixes",
          ver >= (6, 1, 0) and sec.count("Miso's week report") >= 2
          and "capture-doc" in sec and "upkeep_inline" in sec, out.strip())
    for doc in ("README.md", "INTEGRATE.md"):
        t = open(os.path.join(HERE, doc), encoding="utf-8").read()
        check(f"{doc} documents capture-doc as the hook before a doc-write tool, "
              "with the Python call", "capture-doc" in t and "capture_doc(" in t
              and "BEFORE" in t)


def main():
    t0 = time.time()
    for fn in (t_basic, t_exact30, t_cadence, t_recall_removed, t_concurrency,
               t_inline_upkeep, t_ids, t_meta):
        try:
            fn()
        except Exception as e:
            import traceback
            traceback.print_exc()
            check(f"{fn.__name__}: raised {type(e).__name__}: {e}", False)
    ok = sum(1 for _, c in RESULTS if c)
    print(f"\n{ok}/{len(RESULTS)} passed ({time.time() - t0:.0f}s, "
          f"{'vector' if VECTOR else 'keyword'} mode)")
    return 0 if ok == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
