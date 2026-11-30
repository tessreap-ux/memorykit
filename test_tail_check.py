"""5.0.6: the next-turn tail check. pre-turn checks the previous turn's
receipt: rows still in the DB, log lines still in the markdown log, no turn
left unfinished. Findings are logged once, kept until `tail --ack`, shown by
health as a note (exit code unchanged), and nothing is ever repaired."""
import glob, json, os, re, sqlite3, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
MK = os.path.join(HERE, "memorykit.py")
BASE = dict(os.environ, MEMORYKIT_NO_EMBED="1", MEMORYKIT_AUTO="0",
            MEMORYKIT_REPAIR_EVERY="0")
BASE.pop("MEMORYKIT_TAIL_CHECK", None)
BASE.pop("MEMORYKIT_EXPECTED_INTERVAL", None)


def run(db, *a, env=BASE, stdin=None):
    r = subprocess.run([sys.executable, MK, "--db", db, *a], capture_output=True,
                       text=True, env=env, input=stdin)
    return r.returncode, r.stdout, r.stderr


def fresh():
    d = tempfile.mkdtemp()
    db = os.path.join(d, "mk.db")
    code, out, err = run(db, "init")
    assert code == 0, err
    return db


def post(db, n, env=BASE):
    lines = json.dumps({"speaker": "user", "source": "u", "session": "s",
                        "turn": str(n), "text": f"turn {n}: the user said fact "
                        f"number {n} about the heron project"}) + "\n"
    lines += json.dumps({"speaker": "agent", "session": "s", "turn": str(n),
                         "text": f"turn {n}: agent answered about heron item {n}"}) + "\n"
    code, out, err = run(db, "post-turn", "--jsonl", env=env, stdin=lines)
    assert code == 0 and out.startswith("stored 2"), (out, err)


def pre(db, env=BASE, *extra):
    code, out, err = run(db, "pre-turn", "--query", "heron", *extra, env=env)
    assert code == 0, err
    return err


def ops(db):
    c = {}
    for f in glob.glob(os.path.join(os.path.dirname(db), "memory-log", "*.md")):
        for ln in open(f, encoding="utf-8"):
            m = re.search(r"<!-- mk:(\{.*\}) -->\s*$", ln)
            if m:
                o = json.loads(m.group(1)).get("op")
                c[o] = c.get(o, 0) + 1
    return c


def health(db):
    code, out, err = run(db, "health")
    return code, json.loads(out.strip().splitlines()[-1])


def tail_state(db):
    code, out, err = run(db, "tail")
    assert code == 0, err
    return json.loads(out)


def last_turn_ids(db):
    c = sqlite3.connect(db)
    v = json.loads(c.execute("select value from memorykit_state where key='tail_posts'")
                   .fetchone()[0])
    c.close()
    return v[-1]["ids"]


def rowcount(db):
    c = sqlite3.connect(db)
    n = c.execute("select count(*) from memory_item").fetchone()[0]
    c.close()
    return n


def test_clean_two_turns():
    db = fresh()
    pre(db)                              # first turn after init: clean
    post(db, 1)
    err = pre(db)
    post(db, 2)
    err += pre(db)
    assert "tail check" not in err, err
    o = ops(db)
    assert not o.get("tail_miss") and not o.get("tail_drift"), o
    code, h = health(db)
    assert code == 0 and not h.get("notes") and not h.get("tail_unacked"), h
    t = tail_state(db)
    assert t["last"]["checked_rows"] == 4 and t["unacked"] == [], t
    print("tail: clean two-turn sequence and first turn after init: ok")


def test_row_deleted_recorded_once():
    db = fresh()
    post(db, 1)
    pre(db)
    gone = last_turn_ids(db)[0]
    c = sqlite3.connect(db)
    c.execute("delete from memory_item where id=?", (gone,))
    c.commit()
    c.close()
    before = rowcount(db)
    post(db, 2)
    err = pre(db)                        # turn 1 still in the 2-turn window
    assert f"row {gone[:10]}" in err, err
    post(db, 3)
    err = pre(db)                        # seen before: not logged again
    assert "tail check" not in err, err
    assert ops(db).get("tail_miss") == 1, ops(db)
    c = sqlite3.connect(db)
    assert not c.execute("select 1 from memory_item where id=?", (gone,)).fetchone(), \
        "the tail must never re-write a missing row"
    c.close()
    assert rowcount(db) == before + 4
    code, h = health(db)
    assert any("tail check: 1 unacknowledged" in n for n in h["notes"]), h
    assert not any("tail" in p for p in h["problems"]), h
    print("tail: deleted row recorded once, not re-written: ok")


def test_log_line_removed():
    db = fresh()
    post(db, 1)
    eid = last_turn_ids(db)[1]
    d = os.path.join(os.path.dirname(db), "memory-log")
    for f in glob.glob(os.path.join(d, "*.md")):
        keep = [ln for ln in open(f, encoding="utf-8") if f'"id": "{eid}"' not in ln]
        open(f, "w", encoding="utf-8").writelines(keep)
    err = pre(db)
    assert f"log_line {eid[:10]}" in err, err
    assert ops(db).get("tail_miss") == 1
    t = tail_state(db)
    assert [f["what"] for f in t["unacked"]] == ["log_line"], t
    code, out, _ = run(db, "tail", "--ack")
    acked = json.loads(out)
    assert [f["what"] for f in acked["acked"]] == ["log_line"], acked   # 5.0.7
    assert acked["unacked"] == [], acked     # what it just cleared is not "unacked"
    assert tail_state(db)["unacked"] == [] and ops(db).get("tail_ack") == 1
    code, h = health(db)
    assert not h.get("notes"), h       # acked; the drift itself is health's problem
    assert h["in_db_not_in_log"] == 1, h
    code, out, _ = run(db, "tail", "--ack")    # nothing left: no "acked" field
    again = json.loads(out)
    assert again["unacked"] == [] and "acked" not in again, again
    print("tail: removed log line recorded, ack clears it and reports it as acked: ok")


def test_unfinished_turn():
    db = fresh()
    post(db, 1)
    pre(db)                              # turn 2 starts ... and never posts
    err = pre(db)                        # turn 3
    assert "unfinished_turn" in err, err
    err = pre(db)                        # same gap: not logged again
    assert "tail check" not in err, err
    assert ops(db).get("tail_drift") == 1, ops(db)
    post(db, 3)
    err = pre(db)
    assert "tail check" not in err, err
    print("tail: unfinished turn recorded once on the next pre-turn: ok")


def test_idempotent():
    db = fresh()
    post(db, 1)
    gone = last_turn_ids(db)[0]
    c = sqlite3.connect(db)
    c.execute("delete from memory_item where id=?", (gone,))
    c.commit()
    c.close()
    pre(db, BASE)
    pre(db, BASE, "--no-tail")           # extra recall inside the turn
    t = tail_state(db)
    assert len(t["unacked"]) == 1 and ops(db).get("tail_miss") == 1, (t, ops(db))
    assert not ops(db).get("tail_drift"), ops(db)
    pre(db)                              # a real second pre-turn: the miss is not re-logged
    assert ops(db).get("tail_miss") == 1, ops(db)
    print("tail: idempotent: ok")


def test_env_disables():
    off = dict(BASE, MEMORYKIT_TAIL_CHECK="0")
    db = fresh()
    post(db, 1, env=off)
    gone = last_turn_ids(db)                     # init baseline only? no post receipt
    c = sqlite3.connect(db)
    c.execute("delete from memory_item")
    c.commit()
    c.close()
    err = pre(db, off) + pre(db, off)
    assert "tail check" not in err, err
    o = ops(db)
    assert not o.get("tail_miss") and not o.get("tail_drift"), o
    assert gone == [], gone                      # post-turn left no receipt
    print("tail: MEMORYKIT_TAIL_CHECK=0 disables it: ok")


def test_gap_and_reindex():
    gap = dict(BASE, MEMORYKIT_EXPECTED_INTERVAL="1")
    db = fresh()
    post(db, 1)
    pre(db, gap)
    c = sqlite3.connect(db)                      # pretend the last turn was long ago
    c.execute("update memorykit_state set value=? where key='tail_last_pre'",
              (json.dumps({"at": "2020-01-01T00:00:00+00:00"}),))
    c.commit()
    c.close()
    post(db, 2)
    err = pre(db, gap)
    assert "gap" in err, err
    before = sorted(sqlite3.connect(db).execute("select id from memory_item"))
    code, out, err = run(db, "reindex", "--force")
    assert code == 0 and "skipped" not in out, out + err
    assert sorted(sqlite3.connect(db).execute("select id from memory_item")) == before
    print("tail: expected-interval gap recorded; reindex ignores tail records: ok")


_CHILD = r"""
import json, sys, time
sys.path.insert(0, sys.argv[1])
import memorykit as mk
db, n, delay, go = sys.argv[2], sys.argv[3], float(sys.argv[4]), float(sys.argv[5])
if delay:   # widen the race: sleep between reading tail_posts and writing it back
    real = mk.state_get
    def slow(db_, key, *a, **k):
        v = real(db_, key, *a, **k)
        if key == "tail_posts":
            time.sleep(delay)
        return v
    mk.state_get = slow
while time.time() < go:
    time.sleep(0.005)
ids = mk.post_turn(db, [{"speaker": "user", "source": "u", "session": "c" + n,
                         "turn": n, "text": "concurrent turn " + n + " about herons"}],
                   upkeep=False)
print(json.dumps(ids))
"""


def test_concurrent_post_turns_keep_both_receipts():
    """5.0.7: the receipt is written under the writer lock. Two post-turns
    running at once, in two processes on one DB, both leave their receipt,
    even with a delay forced between the read and the write of tail_posts."""
    import time
    for delay in ("0.6", "0"):
        db = fresh()
        go = str(time.time() + 1.5)
        procs = [subprocess.Popen([sys.executable, "-c", _CHILD, HERE, db, str(n),
                                   delay, go], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, env=BASE)
                 for n in (1, 2)]
        res = [p.communicate(timeout=120) for p in procs]
        assert all(p.returncode == 0 for p in procs), res
        assert not any("receipt skipped" in e for _, e in res), res
        want = sorted(i for out, _ in res for i in json.loads(out.strip().splitlines()[-1]))
        c = sqlite3.connect(db)
        posts = json.loads(c.execute("select value from memorykit_state "
                                     "where key='tail_posts'").fetchone()[0])
        c.close()
        got = sorted(i for p in posts for i in p["ids"])
        assert len(posts) == 2 and got == want and len(want) == 2, (delay, posts, want)
        assert rowcount(db) == 2
    print("tail: two concurrent post-turns keep both receipts: ok")


_THREAD_CHILD = r"""
import json, sys, threading, time
sys.path.insert(0, sys.argv[1])
import memorykit as mk
db, nthreads, delay = sys.argv[2], int(sys.argv[3]), float(sys.argv[4])
if delay:   # widen the race: sleep between reading tail_posts and writing it back
    real = mk.state_get
    def slow(db_, key, *a, **k):
        v = real(db_, key, *a, **k)
        if key == "tail_posts":
            time.sleep(delay)
        return v
    mk.state_get = slow
go = threading.Event()
out, errs = {}, []
def worker(n):
    go.wait()
    try:
        out[n] = mk.post_turn(db, [{"speaker": "user", "source": "u",
                                    "session": "t" + str(n), "turn": str(n),
                                    "text": "threaded turn " + str(n) + " about herons"}],
                              upkeep=False)
    except Exception as e:
        errs.append(repr(e))
ts = [threading.Thread(target=worker, args=(n,)) for n in range(1, nthreads + 1)]
for t in ts:
    t.start()
go.set()
for t in ts:
    t.join(120)
assert not any(t.is_alive() for t in ts), "thread hung"
assert not errs, errs
print(json.dumps(sorted(i for v in out.values() for i in v)))
"""


def test_concurrent_threads_keep_both_receipts():
    """5.0.8: writer_lock serializes threads too. Several threads in one
    process calling post_turn on one DB each leave their receipt, with and
    without a delay forced between the read and the write of tail_posts."""
    n = 3
    env = dict(BASE, MEMORYKIT_TAIL_DEPTH=str(n))  # keep all n receipts (default keeps 2)
    for delay in ("0.6", "0"):
        db = fresh()
        r = subprocess.run([sys.executable, "-c", _THREAD_CHILD, HERE, db, str(n), delay],
                           capture_output=True, text=True, env=env, timeout=180)
        assert r.returncode == 0, (r.stdout, r.stderr)
        assert "receipt skipped" not in r.stderr, r.stderr
        want = json.loads(r.stdout.strip().splitlines()[-1])
        c = sqlite3.connect(db)
        posts = json.loads(c.execute("select value from memorykit_state "
                                     "where key='tail_posts'").fetchone()[0])
        c.close()
        got = sorted(i for p in posts for i in p["ids"])
        assert len(want) == n and rowcount(db) == n, (delay, want)
        assert len(posts) == n and got == want, (delay, posts, want)
    print(f"tail: {n} concurrent threads keep every receipt: ok")


_REENTER_CHILD = r"""
import fcntl, os, sys, threading
sys.path.insert(0, sys.argv[1])
import memorykit as mk
db = sys.argv[2]
done = []
def nest():
    with mk.writer_lock(db, timeout=5):
        with mk.writer_lock(db, timeout=5):
            with mk.writer_lock(db, timeout=5):
                done.append(1)
t = threading.Thread(target=nest)
t.start()
t.join(20)
assert not t.is_alive(), "nested writer_lock deadlocked"
assert done == [1], done
# released afterwards: a fresh descriptor can take the flock, and another
# thread can take writer_lock
fd = os.open(os.path.abspath(db) + ".lock", os.O_RDWR)
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
fcntl.flock(fd, fcntl.LOCK_UN)
os.close(fd)
t2 = threading.Thread(target=nest)
t2.start()
t2.join(20)
assert not t2.is_alive() and done == [1, 1], done
print("ok")
"""


def test_writer_lock_reentrant_same_thread():
    """5.0.8: the same thread nesting writer_lock re-enters without
    deadlocking, and the lock is fully released afterwards."""
    db = fresh()
    r = subprocess.run([sys.executable, "-c", _REENTER_CHILD, HERE, db],
                       capture_output=True, text=True, env=BASE, timeout=60)
    assert r.returncode == 0 and r.stdout.strip() == "ok", (r.stdout, r.stderr)
    print("tail: writer_lock re-entrant within a thread, released after: ok")


if __name__ == "__main__":
    test_clean_two_turns()
    test_row_deleted_recorded_once()
    test_log_line_removed()
    test_unfinished_turn()
    test_idempotent()
    test_env_disables()
    test_gap_and_reindex()
    test_concurrent_post_turns_keep_both_receipts()
    test_concurrent_threads_keep_both_receipts()
    test_writer_lock_reentrant_same_thread()
    print("all tail tests passed (10)")
