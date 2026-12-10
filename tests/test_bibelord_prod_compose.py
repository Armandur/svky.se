import json
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from drift.tjansteproxy import driftmal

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
def test_bibelord_prod_compose_matchar_stagingkontraktet(tmp_path):
    def config(fil, *flaggor, projekt=None):
        miljo = {**os.environ, "SVKY_IMAGE": "svky:syntetisk"}
        miljo.pop("COMPOSE_PROJECT_NAME", None)
        return json.loads(
            _kor(
                "docker",
                "compose",
                *(("-p", projekt) if projekt else ()),
                "--env-file",
                "/dev/null",
                "-f",
                str(fil),
                "config",
                *flaggor,
                "--format",
                "json",
                env=miljo,
            )
        )

    for composefil, envnamn in ((_PROD, ".env.prod"), ("compose.staging.yml", ".env")):
        shutil.copyfile(_BIBELORD / composefil, tmp_path / composefil)
        (tmp_path / envnamn).write_text(f"SVK_WEBAPI_KEY=syntetisk-{envnamn}\n")
    prod = config(tmp_path / _PROD)
    staging = config(tmp_path / "compose.staging.yml")
    appstack = config(_ROT / "docker-compose.yml", "--no-env-resolution", projekt="svk-short")
    tjanst = prod["services"][_MAL]
    motsvarighet = staging["services"][_MAL]
    for stack, composefil, projekt, envnamn, malnat in (
        (prod, _PROD, "svky-prod-bibelord", ".env.prod", "svk-short_tjanster"),
        (
            staging,
            "compose.staging.yml",
            "svky-staging-bibelord",
            ".env",
            "svky-staging_tjanster",
        ),
    ):
        service = stack["services"][_MAL]
        assert re.fullmatch(r"ghcr\.io/armandur/bibelord-rss@sha256:[0-9a-f]{64}", service["image"])
        assert "build" not in service
        assert stack["name"] == projekt
        assert stack["volumes"]["verses"]["name"] == f"{projekt}_verses"
        assert stack["networks"]["tjanster"]["name"] == malnat
        assert stack["networks"]["tjanster"]["external"] is True
        olost = config(tmp_path / composefil, "--no-env-resolution")
        (envfil,) = olost["services"][_MAL]["env_file"]
        assert envfil["path"] == str(tmp_path / envnamn)
        assert envfil.get("required", True) is True
        assert service["environment"]["SVK_WEBAPI_KEY"] == f"syntetisk-{envnamn}"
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
def test_bibelord_prod_bevarar_vers_och_upptacks_med_imagens_etiketter(tmp_path):
    composefil = tmp_path / _PROD
    shutil.copyfile(_BIBELORD / _PROD, composefil)
    envfil = tmp_path / ".env.prod"
    envfil.touch(mode=0o600)
    envfil.write_text("SVK_WEBAPI_KEY=syntetisk-provmiljo\n")
    projekt = f"svky-bibelord-prod-prov-{uuid.uuid4().hex[:8]}"
    miljo = driftmal.Miljo("Bibelordsprov", projekt, str(composefil), str(envfil), "", "")
    malnat = miljo.nat
    kalla = tmp_path / "kalla"
    kalla.mkdir()
    provfil = tmp_path / "prov.compose.yml"
    provfil.write_text(
        f"""
services:
  bibelord-rss:
    labels: !reset {{}}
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
  kallnat:
    internal: true
"""
    )

    def compose(*args, overstyrning=True):
        return _kor(
            "docker",
            "compose",
            "-p",
            projekt,
            "--env-file",
            "/dev/null",
            "-f",
            str(composefil),
            *(("-f", str(provfil)) if overstyrning else ()),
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
        ursprung = json.loads(compose("config", "--format", "json", overstyrning=False))
        etiketter = ursprung["services"][_MAL]["labels"]
        provstack = json.loads(compose("config", "--format", "json"))
        assert not provstack["services"][_MAL].get("labels")
        compose("pull", _MAL)
        compose("up", "--pull", "never", "--no-build", "-d")
        gammal_id = compose("ps", "-q", _MAL).strip()
        (container,) = json.loads(_kor("docker", "inspect", gammal_id))
        assert not container["HostConfig"]["PortBindings"]
        assert set(container["NetworkSettings"]["Networks"]) == {malnat, f"{projekt}_kallnat"}
        (image,) = json.loads(_kor("docker", "image", "inspect", container["Image"]))
        assert {
            nyckel: varde
            for nyckel, varde in container["Config"]["Labels"].items()
            if nyckel.startswith(driftmal.ETIKETT)
        } == {
            nyckel: varde
            for nyckel, varde in image["Config"]["Labels"].items()
            if nyckel.startswith(driftmal.ETIKETT)
        }
        assert driftmal._upptack(miljo) == {
            _MAL: {
                "container": gammal_id,
                "mal": driftmal.asdict(driftmal._mal_fran_etiketter(etiketter)),
            }
        }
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
            compose("down", "-v")
        finally:
            _kor("docker", "network", "rm", malnat)
