"""netguard — the password and the network warning (the same test in every tool with a web page)."""
import base64

from flask import Flask

from mokosh.ui.netguard import NETGUARD_JS, Guard

ROWS = [{"iface": "Wi-Fi", "kind": "wifi", "ip": "192.168.1.20"}]


def make(tmp_path, rows=ROWS, bind="0.0.0.0"):
    app = Flask(__name__)

    @app.get("/x")
    def x():
        return "ok"
    holder = {"rows": rows}
    g = Guard("t", tmp_path / "home", find_addresses=lambda b: [] if b == "127.0.0.1" else holder["rows"])
    g.install(app)
    app.config["NETGUARD_BIND"] = bind
    return app.test_client(), g, holder


def basic(user, pwd):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{pwd}".encode()).decode()}


def test_local_only_no_warning(tmp_path):
    c, _, _ = make(tmp_path, bind="127.0.0.1")
    st = c.get("/api/netguard").get_json()
    assert st["addresses"] == [] and not st["warn"] and not st["auth"]
    assert c.get("/x").status_code == 200


def test_exposed_warns_until_marked_private(tmp_path):
    c, _, _ = make(tmp_path)
    st = c.get("/api/netguard").get_json()
    assert st["warn"] and st["addresses"][0]["ip"] == "192.168.1.20"
    # only this machine's current addresses can be marked
    r = c.post("/api/netguard/trust", json={"ips": ["192.168.1.20", "10.9.9.9"]}).get_json()
    assert r["trusted_ips"] == ["192.168.1.20"]
    assert not c.get("/api/netguard").get_json()["warn"]
    c.post("/api/netguard/trust", json={"remove": "192.168.1.20"})
    assert c.get("/api/netguard").get_json()["warn"]


def test_a_new_address_warns_again(tmp_path):
    c, g, holder = make(tmp_path)
    c.post("/api/netguard/trust", json={"ips": ["192.168.1.20"]})
    holder["rows"] = [{"iface": "Wi-Fi", "kind": "wifi", "ip": "10.0.0.7"}]
    g._rows = None                                  # the address cache expired
    st = c.get("/api/netguard").get_json()
    assert st["warn"] and st["trusted_ips"] == ["192.168.1.20"]


def test_password_is_basic_auth_kept_in_config(tmp_path):
    c, g, _ = make(tmp_path)
    assert c.post("/api/netguard/password", json={"user": "", "password": "x"}).status_code == 400
    assert c.post("/api/netguard/password", json={"user": "me", "password": "s3cret"}).get_json()["auth"]
    cfg = g.read()
    assert cfg["auth_user"] == "me" and cfg["auth_pass"] == "s3cret" and cfg["auth"] is True
    r = c.get("/x")
    assert r.status_code == 401 and r.headers["WWW-Authenticate"].startswith("Basic")
    assert c.get("/x", headers=basic("me", "wrong")).status_code == 401
    assert c.get("/x", headers=basic("me", "s3cret")).status_code == 200
    st = c.get("/api/netguard", headers=basic("me", "s3cret")).get_json()
    assert st["auth"] and not st["warn"] and st["user"] == "me" and "auth_pass" not in st
    # off: open again, the password kept for turning it on
    c.post("/api/netguard/password", json={"off": True}, headers=basic("me", "s3cret"))
    assert c.get("/x").status_code == 200 and g.read()["auth_pass"] == "s3cret"
    c.post("/api/netguard/password", json={"on": True})
    assert c.get("/x").status_code == 401


def test_config_merges_with_other_keys(tmp_path):
    c, g, _ = make(tmp_path)
    g.write({"theme": "ocean"})
    c.post("/api/netguard/trust", json={"ips": ["192.168.1.20"]})
    assert g.read()["theme"] == "ocean"


def test_page_script(tmp_path):
    c, _, _ = make(tmp_path)
    r = c.get("/netguard.js")
    assert r.status_code == 200 and "javascript" in r.content_type and "/api/netguard" in NETGUARD_JS


def test_the_tool_app_has_it(tmp_path, monkeypatch):
    from mokosh.ui import server
    monkeypatch.setattr(server, 'HOME', tmp_path / 'h')
    monkeypatch.setattr(server, '_start', str(tmp_path))
    c = server.create_app().test_client()
    assert c.get("/netguard.js").status_code == 200
    assert "warn" in c.get("/api/netguard").get_json()


# ── v2: where it listens, who may call it ───────────────────────────────────

def test_bind_cli_then_config_then_local(tmp_path):
    from mokosh.ui.netguard import DEFAULT_BIND, PRIVATE_KEYS
    g = Guard("t", tmp_path / "home")
    assert g.bind() == DEFAULT_BIND == "127.0.0.1"
    g.write({"bind": "0.0.0.0"})
    assert g.bind() == "0.0.0.0" and g.bind("192.168.1.20") == "192.168.1.20"
    assert {"bind", "allowed_hosts"} <= set(PRIVATE_KEYS)       # no page writes them


def test_host_of_another_name_is_refused(tmp_path):
    c, g, _ = make(tmp_path)
    for host in ("localhost:8099", "127.0.0.1:8099", "[::1]:8099", "192.168.1.20:8099", "panteon:8099",
                 "panteon.local:8099"):
        assert c.get("/x", headers={"Host": host}).status_code == 200, host
    r = c.get("/x", headers={"Host": "rebind.attacker.example:8099"})
    assert r.status_code == 421 and "allowed_hosts" in r.get_data(as_text=True)
    g.write({"allowed_hosts": ["rebind.attacker.example"]})
    assert c.get("/x", headers={"Host": "rebind.attacker.example:8099"}).status_code == 200


def test_a_page_of_another_site_is_refused(tmp_path):
    c, _, _ = make(tmp_path)
    own = {"Host": "127.0.0.1:8099"}
    ok = c.post("/api/netguard/trust", json={"clear": True}, headers={**own, "Origin": "http://127.0.0.1:8099"})
    assert ok.status_code == 200
    assert c.post("/api/netguard/trust", json={"clear": True}, headers=own).status_code == 200   # curl, a tool
    for bad in ({"Origin": "http://evil.example"}, {"Origin": "http://127.0.0.1:9999"}, {"Origin": "null"},
                {"Referer": "http://evil.example/page"}):
        r = c.post("/api/netguard/password", json={"user": "me", "password": "x"}, headers={**own, **bad})
        assert r.status_code == 403, bad
    assert c.get("/x", headers={**own, "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "no-cors"}).status_code == 403
    assert c.get("/x", headers={**own, "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"}).status_code == 200
    assert "auth_pass" not in Guard("t", tmp_path / "home").read()          # the refused POST changed nothing


def test_known_hosts_for_mcp(tmp_path):
    g = Guard("t", tmp_path / "home", find_addresses=lambda b: ROWS)
    g.write({"allowed_hosts": ["box.example:80"]})
    hosts = g.known_hosts("0.0.0.0")
    assert {"127.0.0.1", "localhost", "192.168.1.20", "box.example"} <= set(hosts)
    assert "192.168.1.20" not in g.known_hosts("127.0.0.1")
