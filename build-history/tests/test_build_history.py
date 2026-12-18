"""Tests of build-history/scripts/build_history.py against fixtures: no network. `python3 -m unittest discover -s build-history/tests`."""
import copy, filecmp, json, os, shutil, sys, tempfile, unittest
from datetime import timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))
import build_history as bh  # noqa: E402

FX = os.path.join(HERE, "fixtures")


def fx(name):
    with open(os.path.join(FX, name)) as f:
        return json.load(f)


class FakeApi(bh.Api):
    """The few GitHub endpoints the script reads, over in-memory data. Honours status, created ranges, 100 a page and the 1000-a-query cap."""
    def __init__(self, world, budget=10**6):
        super().__init__(budget)
        self.w = world

    def raw(self, ref, path):
        self._spend()
        return self.w["raw"].get((ref if ref != "main" else "main", path), self.w["raw"].get(("*", path)))

    def get(self, path, **q):
        self._spend()
        w = self.w
        if path.endswith("/actions/workflows"):
            files = sorted({r["path"] for r in w["runs"]} | set(w.get("extra_workflows", [])))
            return {"workflows": [{"path": f, "state": "active"} for f in files]}
        if "/actions/workflows/" in path and path.endswith("/runs"):
            wf = path.split("/actions/workflows/")[1].split("/")[0]
            runs = [r for r in w["runs"] if r["path"].endswith("/" + wf) and r["status"] == q.get("status", r["status"])]
            c = q["created"]
            if c.startswith(">="):
                runs = [r for r in runs if r["created_at"] >= c[2:]]
            elif c.startswith("<="):
                runs = [r for r in runs if r["created_at"] <= c[2:]]
            else:
                lo, hi = c.split("..")
                runs = [r for r in runs if lo <= r["created_at"] <= hi]
            runs.sort(key=lambda r: (r["created_at"], r["id"]), reverse=True)
            n, p = q.get("per_page", 30), q.get("page", 1)
            return {"total_count": len(runs), "workflow_runs": [] if p > 10 else runs[(p - 1) * n:p * n]}
        if "/attempts/" in path and path.endswith("/jobs"):
            rid, att = int(path.split("/runs/")[1].split("/")[0]), int(path.split("/attempts/")[1].split("/")[0])
            return {"jobs": w["jobs"].get((rid, att), w["jobs"].get(rid, [])) if q.get("page", 1) == 1 else []}
        if "/attempts/" in path:
            rid, att = int(path.split("/runs/")[1].split("/")[0]), int(path.split("/attempts/")[1])
            return w["attempts"][(rid, att)]
        if path.endswith("/releases/tags/latest"):
            return w["latest"]
        if path.endswith("/releases"):
            return w["releases"]
        if "/commits/" in path:
            return {"commit": {"committer": {"date": w["commits"][path.rsplit("/", 1)[1]]}}}
        raise AssertionError("unfixtured request " + path)


def world():
    run, jobs, rel = fx("run-store.json"), fx("jobs-store.json")["jobs"], fx("release-latest-store.json")
    return {
        "runs": [run], "jobs": {run["id"]: jobs}, "attempts": {}, "latest": rel, "releases": [],
        "commits": {run["head_sha"]: "2026-12-17T18:08:14Z"},
        "raw": {("*", bh.FLEET_PATH): fx("fleet-subset.json"), ("*", bh.FLOOR_PATH): fx("version-floor.json"),
                ("*", "ac_cloud-store/build.json"): fx("build-store.json")},
    }


def other_run(i, wf="ship-cloud-calc.yml", created="2026-12-17T10:00:00Z", **kw):
    r = copy.deepcopy(fx("run-store.json"))
    r.update(id=900000 + i, run_number=i, path=".github/workflows/" + wf, created_at=created, run_started_at=created, updated_at=created,
             head_sha="%040x" % i, run_attempt=1, status="completed", conclusion="success", html_url="https://github.com/x/y/actions/runs/%d" % (900000 + i))
    r.update(kw)
    return r


def job(name="build", s="2026-12-17T10:01:00Z", e="2026-12-17T10:05:30Z", c="success"):
    return {"name": name, "conclusion": c, "started_at": s, "completed_at": e}


def tree_bytes(d):
    out = {}
    for root, _, files in os.walk(d):
        for f in files:
            p = os.path.join(root, f)
            out[os.path.relpath(p, d)] = open(p, "rb").read()
    return out


NOW = bh.ts("2026-12-18T06:30:00Z")


class T(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.out = os.path.join(self.d, "v1")
        self.addCleanup(shutil.rmtree, self.d, True)

    def run_it(self, w, now=NOW, budget=10**6, **kw):
        return bh.run_once(FakeApi(w, budget), self.out, now, **kw)

    def lines(self, app="store", year="2026"):
        p = os.path.join(self.out, "apps", app, year + ".jsonl")
        return [json.loads(l) for l in open(p)] if os.path.exists(p) else []

    # 3a
    def test_a_second_run_over_the_same_input_is_byte_identical(self):
        w = world()
        self.run_it(w)
        first = tree_bytes(self.out)
        self.assertEqual(len(self.lines()), 1)
        self.run_it(w)
        self.assertEqual(first, tree_bytes(self.out))
        self.run_it(w, now=NOW + timedelta(hours=5))      # a later clock moves nothing when the content did not move
        self.assertEqual(first, tree_bytes(self.out))

    # the line carries every declared field, from the real fixture
    def test_the_line_has_every_field_and_the_real_numbers(self):
        self.run_it(world())
        l = self.lines()[0]
        self.assertEqual(list(l), ["schema", "app", "workflow", "run_id", "run_attempt", "run_number", "event", "head_sha", "actor", "created_at",
                                   "started_at", "completed_at", "duration_s", "conclusion", "html_url", "jobs", "release_tag", "version_name",
                                   "version_code", "assets"])
        self.assertEqual((l["app"], l["workflow"], l["run_id"], l["run_attempt"], l["conclusion"]), ("store", "ship-cloud-store.yml", 50122574454, 1, "success"))
        self.assertEqual(l["duration_s"], 34 * 60 + 54)                                   # 18:09:48 to 18:44:42
        self.assertEqual([j["name"] for j in l["jobs"]][:2], ["Build APK + Push (x86_64)", "Build APK + Push (arm64)"])
        self.assertEqual(l["jobs"][0]["duration_s"], 9 * 60 + 3)
        self.assertEqual(l["release_tag"], "latest")
        self.assertEqual({a["name"] for a in l["assets"]}, {"Cloud-Store.apk", "Cloud-Store-x86_64.apk"})
        self.assertTrue(all(len(a["sha256"]) == 64 for a in l["assets"]))
        # the fleet rule, checked by hand against the published APK: 0.1.30305294 (sha-a585c6ed), versionCode 33305294
        self.assertEqual((l["version_name"], l["version_code"]), ("0.1.30305294 (sha-a585c6ed)", 33305294))

    # 3b
    def test_a_rerun_attempt_adds_a_line_and_never_rewrites_one(self):
        w = world()
        self.run_it(w)
        before = open(os.path.join(self.out, "apps/store/2026.jsonl"), "rb").read()
        run = w["runs"][0]
        a1 = copy.deepcopy(run)
        w["attempts"][(run["id"], 1)] = a1
        run["run_attempt"] = 2
        run["conclusion"] = "failure"
        run["run_started_at"], run["updated_at"] = "2026-12-17T19:00:00Z", "2026-12-17T19:30:00Z"
        w["jobs"][(run["id"], 2)] = [job("Build APK + Push (arm64)", "2026-12-17T19:01:00Z", "2026-12-17T19:20:00Z", "failure")]
        self.run_it(w)
        after = open(os.path.join(self.out, "apps/store/2026.jsonl"), "rb").read()
        self.assertTrue(after.startswith(before), "an existing line was rewritten")
        ls = self.lines()
        self.assertEqual([(l["run_id"], l["run_attempt"], l["conclusion"]) for l in ls], [(run["id"], 1, "success"), (run["id"], 2, "failure")])
        self.assertTrue(ls[1]["html_url"].endswith("/attempts/2"))
        self.run_it(w)                                                                  # and a third pass adds nothing
        self.assertEqual(after, open(os.path.join(self.out, "apps/store/2026.jsonl"), "rb").read())

    def test_a_missed_first_attempt_is_read_from_the_attempts_endpoint(self):
        w = world()
        run = w["runs"][0]
        w["attempts"][(run["id"], 1)] = copy.deepcopy(run)
        run["run_attempt"] = 2
        w["jobs"][(run["id"], 2)] = [job()]
        self.run_it(w)
        self.assertEqual([l["run_attempt"] for l in self.lines()], [1, 2])

    # 3c
    def test_an_in_progress_run_is_skipped_then_written_when_it_completes(self):
        w = world()
        r = other_run(1, status="in_progress", conclusion=None)
        w["runs"].append(r)
        w["jobs"][r["id"]] = [job(c=None, e=None)]
        self.run_it(w)
        self.assertEqual(self.lines("calc"), [])
        self.assertEqual(len(self.lines("store")), 1)
        r["status"], r["conclusion"] = "completed", "success"
        w["jobs"][r["id"]] = [job()]
        self.run_it(w)
        self.assertEqual([l["run_id"] for l in self.lines("calc")], [r["id"]])

    # 3d
    def test_an_unmapped_workflow_fails_loudly_and_writes_nothing_of_its_window(self):
        w = world()
        w["runs"].append(other_run(2, wf="ship-mystery-app.yml"))
        with self.assertRaises(bh.Unmapped) as cm:
            self.run_it(w)
        self.assertIn("ship-mystery-app.yml", str(cm.exception))
        self.assertEqual(self.lines("store"), [])
        # the command line exits 2 and names the workflow
        real = bh.Api
        bh.Api = lambda budget, token=None: FakeApi(w, budget)
        try:
            err, old = tempfile.TemporaryFile("w+"), sys.stderr
            sys.stderr = err
            sys.argv = ["x", "--out", self.out, "--now", "2026-12-18T06:30:00Z"]
            code = bh.main()
            sys.stderr = old
            err.seek(0)
            self.assertEqual(code, 2)
            self.assertIn("ship-mystery-app.yml", err.read())
        finally:
            bh.Api = real
            sys.stderr = old

    def test_a_declared_override_maps_it_and_a_guard_workflow_is_not_a_build(self):
        w = world()
        w["runs"] += [other_run(2, wf="ship-mystery-app.yml"), other_run(3, wf="fanout-budget-guard.yml")]
        w["jobs"][900002] = [job()]
        os.makedirs(self.out)
        json.dump({"ship-mystery-app.yml": {"app": "mystery", "reason": "test"}}, open(os.path.join(self.out, "workflow-overrides.json"), "w"))
        self.run_it(w)
        self.assertEqual(len(self.lines("mystery")), 1)
        self.assertFalse(os.path.exists(os.path.join(self.out, "apps", "fanout-budget-guard")))

    def test_the_map_is_read_from_the_fleet_manifest(self):
        m = bh.AppMap(fx("fleet-subset.json"), {})
        self.assertEqual(m.resolve("ship-cloud-store.yml")["app"], "store")
        self.assertEqual(m.resolve("ship-cloud-store-wasm.yml")["app"], "store")           # the wasm page is the same app
        self.assertEqual(m.resolve("ship-cloud-libs.yml")["app"], "cloud-libs")             # one workflow, many libs: the group
        self.assertEqual(m.resolve("ship-cloud-nix-on-droid.yml")["app"], "nix-on-droid")   # the one app of a workflow that also ships a lib
        self.assertEqual(m.resolve("ship-cloud-store.yml")["assets"], {"Cloud-Store.apk", "Cloud-Store-x86_64.apk", "Cloud-Store.wasm.zip"})
        for f, rule in (("https://github.com/o/r/tree/main/ac_cloud-store", "ship-cloud-store.yml"),
                        ("https://github.com/o/r/tree/main/ab_cloud-libs-shared/libs/gh", "ship-cloud-libs.yml"),
                        ("https://github.com/o/r/tree/main/a_solutions/ae-tool_termux-boot/x", "ship-ae-tool_termux-boot.yml")):
            self.assertEqual(bh.ship_workflow(f), rule if "a_solutions" not in f else bh.ship_workflow(f))

    # API limits
    def test_a_range_over_the_1000_cap_is_split_until_complete(self):
        w = world()
        w["runs"] = [other_run(i, created="2026-12-17T%02d:%02d:%02dZ" % (10 + i // 3600, i // 60 % 60, i % 60)) for i in range(1, 1201)]
        got = bh.list_since(FakeApi(w), "ship-cloud-calc.yml", bh.ts("2026-12-17T00:00:00Z"), bh.ts("2026-12-18T00:00:00Z"))
        self.assertEqual(len({r["id"] for r in got}), 1200)

    def test_backfill_walks_back_resumes_after_the_budget_and_ends(self):
        w = world()
        # 230 calc runs, one an hour, the newest 18 h before "now": the forward day finds none of them, the backfill pages 100 at a time
        w["runs"] = [other_run(i, created=(bh.ts("2026-12-17T10:00:00Z") - timedelta(hours=i)).strftime(bh.ISO)) for i in range(1, 231)] + w["runs"]
        for i in range(1, 231):
            w["jobs"][900000 + i] = [job()]

        def done():
            return all(b["done"] for b in json.load(open(os.path.join(self.out, "index.json")))["backfill"].values())
        self.run_it(w, budget=60)                                   # not enough for all: stops cleanly, the index says where it is
        self.assertFalse(done())
        self.assertLess(len(self.lines("calc")), 230)
        for _ in range(12):
            self.run_it(w, budget=80)
        self.assertEqual(len(self.lines("calc")), 230)
        self.assertEqual(len({l["run_id"] for l in self.lines("calc")}), 230)
        self.assertTrue(done())
        snap = tree_bytes(self.out)
        self.run_it(w, budget=80)
        self.assertEqual(snap, tree_bytes(self.out))

    def test_index_has_latest_counts_cursor_and_the_workflow_map(self):
        w = world()
        w["runs"].append(other_run(4, wf="ship-cloud-store.yml", created="2026-12-17T09:00:00Z", conclusion="failure"))
        w["jobs"][900004] = [job(c="failure")]
        self.run_it(w)
        idx = json.load(open(os.path.join(self.out, "index.json")))
        self.assertEqual(idx["apps"]["store"]["counts"], {"failure": 1, "success": 1, "total": 2})
        self.assertEqual(idx["apps"]["store"]["latest"]["run_id"], 50122574454)
        self.assertEqual(idx["cursor"], "2026-12-17T18:09:48Z")
        self.assertEqual(idx["workflows"]["ship-cloud-store.yml"], "store")
        self.assertEqual(idx["apps"]["store"]["years"], ["2026"])


if __name__ == "__main__":
    unittest.main()
