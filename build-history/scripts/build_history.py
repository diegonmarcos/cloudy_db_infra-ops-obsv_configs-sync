#!/usr/bin/env python3
"""Per-app build history of cloudy-u-android, pulled by the workflow of THIS repo (#2141).

Store (git, public):  build-history/v1/apps/<app_id>/<yyyy>.jsonl   append-only, one line per completed run attempt
                      build-history/v1/index.json                    per app: latest run, counts; generated_at; read cursor
Nothing pushes into this repo from outside: the scheduled workflow runs this script with its own GITHUB_TOKEN and commits.

Source:  GET repos/<source>/actions/runs?status=completed&created=<window>   (+ run attempts, jobs, releases), read only.
App map: read, never copied, from the app list Cloud Store itself uses (aa_cloud-superapp/data/constellation-fleet.json on main):
         a workflow maps to its app by the SAME rule as the Store's GhActions.shipWorkflow(repo_url). Ship workflows outside the fleet are
         declared one by one in build-history/v1/workflow-overrides.json. A ship workflow that maps nowhere FAILS LOUDLY (exit 2), and
         nothing of that window is written. Workflows that are not Ship workflows (guards, tests) are not builds and are not in scope.
Dedupe key: run_id + run_attempt. A line is never rewritten; a rerun is a new attempt and so a new line. An in-progress run is skipped
(only status=completed is read; its attempt is written once it completes).
Reads: the repo makes about 12,000 runs a day, nearly all guards, so the listing is per Ship workflow (GET actions/workflows/<file>/runs, the same
runs narrowed to the workflow; the Ship workflow list comes from GET actions/workflows). A forward pass reads each since the cursor minus a
12 h overlap (so a rerun of a recent run is seen); then, with the request budget left, a backfill walks each workflow back one page of 100 at a
time, newest first, as far as the API still lists runs. A workflow whose file was deleted is not in the API's list and is out of scope.
Runs are deterministic: same input, same bytes (generated_at only moves when the content does).
"""
import argparse, json, os, re, sys, time, urllib.error, urllib.request
from datetime import datetime, timedelta, timezone

SCHEMA = 1
SOURCE = "diegonmarcos/cloudy-u-android"
FLEET_PATH = "aa_cloud-superapp/data/constellation-fleet.json"
FLOOR_PATH = "1_cicd/src/data/version-floor.json"
OVERLAP = timedelta(hours=12)       # a rerun of a run created up to this long ago is still seen
WINDOW = timedelta(hours=6)         # backfill window
ISO = "%Y-%m-%dT%H:%M:%SZ"
EPOCH = datetime(2026, 1, 1, tzinfo=timezone.utc)   # the version rule counts seconds from here


class Unmapped(Exception):
    pass


class BudgetExceeded(Exception):
    pass


def ts(s):
    return datetime.strptime(s, ISO).replace(tzinfo=timezone.utc) if s else None


def fmt(d):
    return d.astimezone(timezone.utc).strftime(ISO)


# ── GitHub (real and fixture) ────────────────────────────────────────────────

class Api:
    """The real read-only API. Every call counts against [budget]."""
    def __init__(self, budget, token=None):
        self.budget, self.used, self.token = budget, 0, token

    def _spend(self):
        if self.used >= self.budget:
            raise BudgetExceeded("request budget %d spent" % self.budget)
        self.used += 1

    def get(self, path, **q):
        self._spend()
        url = "https://api.github.com/" + path + ("?" + "&".join("%s=%s" % (k, urllib.request.quote(str(v), safe="=<>.:,")) for k, v in q.items()) if q else "")
        req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
        if self.token:
            req.add_header("Authorization", "Bearer " + self.token)
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                if e.code in (500, 502, 503, 504) and attempt < 3:
                    time.sleep(2 ** attempt); continue
                if e.code in (403, 429) and e.headers.get("X-RateLimit-Remaining") == "0":
                    raise BudgetExceeded("GitHub quota is spent until %s" % e.headers.get("X-RateLimit-Reset"))
                raise RuntimeError("GET %s -> HTTP %d %s" % (url, e.code, e.read()[:300]))

    def raw(self, ref, path):
        """A file of the source repo from raw.githubusercontent.com: no credential, no API quota."""
        url = "https://raw.githubusercontent.com/%s/%s/%s" % (SOURCE, ref, path)
        try:
            with urllib.request.urlopen(url, timeout=60) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise


# ── the app map ──────────────────────────────────────────────────────────────

def ship_workflow(repo_url):
    """Port of GhActions.shipWorkflow (the Store's own rule): the ship workflow file of an app from its repo link."""
    m = re.search(r"/tree/[^/]+/([^?#]+)", repo_url or "")
    path = m.group(1) if m else ""
    if path == "ab_cloud-libs-shared" or path.startswith("ab_cloud-libs-shared/"):
        return "ship-cloud-libs.yml"
    mod = path.split("/")[0]
    d = path.split("/")[1] if path.startswith("a_solutions/") and "/" in path else mod
    name = d.split("_", 1)[1].lower() if "_" in d else ""
    return "ship-%s.yml" % name if name else None


def module_dir(repo_url):
    m = re.search(r"/tree/[^/]+/([^/?#]+)", repo_url or "")
    return m.group(1) if m else None


class AppMap:
    """workflow file -> {app, module, assets} from the fleet manifest (read) plus the declared overrides."""
    def __init__(self, fleet, overrides):
        by_wf = {}
        for a in fleet.get("apps", []):
            wf = ship_workflow(a.get("repo_url"))
            if wf:
                by_wf.setdefault(wf, []).append(a)
        self.wf = {}
        for wf, entries in by_wf.items():
            apps = [e for e in entries if e.get("kind") == "app"]
            app_id = apps[0]["id"] if len(apps) == 1 else (entries[0]["id"] if len(entries) == 1 else wf[len("ship-"):-len(".yml")])
            assets = set()
            for e in entries:
                if e.get("asset"):
                    assets.add(e["asset"])
                assets.update(v for v in (e.get("assets") or {}).values() if v)
            self.wf[wf] = {"app": app_id, "module": module_dir(entries[0].get("repo_url")), "assets": assets}
        for wf, o in (overrides or {}).items():
            if not wf.startswith("_"):
                self.wf[wf] = {"app": o["app"], "module": o.get("module"), "assets": set(o.get("assets", []))}

    def resolve(self, wf):
        for cand in (wf, re.sub(r"-wasm\.yml$", ".yml", wf)):
            if cand in self.wf:
                return self.wf[cand]
        raise Unmapped(wf)

    def index_map(self):
        return {wf: v["app"] for wf, v in sorted(self.wf.items())}


def is_ship(run):
    return re.fullmatch(r"ship[^/]*\.yml", (run.get("path") or "").split("@")[0].rsplit("/", 1)[-1]) is not None


def wf_file(run):
    return (run.get("path") or "").split("@")[0].rsplit("/", 1)[-1]


# ── store on disk ────────────────────────────────────────────────────────────

class Store:
    def __init__(self, out):
        self.out = out
        self.lines = {}     # app -> [line dict] in file order
        self.seen = set()
        self.new = {}       # (app, year) -> [line dict]
        root = os.path.join(out, "apps")
        for app in sorted(os.listdir(root)) if os.path.isdir(root) else []:
            for fn in sorted(os.listdir(os.path.join(root, app))):
                if fn.endswith(".jsonl"):
                    with open(os.path.join(root, app, fn), encoding="utf-8") as f:
                        for ln in f:
                            if ln.strip():
                                d = json.loads(ln)
                                self.lines.setdefault(app, []).append(d)
                                self.seen.add((d["run_id"], d["run_attempt"]))

    def has(self, run_id, attempt):
        return (run_id, attempt) in self.seen

    def add(self, line):
        self.seen.add((line["run_id"], line["run_attempt"]))
        self.lines.setdefault(line["app"], []).append(line)
        self.new.setdefault((line["app"], line["created_at"][:4]), []).append(line)

    def flush(self):
        """Append the new lines, in a fixed order, to their year files. Existing bytes are never touched."""
        for (app, year), ls in sorted(self.new.items()):
            ls.sort(key=lambda d: (d["created_at"], d["run_id"], d["run_attempt"]))
            d = os.path.join(self.out, "apps", app)
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, year + ".jsonl"), "a", encoding="utf-8", newline="\n") as f:
                for l in ls:
                    f.write(dumps(l) + "\n")
        n = sum(len(v) for v in self.new.values())
        self.new = {}
        return n


def dumps(o):
    return json.dumps(o, separators=(",", ":"), ensure_ascii=True)


# ── one run attempt -> one line ──────────────────────────────────────────────

class Resolver:
    """Release assets and versions for a line; caches per invocation."""
    def __init__(self, api, floor):
        self.api, self.floor = api, floor or {}
        self._rel = None
        self._commit = {}
        self._bj = {}

    def releases(self):
        if self._rel is None:
            rel = []
            try:
                rel.append(self.api.get("repos/%s/releases/tags/latest" % SOURCE))
                rel += self.api.get("repos/%s/releases" % SOURCE, per_page=100)
            except BudgetExceeded:
                raise
            self._rel = rel
        return self._rel

    def published(self, info, started, completed):
        """The release assets this run uploaded: asset updated_at inside the run's window, an asset the app's workflow declares."""
        lo, hi = started, completed + timedelta(minutes=2)
        tag, out, seen = None, [], set()
        for rel in self.releases():
            for a in rel.get("assets", []):
                n = a["name"]
                if n in info["assets"] and n not in seen and lo <= ts(a["updated_at"]) <= hi:
                    seen.add(n)
                    out.append({"name": n, "size": a["size"], "sha256": (a.get("digest") or "").replace("sha256:", "") or None})
                    if tag is None or rel["tag_name"] != "latest":
                        tag = rel["tag_name"]
        return tag, sorted(out, key=lambda x: x["name"])

    def version(self, info, sha, tag, assets):
        """versionName / versionCode by the fleet rule (version-floor.json::rule): code = base + seconds from 2026-01-01Z to the SOURCE
        commit time, name = MAJOR.MINOR.<seconds> (sha-<8>). Only for an apk published on the rolling tag by an app on the rule; else null."""
        if tag != "latest" or not any(a["name"].endswith(".apk") for a in assets) or not info.get("module"):
            return None, None
        rule = (self.floor.get("rule") or {})
        if info["module"] in (rule.get("pending") or {}):
            return None, None
        key = (sha, info["module"])
        if key not in self._bj:
            self._bj[key] = self.api.raw(sha, info["module"] + "/build.json")
        android = ((self._bj[key] or {}).get("android")) or {}
        m = re.match(r"(\d+)\.(\d+)", android.get("version_name") or "")
        if not m:
            return None, None
        if sha not in self._commit:
            self._commit[sha] = ts(self.api.get("repos/%s/commits/%s" % (SOURCE, sha))["commit"]["committer"]["date"])
        tick = max(int((self._commit[sha] - EPOCH).total_seconds()), int(self.floor.get("floor", 0)) - 3000000)
        base = android.get("version_code_base") or rule.get("code_base", 3000000)
        return "%s.%s.%d (sha-%s)" % (m.group(1), m.group(2), tick, sha[:8]), int(base) + tick


def make_line(api, res, appmap, run):
    info = appmap.resolve(wf_file(run))
    attempt = run.get("run_attempt") or 1
    jobs, page = [], 1
    while True:
        r = api.get("repos/%s/actions/runs/%d/attempts/%d/jobs" % (SOURCE, run["id"], attempt), per_page=100, page=page)
        jobs += r.get("jobs", [])
        if len(r.get("jobs", [])) < 100:
            break
        page += 1
    started = ts(run.get("run_started_at") or run["created_at"])
    ends = [ts(j["completed_at"]) for j in jobs if j.get("completed_at")]
    completed = max(ends) if ends else ts(run["updated_at"])
    tag, assets = res.published(info, started, completed)
    vname, vcode = res.version(info, run["head_sha"], tag, assets)
    jl = []
    for j in jobs:
        s, e = ts(j.get("started_at")), ts(j.get("completed_at"))
        jl.append({"name": j["name"], "conclusion": j.get("conclusion"), "duration_s": int((e - s).total_seconds()) if s and e else None})
    return {
        "schema": SCHEMA, "app": info["app"], "workflow": wf_file(run), "run_id": run["id"], "run_attempt": attempt,
        "run_number": run["run_number"], "event": run["event"], "head_sha": run["head_sha"],
        "actor": (run.get("actor") or {}).get("login"), "created_at": run["created_at"], "started_at": fmt(started),
        "completed_at": fmt(completed), "duration_s": int((completed - started).total_seconds()),
        "conclusion": run.get("conclusion"),
        "html_url": run["html_url"] if attempt == 1 or "/attempts/" in run["html_url"] else "%s/attempts/%d" % (run["html_url"], attempt),
        "jobs": jl, "release_tag": tag, "version_name": vname, "version_code": vcode, "assets": assets,
    }


# ── listing ──────────────────────────────────────────────────────────────────

def ship_workflows(api):
    """Every Ship workflow file the repo has right now (GET actions/workflows): the list the app map must cover."""
    out, page = [], 1
    while True:
        r = api.get("repos/%s/actions/workflows" % SOURCE, per_page=100, page=page).get("workflows", [])
        out += [w["path"].split("@")[0].rsplit("/", 1)[-1] for w in r if is_ship({"path": w["path"]}) and w.get("state") != "deleted"]
        if len(r) < 100:
            return sorted(set(out))
        page += 1


def runs_of(api, wf, created, page=1):
    """One page (newest first) of one workflow's completed runs. The repo makes some 12,000 runs a day, nearly all guards, so the Ship workflows
    are read one by one: GET actions/workflows/<file>/runs is the same listing as actions/runs, narrowed to the workflow."""
    return api.get("repos/%s/actions/workflows/%s/runs" % (SOURCE, wf), status="completed", created=created, per_page=100, page=page).get("workflow_runs", [])


def list_since(api, wf, lo, now):
    """All completed runs of [wf] created at or after [lo]; at most 10 pages of 100 (the API's 1000-a-query cap), so a full range is halved."""
    return _split(api, wf, lo, None, now)


def _split(api, wf, lo, hi, now):
    rng = ">=%s" % fmt(lo) if hi is None else "%s..%s" % (fmt(lo), fmt(hi))
    runs = []
    for page in range(1, 11):
        got = runs_of(api, wf, rng, page)
        runs += got
        if len(got) < 100:
            return runs
    hi = hi or now
    if hi - lo < timedelta(seconds=2):
        raise RuntimeError("more than 1000 runs of %s in one second" % wf)
    mid = lo + (hi - lo) // 2
    return _split(api, wf, lo, mid, now) + _split(api, wf, mid + timedelta(seconds=1), hi, now)


def process(api, res, store, appmap, runs):
    """Runs (any order) -> new lines in [store]. Unmapped ship workflows abort before anything is added."""
    ship = [r for r in runs if is_ship(r)]
    bad = sorted({wf_file(r) for r in ship if _unmapped(appmap, wf_file(r))})
    if bad:
        raise Unmapped(", ".join(bad))
    n = 0
    for r in sorted(ship, key=lambda r: (r["created_at"], r["id"])):
        attempt = r.get("run_attempt") or 1
        for k in range(1, attempt + 1):          # an earlier attempt never seen (the list only shows the latest)
            if store.has(r["id"], k):
                continue
            run = r if k == attempt else api.get("repos/%s/actions/runs/%d/attempts/%d" % (SOURCE, r["id"], k))
            if run.get("status") != "completed":
                continue
            store.add(make_line(api, res, appmap, run))
            n += 1
    return n


def _unmapped(appmap, wf):
    try:
        appmap.resolve(wf); return False
    except Unmapped:
        return True


# ── index ────────────────────────────────────────────────────────────────────

def build_index(store, appmap, cursor, backfill, source=SOURCE):
    apps = {}
    for app, ls in sorted(store.lines.items()):
        ls = sorted(ls, key=lambda d: (d["completed_at"], d["run_id"], d["run_attempt"]))
        counts = {"total": len(ls)}
        for l in ls:
            c = l["conclusion"] or "unknown"
            counts[c] = counts.get(c, 0) + 1
        last = ls[-1]
        apps[app] = {"latest": {k: last[k] for k in ("workflow", "run_id", "run_attempt", "run_number", "conclusion", "completed_at", "html_url",
                                                      "version_name", "version_code", "release_tag")},
                     "counts": dict(sorted(counts.items())), "years": sorted({l["created_at"][:4] for l in ls})}
    return {"schema": SCHEMA, "source": source, "cursor": cursor, "backfill": backfill, "workflows": appmap.index_map(), "apps": apps}


def write_index(out, idx, now):
    """generated_at moves only when the content does: a run that found nothing new leaves the file byte-identical."""
    path = os.path.join(out, "index.json")
    old = None
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            old = json.load(f)
    body = dict(idx)
    body["generated_at"] = old["generated_at"] if old and {k: v for k, v in old.items() if k != "generated_at"} == body else fmt(now)
    text = json.dumps(dict(sorted(body.items())), indent=1, sort_keys=True, ensure_ascii=True) + "\n"
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


# ── main ─────────────────────────────────────────────────────────────────────

def run_once(api, out, now):
    os.makedirs(out, exist_ok=True)
    fleet = api.raw("main", FLEET_PATH)
    if not fleet or not fleet.get("apps"):
        raise RuntimeError("the fleet manifest %s could not be read: refusing to guess an app map" % FLEET_PATH)
    ov_path = os.path.join(out, "workflow-overrides.json")
    overrides = json.load(open(ov_path)) if os.path.exists(ov_path) else {}
    appmap = AppMap(fleet, overrides)
    store = Store(out)
    idx_path = os.path.join(out, "index.json")
    old = json.load(open(idx_path)) if os.path.exists(idx_path) else {}
    cursor, backfill = old.get("cursor"), dict(old.get("backfill") or {})
    res = Resolver(api, api.raw("main", FLOOR_PATH))
    added = 0
    try:
        wfs = ship_workflows(api)
        bad = [w for w in wfs if _unmapped(appmap, w)]
        if bad:
            raise Unmapped(", ".join(bad))
        # forward: each Ship workflow's runs created since the cursor (minus the overlap, so a rerun of a recent run is seen)
        start = (ts(cursor) - OVERLAP) if cursor else now - timedelta(days=1)
        newest = cursor
        for wf in wfs:
            runs = list_since(api, wf, start, now)
            added += process(api, res, store, appmap, runs)
            newest = max([r["created_at"] for r in runs] + ([newest] if newest else []), default=newest)
            if wf not in backfill:
                backfill[wf] = {"done": False, "floor": fmt(start)}
            store.flush()
        cursor = newest
        # backfill: one page per workflow per round, newest first, as far back as the API lists runs, while the budget lasts
        while any(not b["done"] for b in backfill.values()):
            for wf in wfs:
                b = backfill[wf]
                if b["done"]:
                    continue
                page = runs_of(api, wf, "<=%s" % b["floor"])
                added += process(api, res, store, appmap, page)
                store.flush()
                if len(page) < 100:
                    b["done"] = True
                else:
                    lowest = min(r["created_at"] for r in page)
                    if lowest >= b["floor"]:
                        raise RuntimeError("100 runs of %s share one second: cannot page past %s" % (wf, lowest))
                    b["floor"] = lowest
    except BudgetExceeded as e:
        print("budget: %s; the next run continues" % e)
    finally:
        store.flush()
        write_index(out, build_index(store, appmap, cursor, dict(sorted(backfill.items()))), now)
    return added


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="build-history/v1")
    ap.add_argument("--budget", type=int, default=int(os.environ.get("BUDGET", "700")))
    ap.add_argument("--now", help="ISO time (tests); default the wall clock")
    a = ap.parse_args()
    now = ts(a.now) if a.now else datetime.now(timezone.utc).replace(microsecond=0)
    api = Api(a.budget, os.environ.get("GITHUB_TOKEN"))
    try:
        n = run_once(api, a.out, now)
    except Unmapped as e:
        sys.stderr.write("UNMAPPED ship workflow(s): %s\nAdd the app to the fleet manifest, or declare the workflow in %s/workflow-overrides.json\n" % (e, a.out))
        return 2
    print("added %d line(s); %d request(s)" % (n, api.used))
    return 0


if __name__ == "__main__":
    sys.exit(main())
