"""Tracker text -> the words a person wrote: GitHub / GitLab markdown noise taken out.

A task on GitHub is mostly not its author's words: the issue / pull request template (the
headings and checklists every task repeats — in sqlfluff 2 700 of 4 346 tasks carry the same
"Pull Request checklist" whose lines name `test/fixtures/rules/std_rule_cases`), HTML comments
of the template, bot sections ("auto-generated description by cubic"), fenced code and logs,
links, @mentions, badges. Embeddings and word statistics read all of it as if the task said it.

clean_text() works on one text with no knowledge of the project:
  - bot sections between "<!-- … auto-generated … -->" and "<!-- End of auto-generated … -->"
  - HTML comments, tags (their text kept), images, bare URLs, [text](url) -> text
  - fenced code blocks (``` / ~~~) dropped (keep_code=True keeps their lines)
  - markdown markers: headings, list bullets, checkboxes, quotes, emphasis, tables' rules;
    inline `code` keeps its text (a person naming an identifier is their own word)
  - @mentions and #123 references
  - boilerplate: lines whose normalised form is in the given set
find_boilerplate() learns that set from the corpus itself: a line that appears in at least
min_share of the texts (default 1 %, and at least min_count of them) is a template's, not a
person's — at 2 % sqlfluff's issue template (in ~85 of 4 346 tasks; most tasks are pull
requests) stayed; 1 % takes it, the release bot's and the coding agents' templates too.

The database keeps the raw text: `mokosh clean` writes DESCRIPTION_CLEAN and COMMENTS_CLEAN
beside DESCRIPTION / COMMENTS (TITLE is short and stays as it is) and the learned boilerplate
into MOKOSH_META ('clean'), so a reader chooses and every earlier measurement stays valid.
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter

CLEAN_VERSION = 1
COLUMNS = (("DESCRIPTION", "DESCRIPTION_CLEAN"), ("COMMENTS", "COMMENTS_CLEAN"))

_BOT = re.compile(r"<!--[^>]*auto-generated[^>]*-->.*?<!--[^>]*end of auto-generated[^>]*-->", re.I | re.S)
_HTML_COMMENT = re.compile(r"<!--.*?(-->|$)", re.S)
_FENCE = re.compile(r"^\s*(```|~~~)")
_IMG = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_REFLINK = re.compile(r"\[([^\]]*)\]\[[^\]]*\]")              # [text][1]
_REFDEF = re.compile(r"^\s*\[[^\]]+\]:\s*\S*\s*$")             # [1]: https://…
_URL = re.compile(r"(?:https?|ftp)://\S+|www\.\S+")
_TAG_DROP = re.compile(r"<(img|br|hr|input)\b[^>]*>", re.I)
_TAG = re.compile(r"</?[A-Za-z][A-Za-z0-9-]*(?:\s[^<>]*)?/?>")
_MENTION = re.compile(r"(?<![\w.])@[A-Za-z0-9][\w-]*(?:/[\w.-]+)?")
_REF = re.compile(r"(?<![\w&])#\d+\b")
_HEAD = re.compile(r"^\s{0,3}#{1,6}\s*")
_CHECK = re.compile(r"^\s*(?:[-*+]|\d+[.)])?\s*\[[ xX]\]\s*")
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_QUOTE = re.compile(r"^\s*(?:>\s?)+")
_EMPH = re.compile(r"(\*\*|__|~~|(?<!\w)[*_](?=\S)|(?<=\S)[*_](?!\w))")
_TABLE_RULE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_ONLY_PUNCT = re.compile(r"^[\W_]*$")


def _line(ln: str) -> str:
    """One markdown line -> its plain words (structure only, no boilerplate decision)."""
    if _TABLE_RULE.match(ln) or _REFDEF.match(ln):
        return ""
    ln = _IMG.sub(" ", ln)
    ln = _LINK.sub(r"\1", ln)
    ln = _REFLINK.sub(r"\1", ln)
    ln = _URL.sub(" ", ln)
    ln = _TAG_DROP.sub(" ", ln)
    ln = _TAG.sub(" ", ln)
    ln = _CHECK.sub("", ln)
    ln = _HEAD.sub("", ln)
    ln = _QUOTE.sub("", ln)
    ln = _BULLET.sub("", ln)
    ln = _MENTION.sub(" ", ln)
    ln = _REF.sub(" ", ln)
    ln = ln.replace("`", "")
    ln = _EMPH.sub("", ln)
    ln = ln.replace("|", " ")
    ln = " ".join(ln.split())
    return "" if _ONLY_PUNCT.match(ln) else ln


def norm(line: str) -> str:
    """The form a boilerplate line is matched by: plain words, lower case, single spaces."""
    return " ".join(_line(line).lower().split())


def _lines(text: str, keep_code: bool):
    """Plain lines of a text (code fences dropped unless keep_code), before boilerplate."""
    if not text:
        return []
    text = _BOT.sub("\n", str(text))
    text = _HTML_COMMENT.sub("\n", text)
    out, fence = [], False
    for raw in text.splitlines():
        if _FENCE.match(raw):
            fence = not fence
            continue
        if fence:
            if keep_code and raw.strip():
                out.append(" ".join(raw.split()))
            continue
        ln = _line(raw)
        if ln:
            out.append(ln)
    return out


def clean_text(text, boilerplate=frozenset(), keep_code=False) -> str:
    """A tracker text -> the person's words, one line per paragraph line."""
    lines = [ln for ln in _lines(text, keep_code) if " ".join(ln.lower().split()) not in boilerplate]
    return "\n".join(lines)


def find_boilerplate(texts, min_share=0.01, min_count=20) -> list:
    """Lines that recur in at least min_share of the texts (and min_count of them): templates."""
    df = Counter()
    n = 0
    for t in texts:
        n += 1
        df.update({" ".join(ln.lower().split()) for ln in _lines(t, keep_code=False)})
    need = max(min_count, int(min_share * n + 0.999))
    return sorted((ln for ln, c in df.items() if c >= need), key=lambda ln: -df[ln])


def clean_db(db_file: str, dry_run=False, keep_code=False, min_share=0.01, min_count=20, log=print) -> dict:
    """Write DESCRIPTION_CLEAN / COMMENTS_CLEAN for every task; the raw columns stay.
    -> {"tasks", "boilerplate": {column: n}, "chars": {column: [raw, clean]}}"""
    from . import schema
    conn = sqlite3.connect(db_file)
    try:
        if not schema.has_task_table(conn):
            log("no TASK table (commits-only database): nothing to clean")
            return {"tasks": 0, "boilerplate": {}, "chars": {}}
        task_t, _ = schema.tables(conn)
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({task_t})")}
        rows = conn.execute(f"SELECT rowid, DESCRIPTION, COMMENTS FROM {task_t}").fetchall()
        dec = lambda v: v.decode("utf-8", "replace") if isinstance(v, bytes) else (v or "")
        meta, chars, updates = {"version": CLEAN_VERSION, "keep_code": keep_code, "min_share": min_share,
                                "min_count": min_count, "boilerplate": {}}, {}, {}
        for i, (src, dst) in enumerate(COLUMNS, start=1):
            texts = [dec(r[i]) for r in rows]
            bp = find_boilerplate(texts, min_share, min_count)
            meta["boilerplate"][src] = bp
            bps = frozenset(bp)
            cleaned = [clean_text(t, bps, keep_code) for t in texts]
            chars[src] = [sum(map(len, texts)), sum(map(len, cleaned))]
            updates[dst] = cleaned
            log(f"{src}: {len(bp)} boilerplate lines (in >= {max(min_count, int(min_share * len(rows) + 0.999))} "
                f"of {len(rows)} tasks); {chars[src][0]:,} -> {chars[src][1]:,} characters")
            for ln in bp[:8]:
                log(f"    {ln[:100]}")
        if not dry_run:
            for _, dst in COLUMNS:
                if dst not in have:
                    conn.execute(f"ALTER TABLE {task_t} ADD COLUMN {dst} TEXT")
            conn.executemany(f"UPDATE {task_t} SET DESCRIPTION_CLEAN = ?, COMMENTS_CLEAN = ? WHERE rowid = ?",
                             [(d, c, r[0]) for d, c, r in zip(updates["DESCRIPTION_CLEAN"], updates["COMMENTS_CLEAN"], rows)])
            conn.execute("CREATE TABLE IF NOT EXISTS MOKOSH_META (KEY TEXT PRIMARY KEY, VALUE TEXT)")
            conn.execute("INSERT OR REPLACE INTO MOKOSH_META VALUES ('clean', ?)", (json.dumps(meta, ensure_ascii=False),))
            conn.commit()
            log(f"{len(rows)} tasks: DESCRIPTION_CLEAN, COMMENTS_CLEAN written (the raw columns kept)")
        return {"tasks": len(rows), "boilerplate": {k: len(v) for k, v in meta["boilerplate"].items()}, "chars": chars}
    finally:
        conn.close()
