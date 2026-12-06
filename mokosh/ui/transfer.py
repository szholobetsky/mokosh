"""transfer — an index as a zip, and a zip back into a folder (Export / Import of a pantheon web UI).

One identical copy in simargl, gamayun, svitovyd, mokosh and alkonost (compare TRANSFER_VERSION);
each server decides what its index is and where an imported one goes — this module only packs
and unpacks safely:

* a zip comes from the network: no absolute paths, no "..", no drive letters, no links, at most
  MAX_FILES files and MAX_BYTES unpacked; a bad one is refused whole, nothing written;
* nothing is overwritten: the target folder must not exist; the zip is unpacked beside it
  first and renamed into place, so a failed import leaves nothing behind;
* a target must lie inside the folder the UI was started in (`inside`) — a remote client
  writes nowhere else.
"""
from __future__ import annotations

import io
import os
import re
import shutil
import stat
import uuid
import zipfile
from pathlib import Path

TRANSFER_VERSION = 1
MAX_FILES = 20000
MAX_BYTES = 8 * 1024 ** 3          # unpacked; a code index of a big project is a few hundred MB
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,99}$")


class TransferError(ValueError):
    pass


def safe_name(name, what="name"):
    """A folder / index name: letters, digits, . _ - and space; not '.', '..' or a path."""
    name = (name or "").strip()
    if not _NAME.match(name) or name in (".", "..") or name.endswith("."):
        raise TransferError(f"bad {what}: {name!r} (letters, digits, . _ - only)")
    return name


def inside(base, path):
    """The absolute path of `path` (relative to base, or absolute) if it is base or under it."""
    base = os.path.realpath(base)
    p = os.path.realpath(path if os.path.isabs(path) else os.path.join(base, path))
    if os.path.normcase(p) != os.path.normcase(base) and not os.path.normcase(p).startswith(os.path.normcase(base) + os.sep):
        raise TransferError(f"not inside {base}: {path}")
    return p


def zip_folder(folder, arc_root, skip=(), rewrite=None):
    """A BytesIO zip of `folder` under `arc_root/`. skip: names (files or folders) left out;
    rewrite(rel_path, bytes) -> bytes | None (None = leave the file out)."""
    folder = Path(folder)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for dirpath, dirnames, filenames in os.walk(folder):
            dirnames[:] = sorted(d for d in dirnames if d not in skip and not os.path.islink(os.path.join(dirpath, d)))
            for fn in sorted(filenames):
                full = Path(dirpath) / fn
                if fn in skip or full.is_symlink():
                    continue
                rel = full.relative_to(folder).as_posix()
                arc = f"{arc_root}/{rel}" if arc_root else rel
                if rewrite:
                    data = rewrite(rel, full.read_bytes())
                    if data is not None:
                        zf.writestr(arc, data)
                else:
                    zf.write(full, arcname=arc)
    buf.seek(0)
    return buf


def _members(zf):
    infos = [i for i in zf.infolist() if not i.is_dir()]
    if not infos:
        raise TransferError("the zip is empty")
    if len(infos) > MAX_FILES:
        raise TransferError(f"too many files in the zip ({len(infos)} > {MAX_FILES})")
    if sum(i.file_size for i in infos) > MAX_BYTES:
        raise TransferError("the zip unpacks to more than the limit")
    out = []
    for i in infos:
        name = i.filename.replace("\\", "/")
        parts = name.split("/")
        if (name.startswith("/") or re.match(r"^[A-Za-z]:", name) or any(p in ("", ".", "..") for p in parts)):
            raise TransferError(f"unsafe path in the zip: {i.filename}")
        if stat.S_ISLNK(i.external_attr >> 16):
            raise TransferError(f"a link in the zip: {i.filename}")
        out.append((i, parts))
    return out


def top_folder(data):
    """The single top folder of a zip, or None when its files are not under one folder."""
    with zipfile.ZipFile(io.BytesIO(data) if isinstance(data, bytes) else data) as zf:
        tops = {parts[0] for _, parts in _members(zf) if len(parts) > 1}
        loose = any(len(parts) == 1 for _, parts in _members(zf))
    return tops.pop() if len(tops) == 1 and not loose else None


def unpack(data, target, strip_top=None, require=()):
    """Unpack zip bytes into the NEW folder `target`. strip_top: the zip's top folder whose
    content goes into target (None = the zip's files as they are). require: relative paths
    that must be in it (e.g. "meta.json"). Returns target as a Path."""
    target = Path(target)
    if target.exists():
        raise TransferError(f"already exists, nothing overwritten: {target}")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data) if isinstance(data, bytes) else data)
    except zipfile.BadZipFile:
        raise TransferError("not a zip file")
    with zf:
        members = _members(zf)
        if strip_top:
            if any(parts[0] != strip_top or len(parts) == 1 for _, parts in members):
                raise TransferError(f"the zip should hold one folder '{strip_top}'")
            members = [(i, parts[1:]) for i, parts in members]
        have = {"/".join(parts) for _, parts in members}
        missing = [r for r in require if r not in have]
        if missing:
            raise TransferError(f"not an index of this tool — missing {', '.join(missing)}")
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.parent / f".import-{uuid.uuid4().hex[:8]}"
        try:
            for info, parts in members:
                dest = tmp.joinpath(*parts)
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(dest, "wb") as out:
                    shutil.copyfileobj(src, out)
            os.replace(tmp, target)
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
    return target


def upload_bytes(request):
    """The uploaded file of a multipart request (field "file") as bytes and its name."""
    f = request.files.get("file")
    if f is None or not f.filename:
        raise TransferError("no file uploaded")
    return f.read(), f.filename


# ── the Export tab: routes + the page part ──────────────────────────────────

def install(app, tool, list_items, do_import):
    """list_items() -> {"items": [{"label", "detail", "url"}], "targets": [{"value", "label"}],
    "note": str}; do_import(data, filename, target, name) -> {"path", ...}. The page part renders
    into <div id="transfer"></div> (script /transfer.js)."""
    from flask import Response, jsonify, request

    @app.get("/transfer.js")
    def _transfer_js():
        return Response(TRANSFER_JS, mimetype="application/javascript")

    @app.get("/api/transfer")
    def _transfer_list():
        return jsonify({"tool": tool, **list_items()})

    @app.post("/api/transfer/import")
    def _transfer_import():
        try:
            data, filename = upload_bytes(request)
            out = do_import(data, filename, (request.form.get("target") or "").strip(),
                            (request.form.get("name") or "").strip())
        except (TransferError, ValueError, FileNotFoundError) as e:
            return jsonify({"error": str(e)}), 400
        return jsonify({"ok": True, **out})

    return app


TRANSFER_JS = r"""
(function () {
  const S = {
    en: {exp: 'Export', exp_help: 'Download an index to copy it to another device (open the zip there with Import).',
         none: 'nothing to export here yet', dl: 'download', imp: 'Import',
         imp_help: 'An index downloaded from another device (zip, as Export makes it). Nothing existing is overwritten.',
         where: 'into', file: 'file', name: 'name (optional)', go: 'Import',
         done: 'Imported: {path}. Reload the page to see it in the lists.', refresh: 'refresh', need_file: 'choose a file first'},
    uk: {exp: 'Експорт', exp_help: 'Завантажте індекс, щоб перенести його на інший пристрій (там — Імпорт цього zip).',
         none: 'тут ще нічого експортувати', dl: 'завантажити', imp: 'Імпорт',
         imp_help: 'Індекс, завантажений з іншого пристрою (zip, як його робить Експорт). Нічого наявного не перезаписується.',
         where: 'куди', file: 'файл', name: 'назва (необов’язково)', go: 'Імпортувати',
         done: 'Імпортовано: {path}. Оновіть сторінку, щоб побачити його в списках.', refresh: 'оновити', need_file: 'спершу виберіть файл'},
    de: {exp: 'Export', exp_help: 'Einen Index herunterladen, um ihn auf ein anderes Gerät zu bringen (dort mit Import öffnen).',
         none: 'hier gibt es noch nichts zu exportieren', dl: 'herunterladen', imp: 'Import',
         imp_help: 'Ein auf einem anderen Gerät heruntergeladener Index (zip, wie Export ihn macht). Nichts Vorhandenes wird überschrieben.',
         where: 'wohin', file: 'Datei', name: 'Name (optional)', go: 'Importieren',
         done: 'Importiert: {path}. Seite neu laden, um ihn in den Listen zu sehen.', refresh: 'aktualisieren', need_file: 'zuerst eine Datei wählen'},
    fr: {exp: 'Export', exp_help: 'Téléchargez un index pour le copier sur un autre appareil (là-bas : Import du zip).',
         none: 'rien à exporter ici pour l’instant', dl: 'télécharger', imp: 'Import',
         imp_help: 'Un index téléchargé depuis un autre appareil (zip, tel que l’Export le fait). Rien d’existant n’est écrasé.',
         where: 'vers', file: 'fichier', name: 'nom (facultatif)', go: 'Importer',
         done: 'Importé : {path}. Rechargez la page pour le voir dans les listes.', refresh: 'actualiser', need_file: 'choisissez d’abord un fichier'},
    es: {exp: 'Exportar', exp_help: 'Descargue un índice para copiarlo a otro dispositivo (allí: Importar el zip).',
         none: 'aún no hay nada que exportar', dl: 'descargar', imp: 'Importar',
         imp_help: 'Un índice descargado de otro dispositivo (zip, como lo hace Exportar). No se sobrescribe nada existente.',
         where: 'a', file: 'archivo', name: 'nombre (opcional)', go: 'Importar',
         done: 'Importado: {path}. Recargue la página para verlo en las listas.', refresh: 'actualizar', need_file: 'elija un archivo primero'},
    pt: {exp: 'Exportar', exp_help: 'Baixe um índice para copiá-lo para outro dispositivo (lá: Importar o zip).',
         none: 'ainda não há nada para exportar', dl: 'baixar', imp: 'Importar',
         imp_help: 'Um índice baixado de outro dispositivo (zip, como o Exportar faz). Nada existente é sobrescrito.',
         where: 'para', file: 'arquivo', name: 'nome (opcional)', go: 'Importar',
         done: 'Importado: {path}. Recarregue a página para vê-lo nas listas.', refresh: 'atualizar', need_file: 'escolha um arquivo primeiro'},
  };
  const lang = () => ((document.documentElement.lang || 'en').slice(0, 2).toLowerCase());
  const t = (k, v) => {
    let s = (S[lang()] || S.en)[k] || S.en[k] || k;
    for (const n in (v || {})) s = s.split('{' + n + '}').join(v[n]);
    return s;
  };
  const el = (tag, attrs, ...kids) => {
    const e = document.createElement(tag);
    for (const k in (attrs || {})) {
      if (k === 'style') e.style.cssText = attrs[k];
      else if (k.startsWith('on')) e.addEventListener(k.slice(2), attrs[k]);
      else e.setAttribute(k, attrs[k]);
    }
    for (const c of kids) if (c != null) e.append(c.nodeType ? c : document.createTextNode(String(c)));
    return e;
  };
  const dim = 'color:var(--dim, var(--text-muted, #666))';
  const btn = 'font:inherit;padding:4px 12px;border-radius:6px;cursor:pointer;' +
              'border:1px solid var(--line, var(--border, #ccc));background:none;color:inherit';
  let data = null, root = null, msg = '';

  async function load() {
    try { data = await (await fetch('/api/transfer')).json(); }
    catch (e) { data = {items: [], targets: [], note: e.message}; }
    draw();
  }

  function draw() {
    if (!root || !data) return;
    root.textContent = '';
    root.append(el('h2', null, t('exp'), ' ',
      el('button', {style: btn + ';font-size:12px', onclick: () => { msg = ''; load(); }}, '⟳ ' + t('refresh'))));
    root.append(el('p', {style: dim}, t('exp_help')));
    if (data.note) root.append(el('p', {style: dim}, data.note));
    if (!(data.items || []).length) root.append(el('p', {style: dim}, t('none')));
    const tb = el('table', {style: 'border-collapse:collapse;width:100%;margin-bottom:10px'});
    for (const it of data.items || []) {
      tb.append(el('tr', {style: 'border-bottom:1px solid var(--line, var(--border, #ddd))'},
        el('td', {style: 'padding:5px 8px 5px 0;font-weight:600'}, it.label),
        el('td', {style: 'padding:5px 8px;word-break:break-all;' + dim}, it.detail || ''),
        el('td', {style: 'padding:5px 0;white-space:nowrap'}, el('a', {href: it.url, download: ''}, '⬇ ' + t('dl')))));
    }
    root.append(tb);

    root.append(el('h2', null, t('imp')));
    root.append(el('p', {style: dim}, t('imp_help')));
    const file = el('input', {type: 'file', accept: data.accept || '.zip'});
    const name = el('input', {placeholder: t('name'), style: 'width:180px'});
    const where = el('select', {style: 'max-width:100%'});
    for (const tg of data.targets || []) where.append(el('option', {value: tg.value}, tg.label));
    const out = el('div', {style: 'margin-top:8px'}, msg);
    const go = el('button', {style: btn, onclick: async () => {
      if (!file.files.length) { out.textContent = t('need_file'); return; }
      const fd = new FormData();
      fd.append('file', file.files[0]); fd.append('name', name.value); fd.append('target', where.value);
      go.disabled = true; out.textContent = '…';
      try {
        const r = await (await fetch('/api/transfer/import', {method: 'POST', body: fd})).json();
        msg = r.error ? '⚠ ' + r.error : '✓ ' + t('done', {path: r.path});
      } catch (e) { msg = '⚠ ' + e.message; }
      go.disabled = false;
      await load();
    }}, t('go'));
    const row = el('div', {style: 'display:flex;flex-wrap:wrap;gap:10px;align-items:center'},
      el('label', null, t('file') + ' ', file));
    if ((data.targets || []).length) row.append(el('label', null, t('where') + ' ', where));
    row.append(name, go);
    root.append(row, out);
  }

  function start() {
    root = document.getElementById('transfer');
    if (!root) return;
    load();
    new MutationObserver(draw).observe(document.documentElement, {attributes: true, attributeFilter: ['lang']});
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start); else start();
})();
"""

