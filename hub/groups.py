"""Where each cross-repo graph (group) lives on disk.

graphify keeps its merged "global" graph in $HOME/.graphify, so every group
gets its own HOME. The default group keeps the original location, so the MCP
server's default graph and existing setups don't move.

Each group also has a project folder with graphify-out/graph.json pointing at
its merged graph, so agents can query it with project_path like a repo.
"""
from __future__ import annotations

import os
from pathlib import Path

from . import config, store

GROUPS_DIR = config.DATA_DIR / "groups"


def home(slug: str) -> Path:
    if slug == store.DEFAULT_GROUP:
        return config.HOME_DIR
    return GROUPS_DIR / slug / "home"


def graph(slug: str) -> Path:
    """The merged graph file graphify writes for this group."""
    return home(slug) / ".graphify" / "global-graph.json"


def root(slug: str) -> Path:
    """project_path for querying this group over MCP."""
    return GROUPS_DIR / slug


def html(slug: str) -> Path:
    return root(slug) / "graphify-out" / "graph.html"


def ensure(slug: str) -> None:
    out = root(slug) / "graphify-out"
    out.mkdir(parents=True, exist_ok=True)
    home(slug).mkdir(parents=True, exist_ok=True)
    link = out / "graph.json"
    target = graph(slug)
    if link.is_symlink() and os.readlink(link) == str(target):
        return
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(target)


def default_graph() -> Path | None:
    """Graph the MCP server serves when a query has no project_path."""
    candidates = [graph(store.DEFAULT_GROUP)] + [graph(s) for s in store.groups() if s != store.DEFAULT_GROUP]
    return next((p for p in candidates if p.exists()), None)
