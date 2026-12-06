"""mokosh web UI — Flask API + static pages (mokosh/ui/webui, no build step). mokosh gathers the
dataset; simargl, gamayun and svitovyd only read it, so the Setup form and the ingest live here.

Start:  mokosh ui [--port 8093] [--bind 127.0.0.1] [--root FOLDER]

A dataset is a folder <project folder>/.mokosh/<name>/ with project.yaml (layout.py; or an earlier
.simargl/project.yaml): those under the folder the UI was started in, and those remembered in
~/.mokosh/projects.json once opened or set up here (`mokosh init` remembers them too). In the API a
dataset is named by its folder ("folder": <project folder>/.mokosh/<name>); a project folder holding
one dataset is taken for it.

  GET  /api/projects                         known datasets
  POST /api/projects/open   {path}           remember a dataset (its folder, or a project folder: all of its)
  POST /api/mask_preview    {folder, repo, branch, mask, keys}   every commit mask tried on the last commits
  POST /api/init            {folder, overwrite, form}            write <folder>/.mokosh/<form.name>/project.yaml
  POST /api/status          {folder}         project.yaml (tokens masked), ingest_state.yaml, what the db holds
  POST /api/ingest          {folder, phase, force}               mokosh ingest as a job -> {job}
  GET  /api/jobs/<id>                        {status, log, error}
"""
from __future__ import annotations

import json
import re
import os
import subprocess
import sys
import threading
import traceback
import uuid
from pathlib import Path
from urllib.parse import quote

from flask import Flask, jsonify, request, send_file, send_from_directory

from .. import layout
from . import transfer
from .netguard import Guard

UI_DIR = Path(__file__).parent / "webui"
HOME = Path(os.environ.get("MOKOSH_HOME") or Path.home() / ".mokosh")     # MOKOSH_HOME: for the tests
REGISTRY = HOME / "projects.json"
STORE = layout.STORE
LEGACY_STORE = layout.LEGACY_STORE
SKIP = {".git", "node_modules", "venv", ".venv", "__pycache__", "build", "dist", "target", ".idea"}
SECRET = ("token", "password", "secret")

_start = None
_jobs = {}


# ── projects ─────────────────────────────────────────────────────────────────

def _registry() -> list:
    try:
        return [p for p in json.loads(REGISTRY.read_text(encoding="utf-8")) if isinstance(p, str)]
    except (OSError, ValueError):
        return []


def remember(folder: str):
    """Put a dataset folder (.mokosh/<name>) first in ~/.mokosh/projects.json (mokosh init calls it too)."""
    p = os.path.abspath(folder)
    rest = [x for x in _registry() if _same(x) != _same(p)]
    try:
        HOME.mkdir(parents=True, exist_ok=True)
        REGISTRY.write_text(json.dumps([p] + rest[:49], indent=1), encoding="utf-8")
    except OSError:
        pass


def _same(path: str) -> str:
    """One key per folder: c:/x and C:/X are the same folder on Windows."""
    return os.path.normcase(os.path.abspath(path))


def _folder_of(path: str) -> str:
    """A project folder from what was typed: the folder itself, its .mokosh, or a dataset folder in it."""
    p = os.path.abspath(os.path.normpath((path or "").strip().strip('"')))
    if layout.is_store(p):
        return layout.base_of(p)
    if os.path.basename(p) == STORE:
        return os.path.dirname(p)
    return p


def _stores(path: str) -> list:
    """The datasets a remembered / found path stands for: itself, or every one of a project folder."""
    p = os.path.abspath(path)
    return [p] if layout.is_store(p) else layout.stores_in(p)


def _discover(start, max_depth=4) -> list:
    out = []
    if not start or not os.path.isdir(start):
        return out
    base = len(Path(start).parts)
    for dirpath, dirnames, _ in os.walk(start):
        if len(Path(dirpath).parts) - base >= max_depth:
            dirnames[:] = []
        out += layout.stores_in(dirpath)
        dirnames[:] = [d for d in dirnames if d not in SKIP and not d.startswith(".")]
    return out


def _yaml(path):
    import yaml
    try:
        return yaml.safe_load(open(path, encoding="utf-8").read()) or {}
    except (OSError, ValueError):
        return {}


def _yaml_text(path, mask=True):
    import yaml
    if not os.path.isfile(path):
        return ""

    def hide(x):
        if isinstance(x, dict):
            return {k: ("***" if mask and any(s in str(k).lower() for s in SECRET) and v
                        and not str(v).startswith("${") else hide(v)) for k, v in x.items()}
        if isinstance(x, list):
            return [hide(v) for v in x]
        return x
    return yaml.dump(hide(_yaml(path)), default_flow_style=False, allow_unicode=True, sort_keys=False)


def _describe(store):
    """A dataset: "folder" = its own folder (the page's id for it), "base" = the project folder."""
    cfg = _yaml(os.path.join(store, "project.yaml"))
    db_abs = layout.abs_path(store, ((cfg.get("project") or {}).get("db")) or "")
    return {"folder": store, "store": store, "base": layout.base_of(store), "dataset": layout.name_of(store),
            "name": (cfg.get("project") or {}).get("name") or layout.name_of(store),
            "db": db_abs, "db_exists": bool(db_abs) and os.path.isfile(db_abs),
            "tracker": (cfg.get("tasks") or {}).get("source", "")}


def _folder_arg(b) -> str:
    """A project folder (for Setup and the mask preview)."""
    f = _folder_of(b.get("folder") or "")
    if not os.path.isdir(f):
        raise ValueError(f"not a folder: {f}")
    return f


def _store_arg(b) -> str:
    """A dataset folder: the one given, or the only one of a project folder (else a ValueError naming them)."""
    p = (b.get("folder") or "").strip()
    if not p:
        raise ValueError("choose a dataset first")
    return layout.resolve(p, (b.get("project") or "").strip() or None)


def _known():
    seen, out = set(), []
    for f in _registry() + _discover(_start):
        for st in _stores(f):
            if _same(st) not in seen:
                seen.add(_same(st))
                out.append(_describe(st))
    return out


# ── jobs ─────────────────────────────────────────────────────────────────────

def _cli_job(args, cwd):
    """Run the mokosh CLI as a child process; its output streams into the job's log."""
    jid = uuid.uuid4().hex[:12]
    job = {"status": "running", "log": ["$ mokosh " + " ".join(args)], "error": ""}
    _jobs[jid] = job

    def run():
        try:
            env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
            proc = subprocess.Popen([sys.executable, "-m", "mokosh.cli", *args], cwd=cwd, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", env=env)
            for line in proc.stdout:
                line = line.rstrip("\n").split("\r")[-1]          # tqdm redraws with \r: the last state only
                if line.strip():
                    job["log"].append(line)
                    del job["log"][:-400]
            proc.wait()
            job["status"] = "done" if proc.returncode == 0 else "error"
            if proc.returncode:
                job["error"] = f"exit code {proc.returncode}"
        except Exception as e:
            job["status"] = "error"
            job["error"] = f"{type(e).__name__}: {e}"
            job["log"].append(traceback.format_exc())

    threading.Thread(target=run, daemon=True).start()
    return jid


# ── app ──────────────────────────────────────────────────────────────────────

def create_app():
    app = Flask(__name__, static_folder=None)
    Guard("mokosh", lambda: HOME).install(app)      # password + network warning

    @app.errorhandler(ValueError)
    @app.errorhandler(FileNotFoundError)
    def _bad(e):
        return jsonify({"error": str(e)}), 400

    @app.get("/")
    def index():
        return send_from_directory(UI_DIR, "index.html")

    @app.get("/ui/<path:name>")
    def ui(name):
        return send_from_directory(UI_DIR, name)

    @app.get("/api/projects")
    def projects():
        return jsonify({"projects": _known(), "start": _start or ""})

    @app.post("/api/projects/open")
    def open_project():
        p = os.path.abspath(((request.get_json(silent=True) or {}).get("path") or "").strip().strip('"'))
        found = _stores(p) or _stores(_folder_of(p))
        if not found:
            raise ValueError(f"no dataset (.mokosh/<name>/project.yaml) in {p} — fill in the Setup page for it")
        for st in reversed(found):
            remember(st)
        return jsonify(_describe(found[0]))

    @app.post("/api/mask_preview")
    def mask_preview():
        from ..task_extractor import MASK_HELP, compile_mask, preview_masks, project_keys, recent_messages
        b = request.get_json(silent=True) or {}
        folder = _folder_of(b.get("folder") or "") if (b.get("folder") or "").strip() else (_start or ".")
        repo = (b.get("repo") or ".").strip().strip('"')
        repo = repo if os.path.isabs(repo) else os.path.normpath(os.path.join(folder, repo))
        masks = [m for m, _, _ in MASK_HELP]
        keys = project_keys({"jira_project": b.get("keys") or ""})     # the project key(s) of the form, for regex-key
        own = (b.get("mask") or "").strip()
        if own and own not in masks:
            compile_mask(own, keys)
            masks.append(own)
        msgs = recent_messages(repo, 300, (b.get("branch") or "").strip())
        return jsonify({"repo": repo, "total": len(msgs), "keys": keys,
                        "rows": preview_masks(msgs, masks, keys) if msgs else [],
                        "help": [{"mask": m, "example": e} for m, _, e in MASK_HELP]})

    @app.post("/api/init")
    def init():
        import yaml
        from ..task_extractor import compile_mask, project_keys
        from ..tokens import secure
        from ..trackers.github import parse_repo_url
        b = request.get_json(silent=True) or {}
        folder = _folder_arg(b)
        f = {k: (str(v).strip() if v is not None else "") for k, v in (b.get("form") or {}).items()}
        name = layout.check_name(f.get("name") or layout.default_name(folder))
        store = layout.store_dir(folder, name)                    # <folder>/.mokosh/<name>
        path = os.path.join(store, "project.yaml")
        if os.path.isfile(path) and not b.get("overwrite"):
            raise ValueError(f"{os.path.join(STORE, name, 'project.yaml')} already exists — tick 'overwrite' to replace it")
        dbfile = f.get("db") or layout.DB_FILE
        if not os.path.isabs(dbfile):                             # the database inside the dataset's folder
            dbfile = "/".join((STORE, name, os.path.basename(dbfile)))
        cfg = {"project": {"name": name, "db": dbfile},
               "git": {"repo": f.get("repo") or ".", "branch": f.get("branch") or "main"},
               "ingest": {"batch_size": 100, "rate_limit_delay": 1.0}}
        if f.get("since"):
            cfg["git"]["since"] = f["since"]
        tracker = f.get("tracker") or "none"
        fields = {"jira": [("jira_url", "jira_url"), ("jira_project", "jira_project"),
                           ("jira_connector", "jira_connector"), ("jira_token", "jira_token")],
                  "github": [("github_token", "gh_token")],
                  "youtrack": [("youtrack_url", "yt_url"), ("youtrack_project", "yt_project"), ("youtrack_token", "yt_token")],
                  "gitlab": [("gitlab_url", "gl_url"), ("gitlab_project", "gl_project"), ("gitlab_token", "gl_token")]}
        notes = []
        if tracker in fields:
            tc = {"source": tracker}
            for key, name in fields[tracker]:
                if f.get(name):
                    tc[key] = f[name]
            if tracker == "jira":
                tc.setdefault("jira_connector", "api")
            if tracker == "github":                       # one URL: the owner and the repository out of it
                tc["github_owner"], tc["github_repo"] = parse_repo_url(f.get("gh_url", ""))
            mask = f.get("mask") or ("generic" if tracker in ("github", "gitlab") else "simple")
            compile_mask(mask, project_keys(tc))          # regex-key: built from jira_project / youtrack_project
            tc["commit_mask"] = mask
            cfg["tasks"] = tc
            notes = secure(tc, cfg["project"]["name"])   # a token goes to an environment variable
        os.makedirs(store, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            yaml.dump(cfg, fh, default_flow_style=False, allow_unicode=True, sort_keys=False)
        remember(store)
        return jsonify({"folder": store, "base": folder, "store": store, "yaml": _yaml_text(path), "notes": notes,
                        "mode": "tasks" if "tasks" in cfg else "commits"})

    @app.post("/api/status")
    def status():
        b = request.get_json(silent=True) or {}
        d = _describe(_store_arg(b))
        out = {**d, "yaml": _yaml_text(os.path.join(d["store"], "project.yaml")),
               "state": _yaml_text(os.path.join(d["store"], "ingest_state.yaml"), mask=False)}
        if d["db_exists"]:
            from ..cli import status as db_status
            out["stats"] = db_status(d["db"])
        return jsonify(out)

    @app.post("/api/ingest")
    def ingest():
        b = request.get_json(silent=True) or {}
        store = _store_arg(b)
        folder = layout.base_of(store)                            # the paths of project.yaml are relative to it
        args = ["ingest", "--store-dir", store]
        if b.get("phase") in ("git", "tasks"):
            args += ["--phase", b["phase"]]
        if b.get("force"):
            args.append("--force")
        remember(store)
        return jsonify({"job": _cli_job(args, folder)})

    # ── Export tab (transfer.py): the dataset (db + project.yaml without secrets) as a zip ──
    @app.get("/api/download")
    def download():
        import tempfile
        import zipfile
        import yaml
        store = _store_arg({"folder": request.args.get("folder", "")})
        d = next((x for x in _known() if _same(x["store"]) == _same(store)), None)
        if not d or not d["db_exists"]:
            raise FileNotFoundError(f"no dataset (task database) in {store}")
        cfg = _yaml(os.path.join(d["store"], "project.yaml"))

        def clean(x):          # tokens and passwords never leave the machine (an ${ENV} reference may)
            if isinstance(x, dict):
                return {k: clean(v) for k, v in x.items()
                        if not (any(w in str(k).lower() for w in SECRET) and v and not str(v).startswith("${"))}
            if isinstance(x, list):
                return [clean(v) for v in x]
            return x
        cfg = clean(cfg)
        dbname = os.path.basename(d["db"])
        name = transfer.safe_name(re.sub(r"[^A-Za-z0-9._-]", "_", d["dataset"]) or "dataset", "name")
        cfg.setdefault("project", {})["db"] = dbname          # the import puts it back as .mokosh/<name>/<db>
        tmp = tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024)
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:     # <name>/project.yaml, <name>/<db>
            zf.writestr(f"{name}/project.yaml", yaml.dump(cfg, default_flow_style=False, allow_unicode=True,
                                                          sort_keys=False))
            zf.write(d["db"], arcname=f"{name}/{dbname}")
        tmp.seek(0)
        return send_file(tmp, as_attachment=True, download_name=f"{name}.mokosh.zip", mimetype="application/zip")

    def _transfer_list():
        items = [{"label": d["name"], "detail": f"{os.path.getsize(d['db']) // (1024 * 1024)} MB · {d['db']}",
                  "url": f"/api/download?folder={quote(d['folder'])}"} for d in _known() if d["db_exists"]]
        return {"items": items, "note": "tokens and passwords of project.yaml are left out of the zip",
                "targets": [{"value": "start", "label": f"{_start}{os.sep}{STORE}{os.sep}<name>"}]}

    def _transfer_import(data, filename, target, name):
        if not _start:
            raise ValueError("the UI has no start folder")
        top = transfer.top_folder(data)
        if not top:
            raise ValueError("the zip should hold one dataset folder (as Export makes it)")
        import yaml
        name = layout.check_name(transfer.safe_name(name or top, "name"))
        dest = Path(transfer.inside(_start, os.path.join(STORE, name)))       # <start>/.mokosh/<name>
        transfer.unpack(data, dest, strip_top=top, require=("project.yaml",))   # refuses an existing one
        cfg = _yaml(str(dest / "project.yaml"))
        db = os.path.basename(str((cfg.get("project") or {}).get("db") or layout.DB_FILE))
        cfg.setdefault("project", {})["db"] = f"{STORE}/{name}/{db}"          # relative to the start folder
        cfg.setdefault("git", {})["repo"] = "."                                # the repository is not in the zip
        (dest / "project.yaml").write_text(yaml.dump(cfg, default_flow_style=False, allow_unicode=True,
                                                     sort_keys=False), encoding="utf-8")
        remember(str(dest))
        return {"path": str(dest)}

    transfer.install(app, "mokosh", _transfer_list, _transfer_import)

    @app.get("/api/jobs/<jid>")
    def job(jid):
        j = _jobs.get(jid)
        if not j:
            raise ValueError("unknown job")
        return jsonify(j)

    return app


def serve(host=None, port=8093, start=None):
    """host: --bind; None = "bind" in ~/.mokosh/config.json, else 127.0.0.1."""
    global _start
    host = Guard("mokosh", lambda: HOME).bind(host)
    _start = os.path.abspath(start or os.getcwd())
    for st in reversed(layout.stores_in(_start)):
        remember(st)
    from waitress import serve as waitress_serve
    print(f"mokosh UI: http://{'127.0.0.1' if host in ('0.0.0.0', '') else host}:{port}/")
    app = create_app()
    app.config["NETGUARD_BIND"] = host
    Guard("mokosh", lambda: HOME).startup_note(host, port)
    waitress_serve(app, host=host, port=port, threads=8)
