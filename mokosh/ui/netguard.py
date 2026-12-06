"""netguard — where a pantheon web UI listens, who may call it, its password and network warning.

One identical copy in every tool with a web page (simargl, gamayun, svitovyd, mokosh, magura,
alkonost, boyan); the tools share no library, so a change here is copied to all of them (compare
them by NETGUARD_VERSION). vyrii keeps its own older copy of the same rules (netinfo.py).

* where it listens: --bind ADDR, else "bind" in ~/.<tool>/config.json, else 127.0.0.1 — only this
  machine. To be seen on the network: --bind 0.0.0.0, or "bind": "0.0.0.0" in that file.
  (--host is never where a tool listens: in the pantheon it is the Ollama address.)
* who may call it (v2): a request whose Host is not this machine — a name with dots that is not
  this computer's, the sign of DNS rebinding — is refused (421); "allowed_hosts" in the same file
  adds names (a LAN name with a dot, a domain behind a proxy). A browser request from another
  site is refused (403): Sec-Fetch-Site cross-site (but opening a page by a link), or a POST /
  PUT / PATCH / DELETE whose Origin (or Referer) is not this page. A request with neither — curl,
  magura's remote calls, 1bcoder — is not a browser's and passes.
* bind and allowed_hosts are written by the person in the file only: no page sets them
  (PRIVATE_KEYS), else one request could open the tool to the network at the next start;
* a password is HTTP Basic auth, kept as plain text in ~/.<tool>/config.json
  (auth, auth_user, auth_pass) — set from the page, or by editing that file;
* a UI reachable at an address the person has not marked as a private network and with no
  password shows a warning on every page: "visible on the network at <ip>:<port> — set a
  password, or mark this network as private" (trusted_ips in the same config). The tool does
  not guess which network is safe; a new address (DHCP, another router) warns again.

Use:
    guard = Guard("simargl", lambda: HOME)    # ~/.simargl, or a function giving it
    host = guard.bind(args.bind)              # --bind, else config "bind", else 127.0.0.1
    guard.install(app)                        # Host / Origin + password checks, /api/netguard*, /netguard.js
    app.config["NETGUARD_BIND"] = host        # in serve(), before waitress starts
    guard.startup_note(host, port)            # one console line when exposed
and in the page:  <script src="/netguard.js" defer></script>
An MCP server over HTTP: guard.mcp_security(host) -> mcp's TransportSecuritySettings.
"""
from __future__ import annotations

import base64
import hmac
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

NETGUARD_VERSION = 2
DEFAULT_BIND = "127.0.0.1"
PRIVATE_KEYS = ("auth", "auth_user", "auth_pass", "trusted_ips",   # never shown or taken by another config API
                "bind", "allowed_hosts")
_ADDR_TTL = 60          # s: interfaces are looked up again after this — an address may change


# ── where this machine can be reached (vyrii/netinfo.py) ────────────────────

_SKIP = re.compile(r"^(lo|docker|br-|veth|virbr|vmnet|vboxnet|tun|tap|wg|zt|tailscale|dummy|rmnet|ccmni)", re.I)
_WIFI = re.compile(r"(wlan|wlp|wlo|wifi|wi-fi|wireless|802\.11|бездрот|беспровод)", re.I)
_ETH = re.compile(r"^(eth|en|em\d|ethernet)|ethernet|802\.3", re.I)
_LOCAL = ("127.0.0.1", "localhost", "::1")


def _kind(name, media=""):
    text = f"{name} {media}"
    if _WIFI.search(text):
        return "wifi"
    if _ETH.search(name) or _ETH.search(media):
        return "ethernet"
    return "other"


def _windows():
    ps = ("Get-NetAdapter -Physical | Where-Object Status -eq 'Up' | ForEach-Object { "
          "$a = $_; Get-NetIPAddress -InterfaceIndex $a.ifIndex -AddressFamily IPv4 "
          "-ErrorAction SilentlyContinue | ForEach-Object { [pscustomobject]@{ "
          "n = $a.InterfaceAlias; m = [string]$a.PhysicalMediaType; ip = $_.IPAddress } } } "
          "| ConvertTo-Json -Compress")
    out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                         capture_output=True, text=True, timeout=15,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
    if not out:
        return []
    rows = json.loads(out)
    rows = rows if isinstance(rows, list) else [rows]
    return [{"iface": r["n"], "kind": _kind(r["n"], r.get("m") or ""), "ip": r["ip"]} for r in rows]


def _ip_cmd():
    out = subprocess.run(["ip", "-o", "-4", "addr", "show", "up"], capture_output=True, text=True, timeout=5).stdout
    res = []
    for line in out.splitlines():
        m = re.match(r"\d+:\s+(\S+)\s+inet\s+([\d.]+)/", line)
        if m:
            res.append({"iface": m.group(1), "kind": _kind(m.group(1)), "ip": m.group(2)})
    return res


def _psutil():
    import psutil
    stats = psutil.net_if_stats()
    res = []
    for name, addrs in psutil.net_if_addrs().items():
        if name in stats and not stats[name].isup:
            continue
        for a in addrs:
            if a.family == socket.AF_INET:
                res.append({"iface": name, "kind": _kind(name), "ip": a.address})
    return res


def _primary():
    """The address of the default route — a UDP connect sends no packet."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("192.0.2.1", 9))
        return [{"iface": "", "kind": "other", "ip": s.getsockname()[0]}]


def addresses():
    """[{"iface", "kind": ethernet|wifi|other, "ip"}] without loopback and virtual adapters."""
    finders = ([_windows] if sys.platform == "win32" else []) + [_ip_cmd, _psutil, _primary]
    for find in finders:
        try:
            rows = find()
        except Exception:
            continue
        rows = [r for r in rows if r["ip"] and not r["ip"].startswith("127.") and not _SKIP.match(r["iface"] or "")]
        if rows:
            return rows
    return []


def reachable(bind):
    """The addresses a server bound to `bind` answers on; [] when only this machine reaches it."""
    if not bind or bind in _LOCAL:
        return []
    rows = addresses()
    if bind in ("0.0.0.0", "::", ""):
        return rows
    return [r for r in rows if r["ip"] == bind] or [{"iface": "", "kind": "other", "ip": bind}]



# ── who may call it: the Host and the Origin of a request ───────────────────

_SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
_LAN_SUFFIXES = (".localhost", ".local", ".lan", ".home", ".home.arpa", ".internal")


def host_name(hostport):
    """'Panteon:8099' -> 'panteon', '[::1]:80' -> '::1', '10.0.0.5' -> '10.0.0.5'."""
    h = (hostport or "").strip().lower()
    if h.startswith("["):
        return h[1:h.index("]")] if "]" in h else h[1:]
    if h.count(":") == 1:
        h = h.split(":", 1)[0]
    return h.rstrip(".")


def _is_ip(h):
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        return False


def _own_names():
    names = set()
    for f in (socket.gethostname, socket.getfqdn):
        try:
            names.add(f().lower().rstrip("."))
        except Exception:
            pass
    return names - {""}


def host_allowed(hostport, extra=()):
    """True when a request's Host names this machine as a browser on this machine or the LAN
    would: an IP address, localhost, a name without a dot (a LAN name), a .local / .lan / ...
    name, this computer's own name, or one listed in allowed_hosts. A name with dots under a
    public domain is what a DNS-rebinding page sends — refused. No Host at all: not a browser."""
    h = host_name(hostport)
    if not h:
        return True
    if h in {host_name(x) for x in extra or ()} or _is_ip(h) or h == "localhost" or "." not in h:
        return True
    return h.endswith(_LAN_SUFFIXES) or h in _own_names()


def foreign_request(method, host, headers):
    """None when the request may go on, else why a browser sent it from another site:
    Sec-Fetch-Site cross-site (but a page opened by a link: GET + navigate), or a changing
    method whose Origin (else Referer) is not this page. Neither header: curl, a tool — passes."""
    site = (headers.get("Sec-Fetch-Site") or "").lower()
    navigate = method in ("GET", "HEAD") and (headers.get("Sec-Fetch-Mode") or "").lower() == "navigate"
    if site == "cross-site" and not navigate:
        return "a request from another site"
    if method in _SAFE_METHODS:
        return None
    src = headers.get("Origin")
    if src is None:
        src = headers.get("Referer")
    if src is None:
        return None
    if src.strip().lower() == "null":
        return "a request from a page with no origin"
    netloc = urlsplit(src.strip()).netloc.lower()
    if netloc != (host or "").strip().lower():
        return f"a request from {netloc or src}"
    return None


def bind_address(cli, cfg):
    """--bind wins, else "bind" of the config, else 127.0.0.1 (only this machine)."""
    if cli:
        return cli
    b = cfg.get("bind") if isinstance(cfg, dict) else None
    return b.strip() if isinstance(b, str) and b.strip() else DEFAULT_BIND


# ── the guard ───────────────────────────────────────────────────────────────

class Guard:
    def __init__(self, tool, home, find_addresses=reachable):
        """home: the tool's folder (~/.<tool>) or a function giving it — read on every call, so a
        test that moves the tool's home moves the guard's config too."""
        self.tool = tool
        self._home = home
        self.boot = str(int(time.time()))
        self._find = find_addresses
        self._lock = threading.Lock()
        self._rows = None
        self._rows_at = 0.0
        self._rows_bind = None

    @property
    def path(self):
        return Path(self._home() if callable(self._home) else self._home) / "config.json"

    # config (shared with the tool's own keys, if it has any — written by merging)
    def read(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def write(self, updates):
        cfg = self.read()
        cfg.update(updates)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    def auth_on(self, cfg=None):
        cfg = self.read() if cfg is None else cfg
        return cfg.get("auth") is not False and bool(cfg.get("auth_pass"))

    def bind(self, cli=None):
        """Where to listen: --bind (cli), else "bind" in the config, else 127.0.0.1."""
        return bind_address(cli, self.read())

    def allowed_hosts(self, cfg=None):
        cfg = self.read() if cfg is None else cfg
        extra = cfg.get("allowed_hosts") or []
        return [str(x).strip() for x in (extra if isinstance(extra, list) else [extra]) if str(x).strip()]

    def known_hosts(self, bind):
        """The names this server may be called by, as a list (for checks that take one, as mcp's):
        localhost, this computer's names, the addresses it listens on, allowed_hosts."""
        names = ["127.0.0.1", "localhost", "[::1]"] + sorted(_own_names())
        if bind and bind not in _LOCAL:
            names += [r["ip"] for r in self.rows(bind)]
        names += [host_name(x) for x in self.allowed_hosts()]
        return list(dict.fromkeys(n for n in names if n))

    def mcp_security(self, bind):
        """mcp's TransportSecuritySettings for an MCP server over HTTP: the Host must be one of
        known_hosts (any port), and a browser's Origin too (mcp checks lists only)."""
        from mcp.server.transport_security import TransportSecuritySettings
        hosts = self.known_hosts(bind)
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[f"{h}:*" for h in hosts],
            allowed_origins=[f"{p}://{h}:*" for h in hosts for p in ("http", "https")])

    def rows(self, bind):
        with self._lock:
            if self._rows is None or self._rows_bind != bind or time.time() - self._rows_at > _ADDR_TTL:
                try:
                    self._rows = self._find(bind)
                except Exception:
                    self._rows = []
                self._rows_at, self._rows_bind = time.time(), bind
            return list(self._rows)

    def state(self, bind, port=""):
        cfg = self.read()
        trusted = set(cfg.get("trusted_ips") or [])
        rows = [{**r, "trusted": r["ip"] in trusted} for r in self.rows(bind)]
        auth = self.auth_on(cfg)
        return {"tool": self.tool, "version": NETGUARD_VERSION, "boot": self.boot, "bind": bind, "port": port,
                "auth": auth, "user": cfg.get("auth_user", "") if auth else "",
                "has_password": bool(cfg.get("auth_pass")),
                "addresses": rows, "trusted_ips": sorted(trusted),
                "warn": not auth and any(not r["trusted"] for r in rows)}

    def check(self, header):
        """True when the Authorization header carries the saved user and password (or none is needed)."""
        cfg = self.read()
        if not self.auth_on(cfg):
            return True
        if not header or not header.startswith("Basic "):
            return False
        try:
            user, _, pwd = base64.b64decode(header[6:]).decode("utf-8", "replace").partition(":")
        except Exception:
            return False
        return (hmac.compare_digest(user.encode(), str(cfg.get("auth_user", "")).encode())
                and hmac.compare_digest(pwd.encode(), str(cfg.get("auth_pass", "")).encode()))

    def startup_note(self, bind, port):
        if bind in _LOCAL:
            return
        st = self.state(bind, str(port))
        if st["warn"]:
            where = ", ".join(f"{r['ip']}:{port}" for r in st["addresses"] if not r["trusted"])
            print(f"WARNING: {self.tool} is visible on the network at {where} with no password — set one "
                  f"on the page (lock button) or in {self.path}, or mark the network as private there.")

    # flask
    def install(self, app):
        from flask import Response, jsonify, request

        def bind():
            return app.config.get("NETGUARD_BIND", "127.0.0.1")

        @app.before_request
        def _netguard_origin():
            if not host_allowed(request.host, self.allowed_hosts()):
                return Response(f"{self.tool}: this address ({host_name(request.host)}) is not this computer - "
                                f"if it is, add it to allowed_hosts in {self.path}", 421,
                                {"Content-Type": "text/plain; charset=utf-8"})
            why = foreign_request(request.method, request.host, request.headers)
            if why:
                return Response(f"{self.tool}: refused {why} - only its own page may call it", 403,
                                {"Content-Type": "text/plain; charset=utf-8"})
            return None

        @app.before_request
        def _netguard_auth():
            if self.check(request.headers.get("Authorization", "")):
                return None
            return Response("Unauthorized", 401, {"WWW-Authenticate": f'Basic realm="{self.tool}"'})

        @app.get("/netguard.js")
        def _netguard_js():
            return Response(NETGUARD_JS, mimetype="application/javascript")

        @app.get("/api/netguard")
        def _netguard_state():
            port = request.host.rsplit(":", 1)[1] if ":" in request.host else ""
            return jsonify(self.state(bind(), port))

        @app.post("/api/netguard/trust")
        def _netguard_trust():
            """{"ips": [...]} marks current addresses as a private network; {"remove": ip}; {"clear": true}."""
            b = request.get_json(silent=True) or {}
            cfg = self.read()
            if b.get("clear"):
                trusted = []
            elif b.get("remove"):
                trusted = [ip for ip in cfg.get("trusted_ips") or [] if ip != b["remove"]]
            else:
                current = {r["ip"] for r in self.rows(bind())}
                trusted = sorted(set(cfg.get("trusted_ips") or []) | {ip for ip in b.get("ips") or [] if ip in current})
            self.write({"trusted_ips": trusted})
            return jsonify({"ok": True, "trusted_ips": trusted})

        @app.post("/api/netguard/password")
        def _netguard_password():
            """{"user", "password"} sets the password and turns it on; {"off": true} turns it off
            (the password stays in the config for turning it on again)."""
            b = request.get_json(silent=True) or {}
            if b.get("off"):
                self.write({"auth": False})
                return jsonify({"ok": True, "auth": False})
            if b.get("on"):
                if not self.read().get("auth_pass"):
                    return jsonify({"error": "no password saved yet"}), 400
                self.write({"auth": True})
                return jsonify({"ok": True, "auth": True})
            user, pwd = (b.get("user") or "").strip(), b.get("password") or ""
            if not user or not pwd or ":" in user:
                return jsonify({"error": "a user name (no ':') and a password are needed"}), 400
            self.write({"auth": True, "auth_user": user, "auth_pass": pwd})
            return jsonify({"ok": True, "auth": True})

        return self


# ── the page part: a lock button in the corner and the warning dialog ───────
# No dependency on the tool's own JS; colours from its theme variables with fallbacks.

NETGUARD_JS = r"""
(function () {
  const S = {
    en: {visible: '{tool} is visible on the network', at: 'Anyone on these networks can open it — there is no password:',
         set_pw: 'Set a password', user: 'user', password: 'password', save: 'Save and turn on',
         pw_on: 'Password is on (user {user})', pw_off_btn: 'Turn the password off', pw_on_btn: 'Turn it on again',
         private_title: 'Private networks (no password needed there)', mark: 'These ticked addresses are a private network',
         none: 'none', remove: 'remove', later: 'Later', close: 'Close', local: 'Only this computer can open {tool}',
         reload: 'Saved. The page reloads — the browser will ask for the user and password.',
         title_lock: 'Password and network', open_net: 'Open to the network: start it with --bind 0.0.0.0 (or "bind" in config.json)'},
    uk: {visible: '{tool} видно в мережі', at: 'Будь-хто в цих мережах може його відкрити — пароля немає:',
         set_pw: 'Встановити пароль', user: 'користувач', password: 'пароль', save: 'Зберегти й увімкнути',
         pw_on: 'Пароль увімкнено (користувач {user})', pw_off_btn: 'Вимкнути пароль', pw_on_btn: 'Увімкнути знову',
         private_title: 'Приватні мережі (там пароль не потрібен)', mark: 'Позначені адреси — приватна мережа',
         none: 'немає', remove: 'прибрати', later: 'Пізніше', close: 'Закрити', local: '{tool} відкривається лише на цьому комп’ютері',
         reload: 'Збережено. Сторінка перезавантажиться — браузер спитає користувача й пароль.',
         title_lock: 'Пароль і мережа', open_net: 'Відкрити в мережу: запуск з --bind 0.0.0.0 (або "bind" у config.json)'},
    de: {visible: '{tool} ist im Netzwerk sichtbar', at: 'Jeder in diesen Netzen kann es öffnen — kein Passwort:',
         set_pw: 'Passwort setzen', user: 'Benutzer', password: 'Passwort', save: 'Speichern und einschalten',
         pw_on: 'Passwort ist an (Benutzer {user})', pw_off_btn: 'Passwort ausschalten', pw_on_btn: 'Wieder einschalten',
         private_title: 'Private Netze (dort kein Passwort nötig)', mark: 'Die markierten Adressen sind ein privates Netz',
         none: 'keine', remove: 'entfernen', later: 'Später', close: 'Schließen', local: 'Nur dieser Computer kann {tool} öffnen',
         reload: 'Gespeichert. Die Seite lädt neu — der Browser fragt nach Benutzer und Passwort.',
         title_lock: 'Passwort und Netzwerk', open_net: 'Fürs Netz öffnen: mit --bind 0.0.0.0 starten (oder "bind" in config.json)'},
    fr: {visible: '{tool} est visible sur le réseau', at: 'N’importe qui sur ces réseaux peut l’ouvrir — aucun mot de passe :',
         set_pw: 'Définir un mot de passe', user: 'utilisateur', password: 'mot de passe', save: 'Enregistrer et activer',
         pw_on: 'Mot de passe actif (utilisateur {user})', pw_off_btn: 'Désactiver le mot de passe', pw_on_btn: 'Réactiver',
         private_title: 'Réseaux privés (pas de mot de passe là)', mark: 'Les adresses cochées sont un réseau privé',
         none: 'aucun', remove: 'retirer', later: 'Plus tard', close: 'Fermer', local: 'Seul cet ordinateur peut ouvrir {tool}',
         reload: 'Enregistré. La page se recharge — le navigateur demandera l’utilisateur et le mot de passe.',
         title_lock: 'Mot de passe et réseau', open_net: 'Ouvrir au réseau : lancer avec --bind 0.0.0.0 (ou "bind" dans config.json)'},
    es: {visible: '{tool} es visible en la red', at: 'Cualquiera en estas redes puede abrirlo — no hay contraseña:',
         set_pw: 'Poner una contraseña', user: 'usuario', password: 'contraseña', save: 'Guardar y activar',
         pw_on: 'Contraseña activa (usuario {user})', pw_off_btn: 'Quitar la contraseña', pw_on_btn: 'Activarla de nuevo',
         private_title: 'Redes privadas (sin contraseña allí)', mark: 'Las direcciones marcadas son una red privada',
         none: 'ninguna', remove: 'quitar', later: 'Más tarde', close: 'Cerrar', local: 'Solo este ordenador puede abrir {tool}',
         reload: 'Guardado. La página se recarga — el navegador pedirá usuario y contraseña.',
         title_lock: 'Contraseña y red', open_net: 'Abrir a la red: iniciar con --bind 0.0.0.0 (o "bind" en config.json)'},
    pt: {visible: '{tool} está visível na rede', at: 'Qualquer pessoa nestas redes pode abri-lo — não há senha:',
         set_pw: 'Definir uma senha', user: 'usuário', password: 'senha', save: 'Salvar e ativar',
         pw_on: 'Senha ativa (usuário {user})', pw_off_btn: 'Desativar a senha', pw_on_btn: 'Ativar de novo',
         private_title: 'Redes privadas (sem senha ali)', mark: 'Os endereços marcados são uma rede privada',
         none: 'nenhuma', remove: 'remover', later: 'Depois', close: 'Fechar', local: 'Só este computador pode abrir {tool}',
         reload: 'Salvo. A página recarrega — o navegador pedirá usuário e senha.',
         title_lock: 'Senha e rede', open_net: 'Abrir para a rede: iniciar com --bind 0.0.0.0 (ou "bind" no config.json)'},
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
  const C = {panel: 'var(--panel, #fff)', text: 'var(--text, #1f2328)', line: 'var(--line, var(--border, #ccc))',
             dim: 'var(--dim, var(--text-muted, #666))', accent: 'var(--accent, #5a47b0)', neg: 'var(--neg, var(--urgent, #b3261e))'};
  const btnCss = `font:inherit;padding:5px 12px;border-radius:6px;cursor:pointer;border:1px solid ${C.line};background:none;color:${C.text}`;
  const post = (url, body) => fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json'},
                                          body: JSON.stringify(body)}).then(r => r.json());
  let st = null, badge = null, dlg = null;

  const untrusted = () => st.addresses.filter(a => !a.trusted).map(a => a.ip).sort();
  const laterKey = () => `netguard:${st.tool}:${st.boot}:${untrusted().join(',')}`;

  function drawBadge() {
    if (!badge) {
      badge = el('button', {title: '', onclick: () => open(false),
        style: `position:fixed;right:10px;bottom:10px;z-index:9998;font-size:15px;line-height:1;padding:6px 8px;` +
               `border-radius:16px;cursor:pointer;border:1px solid ${C.line};background:${C.panel};opacity:.8`});
      document.body.append(badge);
    }
    badge.textContent = st.warn ? '⚠' : (st.auth ? '🔒' : '🔓');
    badge.style.color = st.warn ? 'inherit' : C.text;
    badge.style.borderColor = st.warn ? 'red' : '';
    badge.title = t('title_lock');
  }

  function close() { if (dlg) { dlg.remove(); dlg = null; } }

  function open(warning) {
    close();
    const box = el('div', {style: `background:${C.panel};color:${C.text};border:1px solid ${C.line};border-radius:10px;` +
                                  `max-width:520px;width:calc(100% - 32px);padding:18px 20px;font:14px/1.45 system-ui,sans-serif;` +
                                  `max-height:90vh;overflow:auto`});
    const port = st.port ? ':' + st.port : '';
    const ticks = [];
    if (st.warn) {
      box.append(el('h2', {style: `margin:0 0 8px;color:${C.neg};font-size:19px`}, '⚠ ' + t('visible', {tool: st.tool}).toUpperCase()));
      box.append(el('div', {style: `color:${C.dim};margin-bottom:6px`}, t('at')));
    } else {
      box.append(el('h3', {style: 'margin:0 0 8px'}, t('title_lock')));
      if (!st.addresses.length) box.append(el('div', {style: `color:${C.dim}`}, t('local', {tool: st.tool}), el('br'), t('open_net')));
    }
    for (const a of st.addresses) {
      const cb = el('input', {type: 'checkbox'});
      if (a.trusted) { cb.checked = true; cb.disabled = true; } else ticks.push([cb, a.ip]);
      box.append(el('label', {style: 'display:block;margin:3px 0'}, cb, ' ',
        el('b', null, a.kind === 'wifi' ? 'Wi-Fi' : (a.kind === 'ethernet' ? 'Ethernet' : (a.iface || 'IP'))),
        ' ' + a.ip + port + (a.iface && a.kind !== 'other' ? `  (${a.iface})` : '')));
    }
    if (ticks.length) box.append(el('button', {style: btnCss + ';margin:6px 0', onclick: async () => {
      const ips = ticks.filter(([cb]) => cb.checked).map(([, ip]) => ip);
      if (!ips.length) return;
      await post('/api/netguard/trust', {ips}); await load(); open(false);
    }}, t('mark')));

    // password
    box.append(el('h4', {style: 'margin:14px 0 6px'}, st.auth ? t('pw_on', {user: st.user}) : t('set_pw')));
    const u = el('input', {placeholder: t('user'), value: st.user || '', autocomplete: 'username', style: 'width:140px'});
    const p = el('input', {type: 'password', placeholder: t('password'), autocomplete: 'new-password', style: 'width:160px'});
    const msg = el('div', {style: `color:${C.dim};margin-top:4px`});
    box.append(el('div', {style: 'display:flex;gap:8px;flex-wrap:wrap'}, u, p,
      el('button', {style: btnCss, onclick: async () => {
        const r = await post('/api/netguard/password', {user: u.value, password: p.value});
        if (r.error) { msg.textContent = r.error; return; }
        msg.textContent = t('reload'); setTimeout(() => location.reload(), 1200);
      }}, t('save'))), msg);
    if (st.auth) box.append(el('button', {style: btnCss + ';margin-top:6px', onclick: async () => {
      await post('/api/netguard/password', {off: true}); await load(); open(false); }}, t('pw_off_btn')));
    else if (st.has_password) box.append(el('button', {style: btnCss + ';margin-top:6px', onclick: async () => {
      await post('/api/netguard/password', {on: true}); location.reload(); }}, t('pw_on_btn')));

    // private networks
    box.append(el('h4', {style: 'margin:14px 0 6px'}, t('private_title')));
    if (!st.trusted_ips.length) box.append(el('div', {style: `color:${C.dim}`}, t('none')));
    for (const ip of st.trusted_ips) box.append(el('div', null, ip + ' ',
      el('button', {style: btnCss + ';padding:1px 8px', onclick: async () => {
        await post('/api/netguard/trust', {remove: ip}); await load(); open(false); }}, t('remove'))));

    const row = el('div', {style: 'display:flex;justify-content:flex-end;gap:8px;margin-top:16px'});
    if (warning) row.append(el('button', {style: btnCss, onclick: () => {
      try { localStorage.setItem(laterKey(), '1'); } catch (e) {} close(); }}, t('later')));
    else row.append(el('button', {style: btnCss, onclick: close}, t('close')));
    box.append(row);
    dlg = el('div', {style: 'position:fixed;inset:0;z-index:9999;display:flex;align-items:center;justify-content:center;' +
                            'background:rgba(0,0,0,.45)'}, box);
    if (!warning) dlg.addEventListener('click', e => { if (e.target === dlg) close(); });
    document.body.append(dlg);
  }

  async function load() {
    try { st = await (await fetch('/api/netguard')).json(); } catch (e) { return; }
    drawBadge();
    let later = false;
    try { later = !!localStorage.getItem(laterKey()); } catch (e) {}
    if (st.warn && !later && !dlg) open(true);
  }
  const start = () => { load(); setInterval(load, 5 * 60 * 1000); };   // a changed address warns again
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start); else start();
})();
"""
