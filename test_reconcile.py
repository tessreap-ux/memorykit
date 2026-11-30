"""5.0.6: upkeep's backlog reconciler. Past the health threshold, upkeep
takes a bigger capped slice and logs a reconcile record; under it, the
normal 2; MEMORYKIT_UPKEEP_CATCHUP=0 turns catch-up off; reindex ignores
reconcile records."""
import json, os, sqlite3, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
MK = os.path.join(HERE, "memorykit.py")
BASE = dict(os.environ, MEMORYKIT_NO_EMBED="1", MEMORYKIT_AUTO="0",
            MEMORYKIT_SETTLE_HOURS="999", MEMORYKIT_SETTLE_TURNS="2")


def run(db, *a, env=BASE):
    r = subprocess.run([sys.executable, MK, "--db", db, *a], capture_output=True, text=True, env=env)
    return r.returncode, r.stdout + r.stderr


def upkeep_once(db, env=BASE):
    code = ("import importlib.util,json,sys;s=importlib.util.spec_from_file_location('mk',%r);"
            "m=importlib.util.module_from_spec(s);s.loader.exec_module(m);"
            "print(json.dumps(m.upkeep_step(sys.argv[1])))") % MK
    r = subprocess.run([sys.executable, "-c", code, db], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1]), r.stderr


def health(db, env=BASE):
    return json.loads(run(db, "health", env=env)[1].strip().splitlines()[-1])


def rows(db):
    c = sqlite3.connect(db)
    r = sorted(c.execute("select id, project, salience, content from memory_item"))
    c.close()
    return r


def store(n):
    d = tempfile.mkdtemp()
    db = os.path.join(d, "mk.db")
    run(db, "init")
    for i in range(n):
        run(db, "capture", "--speaker", "user", "--provenance", "user-said",
            "--text", f"reconcile turn {i}: the {i}th fact about project lark-{i}",
            "--salience", "6")
    return db


def ops(db):
    import glob, re
    c = {}
    for f in glob.glob(os.path.join(os.path.dirname(db), "**", "*.md"), recursive=True):
        for ln in open(f, encoding="utf-8"):
            m = re.search(r"<!-- mk:(\{.*\}) -->\s*$", ln)
            if m:
                o = json.loads(m.group(1)).get("op")
                c[o] = c.get(o, 0) + 1
    return c


def test_catches_up():
    db = store(20)                       # 18 settled, threshold 2*4 = 8
    h0 = health(db)
    assert h0["settled_backlog"] == 18 and h0["problems"], h0
    res, err = upkeep_once(db)
    assert res["distilled"] == 12, res   # over 10 + base 2, under the cap of 16
    assert "backlog catch-up distilled 12" in err, err
    assert ops(db).get("reconcile") == 1, ops(db)
    h1 = health(db)
    assert h1["settled_backlog"] <= 8 and not any("piling" in p for p in h1["problems"]), h1
    res, err = upkeep_once(db)           # back under: the normal slice, no record
    assert res["distilled"] == 2 and "catch-up" not in err, (res, err)
    assert ops(db).get("reconcile") == 1
    before = rows(db)
    code, out = run(db, "reindex", "--force")
    assert code == 0 and "skipped" not in out, out
    assert rows(db) == before
    print("reconcile catches up: ok")


def test_capped_and_off():
    db = store(40)                       # 38 settled, over by 30: capped at 16
    res, _ = upkeep_once(db)
    assert res["distilled"] == 16, res
    db2 = store(20)
    res, err = upkeep_once(db2, env=dict(BASE, MEMORYKIT_UPKEEP_CATCHUP="0"))
    assert res["distilled"] == 2 and "catch-up" not in err and not ops(db2).get("reconcile"), res
    print("reconcile capped and switchable: ok")


if __name__ == "__main__":
    test_catches_up()
    test_capped_and_off()
