"""Self-updating graphify engine.

The image ships a pinned graphifyy. Every UPDATE_INTERVAL_HOURS the hub asks
PyPI for the latest release; if it's newer, it installs it into a fresh venv
under /data/engine (layered on the image's packages), smoke-tests a real build
with it, then atomically points /data/engine/current at it, restarts the MCP
server and rebuilds every graph. If anything fails it keeps, or rolls back to,
the engine that was working.

All of this runs on the worker thread (queued like a repo sync), so an update
never overlaps a build.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from . import config, store

ENGINE_DIR = config.DATA_DIR / "engine"
CURRENT = ENGINE_DIR / "current"
PACKAGE = "graphifyy"


def log(msg: str) -> None:
    print(f"[hub] engine: {msg}", flush=True)


def python() -> str:
    """Interpreter that runs graphify: the updated venv if present, else the image's."""
    py = CURRENT / "bin" / "python"
    return str(py) if py.exists() else sys.executable


def version_of(py: str) -> str:
    out = subprocess.run(
        [py, "-c", f"import importlib.metadata as m; print(m.version('{PACKAGE}'))"],
        capture_output=True, text=True, timeout=60,
    )
    return out.stdout.strip() if out.returncode == 0 else "unknown"


def _vkey(v: str) -> tuple:
    try:
        from packaging.version import Version
        return (0, Version(v))
    except Exception:
        return (1, tuple(int(p) if p.isdigit() else 0 for p in v.split(".")))


def newer(a: str, b: str) -> bool:
    """True if version a is newer than version b."""
    if b in ("", "unknown"):
        return True
    return _vkey(a) > _vkey(b)


def latest_release() -> str:
    req = urllib.request.Request(f"https://pypi.org/pypi/{PACKAGE}/json",
                                 headers={"User-Agent": "graphify-hub"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())["info"]["version"]


def reconcile() -> str:
    """At startup: if the image now ships a newer graphify than the self-installed
    one (e.g. after pulling a new image), drop the self-installed one."""
    image_v = version_of(sys.executable)
    if CURRENT.exists():
        venv_v = version_of(python())
        if not newer(venv_v, image_v):
            log(f"image ships {image_v}, self-installed is {venv_v}; using the image's")
            _point_current_at(None)
    current = version_of(python())
    _set(current=current)
    return current


def status() -> dict:
    return store.get_meta("engine")


def _set(**fields) -> None:
    store.set_meta("engine", **fields)


def _run(args: list[str], timeout: int, env: dict | None = None) -> None:
    res = subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                         errors="replace", timeout=timeout, env=env, stdin=subprocess.DEVNULL)
    if res.returncode != 0:
        lines = [ln.strip()[:240] for ln in (res.stderr or res.stdout).strip().splitlines() if ln.strip()]
        raise RuntimeError(f"{Path(args[0]).name} {' '.join(args[1:4])} failed: " + " | ".join(lines[-3:]))


def _smoke_test(py: str, env: dict) -> int:
    """Build a tiny graph with the candidate engine. Returns its node count."""
    smoke = ENGINE_DIR / "smoke"
    shutil.rmtree(smoke, ignore_errors=True)
    src = smoke / "src"
    src.mkdir(parents=True)
    (src / "app.py").write_text(
        "def load(path):\n    return open(path).read()\n\n"
        "def main():\n    return load('x.txt').upper()\n", encoding="utf-8")
    (src / "util.js").write_text(
        "export function add(a, b) { return a + b }\n"
        "export function twice(a) { return add(a, a) }\n", encoding="utf-8")
    _run([py, "-m", "graphify", "extract", str(src), "--out", str(smoke), "--code-only"], 600, env)
    graph = smoke / "graphify-out" / "graph.json"
    _run([py, "-m", "graphify", "cluster-only", str(smoke), "--graph", str(graph), "--no-label"], 600, env)
    _run([py, "-c", "import graphify.serve"], 120, env)
    nodes = len(json.loads(graph.read_text(encoding="utf-8")).get("nodes", []))
    if nodes < 3:
        raise RuntimeError(f"smoke build produced only {nodes} nodes")
    shutil.rmtree(smoke, ignore_errors=True)
    return nodes


def _point_current_at(target: Path | None) -> None:
    """Atomically repoint `current` (None = fall back to the image's engine)."""
    if target is None:
        if CURRENT.is_symlink() or CURRENT.exists():
            CURRENT.unlink()
        return
    tmp = ENGINE_DIR / "current.new"
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    tmp.symlink_to(target.name)          # relative, so it survives a different mount path
    os.replace(tmp, CURRENT)


def _wait_for_mcp(seconds: int = 45) -> bool:
    from . import worker
    from . import groups
    if groups.default_graph() is None:
        return True                       # nothing to serve yet; can't judge
    deadline = time.monotonic() + seconds
    time.sleep(5)
    while time.monotonic() < deadline:
        if worker.mcp_running() and worker.mcp_uptime() >= 10:
            return True
        time.sleep(2)
    return False


def check_and_update(force: bool = False) -> None:
    from . import worker

    current_py = python()
    current = version_of(current_py)
    _set(current=current, last_check=store.now(), state="checking", error=None)
    try:
        latest = latest_release()
    except Exception as e:
        _set(state="error", error=f"PyPI check failed: {e}")
        log(f"PyPI check failed: {e}")
        return
    _set(latest=latest)
    if not force and not newer(latest, current):
        _set(state="up to date")
        return

    log(f"updating {current} -> {latest}")
    _set(state=f"installing {latest}")
    ENGINE_DIR.mkdir(parents=True, exist_ok=True)
    target = ENGINE_DIR / f"{PACKAGE}-{latest}"
    previous = CURRENT.resolve() if CURRENT.is_symlink() else None
    env = worker.child_env()
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env["PIP_CACHE_DIR"] = str(ENGINE_DIR / ".pip-cache")
    try:
        if target != previous:
            shutil.rmtree(target, ignore_errors=True)
            _run([sys.executable, "-m", "venv", "--system-site-packages", str(target)], 300, env)
        py = str(target / "bin" / "python")
        _run([py, "-m", "pip", "install", "--upgrade", f"{PACKAGE}[mcp]=={latest}"], 1200, env)
        got = version_of(py)
        if got != latest:
            raise RuntimeError(f"installed {got}, expected {latest}")
        _set(state="testing")
        nodes = _smoke_test(py, env)
        log(f"{latest} passed the smoke build ({nodes} nodes)")
    except Exception as e:
        if target != previous:
            shutil.rmtree(target, ignore_errors=True)
        _set(state="error", error=f"update to {latest} failed, still on {current}: {e}"[:2000])
        log(f"update to {latest} failed: {e}")
        return

    _point_current_at(target)
    worker.restart_mcp()
    if not _wait_for_mcp():
        _point_current_at(previous)
        worker.restart_mcp()
        _set(state="error", error=f"MCP server didn't stay up on {latest}; rolled back to {current}")
        log(f"MCP server unhealthy on {latest}; rolled back to {current}")
        return

    for old in ENGINE_DIR.glob(f"{PACKAGE}-*"):
        if old not in (target, previous):
            shutil.rmtree(old, ignore_errors=True)
    _set(state="up to date", current=latest, previous=current, last_update=store.now(), error=None)
    queued = worker.enqueue_all(force=True)
    log(f"now on {latest}; rebuilding {queued} repo(s) with it")
