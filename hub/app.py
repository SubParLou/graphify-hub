"""Dashboard, GitHub webhook and status API."""
from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime, timezone
import contextlib
import hmac
import json
import time
from html import escape
from urllib.parse import parse_qs, quote

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from . import config, engine, groups, store, worker

COOKIE = "hub_session"
PUBLIC = {"/login", "/healthz", "/webhook/github"}


def _session_token() -> str:
    return hmac.new(config.API_KEY.encode(), b"graphify-hub-session", hashlib.sha256).hexdigest()


def _authed(request: Request) -> bool:
    bearer = request.headers.get("authorization", "")
    if bearer.lower().startswith("bearer ") and hmac.compare_digest(bearer[7:].strip(), config.API_KEY):
        return True
    return hmac.compare_digest(request.cookies.get(COOKIE, ""), _session_token())


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        if request.url.path in PUBLIC or _authed(request):
            return await call_next(request)
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return RedirectResponse("/login", status_code=303)


async def _form_multi(request: Request) -> dict[str, list[str]]:
    body = (await request.body()).decode("utf-8", "replace")
    return {k: [x.strip() for x in v] for k, v in parse_qs(body).items()}


async def _form(request: Request) -> dict[str, str]:
    body = (await request.body()).decode("utf-8", "replace")
    return {k: v[0].strip() for k, v in parse_qs(body).items()}


def _back(msg: str = "") -> RedirectResponse:
    return RedirectResponse("/" + (f"?msg={quote(msg)}" if msg else ""), status_code=303)


# ── GitHub repo list (cached; the picker should not hit the API on every load) ─

_gh_cache: dict = {"at": 0.0, "repos": [], "error": None}


def _github_repos() -> tuple[list[dict], str | None]:
    if not config.all_tokens():
        return [], None
    if time.time() - _gh_cache["at"] > 300:
        try:
            _gh_cache.update(repos=worker.github_repos(), error=None)
        except Exception as e:
            _gh_cache["error"] = f"Could not list GitHub repos: {e}"
        _gh_cache["at"] = time.time()
    return _gh_cache["repos"], _gh_cache["error"]


# ── pages ─────────────────────────────────────────────────────────────────────

CSS = """
:root{--bg:#0f1115;--panel:#171a21;--line:#262b36;--text:#e6e8ee;--dim:#8b93a7;--acc:#5aa9ff;--ok:#3ecf8e;--warn:#f5b84b;--err:#ff6b6b}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 system-ui,-apple-system,Segoe UI,sans-serif}
main{max-width:1100px;margin:0 auto;padding:28px 20px}h1{font-size:20px;margin:0}h2{font-size:15px;margin:28px 0 10px;color:var(--dim);font-weight:600;text-transform:uppercase;letter-spacing:.04em}
header{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:8px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:16px}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:10px 8px;border-bottom:1px solid var(--line);vertical-align:top}th{color:var(--dim);font-weight:500;font-size:12px}
tr:last-child td{border-bottom:0}.dim{color:var(--dim)}.mono,code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px}
.badge{display:inline-block;padding:1px 8px;border-radius:99px;font-size:12px;border:1px solid var(--line)}
.ok{color:var(--ok)}.error{color:var(--err)}.queued,.syncing,.building,.pending,.removing{color:var(--warn)}
input,button{font:inherit;color:var(--text);background:#0c0e12;border:1px solid var(--line);border-radius:7px;padding:7px 10px}
button{cursor:pointer;background:#222836}button:hover{border-color:var(--acc)}button.primary{background:var(--acc);color:#06121f;border-color:var(--acc);font-weight:600}
button.danger:hover{border-color:var(--err);color:var(--err)}form.inline{display:inline}.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
a{color:var(--acc);text-decoration:none}a:hover{text-decoration:underline}.msg{margin:12px 0;padding:10px 12px;border-radius:8px;background:#1c2433;border:1px solid var(--line)}
pre{background:#0c0e12;border:1px solid var(--line);border-radius:8px;padding:12px;overflow:auto;white-space:pre-wrap;word-break:break-all}
.cmd{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:8px 0}.cmd-label{width:100%;color:var(--dim);font-size:12px}
.cmd code{flex:1;min-width:300px;background:#0c0e12;border:1px solid var(--line);border-radius:7px;padding:8px 10px;word-break:break-all}
.small{font-size:12px}.xr{display:inline-block;font-size:11px;padding:0 7px;border-radius:99px;color:var(--ok);border:1px solid #2d5a45;margin-left:4px}
.repo{padding:0;margin-bottom:14px;overflow:visible}.repo-head{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;padding:14px 16px;border-bottom:1px solid var(--line)}
.repo-name{font-size:15px;font-weight:600}.add-branch input{padding:5px 9px}.add-branch button{padding:5px 10px}
.branch{display:grid;grid-template-columns:minmax(150px,1.1fr) minmax(130px,1fr) 80px minmax(110px,.8fr) minmax(150px,1.2fr) auto;gap:12px;align-items:center;padding:10px 16px;border-bottom:1px solid var(--line)}
.branch:last-child{border-bottom:0}.branch:hover{background:#1a1e27}
.b-actions{display:flex;gap:6px;align-items:center;justify-content:flex-end}.b-actions button,.btn{padding:5px 10px;font-size:13px}
.btn{display:inline-block;color:var(--text);background:#222836;border:1px solid var(--line);border-radius:7px;text-decoration:none}.btn:hover{border-color:var(--acc);text-decoration:none}
.btn.disabled{opacity:.4;cursor:default}
button.path{background:none;border:0;padding:0;color:var(--dim);font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;text-align:left;word-break:break-all;cursor:copy}
button.path:hover{color:var(--acc)}
details.menu{position:relative}details.menu summary{list-style:none;cursor:pointer;padding:4px 10px;border:1px solid var(--line);border-radius:7px;background:#222836}
details.menu summary::-webkit-details-marker{display:none}
.menu-body{position:absolute;right:0;top:calc(100% + 4px);z-index:5;background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:4px;min-width:210px;box-shadow:0 8px 24px #0008}
.menu-body form{display:block}.menu-item{width:100%;text-align:left;background:none;border:0;padding:7px 10px;border-radius:6px}.menu-item:hover{background:#222836}
@media (max-width:900px){.branch{grid-template-columns:1fr 1fr}.b-actions{grid-column:1/-1;justify-content:flex-start}}
.b-groups{display:flex;flex-wrap:wrap;gap:4px}
.chip{font-size:11.5px;padding:2px 9px;border-radius:99px;background:none;color:var(--dim);border:1px dashed var(--line)}
.chip:hover{color:var(--text);border-color:var(--acc)}.chip.on{color:var(--ok);border:1px solid #2d5a45;background:#13261d}
.chip.pending{opacity:.6}
.group-row{display:grid;grid-template-columns:minmax(220px,2fr) 130px minmax(170px,1.2fr) auto;gap:12px;align-items:center;padding:12px 16px;border-bottom:1px solid var(--line)}
.group-foot{padding:12px 16px}
.err-text{color:var(--err);font-size:12px;max-width:420px;white-space:pre-wrap}
"""


def _page(title: str, body: str, refresh: bool = False) -> HTMLResponse:
    meta = '<meta http-equiv="refresh" content="10">' if refresh else ""
    return HTMLResponse(
        f'<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        f"{meta}<title>{escape(title)}</title><style>{CSS}</style></head><body><main>{body}</main></body></html>"
    )


def _ago(iso: str | None) -> str:
    if not iso:
        return "never"
    try:
        secs = (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds()
    except ValueError:
        return iso
    for unit, size in (("d", 86400), ("h", 3600), ("min", 60)):
        if secs >= size:
            return f"{int(secs // size)} {unit} ago"
    return "just now"


def _post(action: str, k: str, label: str, cls: str = "", extra: str = "", confirm: str = "") -> str:
    onsubmit = f' onsubmit="return confirm({escape(json.dumps(confirm))})"' if confirm else ""
    return (f'<form class="inline" method="post" action="{action}"{onsubmit}>'
            f'<input type="hidden" name="key" value="{escape(k)}">{extra}'
            f'<button class="{cls}">{label}</button></form>')


def _group_chips(k: str, r: dict) -> str:
    gs = store.groups()
    if not gs:
        return ""
    siblings = {g: other["branch"] for ok, other in store.branches_of(r["full_name"]).items()
                if ok != k for g in other.get("groups", [])}
    chips = []
    for slug, g in gs.items():
        on = slug in r.get("groups", [])
        pending = on != (slug in r.get("groups_in", []))
        if on:
            title = f"In the {g['name']} cross-repo graph. Click to take this branch out."
        elif slug in siblings:
            title = (f"Click to put this branch in {g['name']}; it replaces "
                     f"{siblings[slug]} there (one branch per repo per graph).")
        else:
            title = f"Click to add this branch to the {g['name']} cross-repo graph."
        cls = "chip on" if on else "chip"
        if pending:
            cls += " pending"
        chips.append(
            f'<form class="inline" method="post" action="/repos/group">'
            f'<input type="hidden" name="key" value="{escape(k)}"><input type="hidden" name="group" value="{escape(slug)}">'
            f'<input type="hidden" name="on" value="{"0" if on else "1"}">'
            f'<button class="{cls}" title="{escape(title)}">{"✓ " if on else "+ "}{escape(g["name"])}</button></form>')
    return "".join(chips)


_stats_cache: dict[str, tuple[float, dict]] = {}


def _graph_stats(path) -> dict:
    """Node/edge counts of a graph file, cached by mtime (merged graphs can be big)."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {}
    hit = _stats_cache.get(str(path))
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        stats = {"nodes": len(data.get("nodes", [])), "edges": len(data.get("links", data.get("edges", [])))}
    except (OSError, ValueError):
        stats = {}
    _stats_cache[str(path)] = (mtime, stats)
    return stats


def _render_groups(repos: dict[str, dict]) -> str:
    rows = []
    for slug, g in store.groups().items():
        mem = sorted(((r["full_name"], r["branch"]) for r in repos.values() if slug in r.get("groups", [])),
                     key=lambda x: x[0].lower())
        stats = _graph_stats(groups.graph(slug))
        size = (f'{stats["nodes"]:,} nodes · {stats["edges"]:,} edges' if stats else "empty")
        root = groups.root(slug)
        is_default = slug == store.DEFAULT_GROUP
        claude_md = (f'Use the graphify MCP tools (query_graph, get_node, get_neighbors, shortest_path) with '
                     f'project_path: "{root}" to search across the {g["name"]} repos '
                     f'({", ".join(f"{n}@{b}" for n, b in mem) or "none yet"}) before grepping or reading files.')
        mem_html = (", ".join(f'<span class="mono">{escape(n)}</span> <span class="dim">@ {escape(b)}</span>'
                              for n, b in mem) or '<span class="dim">no branches yet: use the chips on a branch</span>')
        graph_btn = (f'<a class="btn" href="/group-graph?slug={quote(slug)}" target="_blank">Graph</a>'
                     if groups.html(slug).exists() and mem else '<span class="btn disabled">Graph</span>')
        delete = ("" if is_default else
                  f'<form class="inline" method="post" action="/groups/delete" '
                  f'onsubmit="return confirm({escape(json.dumps("Delete the " + g["name"] + " cross-repo graph? Branches keep their own graphs."))})">'
                  f'<input type="hidden" name="group" value="{escape(slug)}"><button class="danger">Delete</button></form>')
        rows.append(f"""<div class="group-row">
      <div><b>{escape(g["name"])}</b>{' <span class="dim small">(default for queries without project_path)</span>' if is_default else ""}
        <div class="small">{mem_html}</div></div>
      <div class="dim small">{len(mem)} branch{"es" if len(mem) != 1 else ""}<div>{escape(size)}</div></div>
      <div><button type="button" class="path" data-copy="{escape(str(root))}" data-label="{escape(str(root))}"
           title="Click to copy this graph's project_path">{escape(str(root))}</button></div>
      <div class="b-actions">{graph_btn}
        <button type="button" data-copy="{escape(claude_md)}" data-label="CLAUDE.md">CLAUDE.md</button>{delete}</div>
    </div>""")
    create = """<form method="post" action="/groups/add" class="row group-new">
      <input name="name" placeholder="new cross-repo graph, e.g. Proper platform" size="34" required maxlength="60">
      <button class="primary">Create</button></form>"""
    return f'<div class="panel" style="padding:0">{"".join(rows)}<div class="group-foot">{create}</div></div>'


def _render_branch(k: str, r: dict) -> str:
    status = r.get("status", "pending")
    full_name, branch = r["full_name"], r["branch"]
    root = worker.repo_root(k)
    has_graph = worker.graph_html(k).exists()
    size = (f'{r["nodes"]:,} nodes · {r["edges"]:,} edges' if r.get("nodes") is not None
            else "not built yet")
    claude_md = (f'Use the graphify MCP tools (query_graph, get_node, get_neighbors, shortest_path) with '
                 f'project_path: "{root}" before grepping or reading files to '
                 f'understand how this codebase ({full_name}, branch {branch}) fits together.')
    chips = _group_chips(k, r)
    err = f'<div class="err-text">{escape(r["error"])}</div>' if r.get("error") else ""
    sha = (r.get("last_sha") or "")[:8]
    sha_link = (f'<a class="mono dim" href="https://github.com/{escape(full_name)}/commit/{escape(r["last_sha"])}" '
                f'target="_blank">{escape(sha)}</a>' if sha else "")
    menu_items = [_post("/repos/sync", k, "Rebuild from scratch", "menu-item",
                        '<input type="hidden" name="force" value="1">')]
    menu_items.append(_post("/repos/remove", k, "Remove branch", "menu-item danger",
                            confirm=f"Remove {full_name} @ {branch} and its graph?"))
    graph_btn = (f'<a class="btn" href="/graph?key={quote(k)}" target="_blank">Graph</a>'
                 if has_graph else '<span class="btn disabled">Graph</span>')
    return f"""<div class="branch">
      <div class="b-name"><span class="mono"><b>{escape(branch)}</b></span>
        <div class="dim small">{sha_link}{" · " if sha else ""}built {escape(_ago(r.get("last_build")))}
          · checked {escape(_ago(r.get("last_checked")))}</div></div>
      <div class="b-groups">{chips}</div>
      <div class="b-status"><span class="badge {escape(status)}">{escape(status)}</span>{err}</div>
      <div class="b-size dim small">{escape(size)}</div>
      <div class="b-path"><button type="button" class="path" data-copy="{escape(str(root))}" data-label="{escape(str(root))}"
           title="Click to copy this branch's project_path">{escape(str(root))}</button></div>
      <div class="b-actions">{graph_btn}
        <button type="button" data-copy="{escape(claude_md)}" data-label="CLAUDE.md">CLAUDE.md</button>
        {_post("/repos/sync", k, "Sync")}
        <details class="menu"><summary title="More">⋯</summary><div class="menu-body">{"".join(menu_items)}</div></details>
      </div></div>"""


def _render_repos(repos: dict[str, dict]) -> str:
    if not repos:
        return '<div class="panel"><p class="dim">No repos yet. Add one below.</p></div>'
    by_repo: dict[str, list[tuple[str, dict]]] = {}
    for k, r in repos.items():
        by_repo.setdefault(r["full_name"], []).append((k, r))
    cards = []
    for full_name in sorted(by_repo, key=str.lower):
        branches = sorted(by_repo[full_name], key=lambda kv: (not kv[1].get("groups"), kv[1]["branch"].lower()))
        n = len(branches)
        gnames = store.groups()
        uses = [f'{escape(gnames[g]["name"])} → <b class="mono">{escape(r["branch"])}</b>'
                for _, r in branches for g in r.get("groups", []) if g in gnames]
        xr_note = (" · ".join(uses) if uses else '<span class="pending">not in any cross-repo graph</span>')
        errors = sum(1 for _, r in branches if r.get("status") == "error")
        err_note = f' · <span class="error">{errors} failing</span>' if errors else ""
        dl = "br-" + hashlib.sha1(full_name.encode()).hexdigest()[:8]
        cards.append(f"""<div class="panel repo">
      <div class="repo-head">
        <div><a class="repo-name" href="https://github.com/{escape(full_name)}" target="_blank">{escape(full_name)}</a>
          <div class="dim small">{n} branch{"es" if n != 1 else ""} · {xr_note}{err_note}</div></div>
        <form class="row add-branch" method="post" action="/repos/add">
          <input type="hidden" name="full_name" value="{escape(full_name)}">
          <input name="branch" list="{dl}" data-repo="{escape(full_name)}" placeholder="add a branch…" size="22"
                 required autocomplete="off"><datalist id="{dl}"></datalist>
          <button>+ Add branch</button></form>
      </div>
      <div class="branches">{"".join(_render_branch(k, r) for k, r in branches)}</div></div>""")
    return "".join(cards)


async def login(request: Request):
    if request.method == "POST":
        key = (await _form(request)).get("key", "")
        if hmac.compare_digest(key, config.API_KEY):
            resp = RedirectResponse("/", status_code=303)
            resp.set_cookie(COOKIE, _session_token(), httponly=True, samesite="strict", max_age=60 * 60 * 24 * 30)
            return resp
        await asyncio.sleep(1)
        return _page("Graphify Hub", '<h1>Graphify Hub</h1><p class="error">Wrong key.</p>' + _login_form())
    return _page("Graphify Hub", "<h1>Graphify Hub</h1>" + _login_form())


def _login_form() -> str:
    return ('<form method="post" class="row" style="margin-top:16px"><input type="password" name="key" '
            'placeholder="HUB_API_KEY" autofocus size="40"><button class="primary">Sign in</button></form>')


async def logout(request: Request):
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(COOKIE)
    return resp


async def dashboard(request: Request):
    repos = store.all_repos()
    gh_repos, gh_error = _github_repos()
    host = request.url.hostname or "<truenas-host>"
    msg = request.query_params.get("msg")
    busy = (any(r.get("status") in ("queued", "syncing", "building", "removing") for r in repos.values())
            or engine.status().get("state", "") in ("checking", "testing") or engine.status().get("state", "").startswith("installing")
            or worker.queue_size() > 0)

    rows = []
    table = _render_repos(repos)

    options = "".join(f'<option value="{escape(g["full_name"])}">{escape(g["default_branch"])}'
                      f'{" · private" if g["private"] else ""}</option>' for g in gh_repos)
    branches = json.dumps({g["full_name"]: g["default_branch"] for g in gh_repos}).replace("<", "\\u003c")
    repo_groups: dict[str, list[str]] = {}
    for r in repos.values():
        repo_groups.setdefault(r["full_name"].lower(), []).extend(r.get("groups", []))
    in_groups = json.dumps(repo_groups).replace("<", "\\u003c")
    group_boxes = "".join(
        f'<label class="dim"><input type="checkbox" name="group" value="{escape(slug)}"'
        f'{" checked" if slug == store.DEFAULT_GROUP else ""}> {escape(g["name"])}</label>'
        for slug, g in store.groups().items())
    groups_panel = _render_groups(repos)

    url = f"http://{host}:{config.MCP_PORT}/mcp"
    masked = "•" * 12 + config.API_KEY[-4:]

    def cmd(key: str, scope: str = "") -> str:
        return (f'claude mcp add {scope}--transport http graphify {url} '
                f'--header "Authorization: Bearer {key}"')

    commands = {
        "project": (cmd(config.API_KEY), cmd(masked)),
        "user": (cmd(config.API_KEY, "--scope user "), cmd(masked, "--scope user ")),
    }
    cmd_rows = "".join(
        f"""<div class="cmd"><div class="cmd-label">{label}</div>
          <code class="mono" data-cmd="{k}">{escape(commands[k][1])}</code>
          <button type="button" class="primary" data-copy-cmd="{k}" data-label="Copy">Copy</button></div>"""
        for k, label in (("project", "This project only: run it inside the project folder"),
                         ("user", "Every project on this machine")))
    cmd_json = json.dumps({k: {"full": v[0], "masked": v[1]} for k, v in commands.items()}).replace("<", "\\u003c")

    eng = engine.status()
    eng_state = eng.get("state") or "not checked yet"
    eng_cls = "ok" if eng_state == "up to date" else ("error" if eng_state == "error" else "pending")
    eng_err = f'<div class="err-text">{escape(eng["error"])}</div>' if eng.get("error") else ""
    auto = (f"checks PyPI every {config.UPDATE_INTERVAL_HOURS:g} h and self-updates"
            if config.AUTO_UPDATE else "auto-update off (AUTO_UPDATE=0)")
    latest = eng.get("latest")
    eng_panel = f"""<div class="row" style="justify-content:space-between">
      <div><b>graphify {escape(eng.get("current") or "?")}</b>
        <span class="badge {eng_cls}">{escape(eng_state)}</span>
        <div class="dim">{escape(auto)} · latest on PyPI {escape(latest or "—")}
          · last check {escape(eng.get("last_check") or "never")}
          {f' · updated {escape(eng["last_update"])} from {escape(eng.get("previous") or "?")}' if eng.get("last_update") else ""}</div>
        {eng_err}</div>
      <form class="inline" method="post" action="/engine/check"><button>Check for update now</button></form></div>"""

    body = f"""
<header><h1>Graphify Hub</h1><div class="row">
  <span class="dim">MCP server: <b class="{'ok' if worker.mcp_running() else 'pending'}">{'running' if worker.mcp_running() else 'waiting for first graph'}</b>
  · queue {worker.queue_size()} · sync every {config.SYNC_INTERVAL_MIN or '—'} min · {escape(config.BUILD_MODE)}</span>
  <form class="inline" method="post" action="/sync-all"><button>Sync all</button></form>
  <a href="/logout">Sign out</a></div></header>
{f'<div class="msg">{escape(msg)}</div>' if msg else ''}
{f'<div class="msg error">{escape(gh_error)}</div>' if gh_error else ''}
<h2>Connect Claude Code</h2><div class="panel">
  {cmd_rows}
  <div class="row" style="margin-top:6px"><button type="button" id="reveal">Show key</button>
    <span class="dim">The copied command includes your hub key. Then add a repo's <b>CLAUDE.md line</b> (button below) to that project.</span></div>
  <p class="dim">Queries without <code>project_path</code> search the <b>Default</b> cross-repo graph. Use a cross-repo graph's
  <code>project_path</code> (below) to search that one, or a branch's to search just that branch. For PR tools, also pass <code>repo: "owner/repo"</code>.</p></div>
<h2>Cross-repo graphs</h2>{groups_panel}
<h2>Repositories</h2>{table}
<h2>Add a repository or branch</h2><div class="panel">
  <form method="post" action="/repos/add" class="row" id="addform">
    <input name="full_name" list="ghrepos" placeholder="owner/repo" size="36" required autocomplete="off">
    <datalist id="ghrepos">{options}</datalist>
    <input name="branch" list="ghbranches" placeholder="branch" value="main" size="24" required autocomplete="off">
    <datalist id="ghbranches"></datalist>
    <span class="dim small">cross-repo graphs:</span> {group_boxes}
    <button class="primary">Add &amp; build</button></form>
  <p class="dim" id="addhint">Pick a repo, then a branch. Add the same repo again with another branch to track both;
  each branch gets its own graph and project_path. A cross-repo graph holds one branch per repo; picking another branch
  of the same repo for it moves it.</p></div>
<h2>Graphify engine</h2><div class="panel">{eng_panel}</div>
<script>
const CMDS = {cmd_json};
let shown = false;
function copyText(text, btn) {{
  const done = () => {{ btn.textContent = "Copied"; setTimeout(() => btn.textContent = btn.dataset.label, 1500); }};
  const fallback = () => {{
    const ta = document.createElement("textarea");
    ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.appendChild(ta); ta.select();
    let ok = false; try {{ ok = document.execCommand("copy"); }} catch (e) {{}}
    ta.remove();
    if (ok) done(); else {{ btn.textContent = "Copy failed"; }}
  }};
  if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(text).then(done, fallback);
  else fallback();
}}
const DEFAULT_BRANCH = {branches};
const IN_GROUPS = {in_groups};
const addForm = document.getElementById("addform");
addForm.full_name.addEventListener("change", async () => {{
  const repo = addForm.full_name.value.trim();
  if (DEFAULT_BRANCH[repo]) addForm.branch.value = DEFAULT_BRANCH[repo];
  const taken = IN_GROUPS[repo.toLowerCase()] || [];
  addForm.querySelectorAll('input[name="group"]').forEach(cb => cb.checked = cb.value === "default" && !taken.includes("default"));
  const dl = document.getElementById("ghbranches");
  dl.innerHTML = "";
  if (!/^[^/\\s]+\\/[^/\\s]+$/.test(repo)) return;
  try {{
    const res = await fetch("/api/branches?repo=" + encodeURIComponent(repo));
    if (!res.ok) return;
    for (const b of (await res.json()).branches) {{
      const o = document.createElement("option"); o.value = b; dl.appendChild(o);
    }}
  }} catch (e) {{}}
}});
document.querySelectorAll("input[data-repo]").forEach(inp => inp.addEventListener("focus", async () => {{
  const dl = document.getElementById(inp.getAttribute("list"));
  if (dl.dataset.loaded) return;
  dl.dataset.loaded = "1";
  try {{
    const res = await fetch("/api/branches?repo=" + encodeURIComponent(inp.dataset.repo));
    if (res.ok) for (const b of (await res.json()).branches) {{
      const o = document.createElement("option"); o.value = b; dl.appendChild(o);
    }}
  }} catch (e) {{}}
}}, {{once: false}}));
document.addEventListener("click", e => document.querySelectorAll("details.menu[open]").forEach(d => {{ if (!d.contains(e.target)) d.open = false; }}));
document.querySelectorAll("[data-copy-cmd]").forEach(b => b.addEventListener("click", () => copyText(CMDS[b.dataset.copyCmd].full, b)));
document.querySelectorAll("[data-copy]").forEach(b => b.addEventListener("click", () => copyText(b.dataset.copy, b)));
document.getElementById("reveal").addEventListener("click", e => {{
  shown = !shown;
  document.querySelectorAll("[data-cmd]").forEach(c => c.textContent = CMDS[c.dataset.cmd][shown ? "full" : "masked"]);
  e.target.textContent = shown ? "Hide key" : "Show key";
}});
</script>"""
    return _page("Graphify Hub", body, refresh=busy)


async def add_repo(request: Request):
    multi = await _form_multi(request)
    form = {k: v[0] for k, v in multi.items()}
    name = form.get("full_name", "").removeprefix("https://github.com/").removesuffix(".git").strip("/")
    branch = form.get("branch") or "main"
    if not store.valid_name(name):
        return _back("Use the form owner/repo.")
    if not store.valid_branch(branch):
        return _back("That branch name isn't valid.")
    k, message = store.add(name, branch, groups=[g for g in multi.get("group", []) if g in store.groups()])
    if k:
        for ok, other in store.branches_of(name).items():   # siblings a group was moved away from
            if ok != k and set(other.get("groups", [])) != set(other.get("groups_in", [])):
                worker.enqueue(ok, "groups")
        worker.enqueue(k, "sync", force=True)
    return _back(message)


async def _entry_from_form(request: Request) -> tuple[str | None, dict]:
    form = await _form(request)
    k = form.get("key", "")
    return (k if store.get(k) else None), form


async def sync_repo(request: Request):
    k, form = await _entry_from_form(request)
    if not k:
        return _back("Unknown repo branch.")
    worker.enqueue(k, "sync", force=form.get("force") == "1")
    return _back(f"Queued {k}.")


async def remove_repo(request: Request):
    k, _ = await _entry_from_form(request)
    if k:
        store.update(k, status="removing")
        worker.enqueue(k, "remove")
    return _back(f"Removing {k}." if k else "Unknown repo branch.")


async def set_group(request: Request):
    k, form = await _entry_from_form(request)
    slug = form.get("group", "")
    if not k or slug not in store.groups():
        return _back("Unknown branch or cross-repo graph.")
    entry = store.get(k)
    name = store.group_name(slug)
    if form.get("on") == "1":
        sibling_keys = [ok for ok, o in store.branches_of(entry["full_name"]).items() if ok != k and slug in o["groups"]]
        moved = store.join_group(k, slug)
        for ok in sibling_keys:              # take the old branch out first
            worker.enqueue(ok, "groups")
        worker.enqueue(k, "groups")
        msg = f"Adding {k} to {name}" + (f" (replacing {moved})." if moved else ".")
    else:
        store.leave_group(k, slug)
        worker.enqueue(k, "groups")
        msg = f"Taking {k} out of {name}."
    return _back(msg)


async def add_group(request: Request):
    slug, message = store.add_group((await _form(request)).get("name", ""))
    if slug:
        groups.ensure(slug)
    return _back(message)


async def delete_group(request: Request):
    slug = (await _form(request)).get("group", "")
    if slug == store.DEFAULT_GROUP or slug not in store.groups():
        return _back("That cross-repo graph can't be deleted.")
    name = store.group_name(slug)
    store.forget_group(slug)
    worker.enqueue(slug, "drop_group")
    return _back(f"Deleted the {name} cross-repo graph. Its branches keep their own graphs.")


async def group_graph_view(request: Request):
    slug = request.query_params.get("slug", "")
    path = groups.html(slug) if slug in store.groups() else None
    if not path or not path.exists():
        return Response("No graph for that cross-repo graph yet.", status_code=404)
    return FileResponse(path, media_type="text/html",
                        headers={"Content-Security-Policy": "sandbox allow-scripts allow-popups"})


_branch_cache: dict[str, tuple[float, list[str]]] = {}


async def api_branches(request: Request):
    repo = request.query_params.get("repo", "")
    if not store.valid_name(repo):
        return JSONResponse({"error": "bad repo"}, status_code=400)
    hit = _branch_cache.get(repo.lower())
    if not hit or time.time() - hit[0] > 120:
        try:
            names = await asyncio.to_thread(worker.github_branches, repo)
        except Exception as e:
            return JSONResponse({"error": str(e)[:200], "branches": []}, status_code=502)
        hit = _branch_cache[repo.lower()] = (time.time(), names)
    return JSONResponse({"branches": hit[1]})


async def engine_check(request: Request):
    worker.enqueue("engine", "engine", force=False)
    return _back("Checking PyPI for a graphify update; this page refreshes when it's done.")


async def sync_all(request: Request):
    return _back(f"Queued {worker.enqueue_all()} repo(s).")


async def graph_view(request: Request):
    k = request.query_params.get("key", "")
    path = worker.graph_html(k) if store.get(k) else None
    if not path or not path.exists():
        return Response("No graph for that repo branch yet.", status_code=404)
    # Sandboxed: the page's scripts run in an opaque origin, so they can't use
    # the dashboard session cookie or post to the dashboard.
    return FileResponse(path, media_type="text/html",
                        headers={"Content-Security-Policy": "sandbox allow-scripts allow-popups"})


async def api_status(request: Request):
    return JSONResponse({"mcp_running": worker.mcp_running(), "queue": worker.queue_size(),
                         "engine": engine.status(), "groups": store.groups(),
                         "repos": store.all_repos()})


async def webhook(request: Request):
    if not config.WEBHOOK_SECRET:
        return JSONResponse({"error": "webhooks disabled (WEBHOOK_SECRET not set)"}, status_code=404)
    body = await request.body()
    expected = "sha256=" + hmac.new(config.WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(request.headers.get("x-hub-signature-256", ""), expected):
        return JSONResponse({"error": "bad signature"}, status_code=401)
    event = request.headers.get("x-github-event", "")
    if event == "ping":
        return JSONResponse({"ok": True, "pong": True})
    if event != "push":
        return JSONResponse({"ok": True, "ignored": event})
    payload = json.loads(body)
    full = (payload.get("repository") or {}).get("full_name", "")
    tracked = store.branches_of(full)
    if not tracked:
        return JSONResponse({"ok": True, "ignored": "repo not tracked"})
    hits = [k for k, v in tracked.items() if payload.get("ref") == f"refs/heads/{v['branch']}"]
    if not hits:
        return JSONResponse({"ok": True, "ignored": "branch not tracked"})
    for k in hits:
        worker.enqueue(k, "sync")
    return JSONResponse({"ok": True, "queued": hits})


async def healthz(request: Request):
    return JSONResponse({"ok": True})


@contextlib.asynccontextmanager
async def lifespan(app):
    worker.start()
    yield
    worker.stop()


def create_app() -> Starlette:
    return Starlette(
        routes=[
            Route("/", dashboard),
            Route("/login", login, methods=["GET", "POST"]),
            Route("/logout", logout),
            Route("/repos/add", add_repo, methods=["POST"]),
            Route("/repos/sync", sync_repo, methods=["POST"]),
            Route("/repos/remove", remove_repo, methods=["POST"]),
            Route("/repos/group", set_group, methods=["POST"]),
            Route("/groups/add", add_group, methods=["POST"]),
            Route("/groups/delete", delete_group, methods=["POST"]),
            Route("/group-graph", group_graph_view),
            Route("/api/branches", api_branches),
            Route("/sync-all", sync_all, methods=["POST"]),
            Route("/engine/check", engine_check, methods=["POST"]),
            Route("/graph", graph_view),
            Route("/api/status", api_status),
            Route("/webhook/github", webhook, methods=["POST"]),
            Route("/healthz", healthz),
        ],
        middleware=[Middleware(AuthMiddleware)],
        lifespan=lifespan,
    )
