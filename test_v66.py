#!/usr/bin/env python3
"""memorykit 6.6.0 / 6.6.1: entities, constraints, rule-over-chatter ranking, query log.

1. `entity`: names with aliases and links; recall expands a query that names
   one entity to rows naming the entities linked to it.
2. Ranking: a constraint (and a user's standing rule) outranks status chatter
   about the same topic.
3. `constraint`: a row marked as a standing rule is held like a pin, surfaced
   FIRST by search / pre-turn / brief when the query overlaps its scope, shown
   as STALE (never dropped) past its expiry, carried by supersede, rebuilt by
   reindex.
4. Query log: search and pre-turn append {at, cmd, query, ids, ...} to
   query-log.jsonl next to the DB; `query-log` reads it.
5. `coverage --query` exit codes (0 present, 1 absent, 2 no DB).

    python3 test_v66.py                          # keyword mode
    MEMORYKIT_TEST_VECTOR=1 python3 test_v66.py  # with the embedder
    MEMORYKIT_LEGACY65=/path/to/6.5.0/memorykit.py  # optional: a 6.5.0 store

Prints one PASS/FAIL line per check.
"""
import json
import os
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
MODE = "vector" if VECTOR else "keyword"


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  ({str(detail)[:600]})" if detail else ""),
          flush=True)


def env(**kw):
    e = dict(os.environ)
    for k in ("MEMORYKIT_MD_DIR", "MEMORYKIT_TAIL_CHECK", "MEMORYKIT_AUTO", "MEMORYKIT_DB",
              "MEMORYKIT_LINK", "MEMORYKIT_AUTO_SUPERSEDE", "MEMORYKIT_EXPAND",
              "MEMORYKIT_QUERY_LOG", "MEMORYKIT_TZ"):
        e.pop(k, None)
    if not VECTOR:
        e["MEMORYKIT_NO_EMBED"] = "1"
    e["MEMORYKIT_REPAIR_EVERY"] = "0"
    e["PYTHONDONTWRITEBYTECODE"] = "1"
    e.update({k: str(v) for k, v in kw.items()})
    return e


def run(*args, script=MK, **kw):
    p = subprocess.run([sys.executable, script, *args], capture_output=True, text=True,
                       env=env(**kw))
    return p.returncode, p.stdout, p.stderr


def store(script=MK):
    d = tempfile.mkdtemp(prefix="mk66-")
    db = os.path.join(d, "m.db")
    run("--db", db, "init", script=script)
    return db


def cap(db, text, speaker="agent", *extra, script=MK, **kw):
    rc, out, err = run("--db", db, "capture", "--speaker", speaker, "--text", text,
                       "--json", *extra, script=script, **kw)
    try:
        return json.loads(out.strip().splitlines()[-1])["id"]
    except Exception:
        raise AssertionError(f"capture failed rc={rc} out={out} err={err}")


def ids_of(out):
    return [ln.split()[0] for ln in out.strip().splitlines() if ln.strip() and
            not ln.startswith("(")]


RULE_USER = ("the other plant job looks fine and I want you to keep ones like that in mind "
             "but even if i got accepted it would be awkward for the company i just "
             "interviewed at so keep the qualities but take it off the list")
RULE_AGENT = ("Done. It's off your list. I'll also skip anything else on that Larkfield "
              "campus until Orvane decides on the 15th.")
CHATTER = [
    "Brindle Works sent you a new message on Indeed about the Production Operator role.",
    "Brindle Works invited you to schedule a phone interview for Production Operator Day Shift.",
    "To: hr@brindle.example Subject: Production Operator interview at Brindle Works, thanks.",
    "Brindle Works Production Operator listing, Larkfield, $21 to $25 an hour, day shift.",
    "Application submitted: Production Operator at Brindle Works in Larkfield.",
    "Orvane HR replied on Indeed: thanks for coming in, have a great holiday.",
    "Pelton Shepherd thank you email sent to Samantha after the machinist interview.",
    "Pelton Shepherd recruiter asked for a Teams call on Wednesday at 3 PM.",
    "The shed roof needs fixing before the winter rains start.",
    "Dana booked the Lisbon flat with the balcony for the March trip.",
]
Q_SEARCH = "Brindle Works Production Operator Larkfield"
Q_PRE = "apply to Brindle Works Production Operator day shift Larkfield"
Q_OTHER = "Pelton Shepherd thank you email"


def seed(db):
    for t in CHATTER:
        cap(db, t)
    u = cap(db, RULE_USER, "user")
    a = cap(db, RULE_AGENT, "agent")
    for args in (["entity", "add", "Larkfield Plant campus", "--kind", "site",
                  "--alias", "Larkfield campus", "--alias", "Plant campus"],
                 ["entity", "add", "B&W Works", "--alias", "Brindle Works", "--kind", "employer",
                  "--link", "4400 Quarry Rd", "--link", "Larkfield Plant campus"],
                 ["entity", "add", "4400 Quarry Rd", "--alias", "4400 Quarry Road",
                  "--link", "Larkfield Plant campus"],
                 ["entity", "add", "Orvane", "--kind", "employer",
                  "--link", "Larkfield Plant campus"]):
        rc, out, err = run("--db", db, *args)
        assert rc == 0, (args, out, err)
    return u, a


# ------------------------------------------------------------- 1. entities

def t_entities():
    db = store()
    seed(db)
    rc, out, _ = run("--db", db, "entity", "list", "--json")
    reg = json.loads(out)
    check(f"entity add/alias/link builds an undirected registry [{MODE}]",
          rc == 0 and "b and w works" in reg and "larkfield plant campus" in
          reg["b and w works"]["links"] and "b and w works" in reg["larkfield plant campus"]["links"],
          out)
    rc, out, _ = run("--db", db, "entity", "expand", "--query", "B & W Works opening", "--json")
    hop = json.loads(out)
    check("'&' matches with or without spaces; links expand by hop",
          hop.get("B&W Works") == 0 and hop.get("Larkfield Plant campus") == 1
          and hop.get("Orvane") == 2, out)
    rc, out, _ = run("--db", db, "entity", "expand", "--query", "Brindle Works opening", "--json")
    check("an alias matches its entity", json.loads(out).get("B&W Works") == 0, out)
    rc, out, _ = run("--db", db, "entity", "expand", "--query", "the shed roof", "--json")
    check("text naming no entity expands to nothing", json.loads(out) == {}, out)
    # expansion: a query naming B&W finds a row that names only Orvane (linked)
    rc, out, _ = run("--db", db, "search", "--query", "B&W Works", "--limit", "10")
    check("search expands across links (a row naming only a linked entity is found)",
          "Orvane HR replied" in out, out)
    rc, out, _ = run("--db", db, "entity", "unlink", "Orvane", "Larkfield Plant campus")
    rc2, out2, _ = run("--db", db, "entity", "expand", "--query", "B&W Works", "--json")
    check("entity unlink removes the link both ways", rc == 0 and "Orvane" not in json.loads(out2),
          out2)
    rc, out, err = run("--db", db, "entity", "link", "Orvane", "Orvane")
    check("an entity cannot link to itself (exit 2)", rc == 2, err)


# ------------------------------------------------------------ 2+3. constraints

def t_constraints():
    db = store()
    u, a = seed(db)
    # before marking: the rule is NOT in the top 3 for the listing query
    rc, out, _ = run("--db", db, "search", "--query", Q_SEARCH, "--limit", "5")
    before = ids_of(out)[:3]
    for eid in (u, a):
        rc, out, err = run("--db", db, "constraint", eid, "--scope", "Larkfield Plant campus",
                           "--expires", "2099-12-31", "--note", "until Orvane decides")
        assert rc == 0, (out, err)
    rc, out, _ = run("--db", db, "constraint", "--list", "--json")
    lst = json.loads(out)
    check("constraint marks rows; --list shows scope and expiry",
          len(lst) == 2 and all(x["scope"] == ["Larkfield Plant campus"] and
                                x["expires_at"].startswith("2099-12-31T23:59:59") for x in lst),
          out)
    rc, out, _ = run("--db", db, "search", "--query", Q_SEARCH, "--limit", "5")
    top = ids_of(out)[:3]
    check(f"search: a scoped constraint is in the top 3 via entity link [{MODE}]",
          u[:10] in top or a[:10] in top, f"before={before} after={top} out={out}")
    first = out.strip().splitlines()[0]
    check("constraint line is first and tagged with expiry and scope",
          "[constraint until 2099-12-31; scope: " in first, first)
    rc, out, _ = run("--db", db, "pre-turn", "--query", Q_PRE, "--no-tail", "--no-attach")
    check(f"pre-turn: constraint in the top 3 [{MODE}]",
          any(x in ids_of(out)[:3] for x in (u[:10], a[:10])), out)
    rc, out, _ = run("--db", db, "pre-turn", "--query", Q_PRE, "--budget", "5", "--no-tail",
                     "--no-attach")
    check("pre-turn: constraints are shown even when the budget is tiny",
          u[:10] in ids_of(out) and a[:10] in ids_of(out), out)
    # (a 15-row store: past the 3 real hits, any row is filler, so look at the top 3)
    rc, out, _ = run("--db", db, "search", "--query", Q_OTHER, "--limit", "3")
    check(f"unrelated query does NOT surface the constraint [{MODE}]",
          u[:10] not in ids_of(out) and a[:10] not in ids_of(out) and "[constraint" not in out,
          out)
    rc, out, _ = run("--db", db, "search", "--query", "Orvane holiday reply", "--limit", "5")
    check("a query naming a linked entity (Orvane) surfaces the campus constraint",
          "[constraint" in out, out)
    rc, out, _ = run("--db", db, "brief", "--query", Q_SEARCH)
    check("brief shows the constraint first, tagged",
          rc == 0 and "[constraint" in out.splitlines()[0], out)
    rc, out, _ = run("--db", db, "search", "--query", "Larkfield campus parking", "--limit", "5")
    check("a plain query naming the scope entity surfaces it", "[constraint" in out, out)

    # held like a pin
    keep = cap(db, "Keeper row for the merge guard test, about nothing in particular.")
    rc, out, err = run("--db", db, "merge", "--keep", keep, "--drop", u)
    check("merge refuses to fold a constraint away (exit 2)", rc == 2 and "constraint" in err, err)
    # stale: expired constraint still shown, tagged STALE; health notes it, exit unchanged
    rc, out, err = run("--db", db, "constraint", a, "--expires", "2001-01-01")
    rc, out, _ = run("--db", db, "search", "--query", Q_SEARCH, "--limit", "5")
    check("past its expiry a constraint is still surfaced, tagged STALE",
          a[:10] in ids_of(out) and "[constraint STALE since 2001-01-01" in out, out)
    lines = out.strip().splitlines()
    check("active constraints sort ahead of stale ones",
          lines[0].startswith(u[:10]) and lines[1].startswith(a[:10]), out)
    rc, out, _ = run("--db", db, "health")
    h = json.loads(out)
    check("health counts constraints (1 active, 1 stale) and notes the stale one",
          h.get("constraints") == {"active": 1, "stale": 1} and h.get("entities") == 4
          and any("past its expiry" in n for n in h.get("notes", [])), out[:600])
    # supersede carries the constraint to the correction
    new = cap(db, "Correction: skip the Larkfield campus only until the 16th, then ask again.",
              "user")
    rc, out, err = run("--db", db, "supersede", "--old", u, "--new", new)
    rc, out, _ = run("--db", db, "constraint", "--list", "--json")
    ids = [x["id"] for x in json.loads(out)]
    check("supersede carries the constraint to the new row", new[:10] in ids and u[:10] not in ids,
          out)
    # reindex rebuilds entities and constraints from the log alone
    rc, out, err = run("--db", db, "reindex", "--force")
    rc1, o1, _ = run("--db", db, "entity", "list", "--json")
    rc2, o2, _ = run("--db", db, "constraint", "--list", "--json")
    got = sorted(x["id"] for x in json.loads(o2))
    check("reindex rebuilds the entity registry and the constraints",
          rc == 0 and len(json.loads(o1)) == 4 and got == sorted([new[:10], a[:10]]),
          f"{out[-300:]} {err[-300:]} {o2}")
    # clear
    rc, out, _ = run("--db", db, "constraint", new, "--clear")
    rc, out2, _ = run("--db", db, "constraint", "--list", "--json")
    check("constraint --clear ends it (the row stays)", new[:10] not in out2 and rc == 0, out2)
    rc, out, err = run("--db", db, "constraint", "deadbeefdeadbeef")
    check("constraint on an unknown id exits 2", rc == 2, err)
    rc, out, err = run("--db", db, "constraint", a, "--expires", "next tuesday")
    check("a bad --expires exits 2", rc == 2, err)


def t_constraint_without_entities():
    """A plain-phrase scope works with no entity registry at all."""
    db = store()
    for t in CHATTER:
        cap(db, t)
    r = cap(db, "Never book anything at the Harbor Point venue again.", "user")
    run("--db", db, "constraint", r, "--scope", "Harbor Point")
    rc, out, _ = run("--db", db, "search", "--query", "wedding venue Harbor Point Saturday",
                     "--limit", "3")
    check("plain-phrase scope: surfaced first with no entities registered",
          ids_of(out)[:1] == [r[:10]], out)
    rc, out, _ = run("--db", db, "search", "--query", "Lisbon flat balcony", "--limit", "3")
    check("plain-phrase scope: absent for a query outside it", r[:10] not in ids_of(out), out)


def t_prefer_source():
    """6.6.1: with --prefer-source, a constraint from that speaker still leads,
    tagged, ahead of the speaker's other rows (pre-turn used to spend the
    speaker's two slots first and show the constraint there untagged)."""
    db = store()
    for t in CHATTER:
        cap(db, t)
    cap(db, "Apply: Production Operator at Brindle Works, Larkfield, day shift.", "user",
        "--source", "dana")
    cap(db, "Apply: Machine Operator at Brindle Works in Larkfield, $24 an hour.", "user",
        "--source", "dana")
    r = cap(db, RULE_USER, "user", "--source", "dana")
    run("--db", db, "entity", "add", "Larkfield Plant campus", "--alias", "Larkfield campus")
    run("--db", db, "entity", "add", "Brindle Works", "--link", "Larkfield Plant campus")
    run("--db", db, "constraint", r, "--scope", "Larkfield Plant campus")
    rc, out, _ = run("--db", db, "pre-turn", "--query", Q_PRE, "--prefer-source", "dana",
                     "--no-tail", "--no-attach")
    first = out.strip().splitlines()[0] if out.strip() else ""
    check(f"pre-turn --prefer-source: the speaker's constraint leads, tagged [{MODE}]",
          first.startswith(r[:10]) and "[constraint" in first, out)
    check("pre-turn --prefer-source: the speaker's other rows still follow",
          sum(1 for ln in out.splitlines() if "@dana" in ln) >= 2, out)
    log = os.path.join(os.path.dirname(db), "query-log.jsonl")
    rec = [json.loads(x) for x in open(log)][-1]
    check("query log keeps the constraint pre-turn surfaced with --prefer-source",
          rec["cmd"] == "pre-turn" and rec.get("constraints") == [r[:10]], rec)


def t_rule_over_chatter():
    """Without any marking: a user's standing rule outranks notices that
    share the topic (tilts only, never a gate)."""
    db = store()
    for t in CHATTER:  # a store with more than three rows, so min-max has a spread
        cap(db, t)
    c1 = cap(db, "Quarry Labs sent you a new message on Indeed about the Quarry Labs technician job.")
    c2 = cap(db, "Quarry Labs invited you to schedule a phone interview, technician job.")
    rule = cap(db, "Skip the Quarry Labs technician job, take it off the list.", "user")
    rc, out, _ = run("--db", db, "search", "--query", "Quarry Labs technician job", "--limit", "3")
    check(f"user-said standing rule ranks above status chatter [{MODE}]",
          ids_of(out)[:1] == [rule[:10]], out)


# ---------------------------------------------------------------- 4. query log

def t_query_log():
    db = store()
    u, a = seed(db)
    run("--db", db, "constraint", u, "--scope", "Larkfield Plant campus")
    log = os.path.join(os.path.dirname(db), "query-log.jsonl")
    run("--db", db, "search", "--query", Q_SEARCH)
    run("--db", db, "pre-turn", "--query", Q_PRE, "--no-tail", "--no-attach")
    recs = [json.loads(x) for x in open(log)] if os.path.exists(log) else []
    check("search and pre-turn append to query-log.jsonl next to the DB",
          [r["cmd"] for r in recs] == ["search", "pre-turn"], recs)
    check("each entry has at, query, ids, constraints and entities",
          recs and all(r.get("at") and r.get("query") and r.get("ids") for r in recs)
          and u[:10] in recs[0].get("constraints", []) and "B&W Works" in recs[0].get("entities", []),
          recs[:1])
    rc, out, _ = run("--db", db, "query-log", "--grep", "apply to")
    check("query-log --grep reads it back (exit 0)",
          rc == 0 and len(out.strip().splitlines()) == 1 and " pre-turn " in out, out)
    rc, out, _ = run("--db", db, "query-log", "--id", u[:10], "--json")
    check("query-log --id finds the queries that returned an id",
          rc == 0 and len(out.strip().splitlines()) == 2, out)
    n = len(open(log).readlines())
    run("--db", db, "brief", "--query", Q_SEARCH)
    check("brief stays read-only: no log entry unless MEMORYKIT_QUERY_LOG is set",
          len(open(log).readlines()) == n)
    other = os.path.join(os.path.dirname(db), "elsewhere.jsonl")
    run("--db", db, "brief", "--query", Q_SEARCH, MEMORYKIT_QUERY_LOG=other)
    check("brief logs to an explicit MEMORYKIT_QUERY_LOG",
          os.path.exists(other) and json.loads(open(other).readline())["cmd"] == "brief")
    run("--db", db, "search", "--query", "anything at all", MEMORYKIT_QUERY_LOG="off")
    check("MEMORYKIT_QUERY_LOG=off writes nothing", len(open(log).readlines()) == n)


def t_hook_logs():
    db = store()
    cap(db, "Hook query log row about the Atlas budget for spring planning.")
    p = subprocess.run([sys.executable, MK, "--db", db, "hook", "pre"], input="Atlas budget spring",
                       capture_output=True, text=True, env=env())
    log = os.path.join(os.path.dirname(db), "query-log.jsonl")
    recs = [json.loads(x) for x in open(log)] if os.path.exists(log) else []
    check("hook pre is logged (as pre-turn)", p.returncode == 0 and recs and
          recs[-1]["cmd"] == "pre-turn" and "Atlas" in recs[-1]["query"], recs or p.stderr)


# ---------------------------------------------------------------- 5. coverage

def t_coverage():
    db = store()
    cap(db, "Brindle Works Production Operator listing in Larkfield.")
    rc1, _, _ = run("--db", db, "coverage", "--query", "Brindle")
    rc2, _, _ = run("--db", db, "coverage", "--query", "zanzibarquux")
    rc3, _, _ = run("--db", os.path.join(tempfile.mkdtemp(), "none.db"), "coverage",
                    "--query", "Brindle")
    check("coverage --query exits 0 present / 1 absent / 2 no DB", (rc1, rc2, rc3) == (0, 1, 2),
          (rc1, rc2, rc3))


# ---------------------------------------------------------------- 6. upgrade

def t_legacy():
    L = os.environ.get("MEMORYKIT_LEGACY65")
    if not L or not os.path.exists(L):
        print("SKIP  6.5.0 store check (set MEMORYKIT_LEGACY65)")
        return
    db = store(script=L)
    a = cap(db, RULE_AGENT, script=L)
    for t in CHATTER[:5]:
        cap(db, t, script=L)
    rc, out, err = run("--db", db, "entity", "add", "Larkfield Plant campus",
                       "--alias", "Larkfield campus", "--link", "Brindle Works")
    rc2, out2, err2 = run("--db", db, "constraint", a, "--scope", "Larkfield Plant campus")
    rc3, out3, _ = run("--db", db, "search", "--query", Q_SEARCH, "--limit", "3")
    rc4, out4, _ = run("--db", db, "health")
    check("a 6.5.0 store takes entities and constraints with no migration",
          rc == 0 and rc2 == 0 and ids_of(out3)[:1] == [a[:10]] and rc4 == 0,
          f"{err}{err2}{out3}{out4[:300]}")
    rc, out, _ = run("--db", db, "search", "--query", Q_SEARCH, script=L)
    check("6.5.0 can still read a store 6.6.0 wrote to", rc == 0 and out.strip(), out)


def t_meta():
    rc, out, _ = run("version")
    v = tuple(int(x) for x in out.strip().split("."))
    check("version 6.6.1 or later", v >= (6, 6, 1), out)
    ch = open(os.path.join(HERE, "CHANGELOG.md")).read()
    check("CHANGELOG has 6.6.0 and 6.6.1 entries", "## 6.6.0" in ch and "## 6.6.1" in ch)
    for c in ("entity", "constraint", "query-log"):
        rc, out, _ = run(c, "--help")
        check(f"{c} --help works", rc == 0 and "usage" in out)


def main():
    t0 = time.time()
    for t in (t_entities, t_constraints, t_constraint_without_entities, t_prefer_source, t_rule_over_chatter,
              t_query_log, t_hook_logs, t_coverage, t_legacy, t_meta):
        try:
            t()
        except Exception as e:
            import traceback
            traceback.print_exc()
            check(f"{t.__name__} raised", False, repr(e))
    bad = [n for n, ok in RESULTS if not ok]
    print(f"{len(RESULTS) - len(bad)}/{len(RESULTS)} passed ({time.time() - t0:.0f}s, {MODE} mode)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
