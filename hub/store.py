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

DEFAULT_GROUP = "default"
GROUP_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")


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
        # v2 entries had one "global" flag; v3 has named cross-repo graphs.
        # "groups" is what the user picked, "groups_in" what is applied.
        for v in _repos.values():
            if "groups" not in v:
                v["groups"] = [DEFAULT_GROUP] if v.pop("global", False) else []
                v["groups_in"] = list(v["groups"])
                migrated = True
        if DEFAULT_GROUP not in _meta.setdefault("groups", {}):
            _meta["groups"][DEFAULT_GROUP] = {"name": "Default", "created": now()}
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


def add(full_name: str, branch: str, groups: list[str]) -> tuple[str | None, str]:
    """Track a repo branch. Returns (key, message); key is None if refused."""
    k = key(full_name, branch)
    with _lock:
        if k in _repos:
            return None, f"{full_name} @ {branch} is already tracked."
        owner, repo = full_name.split("/")
        path = config.REPOS_DIR / owner / f"{repo}@{_branch_slug(branch)}"
        if any(v.get("path") == str(path) for v in _repos.values()):
            path = path.with_name(path.name + "-" + hashlib.sha1(branch.encode()).hexdigest()[:6])
        _repos[k] = {"full_name": full_name, "branch": branch, "path": str(path), "tag": k,
                     "groups": [], "groups_in": [], "added": now(), "status": "pending"}
        notes = []
        for g in groups:
            moved = join_group(k, g, save=False)
            if moved:
                notes.append(f"{group_name(g)} now uses {branch} instead of {moved}")
        _save()
        tail = (" " + "; ".join(notes) + ".") if notes else ""
        return k, f"Added {full_name} @ {branch}; first build queued.{tail}"


# ── cross-repo graphs (groups) ────────────────────────────────────────────────

def groups() -> dict[str, dict]:
    with _lock:
        gs = dict(_meta.get("groups", {}))
    return dict(sorted(gs.items(), key=lambda kv: (kv[0] != DEFAULT_GROUP, kv[1]["name"].lower())))


def group_name(slug: str) -> str:
    return groups().get(slug, {}).get("name", slug)


def add_group(name: str) -> tuple[str | None, str]:
    name = " ".join(name.split())[:60]
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40]
    if not name or not GROUP_SLUG_RE.match(slug or "-"):
        return None, "Give the cross-repo graph a name with letters or numbers."
    with _lock:
        if slug in _meta.setdefault("groups", {}):
            return None, f"A cross-repo graph called {name!r} already exists."
        _meta["groups"][slug] = {"name": name, "created": now()}
        _save()
    return slug, f"Created cross-repo graph {name!r}. Add branches to it with the chips on each branch."


def forget_group(slug: str) -> None:
    """Drop a group from the store (the worker removes its files)."""
    with _lock:
        _meta.get("groups", {}).pop(slug, None)
        for v in _repos.values():
            v["groups"] = [g for g in v.get("groups", []) if g != slug]
            v["groups_in"] = [g for g in v.get("groups_in", []) if g != slug]
        _save()


def members(slug: str) -> dict[str, dict]:
    with _lock:
        return {k: dict(v) for k, v in _repos.items() if slug in v.get("groups", [])}


def join_group(k: str, slug: str, save: bool = True) -> str | None:
    """Put entry k in group slug. A group holds one branch per repo, so a sibling
    branch already in it is taken out. Returns that sibling's branch, if any."""
    with _lock:
        entry = _repos.get(k)
        if not entry or slug not in _meta.get("groups", {}) or slug in entry["groups"]:
            return None
        moved = None
        for ok, other in _repos.items():
            if ok != k and other["full_name"].lower() == entry["full_name"].lower() and slug in other["groups"]:
                other["groups"] = [g for g in other["groups"] if g != slug]
                moved = other["branch"]
        entry["groups"] = entry["groups"] + [slug]
        if save:
            _save()
        return moved


def leave_group(k: str, slug: str) -> None:
    with _lock:
        entry = _repos.get(k)
        if entry and slug in entry["groups"]:
            entry["groups"] = [g for g in entry["groups"] if g != slug]
            _save()


def update(k: str, **fields) -> None:
    with _lock:
        if k in _repos:
            _repos[k].update(fields)
            _save()


def remove(k: str) -> None:
    with _lock:
        _repos.pop(k, None)
        _save()
