"""Where mokosh keeps a dataset: <folder>/.mokosh/<name>/ — project.yaml, the task database, ingest_state.yaml.

The rule of every pantheon tool (simrgl AGENTS.md, 2026-11-04): a tool's dot-folder, and inside it one folder
per project — never files straight in .mokosh/. <folder> is the project folder (usually the repository): the
paths in project.yaml (git.repo, project.db) are relative to it, so `.` is the repository and the database is
`.mokosh/<name>/units.db`. One folder may hold several datasets (another tracker, another branch).

An earlier `simargl init` folder (.simargl/project.yaml — sonar, flink) is still read as it is (LEGACY).
"""
from __future__ import annotations

import os
import re

STORE = ".mokosh"
LEGACY_STORE = ".simargl"
DB_FILE = "units.db"
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")


def check_name(name: str) -> str:
    name = (name or "").strip()
    if not _NAME.match(name) or name.endswith("."):
        raise ValueError(f"a dataset name: letters, digits, . _ - (got {name!r})")
    return name


def default_name(folder: str) -> str:
    """The folder's name made a dataset name."""
    n = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(os.path.abspath(folder))).strip("._-")
    return n or "project"


def store_dir(folder: str, name: str) -> str:
    return os.path.join(os.path.abspath(folder), STORE, check_name(name))


def is_store(path: str) -> bool:
    """A dataset folder: .mokosh/<name>/project.yaml, or an earlier .simargl/project.yaml."""
    p = os.path.abspath(path)
    if not os.path.isfile(os.path.join(p, "project.yaml")):
        return False
    return os.path.basename(os.path.dirname(p)) == STORE or os.path.basename(p) == LEGACY_STORE


def base_of(store: str) -> str:
    """The project folder a dataset's paths are relative to."""
    p = os.path.abspath(store)
    return os.path.dirname(p) if os.path.basename(p) == LEGACY_STORE else os.path.dirname(os.path.dirname(p))


def stores_in(folder: str) -> list[str]:
    """The datasets of a project folder: .mokosh/<name>/ (by name), then an earlier .simargl/."""
    out = []
    d = os.path.join(os.path.abspath(folder), STORE)
    if os.path.isdir(d):
        out += [os.path.join(d, n) for n in sorted(os.listdir(d)) if is_store(os.path.join(d, n))]
    legacy = os.path.join(os.path.abspath(folder), LEGACY_STORE)
    if is_store(legacy):
        out.append(legacy)
    return out


def resolve(path: str | None = None, name: str | None = None) -> str:
    """A dataset folder from what was given: a dataset folder itself, a .mokosh folder, or a project folder
    (default: the current one) — with the name when it holds several. ValueError says what there is."""
    p = os.path.abspath((path or ".").strip().strip('"'))
    if is_store(p):
        return p
    if os.path.basename(p) == STORE:
        p = os.path.dirname(p)
    if name:
        s = store_dir(p, name)
        if is_store(s):
            return s
        raise ValueError(f"no dataset '{name}' in {p} (no {os.path.join(STORE, name, 'project.yaml')})")
    found = stores_in(p)
    if len(found) == 1:
        return found[0]
    if not found:
        raise ValueError(f"no dataset in {p} — run: mokosh init")
    names = [os.path.basename(s) for s in found]
    raise ValueError(f"{len(found)} datasets in {p}: {', '.join(names)} — name one (--project)")


def name_of(store: str) -> str:
    p = os.path.abspath(store)
    return os.path.basename(base_of(p)) if os.path.basename(p) == LEGACY_STORE else os.path.basename(p)


def abs_path(store: str, rel: str) -> str:
    """A path of project.yaml (relative to the project folder) made absolute."""
    return rel if not rel or os.path.isabs(rel) else os.path.normpath(os.path.join(base_of(store), rel))
