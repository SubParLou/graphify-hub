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

from . import config, engine, store, worker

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
.branch{display:grid;grid-template-columns:minmax(170px,1.3fr) 90px minmax(120px,.9fr) minmax(160px,1.3fr) auto;gap:12px;align-items:center;padding:10px 16px;border-bottom:1px solid var(--line)}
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
    star = ('<span class="xr" title="This branch is the one in the cross-repo graph">cross-repo</span>'
            if r.get("global") else "")
    err = f'<div class="err-text">{escape(r["error"])}</div>' if r.get("error") else ""
    sha = (r.get("last_sha") or "")[:8]
    sha_link = (f'<a class="mono dim" href="https://github.com/{escape(full_name)}/commit/{escape(r["last_sha"])}" '
                f'target="_blank">{escape(sha)}</a>' if sha else "")
    menu_items = [_post("/repos/sync", k, "Rebuild from scratch", "menu-item",
                        '<input type="hidden" name="force" value="1">')]
    if not r.get("global"):
        menu_items.append(_post("/repos/promote", k, "Use for cross-repo graph", "menu-item"))
    menu_items.append(_post("/repos/remove", k, "Remove branch", "menu-item danger",
                            confirm=f"Remove {full_name} @ {branch} and its graph?"))
    graph_btn = (f'<a class="btn" href="/graph?key={quote(k)}" target="_blank">Graph</a>'
                 if has_graph else '<span class="btn disabled">Graph</span>')
    return f"""<div class="branch">
      <div class="b-name"><span class="mono"><b>{escape(branch)}</b></span> {star}
        <div class="dim small">{sha_link}{" · " if sha else ""}built {escape(_ago(r.get("last_build")))}
          · checked {escape(_ago(r.get("last_checked")))}</div></div>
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
    groups: dict[str, list[tuple[str, dict]]] = {}
    for k, r in repos.items():
        groups.setdefault(r["full_name"], []).append((k, r))
    cards = []
    for full_name in sorted(groups, key=str.lower):
        branches = sorted(groups[full_name], key=lambda kv: (not kv[1].get("global"), kv[1]["branch"].lower()))
        n = len(branches)
        xr = next((r["branch"] for _, r in branches if r.get("global")), None)
        xr_note = (f'cross-repo graph uses <b class="mono">{escape(xr)}</b>' if xr
                   else '<span class="pending">no branch in the cross-repo graph</span>')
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
          {"" if xr else '<input type="hidden" name="global" value="1">'}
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
    in_global = json.dumps(sorted({r["full_name"].lower() for r in repos.values() if r.get("global")})).replace("<", "\\u003c")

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
  <p class="dim">Queries without <code>project_path</code> search all repos at once. For PR tools, also pass <code>repo: "owner/repo"</code>.</p></div>
<h2>Repositories</h2>{table}
<h2>Add a repository or branch</h2><div class="panel">
  <form method="post" action="/repos/add" class="row" id="addform">
    <input name="full_name" list="ghrepos" placeholder="owner/repo" size="36" required autocomplete="off">
    <datalist id="ghrepos">{options}</datalist>
    <input name="branch" list="ghbranches" placeholder="branch" value="main" size="24" required autocomplete="off">
    <datalist id="ghbranches"></datalist>
    <label class="dim"><input type="checkbox" name="global" value="1" checked> include in cross-repo graph</label>
    <button class="primary">Add &amp; build</button></form>
  <p class="dim" id="addhint">Pick a repo, then a branch. Add the same repo again with another branch to track both;
  each branch gets its own graph and project_path. Only one branch per repo can be in the cross-repo graph.</p></div>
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
const IN_GLOBAL = new Set({in_global});
const addForm = document.getElementById("addform");
addForm.full_name.addEventListener("change", async () => {{
  const repo = addForm.full_name.value.trim();
  if (DEFAULT_BRANCH[repo]) addForm.branch.value = DEFAULT_BRANCH[repo];
  addForm.global.checked = !IN_GLOBAL.has(repo.toLowerCase());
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
    form = await _form(request)
    name = form.get("full_name", "").removeprefix("https://github.com/").removesuffix(".git").strip("/")
    branch = form.get("branch") or "main"
    if not store.valid_name(name):
        return _back("Use the form owner/repo.")
    if not store.valid_branch(branch):
        return _back("That branch name isn't valid.")
    k, message = store.add(name, branch, in_global=form.get("global") == "1")
    if k:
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


async def promote_repo(request: Request):
    k, _ = await _entry_from_form(request)
    if not k:
        return _back("Unknown repo branch.")
    worker.enqueue(k, "promote")
    return _back(f"Switching the cross-repo graph to {k}.")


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
                         "engine": engine.status(), "repos": store.all_repos()})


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
            Route("/repos/promote", promote_repo, methods=["POST"]),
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
