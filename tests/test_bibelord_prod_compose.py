import json
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

_ROT = Path(__file__).resolve().parents[1]
_BIBELORD = _ROT / "bibelord-rss"
_MAL = "bibelord-rss"
_PROD = "compose.prod.yml"
_KOMPOSEPROV = pytest.mark.skipif(
    os.getenv("SVKY_TJANSTEPROXY_PROV") != "1", reason="Bygger och kör lokal Compose"
)


def _kor(*args, **kwargs):
    return subprocess.run(
        args, check=True, text=True, capture_output=True, timeout=120, **kwargs
    ).stdout


def test_git_ignorerar_bibelords_produktionsfil():
    resultat = _kor("git", "check-ignore", "--no-index", "-v", "bibelord-rss/.env.prod", cwd=_ROT)
    assert resultat.startswith(".gitignore:")


@pytest.mark.parametrize("register", ["tjanstemal/mal.json", "tjanstemal-staging/mal.json"])
def test_git_ignorerar_driftens_malregister(register):
    resultat = _kor("git", "check-ignore", "--no-index", "-v", register, cwd=_ROT)
    assert resultat.startswith(".gitignore:")


@_KOMPOSEPROV
def test_bibelord_prod_compose_matchar_stagingkontraktet():
    def config(fil, *projekt):
        miljo = {**os.environ, "SVKY_IMAGE": "svky:syntetisk"}
        miljo.pop("COMPOSE_PROJECT_NAME", None)
        return json.loads(
            _kor(
                "docker",
                "compose",
                *projekt,
                "--env-file",
                "/dev/null",
                "-f",
                str(fil),
                "config",
                "--no-env-resolution",
                "--format",
                "json",
                env=miljo,
            )
        )

    prod = config(_BIBELORD / _PROD)
    staging = config(_BIBELORD / "compose.staging.yml")
    appstack = config(_ROT / "docker-compose.yml", "-p", "svk-short")
    tjanst = prod["services"][_MAL]
    motsvarighet = staging["services"][_MAL]
    assert prod["name"] != staging["name"]
    assert prod["volumes"]["verses"]["name"] != staging["volumes"]["verses"]["name"]
    (envfil,) = tjanst["env_file"]
    assert envfil["path"] == str(_BIBELORD / ".env.prod")
    assert envfil.get("required", True) is True
    assert not tjanst.get("ports")
    assert tjanst["labels"]["se.svky.mal.halsovag"] == "/healthz"
    assert tjanst["labels"]["se.svky.mal.port"] == "8080"
    for nyckel in (
        "labels",
        "volumes",
        "read_only",
        "cap_drop",
        "security_opt",
        "logging",
        "restart",
    ):
        assert tjanst[nyckel] == motsvarighet[nyckel]
    assert set(tjanst["networks"]) == {"tjanster", "kallnat"}
    malnat = prod["networks"]["tjanster"]
    assert malnat["external"] is True
    assert malnat["name"] == appstack["networks"]["tjanster"]["name"] == "svk-short_tjanster"
    assert appstack["networks"]["tjanster"]["internal"] is True
    assert not prod["networks"]["kallnat"].get("internal", False)
    assert not prod["networks"]["kallnat"].get("external", False)


@_KOMPOSEPROV
def test_bibelord_prod_bevarar_vers_och_undantar_env_fran_byggkontext(tmp_path):
    kontext = tmp_path / "bibelord"
    shutil.copytree(_BIBELORD, kontext, ignore=shutil.ignore_patterns(".env*", "__pycache__"))
    envfil = kontext / ".env.prod"
    envfil.touch(mode=0o600)
    envfil.write_text("SVK_WEBAPI_KEY=syntetisk-provmiljo\n")
    export = tmp_path / "byggkontext"
    _kor(
        "docker",
        "build",
        "--output",
        f"type=local,dest={export}",
        "-f",
        "-",
        str(kontext),
        input="FROM scratch\nCOPY . /\n",
    )
    assert (export / "feed.py").is_file()
    assert not (export / envfil.name).exists()

    projekt = f"svky-bibelord-prod-prov-{uuid.uuid4().hex[:8]}"
    malnat = f"{projekt}-mal"
    kalla = tmp_path / "kalla"
    kalla.mkdir()
    provfil = kontext / "prov.compose.yml"
    provfil.write_text(
        f"""
services:
  bibelord-rss:
    command:
      - python
      - -u
      - -c
      - |
        import feed
        feed.API_URL = "http://kalla:8080/bibelord.json"
        feed.POLL_SECONDS = 1
        feed.main()
  kalla:
    image: python:3.12-slim
    command: ["python", "-m", "http.server", "8080", "-d", "/provdata"]
    volumes:
      - {json.dumps(str(kalla) + ":/provdata:ro")}
    networks: [kallnat]
  matpunkt:
    image: python:3.12-slim
    command: ["sleep", "1800"]
    networks: [tjanster]
networks:
  tjanster:
    name: {malnat}
"""
    )

    def compose(*args):
        return _kor(
            "docker",
            "compose",
            "-p",
            projekt,
            "--env-file",
            "/dev/null",
            "-f",
            str(kontext / _PROD),
            "-f",
            str(provfil),
            *args,
        )

    def svar(vag):
        return json.loads(
            compose(
                "exec",
                "-T",
                "matpunkt",
                "python",
                "-c",
                "import http.client, json, sys\n"
                "c = http.client.HTTPConnection('bibelord-rss', 8080, timeout=2)\n"
                "c.request('GET', sys.argv[1])\n"
                "r = c.getresponse()\n"
                "print(json.dumps([r.status, r.read().decode()]))",
                vag,
            )
        )

    def vanta(las, villkor):
        slut = time.monotonic() + 30
        while time.monotonic() < slut:
            try:
                senaste = las()
                if villkor(senaste):
                    return senaste
            except subprocess.CalledProcessError as fel:
                senaste = fel.stderr
            time.sleep(0.25)
        pytest.fail(f"Provet fick senast {senaste!r}")

    def rss(text):
        temp = kalla / "nasta.json"
        temp.write_text(
            json.dumps(
                {
                    "text": text,
                    "links": [
                        {"link_text": "Prov 1:1", "link": "https://www.bibeln.se/bibel/PSA.1.1"}
                    ],
                }
            )
        )
        temp.replace(kalla / "bibelord.json")
        _, body = vanta(lambda: svar("/rss.xml"), lambda s: s[0] == 200 and text in s[1])
        (item,) = ET.fromstring(body).findall("channel/item")
        assert item.findtext("description") == f"{text}<br>Prov 1:1"
        return body, item.findtext("guid")

    def cache():
        return json.loads(compose("exec", "-T", _MAL, "cat", "/data/verse.json"))

    def logg():
        return compose("logs", "--no-color", _MAL)

    _kor("docker", "network", "create", "--internal", malnat)
    try:
        compose("up", "--pull", "never", "--build", "-d")
        gammal_id = compose("ps", "-q", _MAL).strip()
        (container,) = json.loads(_kor("docker", "inspect", gammal_id))
        assert not container["HostConfig"]["PortBindings"]
        assert set(container["NetworkSettings"]["Networks"]) == {malnat, f"{projekt}_kallnat"}
        vanta(lambda: svar("/healthz"), lambda s: s[0] == 200)
        assert svar("/rss.xml")[0] == 503

        _, forsta_guid = rss("Första provversen")
        senaste_rss, senaste_guid = rss("Nästa provvers")
        assert senaste_guid and senaste_guid != forsta_guid

        fel = "Kunde inte hämta bibelordet (HTTP 404)."
        tidigare_fel = logg().count(fel)
        (kalla / "bibelord.json").unlink()
        vanta(logg, lambda loggar: loggar.count(fel) > tidigare_fel)
        assert svar("/rss.xml") == [200, senaste_rss]
        senaste_cache = cache()
        assert senaste_cache["checked_at"]

        compose("up", "--pull", "never", "-d", "--no-deps", "--force-recreate", _MAL)
        assert compose("ps", "-q", _MAL).strip() != gammal_id
        vanta(logg, lambda loggar: fel in loggar)
        assert svar("/rss.xml") == [200, senaste_rss]
        assert cache() == senaste_cache
        assert "syntetisk-provmiljo" not in logg()
    finally:
        try:
            compose("down", "-v", "--rmi", "local")
        finally:
            _kor("docker", "network", "rm", malnat)
