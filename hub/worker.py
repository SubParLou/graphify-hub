"""Background work: clone/pull repos, build graphs, merge the global graph,
and keep the graphify MCP server running.

Everything that touches the global graph runs on one worker thread, so two
builds never write global-graph.json at the same time.
"""
from __future__ import annotations

import base64
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from . import config, engine, groups, store

_queue: "queue.Queue[tuple[str, str, bool]]" = queue.Queue()
_pending: set[str] = set()
_pending_lock = threading.Lock()
_stop = threading.Event()
_mcp_proc: subprocess.Popen | None = None
_mcp_started = 0.0
_mcp_graph: Path | None = None


def log(msg: str) -> None:
    print(f"[hub] {msg}", flush=True)


# ── environment for child processes ──────────────────────────────────────────

def child_env(token: str | None = None) -> dict[str, str]:
    if token is None:
        token = config.GITHUB_TOKEN or next(iter(config.all_tokens()), "")
    env = dict(os.environ)
    env["HOME"] = str(config.HOME_DIR)
    env["GRAPHIFY_NO_CTA"] = "1"
    env["GRAPHIFY_QUERY_LOG"] = str(config.DATA_DIR / "hub" / "queries.log")
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GH_CONFIG_DIR"] = str(config.HOME_DIR / ".config" / "gh")
    if token:
        env["GH_TOKEN"] = token
        # Token goes to git as an HTTP header through env-only config, so it never
        # lands in argv (visible in ps) or in the clone's .git/config.
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "http.https://github.com/.extraheader"
        env["GIT_CONFIG_VALUE_0"] = f"AUTHORIZATION: basic {basic}"
    # The hub's own secrets are not the build's business.
    for k in [k for k in env if k in ("HUB_API_KEY", "WEBHOOK_SECRET") or k.startswith("GITHUB_TOKEN")]:
        env.pop(k)
    return env


def _run(args: list[str], cwd: Path | None = None, timeout: int = 600, token: str | None = None,
         home: Path | None = None) -> str:
    env = child_env(token)
    if home is not None:
        env["HOME"] = str(home)    # graphify's global graph lives in $HOME/.graphify
    res = subprocess.run(
        args, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
    )
    if res.returncode != 0:
        tail = (res.stderr or res.stdout).strip().splitlines()[-8:]
        raise RuntimeError(f"{' '.join(args[:3])} failed ({res.returncode}): " + " | ".join(tail))
    return res.stdout


def _graphify(*args: str, timeout: int | None = None, home: Path | None = None) -> str:
    return _run([engine.python(), "-m", "graphify", *args], cwd=config.DATA_DIR,
                timeout=timeout or config.BUILD_TIMEOUT_SEC, home=home)


# ── paths ─────────────────────────────────────────────────────────────────────

def repo_root(k: str) -> Path:
    """Directory the MCP server's project_path points at (holds graphify-out/)."""
    entry = store.get(k)
    return Path(entry["path"]) if entry else config.REPOS_DIR / "_missing_"


def graph_html(k: str) -> Path:
    return repo_root(k) / "graphify-out" / "graph.html"


# ── queue ─────────────────────────────────────────────────────────────────────

def enqueue(k: str, action: str = "sync", force: bool = False) -> bool:
    """Queue work for a tracked entry (key "owner/repo@branch")."""
    pending_key = f"{action}:{k}"
    with _pending_lock:
        if pending_key in _pending:
            return False
        _pending.add(pending_key)
    if action == "sync":
        store.update(k, status="queued")
    _queue.put((action, k, force))
    return True


def enqueue_all(force: bool = False) -> int:
    return sum(enqueue(name, "sync", force) for name in store.all_repos())


def queue_size() -> int:
    return _queue.qsize()


# ── one repo ──────────────────────────────────────────────────────────────────

def _sync(k: str, force: bool) -> None:
    entry = store.get(k)
    if not entry:
        return
    full_name, branch = entry["full_name"], entry["branch"]
    root = Path(entry["path"])
    src = root / "src"
    token = config.token_for(full_name.split("/")[0])
    started = time.monotonic()
    store.update(k, status="syncing", error=None)

    if not (src / ".git").exists():
        shutil.rmtree(src, ignore_errors=True)
        src.parent.mkdir(parents=True, exist_ok=True)
        _run(["git", "clone", "--depth", "1", "--single-branch", "--branch", branch,
              f"https://github.com/{full_name}.git", str(src)], timeout=1800, token=token)
    else:
        _run(["git", "fetch", "--depth", "1", "origin", branch], cwd=src, timeout=1800, token=token)
        _run(["git", "reset", "--hard", "FETCH_HEAD"], cwd=src)
        _run(["git", "clean", "-fdq"], cwd=src)
    sha = _run(["git", "rev-parse", "HEAD"], cwd=src).strip()

    graph = root / "graphify-out" / "graph.json"
    if not force and sha == entry.get("last_sha") and graph.exists():
        store.update(k, status="ok", last_checked=store.now())
        return

    store.update(k, status="building")
    extract = ["extract", str(src), "--out", str(root)]
    if config.BUILD_MODE == "code-only":
        extract.append("--code-only")
    _graphify(*extract)

    cluster = ["cluster-only", str(root), "--graph", str(graph)]
    if not config.LLM_LABELS:
        cluster.append("--no-label")
    _graphify(*cluster)

    stats = json.loads(graph.read_text(encoding="utf-8"))
    store.update(
        k, status="ok", last_sha=sha, last_build=store.now(), last_checked=store.now(),
        nodes=len(stats.get("nodes", [])), edges=len(stats.get("links", stats.get("edges", []))),
        build_seconds=round(time.monotonic() - started, 1),
    )
    log(f"built {k} @ {sha[:8]}")
    enqueue_rebuilds(entry.get("groups", []))


# ── cross-repo graphs ─────────────────────────────────────────────────────────
# A cross-repo graph is always rebuilt from scratch from its members' graphs,
# never patched in place. graphify namespaces code nodes per tag, but some
# import/module nodes are shared by label with whichever member added them
# first; removing or re-adding that member would strip the others' edges to
# them. A full rebuild sidesteps that, so any branches (even several of one
# repo) can share a graph.

_EMPTY_GRAPH = {"directed": False, "multigraph": False, "graph": {}, "nodes": [], "links": []}


def _group_html(slug: str) -> None:
    if groups.graph(slug).exists():
        try:
            _graphify("export", "html", "--graph", str(groups.root(slug) / "graphify-out" / "graph.json"),
                      timeout=900)
        except RuntimeError as e:
            log(f"graph.html for group {slug}: {e}")


def enqueue_rebuilds(slugs) -> None:
    for slug in sorted(set(slugs)):
        if slug in store.groups():
            enqueue(slug, "rebuild_group")


def _rebuild_group(slug: str) -> None:
    if slug not in store.groups():
        return
    groups.ensure(slug)
    members = {k: v for k, v in sorted(store.members(slug).items())
               if (Path(v["path"]) / "graphify-out" / "graph.json").exists()}
    build_home = groups.root(slug) / ".rebuild-home"
    shutil.rmtree(build_home, ignore_errors=True)
    (build_home / ".graphify").mkdir(parents=True)
    for k, v in members.items():
        _graphify("global", "add", str(Path(v["path"]) / "graphify-out" / "graph.json"),
                  "--as", v["tag"], timeout=900, home=build_home)
    built = build_home / ".graphify"
    if not members:
        (built / "global-graph.json").write_text(json.dumps(_EMPTY_GRAPH), encoding="utf-8")
        (built / "global-manifest.json").write_text(json.dumps({"version": 1, "repos": {}}), encoding="utf-8")
    live = groups.graph(slug).parent
    live.mkdir(parents=True, exist_ok=True)
    # Manifest first, graph last: the MCP server reloads on the graph's mtime.
    for name in ("global-manifest.json", "global-graph.json"):
        os.replace(built / name, live / name)
    shutil.rmtree(build_home, ignore_errors=True)
    for k, v in store.all_repos().items():
        applied = [g for g in v.get("groups_in", []) if g != slug] + ([slug] if k in members else [])
        if applied != v.get("groups_in", []):
            store.update(k, groups_in=applied)
    _group_html(slug)
    log(f"rebuilt cross-repo graph {slug} from {len(members)} branch(es)")
    if _mcp_graph != groups.default_graph():
        restart_mcp()        # the default graph appeared or moved


def _drop_group(slug: str) -> None:
    if slug == store.DEFAULT_GROUP:
        return
    shutil.rmtree(groups.root(slug), ignore_errors=True)
    log(f"deleted cross-repo graph {slug}")
    if _mcp_graph and not _mcp_graph.exists():
        restart_mcp()


def _remove(k: str) -> None:
    entry = store.get(k)
    if not entry:
        return
    repos_dir = config.REPOS_DIR.resolve()
    root = Path(entry["path"]).resolve()
    if repos_dir in root.parents:
        shutil.rmtree(root, ignore_errors=True)
        parent = root.parent
        while parent != repos_dir and parent.exists() and not any(parent.iterdir()):
            parent.rmdir()
            parent = parent.parent
    store.remove(k)
    enqueue_rebuilds(set(entry.get("groups", [])) | set(entry.get("groups_in", [])))
    log(f"removed {k}")


def _worker_loop() -> None:
    while not _stop.is_set():
        try:
            action, k, force = _queue.get(timeout=1)
        except queue.Empty:
            continue
        with _pending_lock:
            _pending.discard(f"{action}:{k}")
        try:
            if action == "sync":
                _sync(k, force)
            elif action == "remove":
                _remove(k)
            elif action == "rebuild_group":
                _rebuild_group(k)
            elif action == "drop_group":
                _drop_group(k)
            elif action == "group_html":
                _group_html(k)
            elif action == "engine":
                engine.check_and_update(force)
        except Exception as e:  # keep the worker alive whatever one repo does
            log(f"{action} {k} failed: {e}")
            if action == "engine":
                store.set_meta("engine", state="error", error=str(e)[:2000])
                continue
            if action in ("drop_group", "group_html", "rebuild_group"):
                continue
            store.update(k, status="error", error=str(e)[:2000], last_checked=store.now())
        finally:
            _queue.task_done()


def _scheduler_loop() -> None:
    if config.SYNC_INTERVAL_MIN <= 0:
        return
    while not _stop.wait(config.SYNC_INTERVAL_MIN * 60):
        n = enqueue_all()
        if n:
            log(f"scheduled sync: {n} repo(s) queued")


# ── MCP server supervisor ─────────────────────────────────────────────────────

def mcp_running() -> bool:
    return _mcp_proc is not None and _mcp_proc.poll() is None


def mcp_uptime() -> float:
    return time.monotonic() - _mcp_started if mcp_running() else 0.0


def restart_mcp() -> None:
    """Stop the MCP server; its supervisor starts it again on the current engine."""
    if mcp_running():
        _mcp_proc.terminate()
        try:
            _mcp_proc.wait(15)
        except subprocess.TimeoutExpired:
            _mcp_proc.kill()


def _mcp_loop() -> None:
    """Run graphify's HTTP MCP server on the global graph; restart it if it dies.

    It reloads graph.json files by mtime on its own, so rebuilds need no restart.
    """
    global _mcp_proc, _mcp_started, _mcp_graph
    backoff = 2
    while not _stop.is_set():
        default = groups.default_graph()
        if default is None:
            _stop.wait(5)       # no cross-repo graph built yet
            continue
        _mcp_graph = default
        env = child_env()
        env["GRAPHIFY_API_KEY"] = config.API_KEY
        log(f"starting MCP server on :{config.MCP_PORT}")
        _mcp_started = time.monotonic()
        _mcp_proc = subprocess.Popen(
            [engine.python(), "-m", "graphify.serve", str(default),
             "--transport", "http", "--host", "0.0.0.0", "--port", str(config.MCP_PORT)],
            cwd=config.DATA_DIR, env=env, stdin=subprocess.DEVNULL,
        )
        started = time.monotonic()
        while _mcp_proc.poll() is None and not _stop.is_set():
            _stop.wait(2)
        if _stop.is_set():
            break
        if _mcp_proc.returncode in (-15, 143):     # we asked it to restart
            backoff = 2
            continue
        log(f"MCP server exited ({_mcp_proc.returncode}); restarting in {backoff}s")
        backoff = 2 if time.monotonic() - started > 60 else min(backoff * 2, 120)
        _stop.wait(backoff)


def _engine_loop() -> None:
    if not config.AUTO_UPDATE:
        return
    # First check soon after start, so a redeploy catches up quickly.
    if _stop.wait(120):
        return
    while True:
        enqueue("engine", "engine")
        if _stop.wait(config.UPDATE_INTERVAL_HOURS * 3600):
            return


def start() -> None:
    engine.reconcile()
    for slug in store.groups():
        groups.ensure(slug)
    # Rebuild every cross-repo graph once, which also repairs any merged
    # incrementally by older versions.
    enqueue_rebuilds(store.groups())
    for target in (_worker_loop, _scheduler_loop, _mcp_loop, _engine_loop):
        threading.Thread(target=target, daemon=True, name=target.__name__).start()
    # Catch up on anything never built or changed while the hub was down.
    enqueue_all()


def stop() -> None:
    _stop.set()
    if mcp_running():
        _mcp_proc.terminate()
        try:
            _mcp_proc.wait(10)
        except subprocess.TimeoutExpired:
            _mcp_proc.kill()


# ── GitHub API (repo picker) ──────────────────────────────────────────────────

def github_repos(max_pages: int = 5) -> list[dict]:
    """Repos the configured tokens can see, most recently pushed first."""
    out: dict[str, dict] = {}
    for token in config.all_tokens():
        for page in range(1, max_pages + 1):
            req = urllib.request.Request(
                f"https://api.github.com/user/repos?per_page=100&page={page}&sort=pushed"
                "&affiliation=owner,collaborator,organization_member",
                headers={"Authorization": f"Bearer {token}",
                         "Accept": "application/vnd.github+json",
                         "X-GitHub-Api-Version": "2022-11-28",
                         "User-Agent": "graphify-hub"},
            )
            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    batch = json.loads(resp.read())
            except Exception as e:  # one bad token shouldn't hide the others' repos
                log(f"repo list failed for a token: {e}")
                break
            for r in batch:
                out.setdefault(r["full_name"], {"full_name": r["full_name"],
                                                "default_branch": r.get("default_branch") or "main",
                                                "private": r.get("private", False)})
            if len(batch) < 100:
                break
    return list(out.values())


def github_branches(full_name: str, max_pages: int = 3) -> list[str]:
    """Branch names of one repo, using that owner's token."""
    token = config.token_for(full_name.split("/")[0])
    names: list[str] = []
    for page in range(1, max_pages + 1):
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": "graphify-hub"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(
            f"https://api.github.com/repos/{full_name}/branches?per_page=100&page={page}", headers=headers)
        with urllib.request.urlopen(req, timeout=20) as resp:
            batch = json.loads(resp.read())
        names += [b["name"] for b in batch]
        if len(batch) < 100:
            break
    return names
