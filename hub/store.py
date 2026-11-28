"""Tracked repos and their build status, persisted to one JSON file."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from datetime import datetime, timezone

from . import config

FULL_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")

_lock = threading.RLock()
_repos: dict[str, dict] = {}
_meta: dict[str, dict] = {}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def valid_name(full_name: str) -> bool:
    return bool(FULL_NAME_RE.match(full_name)) and ".." not in full_name


def valid_branch(branch: str) -> bool:
    return bool(BRANCH_RE.match(branch)) and ".." not in branch and not branch.startswith(("-", "/"))


def load() -> None:
    with _lock:
        _repos.clear()
        _meta.clear()
        if config.STATE_FILE.exists():
            data = json.loads(config.STATE_FILE.read_text(encoding="utf-8"))
            _repos.update(data.get("repos", {}))
            _meta.update(data.get("meta", {}))
        # v1 entries were keyed "owner/repo" with one branch. Re-key them as
        # "owner/repo@branch" but keep their folder and global-graph tag, so
        # existing project_paths keep working.
        migrated = False
        for old in [k for k, v in _repos.items() if "full_name" not in v]:
            v = _repos.pop(old)
            _repos[key(old, v["branch"])] = {**v, "full_name": old, "path": str(config.REPOS_DIR / old),
                                             "tag": old, "global": True}
            migrated = True
        if migrated:
            _save()
        # A build interrupted by a restart is not still running.
        for r in _repos.values():
            if r.get("status") in ("queued", "syncing", "building"):
                r["status"] = "pending"


def _save() -> None:
    tmp = config.STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"repos": _repos, "meta": _meta}, indent=2), encoding="utf-8")
    os.replace(tmp, config.STATE_FILE)


def get_meta(key: str) -> dict:
    with _lock:
        return dict(_meta.get(key, {}))


def set_meta(key: str, **fields) -> None:
    with _lock:
        _meta.setdefault(key, {}).update(fields)
        _save()


def key(full_name: str, branch: str) -> str:
    return f"{full_name}@{branch}"


def all_repos() -> dict[str, dict]:
    with _lock:
        return {k: dict(v) for k, v in sorted(_repos.items(), key=lambda kv: kv[0].lower())}


def get(k: str) -> dict | None:
    with _lock:
        r = _repos.get(k)
        return dict(r) if r else None


def branches_of(full_name: str) -> dict[str, dict]:
    with _lock:
        return {k: dict(v) for k, v in _repos.items() if v["full_name"].lower() == full_name.lower()}


def _branch_slug(branch: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "-", branch)[:80]


def add(full_name: str, branch: str, in_global: bool) -> tuple[str | None, str]:
    """Track a repo branch. Returns (key, message); key is None if refused."""
    k = key(full_name, branch)
    with _lock:
        if k in _repos:
            return None, f"{full_name} @ {branch} is already tracked."
        siblings = branches_of(full_name)
        note = ""
        if in_global and any(v.get("global") for v in siblings.values()):
            in_global = False
            note = " Another branch of this repo is in the cross-repo graph, so this one isn't."
        owner, repo = full_name.split("/")
        path = config.REPOS_DIR / owner / f"{repo}@{_branch_slug(branch)}"
        if any(v.get("path") == str(path) for v in _repos.values()):
            path = path.with_name(path.name + "-" + hashlib.sha1(branch.encode()).hexdigest()[:6])
        _repos[k] = {"full_name": full_name, "branch": branch, "path": str(path), "tag": k,
                     "global": in_global, "added": now(), "status": "pending"}
        _save()
        return k, f"Added {full_name} @ {branch}; first build queued.{note}"


def update(k: str, **fields) -> None:
    with _lock:
        if k in _repos:
            _repos[k].update(fields)
            _save()


def remove(k: str) -> None:
    with _lock:
        _repos.pop(k, None)
        _save()
