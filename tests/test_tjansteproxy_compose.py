import http.client
import json
import os
import sqlite3
import subprocess
import time
import uuid
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
import yaml

from app.namnkatalog import reservera_tjanstenamn
from app.tjansterevision import Tjanstevag, spara_onskad_revision

pytestmark = pytest.mark.skipif(
    os.getenv("SVKY_TJANSTEPROXY_PROV") != "1", reason="Startar en lokal Compose-stack"
)

_ROT = Path(__file__).resolve().parents[1]
_MAL = {
    "namn": "Testmål",
    "vard": "stubb",
    "port": 8080,
    "halsovag": "/healthz",
    "publika_vagar": {
        "/": "/widget",
        "/rss.xml": "/rss.xml",
        "/widget.js": "/widget.js",
        "/widget.css": "/widget.css",
        "/font.woff2": "/font.woff2",
        "/revision": "/widget/revision",
        "/omdirigering": "/omdirigering",
    },
    "cors": ["/font.woff2", "/revision"],
}
_BIBELORD_VAGAR = {
    "/": "/widget",
    "/rss.xml": "/rss.xml",
    "/widget/revision": "/widget/revision",
}
for filnamn in (
    "widget.css",
    "widget.js",
    "screen-refresh.js",
    "Spectral-Regular.ttf",
    "Spectral-Italic.ttf",
    "OFL.txt",
):
    _BIBELORD_VAGAR[f"/widget-assets/{filnamn}"] = f"/widget-assets/{filnamn}"
_BIBELORD = {
    "namn": "Dagens bibelord",
    "vard": "bibelord-rss",
    "port": 8080,
    "halsovag": "/healthz",
    "publika_vagar": _BIBELORD_VAGAR,
    "cors": [
        "/widget/revision",
        "/widget-assets/Spectral-Regular.ttf",
        "/widget-assets/Spectral-Italic.ttf",
    ],
}


def _vanta(las, villkor, sekunder=45):
    slut = time.monotonic() + sekunder
    senaste = None
    while time.monotonic() < slut:
        try:
            senaste = las()
            if villkor(senaste):
                return senaste
        except (OSError, http.client.HTTPException, subprocess.CalledProcessError) as fel:
            senaste = fel
        time.sleep(0.25)
    raise AssertionError(f"Provet fick senast {senaste!r}")


class Stack:
    composefil = "docker-compose.staging.yml"
    provfil = "tests/tjansteproxy/compose.yml"

    def __init__(self, tmp_path, bibelord=False):
        self.namn = f"svky-tjansteprov-{uuid.uuid4().hex[:8]}"
        self.port = int(subprocess.check_output(["svc", "port"], text=True).strip())
        self.origin = f"http://127.0.0.1:{self.port}"
        self.data = tmp_path / "data"
        self.data.mkdir()
        self.register = tmp_path / "mal"
        self.register.mkdir()
        self.databas = self.data / "links.db"
        self.malfil = self.register / "mal.json"
        mal = {"stubb": _MAL}
        if bibelord:
            mal["bibelord-rss"] = _BIBELORD
            (tmp_path / "kalla").mkdir(mode=0o755)
        bibelord_compose = yaml.safe_load((_ROT / "bibelord-rss/compose.staging.yml").read_text())
        self.malfil.write_text(json.dumps(mal))
        self.env = {
            **os.environ,
            "BASE_URL": self.origin,
            "SVKY_IMAGE": "ghcr.io/armandur/svky.se:latest",
            "SVKY_STAGING_CADDY_PORT": str(self.port),
            "SVKY_STAGING_TARGETS_DIR": str(self.register),
            "TJANS_PROVKATALOG": str(tmp_path),
            "TJANS_BIBELORD_IMAGE": bibelord_compose["services"]["bibelord-rss"]["image"],
        }

    def compose(self, *args, check=True):
        return subprocess.run(
            [
                "docker",
                "compose",
                "-p",
                self.namn,
                "--profile",
                "tjansteproxy",
                "-f",
                self.composefil,
                "-f",
                self.provfil,
                *args,
            ],
            env=self.env,
            cwd=_ROT,
            text=True,
            capture_output=True,
            timeout=60,
            check=check,
        )

    def get(self, vag, headers=None, method="GET"):
        anslutning = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            anslutning.request(method, vag, headers=headers or {})
            svar = anslutning.getresponse()
            return (
                svar.status,
                {key.lower(): value for key, value in svar.getheaders()},
                svar.read(),
            )
        finally:
            anslutning.close()

    def status(self):
        resultat = self.compose("exec", "-T", "svky", "cat", "/app/tjanstestatus/status.json")
        return json.loads(resultat.stdout)

    def spara(self, revision, *vagar):
        with sqlite3.connect(self.databas) as db:
            db.execute("BEGIN IMMEDIATE")
            for vag in vagar:
                reservera_tjanstenamn(db, vag.service_id, vag.prefix)
            return spara_onskad_revision(db, revision, vagar)


@pytest.fixture
def stack(tmp_path, request):
    bibelord = getattr(request, "param", False)
    stack = Stack(tmp_path, bibelord=bibelord)
    targets = ["svky", "caddy-tjanster", "publicerare", "stubb"]
    if bibelord:
        targets.append("bibelord-rss")
    registrerad = False
    try:
        if bibelord:
            stack.compose("pull", "bibelord-rss")
        stack.compose(
            "up",
            "--pull",
            "never",
            "--build",
            "-d",
            *targets,
        )
        _vanta(lambda: stack.get("/healthz"), lambda svar: svar[0] == 200)
        container = stack.compose("ps", "-q", "caddy-tjanster").stdout.strip()
        pid = subprocess.check_output(
            ["docker", "inspect", "-f", "{{.State.Pid}}", container], text=True
        ).strip()
        subprocess.run(
            [
                "svc",
                "register",
                stack.namn,
                "--port",
                str(stack.port),
                "--project",
                "svky",
                "--pid",
                pid,
            ],
            check=True,
        )
        registrerad = True
        assert f":{stack.port}" in subprocess.check_output(["ss", "-tln"], text=True)
        yield stack
    except Exception as fel:
        if isinstance(fel, subprocess.CalledProcessError):
            print(fel.stderr)
        print(stack.compose("logs", "--tail", "60", check=False).stdout)
        raise
    finally:
        stack.compose("down", "-v", "--rmi", "local", check=False)
        if registrerad:
            subprocess.run(["svc", "unregister", stack.namn], check=True)


def test_staging_publicerar_hel_revision_och_isolerar_tjansten(stack):
    with sqlite3.connect(stack.databas) as db:
        db.execute(
            "INSERT INTO links(code, target_url, status) VALUES ('bibelordextra', ?, 1)",
            ("https://www.svenskakyrkan.se/",),
        )
    stack.spara(0, Tjanstevag(1, "bibelord", "stubb"))
    status = _vanta(stack.status, lambda s: s["tillampad_revision"] == 1)
    assert status["mal"]["stubb"]["frisk"] is True
    assert status["fel"] == []

    kod, headers, body = stack.get(
        "/bibelord", {"Cookie": "session=lokal-provsession", "Authorization": "Bearer prov"}
    )
    assert kod == 200
    assert b"Provvers" in body
    assert headers["content-security-policy"].startswith("sandbox allow-scripts;")
    assert "allow-same-origin" not in headers["content-security-policy"]
    assert headers["x-stubb-fick-cookie"] == headers["x-stubb-fick-auth"] == "False"
    assert not {
        "set-cookie",
        "clear-site-data",
        "service-worker-allowed",
        "access-control-allow-credentials",
        "access-control-allow-origin",
    }.intersection(headers)
    assert stack.get("/bibelord/admin")[0] == 404
    assert stack.get("/bibelord/healthz")[0] == 404
    assert stack.get("/bibelord", method="POST")[0] == 404
    assert stack.get("/bibelord/rss.xml?visa=text")[2] == b"/rss.xml?visa=text"
    kod, headers, _ = stack.get("/bibelord/omdirigering")
    assert kod == 502
    assert "location" not in headers
    for vag in ("/bibelord/revision", "/bibelord/font.woff2"):
        kod, headers, _ = stack.get(vag, {"Origin": "null"})
        assert kod == 200
        assert headers["access-control-allow-origin"] == "*"
        assert "access-control-allow-credentials" not in headers
    assert "GET /admin " not in stack.compose("logs", "stubb").stdout
    if webblasare := os.getenv("SVKY_TJANSTEPROXY_WEBBLASARE"):
        subprocess.run(
            [webblasare, "tests/tjansteproxy/webblasare.py", stack.origin],
            cwd=_ROT,
            check=True,
            timeout=30,
        )

    config = json.loads(stack.compose("config", "--format", "json").stdout)
    app = config["services"]["svky"]
    assert {v["target"] for v in app["volumes"]} == {
        "/app/data",
        "/app/app",
        "/app/tjanstestatus",
    }
    assert set(app["networks"]) == {"default"}
    assert set(config["services"]["publicerare"]["networks"]) == {"tjanster"}
    stack.compose(
        "exec",
        "-T",
        "svky",
        "sh",
        "-ec",
        "test ! -e /run/svky-caddy/admin.sock && test ! -e /var/run/docker.sock "
        "&& test ! -e /mal/mal.json && ! touch /app/tjanstestatus/skrivprov",
    )
    stack.compose(
        "exec",
        "-T",
        "publicerare",
        "sh",
        "-ec",
        "! touch /mal/skrivprov && ! touch /databas/skrivprov",
    )
    stack.compose(
        "exec",
        "-T",
        "svky",
        "python",
        "-c",
        "import socket; s=socket.socket(); s.settimeout(2); "
        "assert s.connect_ex(('caddy-tjanster', 2019)) != 0",
    )

    stack.spara(1, Tjanstevag(1, "bibelord", "stubb"), Tjanstevag(2, "annat", "okant"))
    status = _vanta(stack.status, lambda s: s["onskad_revision"] == 2)
    assert status["tillampad_revision"] == 1
    assert status["fel"] == ["Mål okant är inte godkänt."]
    stack.compose("restart", "publicerare", "caddy-tjanster")
    _vanta(lambda: stack.get("/bibelord"), lambda svar: svar[0] == 200)
    assert stack.status()["tillampad_revision"] == 1

    stack.compose("stop", "stubb")
    _vanta(stack.status, lambda s: not s["mal"]["stubb"]["frisk"])
    assert stack.get("/bibelord")[0] == 502
    kod, headers, _ = stack.get("/bibelordextra")
    assert (kod, headers["location"]) == (302, "https://www.svenskakyrkan.se/")
    assert "access-control-allow-origin" not in headers
    assert "sandbox" not in headers.get("content-security-policy", "")

    ny_fil = stack.register / "ny.json"
    ny_fil.write_text("{}")
    ny_fil.replace(stack.malfil)
    status = _vanta(stack.status, lambda s: s["aktiva_vagar"] == [])
    assert status["tillampad_revision"] is None
    assert stack.get("/bibelord")[0] == 404
    assert stack.get("/bibelordextra")[0] == 302


def test_staging_aterstaller_verklig_caddy_efter_fel_vid_bekraftelsen(stack):
    stack.spara(0, Tjanstevag(1, "bibelord", "stubb"))
    _vanta(stack.status, lambda s: s["tillampad_revision"] == 1)
    stack.compose("stop", "publicerare")
    stack.spara(1, Tjanstevag(2, "annat", "stubb"))
    resultat = stack.compose(
        "run",
        "--rm",
        "--no-deps",
        "-T",
        "publicerare",
        "python",
        "-c",
        """
import sys
from drift.tjansteproxy import publicerare

ladda = publicerare.Caddy.ladda
laddningar = []

def fel_vid_forsta_bekraftelsen(caddy, config):
    ladda(caddy, config)
    laddningar.append(len(laddningar) + 1)
    print(f'Caddy laddade konfiguration {laddningar[-1]}', flush=True)
    if len(laddningar) == 1:
        raise RuntimeError('Planerat provfel efter laddning.')

publicerare.Caddy.ladda = fel_vid_forsta_bekraftelsen
sys.argv = ['publicerare', '--en-gang']
publicerare.main()
""",
        check=False,
    )
    assert resultat.returncode == 1
    assert resultat.stdout.splitlines() == [
        "Caddy laddade konfiguration 1",
        "Caddy laddade konfiguration 2",
    ]
    assert stack.get("/bibelord")[0] == 200
    assert stack.get("/annat")[0] == 404
    status = stack.status()
    assert status["onskad_revision"] == 2
    assert status["tillampad_revision"] == 1
    assert status["fel"] == ["Planerat provfel efter laddning."]


@pytest.mark.skipif(
    not os.getenv("SVKY_TJANSTEPROXY_WEBBLASARE"), reason="Provar admin och widget i Chromium"
)
@pytest.mark.parametrize("stack", [True], indirect=True)
def test_bibelord_fran_admin_genom_caddy(stack, tmp_path):
    maladress = "https://www.svenskakyrkan.se/"
    with sqlite3.connect(stack.databas) as db:
        admin_id = db.execute(
            "INSERT INTO users (email, is_admin) VALUES ('prov@svenskakyrkan.se', 1)"
        ).lastrowid
        db.execute(
            "INSERT INTO links(code, target_url, status) VALUES ('bibelordextra', ?, 1)",
            (maladress,),
        )
    cookie = stack.compose(
        "exec",
        "-T",
        "svky",
        "python",
        "-c",
        "import sys; from app.auth import create_session_cookie; "
        "print(create_session_cookie(int(sys.argv[1])))",
        str(admin_id),
    ).stdout.strip()

    def webblasare(steg, *argument):
        subprocess.run(
            [
                os.environ["SVKY_TJANSTEPROXY_WEBBLASARE"],
                "tests/tjansteproxy/bibelord_webblasare.py",
                stack.origin,
                cookie,
                steg,
                *argument,
            ],
            cwd=_ROT,
            check=True,
            timeout=60,
        )

    def grannlank():
        kod, headers, _ = stack.get("/bibelordextra")
        assert (kod, headers.get("location")) == (302, maladress)

    def revision(nummer):
        return _vanta(stack.status, lambda status: status["tillampad_revision"] == nummer)

    _vanta(stack.status, lambda status: status["mal"]["bibelord-rss"]["frisk"])
    grannlank()
    webblasare("publicera")
    revision(3)
    grannlank()
    assert b'<p id="vers">Provvers</p>' in stack.get("/tjansteprov")[2]

    kod, headers, body = stack.get("/bibelord", {"X-Forwarded-Prefix": "/forfalskat"})
    assert kod == 200 and "location" not in headers
    assert "Bibelordet är inte tillgängligt just nu." in body.decode()
    assert b'data-revision-url="/bibelord/widget/revision"' in body
    assert stack.get("/bibelord/rss.xml")[0] == 503
    assert stack.get("/bibelord/healthz")[0] == 404
    container_id = stack.compose("ps", "-q", "bibelord-rss").stdout.strip()

    def provkalla(fil, text, referens):
        fil.write_text(
            json.dumps(
                {
                    "text": text,
                    "links": [
                        {"link_text": referens, "link": "https://www.bibeln.se/bibel/PSA.1.1"}
                    ],
                }
            )
        )

    kalla = tmp_path / "kalla/bibelord.json"
    nasta = tmp_path / "kalla/nasta.json"
    provkalla(kalla, "Första provversen\nAndra raden", "Prov 1:1")
    provkalla(nasta, "Nästa provvers", "Prov 2:2")
    _vanta(lambda: stack.get("/bibelord/rss.xml"), lambda svar: svar[0] == 200)
    guid = None
    for query, text in (
        ("", "Första provversen<br>Andra raden<br>Prov 1:1"),
        ("?visa=text", "Första provversen<br>Andra raden"),
        ("?visa=referens", "Prov 1:1"),
    ):
        kod, headers, body = stack.get("/bibelord/rss.xml" + query)
        assert kod == 200 and headers["content-type"] == "application/rss+xml; charset=utf-8"
        item = ET.fromstring(body).find("channel/item")
        assert item.findtext("description") == text
        if not query:
            guid = item.findtext("guid")
    webblasare("versbyte", str(kalla), str(nasta))
    assert stack.compose("ps", "-q", "bibelord-rss").stdout.strip() == container_id
    rss = ET.fromstring(stack.get("/bibelord/rss.xml")[2])
    assert rss.findtext("channel/item/guid") != guid
    grannlank()

    stack.compose("stop", "bibelord-rss")
    _vanta(stack.status, lambda status: not status["mal"]["bibelord-rss"]["frisk"])
    assert stack.get("/bibelord")[0] == 502
    grannlank()
    assert stack.get("/tjansteprov")[0] == 200
    webblasare("inaktivera")
    revision(4)
    assert stack.get("/bibelord")[0] == 404
    grannlank()
    kalla.unlink()
    stack.compose("start", "bibelord-rss")
    _vanta(stack.status, lambda status: status["mal"]["bibelord-rss"]["frisk"])
    webblasare("aterstall")
    revision(5)
    kod, _, body = stack.get("/bibelord")
    assert kod == 200 and "Nästa provvers" in body.decode()
    assert stack.get("/andraord")[0] == stack.get("/tjansteprov")[0] == 200
    grannlank()
