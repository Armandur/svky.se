import json
import re
import sqlite3
import subprocess
from urllib.parse import urlencode

import pytest
import test_tjansteproxy_compose as composeprov
from test_tjansteproxy_compose import _MAL, _ROT, Stack, _vanta

from app.tjansterevision import Tjanstevag
from drift.tjansteproxy.regler import bygg_config, tolka_malregister

pytestmark = composeprov.pytestmark
staging = composeprov.stack

_CADDY_IMAGE = (
    "caddy:2.11.9-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0"
)

_COMPOSE = """
services:
  svky:
    env_file: !reset []
    environment:
      BASE_URL: https://svky.se
      SECRET_KEY: lokalt-prov-utan-riktiga-sessioner
      SMTP_HOST: 127.0.0.1
      SMTP_PORT: "1"
    volumes:
      - ${TJANS_PROVKATALOG:?}/data:/app/data
      - ./app:/app/app:ro
  caddy:
    ports: !reset []
    volumes:
      - ${TJANS_PROVKATALOG:?}/Caddyfile:/etc/caddy/Caddyfile:ro
      - ./Caddyfile:/etc/caddy/produktionsbas:ro
  publicerare:
    environment:
      XDG_DATA_HOME: /prov-tls-validering
    tmpfs:
      - /prov-tls-validering
    volumes:
      - ${TJANS_PROVKATALOG:?}/Caddyfile:/etc/caddy/Caddyfile:ro
      - ${TJANS_PROVKATALOG:?}/data:/databas:ro
  stubb:
    image: python:3.12-slim
    pull_policy: never
    command: ["python", "-u", "/prov/stubb.py"]
    volumes:
      - ./tests/tjansteproxy:/prov:ro
    networks: [tjanster]
"""

_HTTPS_ANROP = """
import http.client
import json
import ssl
import sys

vag, vard, sni, root, method, headers, body = sys.argv[1:]
if root:
    class HTTPS(http.client.HTTPSConnection):
        def connect(self):
            http.client.HTTPConnection.connect(self)
            self.sock = self._context.wrap_socket(self.sock, server_hostname=sni)
    anslutning = HTTPS('caddy', context=ssl.create_default_context(cadata=root), timeout=5)
else:
    anslutning = http.client.HTTPConnection('caddy', timeout=5)
anslutning.connect()
klient = anslutning.sock.getsockname()[0]
anslutning.request(method, vag, body=body or None, headers={**json.loads(headers), 'Host': vard})
svar = anslutning.getresponse()
print(json.dumps([svar.status, dict(svar.getheaders()), svar.read().decode(), klient]))
"""


class ProdStack(Stack):
    composefil = "docker-compose.yml"

    def get(self, vag, vard="svky.se", *, tls=True, headers=None, method="GET", body=""):
        sni = "www.svky.se" if vard == "www.svky.se" else "svky.se"
        resultat = self.compose(
            "exec",
            "-T",
            "stubb",
            "python",
            "-c",
            _HTTPS_ANROP,
            vag,
            vard,
            sni,
            self.rotcert if tls else "",
            method,
            json.dumps(headers or {}),
            body,
        )
        kod, svarshuvuden, svar, klient = json.loads(resultat.stdout)
        return kod, {namn.lower(): varde for namn, varde in svarshuvuden.items()}, svar, klient

    def adapterad_bas(self, caddyfil):
        return json.loads(
            self.compose(
                "exec",
                "-T",
                "caddy",
                "caddy",
                "adapt",
                "--config",
                caddyfil,
                "--adapter",
                "caddyfile",
            ).stdout
        )

    def aktiv(self):
        resultat = self.compose(
            "exec",
            "-T",
            "publicerare",
            "python",
            "-c",
            "import json; from pathlib import Path; "
            "from drift.tjansteproxy.publicerare import Caddy; "
            "print(json.dumps(Caddy(Path('/run/svky-caddy/admin.sock')).aktiv()))",
            check=False,
        )
        assert resultat.returncode == 0, resultat.stderr
        return json.loads(resultat.stdout)


@pytest.fixture
def prod(tmp_path):
    katalog = tmp_path / "produktion"
    katalog.mkdir()
    prod = ProdStack(katalog)
    prod.provfil = str(katalog / "compose.yml")
    prod.env["SVKY_PROD_TARGETS_DIR"] = str(prod.register)
    prod.malfil.write_text("{}")
    (katalog / "compose.yml").write_text(_COMPOSE)
    bas = (_ROT / "Caddyfile").read_text()
    (katalog / "Caddyfile").write_text(bas.replace("{\n", "{\n    local_certs\n", 1))
    try:
        prod.compose(
            "up", "--pull", "never", "--build", "-d", "svky", "caddy", "publicerare", "stubb"
        )
        prod.rotcert = _vanta(
            lambda: (
                prod.compose(
                    "exec", "-T", "caddy", "cat", "/data/caddy/pki/authorities/local/root.crt"
                ).stdout
            ),
            lambda cert: cert.startswith("-----BEGIN CERTIFICATE-----"),
        )
        _vanta(lambda: prod.get("/healthz"), lambda svar: svar[0] == 200)
        yield prod
    except Exception as fel:
        if isinstance(fel, subprocess.CalledProcessError):
            print(fel.stderr)
        print(prod.compose("logs", "--tail", "60", check=False).stdout)
        raise
    finally:
        prod.compose("down", "-v", check=False)


def _tls_och_lagring(config):
    http = config["apps"]["http"]
    servrar = [server for server in http["servers"].values() if ":443" in server["listen"]]
    vardar = {
        vard
        for server in servrar
        for regel in server["routes"]
        for match in regel.get("match", [])
        for vard in match.get("host", [])
    }
    return vardar, config.get("storage"), config["apps"].get("tls")


def _monteringar(stack, tjanst):
    container = stack.compose("ps", "-q", tjanst).stdout.strip()
    resultat = subprocess.check_output(
        ["docker", "inspect", "--format", "{{json .Mounts}}", container], text=True
    )
    return {montering["Destination"]: montering for montering in json.loads(resultat)}


def _kontrollera_isoleringen(prod, staging):
    socket = "/run/svky-caddy"
    caddy = _monteringar(prod, "caddy")
    publicerare = _monteringar(prod, "publicerare")
    app = _monteringar(prod, "svky")
    assert caddy["/data"]["Name"] == f"{prod.namn}_caddy_data"
    assert caddy["/config"]["Name"] == f"{prod.namn}_caddy_config"
    assert caddy[socket]["Name"] == publicerare[socket]["Name"] == f"{prod.namn}_caddy_admin"
    assert not publicerare[socket]["RW"]
    assert not publicerare["/mal"]["RW"]
    assert not publicerare["/databas"]["RW"]
    assert not app["/app/tjanstestatus"]["RW"]
    assert app["/app/tjanstestatus"]["Name"] == publicerare["/status"]["Name"]
    assert socket not in app and socket not in _monteringar(prod, "stubb")
    staging_publicerare = _monteringar(staging, "publicerare")
    for vag in (socket, "/status", "/var/lib/svky-publisher", "/mal", "/databas"):
        assert publicerare[vag]["Source"] != staging_publicerare[vag]["Source"]

    rattigheter = prod.compose(
        "exec", "-T", "caddy", "stat", "-c", "%a %u:%g", f"{socket}/admin.sock"
    )
    assert rattigheter.stdout.strip() == "600 0:0"
    config = json.loads(prod.compose("config", "--format", "json").stdout)
    assert config["networks"]["tjanster"]["internal"] is True
    assert config["networks"]["tjanster"]["name"] == f"{prod.namn}_tjanster"
    assert set(config["services"]["svky"]["networks"]) == {"default"}
    assert set(config["services"]["stubb"]["networks"]) == {"tjanster"}
    assert not config["services"]["svky"].get("ports")


def test_prod_publicerar_utan_att_andra_tls_kortlankar_eller_staging(prod, staging):
    _kontrollera_isoleringen(prod, staging)
    prod_utan_test_ca = prod.adapterad_bas("/etc/caddy/produktionsbas")
    kandidat = bygg_config(
        prod_utan_test_ca,
        "https://svky.se",
        (Tjanstevag(1, "bibelord", "stubb"),),
        tolka_malregister({"stubb": _MAL}),
        vard="svky.se",
    )
    assert _tls_och_lagring(kandidat) == _tls_och_lagring(prod_utan_test_ca)
    prod.compose(
        "exec",
        "-T",
        "publicerare",
        "env",
        "XDG_DATA_HOME=/rotfilsystemet",
        "python",
        "-c",
        "import json, sys; from pathlib import Path; "
        "from drift.tjansteproxy.publicerare import Caddy; "
        "Caddy(Path('/run/svky-caddy/admin.sock')).validera(json.loads(sys.argv[1]))",
        json.dumps(kandidat),
    )

    bas = prod.adapterad_bas("/etc/caddy/Caddyfile")
    tls = _tls_och_lagring(bas)
    assert tls[0] == {"svky.se", "www.svky.se"}
    assert prod.aktiv() == bas
    grans = prod.compose("exec", "-T", "caddy", "printenv", "XDG_DATA_HOME", "XDG_CONFIG_HOME")
    assert grans.stdout.splitlines() == ["/data", "/config"]
    version = prod.compose("exec", "-T", "caddy", "caddy", "version").stdout
    assert version.startswith("v2.11.9 ")
    assert prod.compose("exec", "-T", "publicerare", "caddy", "version").stdout == version
    for tjanst in ("caddy-tjanster", "publicerare"):
        assert staging.compose("exec", "-T", tjanst, "caddy", "version").stdout == version
    for stack, tjanst in ((prod, "caddy"), (staging, "caddy-tjanster")):
        config = json.loads(stack.compose("config", "--format", "json").stdout)
        assert config["services"][tjanst]["image"] == _CADDY_IMAGE
    tom = _vanta(prod.status, lambda s: s["tillampad_revision"] == 0)
    assert tom["fel"] == []
    assert tom["aktiva_vagar"] == []
    assert tom["mal"] == {}
    assert prod.get("/bibelord")[0] == 404
    okand_vard_fore = prod.get("/bibelord", "okand.invalid")

    with sqlite3.connect(prod.databas) as db:
        db.execute(
            "INSERT INTO links(code, target_url, status) VALUES ('grannlank', ?, 1)",
            ("https://www.svenskakyrkan.se/",),
        )
    kod, headers, *_ = prod.get("/grannlank")
    assert (kod, headers["location"]) == (302, "https://www.svenskakyrkan.se/")
    staging.spara(0, Tjanstevag(2, "stagingord", "stubb"))
    _vanta(staging.status, lambda s: s["tillampad_revision"] == 1)

    prod.malfil.write_text(json.dumps({"stubb": {**_MAL, "namn": "Produktionens provmål"}}))
    prod.spara(0, Tjanstevag(1, "bibelord", "stubb"))
    status = _vanta(prod.status, lambda s: s["tillampad_revision"] == 1)
    assert status["mal"]["stubb"]["namn"] == "Produktionens provmål"
    assert [vag["prefix"] for vag in status["aktiva_vagar"]] == ["bibelord"]
    aktiv = prod.aktiv()
    assert _tls_och_lagring(aktiv) == tls
    assert aktiv == bygg_config(
        bas,
        "https://svky.se",
        (Tjanstevag(1, "bibelord", "stubb"),),
        tolka_malregister({"stubb": _MAL}),
        vard="svky.se",
    )
    assert prod.get("/stagingord")[0] == 404
    kod, headers, svar, _ = prod.get("/bibelord")
    assert kod == 200 and "Provvers" in svar
    assert "script-src https://svky.se/bibelord/" in headers["content-security-policy"]

    kod, headers, *_ = prod.get("/bibelord?extra=1", "www.svky.se")
    assert (kod, headers["location"]) == (301, "https://svky.se/bibelord?extra=1")
    for vard in ("svky.se", "www.svky.se"):
        kod, headers, *_ = prod.get("/bibelord?extra=1", vard, tls=False)
        assert (kod, headers["location"]) == (308, f"https://{vard}/bibelord?extra=1")
    kod, _, svar, _ = prod.get("/bibelord", "okand.invalid")
    assert (kod, svar) == (okand_vard_fore[0], okand_vard_fore[2])
    assert "Provvers" not in svar
    kod, headers, *_ = prod.get("/grannlank")
    assert (kod, headers["location"]) == (302, "https://www.svenskakyrkan.se/")

    stagingstatus = staging.status()
    assert stagingstatus["mal"]["stubb"]["namn"] == "Testmål"
    assert [vag["prefix"] for vag in stagingstatus["aktiva_vagar"]] == ["stagingord"]
    assert staging.get("/stagingord")[0] == 200
    assert staging.get("/bibelord")[0] == 404


def test_prod_skickar_anslutningens_adress_till_appen(prod):
    _, headers, formularet, _ = prod.get("/login")
    token = re.search(r'name="csrf_token" value="([^"]+)"', formularet).group(1)
    kod, _, _, klient = prod.get(
        "/login",
        method="POST",
        headers={
            "Cookie": headers["set-cookie"].split(";", 1)[0],
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Forwarded-For": "203.0.113.9",
        },
        body=urlencode({"email": "prov@svenskakyrkan.se", "csrf_token": token}),
    )
    assert kod == 200
    with sqlite3.connect(prod.databas) as db:
        assert db.execute("SELECT ip FROM rate_limits WHERE action = 'login-ip'").fetchall() == [
            (klient,)
        ]
    assert klient != "203.0.113.9"
