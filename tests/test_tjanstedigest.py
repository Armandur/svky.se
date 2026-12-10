import hashlib
import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit

import pytest
from test_driftmal import Driftprov, _container

from drift.tjansteproxy import driftmal, tjanstedigest

MAL = "psalm"
REPO = "ghcr.io/prov/psalm-image"
KALLA = "https://github.com/prov/psalm-kallkod"
REVISION = "a" * 40
GAMMAL = "sha256:" + "e" * 64
ANNAN = "sha256:" + "f" * 64
STAGING, PROD = driftmal.MILJOER


def _register(monkeypatch, *, otillgangligt=False, revision=REVISION):
    svar = {}
    anrop = []

    def publicera(vag, data):
        kropp = json.dumps(data).encode()
        digest = "sha256:" + hashlib.sha256(kropp).hexdigest()
        svar[vag.replace("{digest}", digest)] = (kropp, digest)
        return digest

    bas = "/v2/prov/psalm-image"
    config = publicera(
        f"{bas}/blobs/{{digest}}",
        {
            "config": {
                "Labels": {
                    "org.opencontainers.image.source": KALLA,
                    "org.opencontainers.image.revision": revision,
                }
            },
        },
    )
    manifest = publicera(f"{bas}/manifests/{{digest}}", {"config": {"digest": config}})
    senaste = publicera(
        f"{bas}/manifests/main",
        {
            "manifests": [
                {"platform": {"os": "unknown", "architecture": "unknown"}, "digest": ANNAN},
                {"platform": {"os": "linux", "architecture": "amd64"}, "digest": manifest},
            ]
        },
    )
    publicera("/token", {"token": "anonym-provtoken"})

    class Register:
        def open(self, begaran, *, timeout):
            url = urlsplit(begaran.full_url)
            assert (url.scheme, url.netloc) == ("https", "ghcr.io")
            anrop.append(url.path)
            if url.path == "/token":
                assert parse_qs(url.query) == {
                    "service": ["ghcr.io"],
                    "scope": ["repository:prov/psalm-image:pull"],
                }
                assert begaran.get_header("Authorization") is None
                if otillgangligt:
                    raise URLError("syntetiskt nätfel")
            else:
                assert begaran.get_header("Authorization") == "Bearer anonym-provtoken"
                if "/manifests/" in url.path:
                    assert "application/vnd.oci.image.index.v1+json" in begaran.get_header("Accept")
            kropp, digest = svar[url.path]
            fil = io.BytesIO(kropp)
            fil.headers = {"Docker-Content-Digest": digest}
            return fil

    monkeypatch.setattr(tjanstedigest, "build_opener", lambda *_: Register())
    return senaste, anrop


@pytest.fixture
def prov(tmp_path, monkeypatch):
    drift = Driftprov(tmp_path)
    rota = tmp_path / "syntetisk-tjanst"
    rota.mkdir()
    (rota / "README.md").touch()
    for miljo in (STAGING, PROD):
        (rota / miljo.tjanstecompose).touch()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SVKY_REPO", raising=False)
    etiketter = {
        driftmal.ETIKETT + k: v
        for k, v in {
            "id": MAL,
            "namn": "Veckans psalm",
            "vard": MAL,
            "port": "8080",
            "halsovag": "/healthz",
            "publika_vagar": '{"/":"/visa"}',
        }.items()
    }

    def forbered(*, kord, last, kalla=KALLA, prod_last=None):
        containrar = {}
        for miljo in (STAGING, PROD):
            container = _container(MAL, etiketter, miljo)
            container["Image"] = ANNAN
            if kord:
                container["Config"]["Image"] = f"{REPO}@{kord}"
            else:
                container["Config"]["Image"] = f"{REPO}:main"
            containrar[container["Id"]] = container

        def docker(*argument):
            if argument[:3] == ("inspect", "--type", "container"):
                return [containrar[argument[3]]]
            if argument[:2] == ("network", "inspect"):
                miljo = STAGING if argument[2] == STAGING.nat else PROD
                return [{"Containers": {f"{miljo.projekt}-{MAL}": {}}}]
            if argument[:2] == ("image", "inspect"):
                assert argument[2] == ANNAN
                return [
                    {
                        "Config": {"Labels": {"org.opencontainers.image.source": kalla}},
                        "RepoDigests": [],
                        "Os": "linux",
                        "Architecture": "amd64",
                    }
                ]
            assert argument[0:2] == ("compose", "-f")
            assert argument[3:] == ("config", "--no-env-resolution", "--format", "json")
            digest = prod_last if Path(argument[2]).name == PROD.tjanstecompose else last
            return {
                "services": {
                    "annat-compose-namn": {
                        "labels": {"se.svky.mal.id": MAL},
                        "image": f"{REPO}@{digest}" if digest else f"{REPO}:main",
                    }
                }
            }

        monkeypatch.setattr(driftmal, "_docker", docker)
        monkeypatch.setattr(driftmal, "_registerkatalog", lambda _: drift.register.parent)
        return drift

    return forbered


# Felbild: indexdigesten ersätts av plattformsdigesten, eller något av de tre
# värdena saknas trots att Docker, Compose och registret har samma digest.
def test_samlar_aktuell_digest_och_revision(monkeypatch, tmp_path, prov):
    senaste, anrop = _register(monkeypatch)
    prov(kord=senaste, last=senaste)
    data = driftmal.samla(tmp_path, STAGING)
    digest = data["digestar"][MAL]
    assert digest["kor"] == digest["last"] == digest["main"]["digest"] == senaste
    assert digest["main"]["revision"] == REVISION
    assert digest["main"]["commitlank"] == f"{KALLA}/commit/{REVISION}"
    assert len(anrop) == 4
    assert set(data["upptackta"][MAL]) == {"mal", "container"}


# Felbild: prod visar stagingens lås, eller gör ett andra registeranrop inom
# fem minuter. En utgången post ger kvar det gamla resultatet utan nytt anrop.
def test_skiljer_miljoernas_las_och_delar_registercache(monkeypatch, tmp_path, prov):
    senaste, anrop = _register(monkeypatch)
    prov(kord=GAMMAL, last=GAMMAL, prod_last=ANNAN)
    staging = driftmal.samla(tmp_path, STAGING)["digestar"][MAL]
    prod = driftmal.samla(tmp_path, PROD)["digestar"][MAL]
    assert (staging["last"], prod["last"], prod["main"]["digest"]) == (GAMMAL, ANNAN, senaste)
    assert staging["main"] == prod["main"]
    assert anrop.count("/token") == 1
    fil = tmp_path / tjanstedigest.CACHEFIL
    cache = json.loads(fil.read_text())
    [post] = cache.values()
    post["hamtad"] = (datetime.now(UTC) - timedelta(minutes=6)).isoformat()
    fil.write_text(json.dumps(cache))
    driftmal.samla(tmp_path, STAGING)
    assert anrop.count("/token") == 2


# Felbild: uppslag går till GHCR utan källetikett eller antar att :main
# betyder att containern kör den nuvarande digesten i registret.
def test_okand_kord_digest_och_kalla(monkeypatch, tmp_path, prov):
    _, anrop = _register(monkeypatch)
    prov(kord=None, last=None, kalla=None)
    data = driftmal.samla(tmp_path, STAGING)["digestar"][MAL]
    assert data == {
        "kor": None,
        "saknas": "Imagen saknar en giltig GitHub-länk i källetiketten.",
    }
    assert anrop == []


# Felbild: GET / visar en digestlista fast målet saknar en källetikett.
def test_driftytans_route_visar_en_rad_utan_kalla(monkeypatch, tmp_path, prov):
    _, anrop = _register(monkeypatch)
    drift = prov(kord=GAMMAL, last=ANNAN, kalla=None)
    data = driftmal.samla(tmp_path, STAGING)
    drift.lage.write_text(
        json.dumps({"hamtad": datetime.now(UTC).isoformat(), STAGING.lagesnyckel: data})
    )
    kod, html = drift.http("GET", "/")
    assert kod == 200
    assert "Imagen saknar en giltig GitHub-länk i källetiketten." in html
    assert '<dl class="maldigestar">' not in html
    assert anrop == []


# Felbild: Docker- och Compose-digesten försvinner vid registerfel. Ett
# nytt uppslag direkt från prod skulle ge två tokenanrop.
def test_registerfel_blir_okant_och_cachas(monkeypatch, tmp_path, prov):
    _, anrop = _register(monkeypatch, otillgangligt=True)
    prov(kord=GAMMAL, last=ANNAN, prod_last=ANNAN)
    for miljo in (STAGING, PROD):
        data = driftmal.samla(tmp_path, miljo)["digestar"][MAL]
        assert (data["kor"], data["last"]) == (GAMMAL, ANNAN)
        assert "digest" not in data["main"]
        assert data["main"]["fel"] == "Kunde inte läsa main i GHCR."
    assert anrop == ["/token"]


# Felbild: ett fel i källans revision skriver över digesten för taggen eller
# ger en commitlänk som inte går till en giltig revision.
def test_behaller_digest_om_revisionen_saknas(monkeypatch, tmp_path, prov):
    senaste, _ = _register(monkeypatch, revision=None)
    prov(kord=GAMMAL, last=ANNAN)
    data = driftmal.samla(tmp_path, STAGING)["digestar"][MAL]["main"]
    assert data["digest"] == senaste
    assert "commitlank" not in data
    assert data["fel"] == "Kunde inte läsa revisionen för main i GHCR."


# Felbild: GET / ger 500, tappar en skillnad eller ger UTC 12:00 vid
# sommartid. I prod ska samma tre digester aldrig utlösa en varning.
def test_driftytans_route_visar_bada_skillnaderna(monkeypatch, tmp_path, prov):
    senaste, _ = _register(monkeypatch)
    drift = prov(kord=GAMMAL, last=ANNAN, prod_last=GAMMAL)
    staging = driftmal.samla(tmp_path, STAGING)
    prod = driftmal.samla(tmp_path, PROD)
    prod["digestar"][MAL]["main"]["digest"] = GAMMAL
    staging["digestar"][MAL]["main"]["hamtad"] = "2026-07-01T12:00:00+00:00"
    drift.lage.write_text(
        json.dumps(
            {
                "hamtad": datetime.now(UTC).isoformat(),
                STAGING.lagesnyckel: staging,
                PROD.lagesnyckel: prod,
            }
        )
    )
    kod, html = drift.http("GET", "/")
    assert kod == 200
    assert all(v in html for v in (GAMMAL, ANNAN, senaste))
    assert html.count("Containern kör en annan digest än Compose-låset.") == 1
    assert html.count("Main i GHCR pekar på en annan digest än Compose-låset.") == 1
    assert (
        'href="https://github.com/Armandur/svky.se/blob/main/syntetisk-tjanst/README.md#byt-digest"'
        in html
    )
    assert f'href="{KALLA}/commit/{REVISION}"' in html
    assert "2026-07-01 14:00:00 svensk tid" in html
