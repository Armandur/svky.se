import http.client
import json
import os
import re
import shlex
import socket
import stat
import subprocess
from copy import deepcopy
from pathlib import Path
from urllib.parse import urlencode

import pytest
import yaml
from test_driftyta import _ladda_yta
from test_tjansteproxy import Caddyprov

from app import database
from app.namnkatalog import reservera_tjanstenamn
from app.tjansterevision import Tjanstevag, spara_onskad_revision
from drift.tjansteproxy import driftmal
from drift.tjansteproxy.publicerare import Publicerare
from drift.tjansteproxy.regler import MAL_ID

ROT = Path(__file__).resolve().parents[1]
ENHETER = ROT / "drift/systemd"
PREFIX = driftmal.ETIKETT
SAMLARE = ROT / "drift/svky-samla-lage.sh"
STAGING, PRODUKTION = driftmal.MILJOER

_DOCKER = """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

data = json.loads(Path(os.environ["SVKY_PROV_DOCKER"]).read_text())
args = sys.argv[1:]
if args == ["network", "inspect", "svky-staging_tjanster"]:
    print(json.dumps([{"Containers": {k: {} for k in data["mal"]}}]))
elif args == ["network", "inspect", "svk-short_tjanster"]:
    print(json.dumps([{"Containers": {k: {} for k in data["prod_mal"]}}]))
elif args == ["inspect", "--type", "container", "svky-staging-publicerare-1"]:
    if data["publicerare"] is None:
        raise SystemExit(1)
    print(json.dumps([data["publicerare"]]))
elif args == ["inspect", "--type", "container", "svk-short-publicerare-1"]:
    if data["prod_publicerare"] is None:
        raise SystemExit(1)
    print(json.dumps([data["prod_publicerare"]]))
elif args[:3] == ["inspect", "--type", "container"]:
    print(json.dumps([(data["mal"] | data["prod_mal"])[k] for k in args[3:]]))
elif args[0] == "compose":
    projekt = args[2]
    compose, envfil = {
        "svky-staging": ("docker-compose.staging.yml", ".env.staging"),
        "svk-short": ("docker-compose.yml", ".env"),
    }[projekt]
    assert args == ["compose", "-p", projekt, "-f", compose, "--env-file", envfil,
                    "config", "--no-env-resolution", "--format", "json", "publicerare"]
    if data.get("configfel") == projekt:
        hemlighet = Path(os.environ["SVKY_PROV_ENV_MAPP"], envfil).read_text()
        print(hemlighet)
        print(hemlighet, file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps({"services": {"publicerare": {"volumes": [
        {"type": "bind", "source": data["registerkataloger"][projekt],
         "target": "/mal", "read_only": True}
    ]}}}))
elif args[:2] == ["inspect", "--format"]:
    print("prov")
elif args[0] == "pull":
    pass
elif args[:2] == ["image", "inspect"]:
    print("prov@sha256:" + 64 * "a")
else:
    raise SystemExit(f"Oväntat Docker-anrop: {args}")
"""

_SYSTEMCTL = """#!/usr/bin/env bash
case "$*" in
    'start --no-block svky-samla-lage.service') exec "$SVKY_PROV_SAMLARE" ;;
    'is-active '*) echo active ;;
    'show '*) echo success ;;
    *) exit 1 ;;
esac
"""


def _container(mal_id, etiketter, miljo):
    return {
        "Id": f"{miljo.projekt}-{mal_id}",
        "Name": f"/prov-{mal_id}",
        "State": {"Running": True},
        "Config": {"Labels": etiketter},
        "NetworkSettings": {"Networks": {miljo.nat: {"Aliases": [mal_id]}}},
    }


def _publicerare(miljo, katalog):
    return {
        "State": {"Running": True},
        "Config": {
            "Labels": {
                "com.docker.compose.project": miljo.projekt,
                "com.docker.compose.service": "publicerare",
            }
        },
        "NetworkSettings": {"Networks": {miljo.nat: {}}},
        "Mounts": [
            {"Type": "bind", "Source": str(katalog), "Destination": "/mal", "RW": False},
        ],
    }


class Driftprov:
    def __init__(self, katalog):
        self.katalog = katalog
        self.lage = katalog / "lage.json"
        self.markorer = katalog / "begaran"
        self.markorer.mkdir()
        mal = katalog / "mal"
        mal.mkdir()
        self.register = mal / "mal.json"
        prod_mal = katalog / "prod-mal"
        prod_mal.mkdir()
        self.prod_register = prod_mal / "mal.json"
        self.dockerfil = katalog / "docker.json"
        self.verktyg = katalog / "bin"
        self.verktyg.mkdir()
        for namn, innehall in (
            ("docker", _DOCKER),
            ("systemctl", _SYSTEMCTL),
            ("git", "#!/bin/sh\nprintf '0\\n'\n"),
        ):
            fil = self.verktyg / namn
            fil.write_text(innehall)
            fil.chmod(0o755)
        bibelord = yaml.safe_load((ROT / "bibelord-rss/compose.staging.yml").read_text())
        etiketter = bibelord["services"]["bibelord-rss"]["labels"]
        andra_id = "andra"
        andra = {
            PREFIX + k: v
            for k, v in {
                "id": andra_id,
                "namn": "Andra tjänsten",
                "vard": andra_id,
                "port": "8081",
                "halsovag": "/status",
                "publika_vagar": '{"/":"/visa"}',
            }.items()
        }
        self.docker = {
            "mal": {
                m: _container(m, e, STAGING)
                for m, e in (("bibelord-rss", etiketter), (andra_id, andra))
            },
            "publicerare": _publicerare(STAGING, mal),
            "prod_mal": {
                f"prod-{andra_id}": _container(
                    andra_id, andra | {PREFIX + "port": "8082"}, PRODUKTION
                )
            },
            "prod_publicerare": _publicerare(PRODUKTION, prod_mal),
            "registerkataloger": {
                STAGING.projekt: str(mal),
                PRODUKTION.projekt: str(prod_mal),
            },
        }
        self.env = {
            **os.environ,
            "PATH": f"{self.verktyg}:{os.environ['PATH']}",
            "SVKY_PROV_DOCKER": str(self.dockerfil),
            "SVKY_PROV_SAMLARE": str(SAMLARE),
            "SVKY_PROV_ENV_MAPP": str(katalog),
            "SVKY_ARBETSKATALOG": str(ROT),
            "SVKY_LAGESFIL": str(self.lage),
            "SVKY_BEGARAN": str(self.markorer),
            "SVKY_GITHUB_TOKEN": "",
        }
        self.skriv_docker()
        self.yta = _ladda_yta(self.lage)
        self.yta.BEGARAN = self.markorer
        self.yta.KORANDE = katalog / "korande"
        self.yta.STEGKATALOG = katalog / "steg"
        self.yta.INLOGGNINGSFIL = katalog / "inloggning.json"

    def skriv_docker(self):
        self.dockerfil.write_text(json.dumps(self.docker))

    def _kor(self, *argument, check=True, umask=-1):
        return subprocess.run(
            argument,
            env=self.env,
            cwd=ROT,
            capture_output=True,
            text=True,
            timeout=30,
            check=check,
            umask=umask,
        )

    def samla(self, miljo=STAGING):
        self._kor(str(SAMLARE))
        return json.loads(self.lage.read_text())[miljo.lagesnyckel]

    def jobb(self, op, umask=-1):
        path = (ENHETER / f"svky-begaran-{op}.path").read_text()
        assert f"PathExists=/var/lib/svky/begaran/{op}" in path
        enhet = re.search(r"^Unit=(.+)$", path, re.M)[1]
        assert enhet == f"svky-begaran-tjanstemal@{op}.service"
        mall = (ENHETER / "svky-begaran-tjanstemal@.service").read_text().replace("%i", op)
        assert "User=rasmus" in mall
        assert "UMask=0022" in mall
        kommando = re.search(r"^ExecStart=(.+)$", mall, re.M)[1]
        resultat = self._kor(*shlex.split(kommando), check=False, umask=umask)
        stada, samla = re.findall(r"^ExecStopPost=\+(.+)$", mall, re.M)
        assert stada == f"/usr/bin/rm -f /var/lib/svky/begaran/{op}"
        (self.markorer / op).unlink()
        systemctl, *argument = shlex.split(samla)
        self._kor(Path(systemctl).name, *argument)
        kvitto = self.katalog / driftmal.OPERATIONER[op].resultat
        return resultat, json.loads(kvitto.read_text())

    def http(self, metod, vag, falt=None, extra=""):
        kropp = urlencode(falt or {}, doseq=True).encode()
        begaran = (
            f"{metod} {vag} HTTP/1.0\r\nHost: localhost\r\n"
            f"Content-Length: {len(kropp)}\r\n{extra}\r\n"
        ).encode() + kropp
        serv, klient = socket.socketpair()
        with serv, klient:
            serv.settimeout(4)
            klient.settimeout(4)
            klient.sendall(begaran)
            self.yta.Handler(serv, ("127.0.0.1", 0), None)
            serv.shutdown(socket.SHUT_WR)
            svar = http.client.HTTPResponse(klient)
            svar.begin()
            return svar.status, svar.read().decode()

    def falt(self, mal_id, op="godkann-mal"):
        html = self.http("GET", "/")[1]
        version = re.search(
            rf'action="/begar/{re.escape(op)}">\s+'
            rf'<input type="hidden" name="mal_id" value="{re.escape(mal_id)}">\s+'
            r'<input type="hidden" name="version" value="([a-f0-9]+)">',
            html,
        )[1]
        falt = {"mal_id": mal_id, "version": version}
        if op == "godkann-mal-produktion":
            falt["bekrafta"] = "ja"
        return falt

    def begar(self, op, mal_id, **extra_falt):
        kod, svar = self.http("POST", f"/begar/{op}", self.falt(mal_id, op) | extra_falt)
        assert kod == 303, svar
        assert (self.markorer / op).read_bytes() == mal_id.encode()


@pytest.fixture
def prov(tmp_path):
    return Driftprov(tmp_path)


def test_ytan_och_publiceraren_kraver_samma_mal_id(tmp_path):
    yta = _ladda_yta(tmp_path / "lage.json")
    assert (yta.MAL_ID.pattern, yta.MAL_ID.flags) == (MAL_ID.pattern, MAL_ID.flags)


@pytest.mark.parametrize(
    "befintligt_mode, umask, vantat_mode",
    [(0o600, 0o022, 0o600), (0o664, 0o022, 0o664), (None, 0o077, 0o644)],
)
def test_registret_bevarar_filrattigheter(prov, befintligt_mode, umask, vantat_mode):
    if befintligt_mode is not None:
        prov.register.write_text("{}\n")
        prov.register.chmod(befintligt_mode)
        fore = prov.register.stat()
    prov.samla()
    prov.begar("godkann-mal", "andra")
    process, _ = prov.jobb("godkann-mal", umask=umask)
    assert process.returncode == 0, process.stderr
    efter = prov.register.stat()
    assert stat.S_IMODE(efter.st_mode) == vantat_mode
    if befintligt_mode is not None:
        assert (efter.st_uid, efter.st_gid) == (fore.st_uid, fore.st_gid)
    assert "andra" in json.loads(prov.register.read_text())


def test_hela_kedjan_med_tva_tjanster_och_publiceraren(prov, client, monkeypatch):
    monkeypatch.setattr("drift.tjansteproxy.publicerare._halsa", lambda mal: {"frisk": True})
    assert set(prov.samla()["upptackta"]) == {"bibelord-rss", "andra"}
    for mal_id in ("bibelord-rss", "andra"):
        prov.begar("godkann-mal", mal_id)
        process, svar = prov.jobb("godkann-mal")
        assert process.returncode == 0, process.stderr
        assert svar["besked"] == f"Mål {mal_id} är godkänt."
    assert "Senaste begäran. Mål andra är godkänt." in prov.http("GET", "/")[1]
    with database.get_db(write_lock=True) as db:
        vagar = (Tjanstevag(1, "bibelord", "bibelord-rss"), Tjanstevag(2, "annat", "andra"))
        for vag in vagar:
            reservera_tjanstenamn(db, vag.service_id, vag.prefix)
        spara_onskad_revision(db, 0, vagar)
    caddy = Caddyprov()
    publicerare = Publicerare(
        caddy,
        deepcopy(caddy.config),
        "https://example.invalid",
        Path(database.DATABASE_PATH),
        prov.register,
        prov.katalog / "journal.json",
        prov.katalog / "status.json",
        vard=None,
    )
    status = publicerare.stam_av()
    assert [v["prefix"] for v in status["aktiva_vagar"]] == ["annat", "bibelord"]
    assert "bibelord-rss:8080" in json.dumps(caddy.config)
    assert "andra:8081" in json.dumps(caddy.config)

    del prov.docker["mal"]["bibelord-rss"]
    prov.skriv_docker()
    assert "bibelord-rss" in prov.samla()["godkanda"]
    assert "Godkännandet står kvar." in prov.http("GET", "/")[1]
    prov.begar("aterkalla-mal", "bibelord-rss")
    assert prov.jobb("aterkalla-mal")[0].returncode == 0
    assert "Mål bibelord-rss är återkallat." in prov.http("GET", "/")[1]
    assert set(json.loads(prov.register.read_text())) == {"andra"}
    assert [v["prefix"] for v in publicerare.stam_av()["aktiva_vagar"]] == ["annat"]


def test_okant_id_och_begaran_fran_annan_webbplats_skriver_inget(prov):
    prov.samla()
    falt = prov.falt("andra")
    for op in driftmal.OPERATIONER:
        kod, svar = prov.http("POST", f"/begar/{op}", {**falt, "mal_id": "okant", "bekrafta": "ja"})
        assert kod == 404
        assert "Målet finns inte i lägesfilen." in svar
        kod, _ = prov.http("POST", f"/begar/{op}", falt, "Origin: https://annan.invalid\r\n")
        assert kod == 403
    assert list(prov.markorer.iterdir()) == []


def test_jobbet_delar_publicerarens_vagregler(prov):
    prov.register.write_text("{}\n")
    prov.samla()
    prov.begar("godkann-mal", "andra")
    etiketter = prov.docker["mal"]["andra"]["Config"]["Labels"]
    etiketter[PREFIX + "publika_vagar"] = '{"/":"/admin"}'
    prov.skriv_docker()
    process, svar = prov.jobb("godkann-mal")
    assert process.returncode == 1
    assert "En intern väg får inte ingå i det publika gränssnittet." in svar["besked"]
    assert prov.register.read_bytes() == b"{}\n"
    kod, html = prov.http("POST", "/begar/godkann-mal", {"mal_id": "andra"})
    assert kod == 400
    assert "En intern väg får inte ingå" in html
    assert list(prov.markorer.iterdir()) == []


@pytest.mark.parametrize(
    "fall, fel",
    [
        ("markor", "Kunde inte läsa begäran som en vanlig markörfil."),
        ("register", "Kunde inte öppna mal.json som en vanlig fil."),
        ("las", "Kunde inte låsa målregistret. Kontrollera låsfilen."),
        ("katalog", "Kunde inte öppna katalogen."),
        ("stoppad", "Publiceraren kör inte i staging."),
        ("saknas", "Staging har ingen tillgänglig publicerare."),
        ("ogiltigt-id", "Begäran innehåller ett ogiltigt mål-ID."),
        ("okant-id", "Målet finns inte bland upptäckta mål i lägesfilen."),
        ("etikettbyte", "Målets container eller etiketter har ändrats."),
        ("ny-lagesfil", "Lägesfilen har ändrats."),
        ("delat-alias", "Värdnamnet behöver vara unikt"),
    ],
)
def test_jobbet_avvisar_utan_att_andra_registret(prov, fall, fel):
    prov.register.write_bytes(b"{}\n")
    prov.samla()
    prov.begar("godkann-mal", "andra")
    markor = prov.markorer / "godkann-mal"
    if fall == "markor":
        ersattning = prov.katalog / "id-fil"
        ersattning.write_bytes(markor.read_bytes())
        markor.unlink()
        markor.symlink_to(ersattning)
    elif fall == "register":
        ersattning = prov.register.with_suffix(".sparad")
        prov.register.rename(ersattning)
        prov.register.symlink_to(ersattning)
    elif fall == "las":
        (prov.katalog / "tjanstemal.lock").symlink_to(prov.register)
    elif fall == "katalog":
        ersattning = prov.katalog / "lank"
        ersattning.symlink_to(prov.register.parent, target_is_directory=True)
        prov.docker["publicerare"]["Mounts"][0]["Source"] = str(ersattning)
        prov.docker["registerkataloger"][STAGING.projekt] = str(ersattning)
    elif fall == "stoppad":
        prov.docker["publicerare"]["State"]["Running"] = False
    elif fall == "saknas":
        prov.docker["publicerare"] = None
    elif fall == "ogiltigt-id":
        markor.write_bytes(b"../andra")
    elif fall == "okant-id":
        markor.write_bytes(b"okant")
    elif fall == "etikettbyte":
        prov.docker["mal"]["andra"]["Config"]["Labels"][PREFIX + "port"] = "3030"
    elif fall == "ny-lagesfil":
        prov.samla()
    elif fall == "delat-alias":
        prov.docker["mal"]["bibelord-rss"]["NetworkSettings"]["Networks"][STAGING.nat][
            "Aliases"
        ].append("andra")
    prov.skriv_docker()
    process, svar = prov.jobb("godkann-mal")
    assert process.returncode == 1, process.stderr
    assert fel in svar["besked"]
    assert prov.register.read_bytes() == b"{}\n"
    if fall == "register":
        assert prov.register.is_symlink()
    assert not markor.exists()


def test_andrade_etiketter_kraver_aterkallelse(prov):
    prov.samla()
    gamla_falt = prov.falt("andra")
    prov.docker["mal"]["andra"]["Config"]["Labels"][PREFIX + "port"] = "3030"
    prov.skriv_docker()
    prov.samla()
    assert prov.http("POST", "/begar/godkann-mal", gamla_falt)[0] == 409
    assert list(prov.markorer.iterdir()) == []
    prov.begar("godkann-mal", "andra")
    assert prov.jobb("godkann-mal")[0].returncode == 0
    prov.docker["mal"]["andra"]["Config"]["Labels"][PREFIX + "port"] = "4040"
    prov.skriv_docker()
    prov.samla()
    html = prov.http("GET", "/")[1]
    assert "Etiketterna har ändrats." in html
    assert "andra:3030" in html and "andra:4040" in html
    aktiva_falt = prov.falt("andra", "aterkalla-mal")
    assert prov.http("POST", "/begar/godkann-mal", aktiva_falt)[0] == 409
    assert json.loads(prov.register.read_text())["andra"]["port"] == 3030
    prov.begar("aterkalla-mal", "andra")
    assert prov.jobb("aterkalla-mal")[0].returncode == 0
    prov.begar("godkann-mal", "andra")
    assert prov.jobb("godkann-mal")[0].returncode == 0
    assert json.loads(prov.register.read_text())["andra"]["port"] == 4040
