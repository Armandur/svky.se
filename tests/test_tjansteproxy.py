import gc
import json
import sqlite3
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from app import database
from app.database import get_db
from app.main import app
from app.namnkatalog import reservera_tjanstenamn
from app.tjansterevision import Tjanstevag, las_onskad_revision, spara_onskad_revision
from drift.tjansteproxy.publicerare import Publicerare
from drift.tjansteproxy.regler import bygg_config, las_malregister, tolka_malregister

_APPPROXY = {"handle": [{"handler": "reverse_proxy", "upstreams": [{"dial": "svky:8000"}]}]}
_BAS = {"apps": {"http": {"servers": {"staging": {"routes": [_APPPROXY]}}}}}
_MAL = {
    "namn": "Testmål",
    "vard": "stubb",
    "port": 8080,
    "halsovag": "/healthz",
    "publika_vagar": {"/": "/widget", "/revision": "/widget/revision"},
    "cors": ["/revision"],
}


class Caddyprov:
    def __init__(self):
        self.config = deepcopy(_BAS)
        self.laddningar = []
        self.fel_efter_laddning = False

    def aktiv(self):
        return self.config

    def ladda(self, config):
        self.config = config
        self.laddningar.append(config)
        if self.fel_efter_laddning:
            self.fel_efter_laddning = False
            raise RuntimeError("Caddy bekräftade inte revisionen.")

    def validera(self, config):
        pass


@pytest.fixture
def publicerare(client, tmp_path, monkeypatch):
    monkeypatch.setattr("drift.tjansteproxy.publicerare._halsa", lambda mal: {"frisk": True})
    register = tmp_path / "mal.json"
    register.write_text(json.dumps({"primar": _MAL, "sekundar": {**_MAL, "vard": "stubb2"}}))
    return Publicerare(
        Caddyprov(),
        _BAS,
        "https://example.invalid",
        tmp_path / database.DATABASE_PATH,
        register,
        tmp_path / "journal.json",
        tmp_path / "status.json",
        vard=None,
    )


@pytest.fixture
def prodkonfig():
    www = {
        "match": [{"host": ["www.svky.se"]}],
        "handle": [{"handler": "static_response", "status_code": 301}],
    }
    svky = {
        "match": [{"host": ["svky.se"]}],
        "handle": [{"handler": "subroute", "routes": [deepcopy(_APPPROXY)]}],
        "terminal": True,
    }
    regler = [www, svky]
    bas = {"apps": {"http": {"servers": {"annan": {"routes": []}, "https": {"routes": regler}}}}}
    return bas, regler


def test_generatorn_lagger_vagar_bara_i_huvudvardens_subroute(prodkonfig):
    bas, regler = prodkonfig
    ursprunglig = deepcopy(bas)
    origin = "https://svky.se"
    assert bygg_config(bas, origin, (), {}, vard="svky.se") == bas

    vag = Tjanstevag(1, "bibelord", "stubb")
    config = bygg_config(bas, origin, (vag,), tolka_malregister({"stubb": _MAL}), vard="svky.se")
    servrar = config["apps"]["http"]["servers"]
    assert servrar["annan"]["routes"] == []
    www, svky = servrar["https"]["routes"]
    assert www == regler[0]
    assert svky["match"] == [{"host": ["svky.se"]}]
    tjanst, app = svky["handle"][0]["routes"]
    assert tjanst["match"] == [{"path": ["/bibelord", "/bibelord/*"]}]
    assert app == _APPPROXY
    assert bas == ursprunglig


@pytest.mark.parametrize("avvikelse", ["saknas", "dubblerad", "delad", "villkorlig"])
def test_generatorn_avvisar_otydlig_vardmatchning(prodkonfig, avvikelse):
    bas, regler = prodkonfig
    if avvikelse == "saknas":
        regler.pop()
    elif avvikelse == "dubblerad":
        regler.append(deepcopy(regler[-1]))
    elif avvikelse == "delad":
        regler[-1]["match"][0]["host"].append("www.svky.se")
    else:
        regler[-1]["match"].append({"path": ["/"]})
    with pytest.raises(ValueError, match="entydig värdmatchning"):
        bygg_config(bas, "https://svky.se", (), {}, vard="svky.se")


@pytest.mark.parametrize("antal_proxyer", [0, 2])
def test_generatorn_kraver_entydig_appproxy(prodkonfig, antal_proxyer):
    bas, regler = prodkonfig
    regler[-1]["handle"][0]["routes"] = [deepcopy(_APPPROXY) for _ in range(antal_proxyer)]
    with pytest.raises(ValueError, match="entydig väg till kortlänksappens proxy"):
        bygg_config(bas, "https://svky.se", (), {}, vard="svky.se")


def test_tom_och_oforandrad_revision_laddar_inte_om(publicerare):
    assert publicerare.stam_av()["tillampad_revision"] == 0
    assert publicerare.caddy.laddningar == []
    _revision(0, Tjanstevag(1, "bibelord", "primar"))
    assert publicerare.stam_av()["tillampad_revision"] == 1
    assert publicerare.stam_av()["tillampad_revision"] == 1
    assert len(publicerare.caddy.laddningar) == 1
    _revision(1)
    assert publicerare.stam_av()["tillampad_revision"] == 2
    assert publicerare.caddy.laddningar[-1] == _BAS


def test_avvisad_laddning_bevarar_revisionen(publicerare, monkeypatch):
    _revision(0, Tjanstevag(1, "bibelord", "primar"))
    assert publicerare.stam_av()["tillampad_revision"] == 1
    forra = publicerare.caddy.config
    _revision(1, Tjanstevag(2, "annat", "sekundar"))

    def avvisa(config):
        raise RuntimeError("Caddy svarade HTTP 400.")

    monkeypatch.setattr(publicerare.caddy, "ladda", avvisa)
    status = publicerare.stam_av()
    assert status["onskad_revision"] == 2
    assert status["tillampad_revision"] == 1
    assert status["fel"] == ["Caddy svarade HTTP 400."]
    assert publicerare.caddy.config == forra
    assert json.loads(publicerare.journal.read_text())["revision"] == 1


def test_socketfel_ger_okand_aktiv_revision(publicerare, monkeypatch):
    _revision(0, Tjanstevag(1, "bibelord", "primar"))
    assert publicerare.stam_av()["tillampad_revision"] == 1

    def avbruten():
        raise ConnectionRefusedError()

    monkeypatch.setattr(publicerare.caddy, "aktiv", avbruten)
    status = publicerare.stam_av()
    assert status["tillampad_revision"] is None
    assert status["aktiva_vagar"] is None
    assert status["fel"]
    assert json.loads(publicerare.journal.read_text())["revision"] == 1


def test_staging_haller_wal_filer_oppna_for_skrivskyddad_lasare(tmp_path, monkeypatch):
    databas = tmp_path / "test.db"
    monkeypatch.setattr(database, "DATABASE_PATH", str(databas))
    monkeypatch.setenv("TJANS_PUBLICERING", "1")
    with TestClient(app):
        # Rensa anslutningar från uppstarten. Livstidsanslutningen håller WAL öppen.
        gc.collect()
        assert databas.with_suffix(".db-wal").is_file()
        assert databas.with_suffix(".db-shm").is_file()
    assert not databas.with_suffix(".db-shm").exists()


def _revision(nummer, *vagar):
    with get_db(write_lock=True) as db:
        for vag in vagar:
            reservera_tjanstenamn(db, vag.service_id, vag.prefix)
        return spara_onskad_revision(db, nummer, vagar)


def test_stale_revision_och_reservation(publicerare):
    vag = Tjanstevag(1, "bibelord", "primar")
    with get_db(write_lock=True) as db, pytest.raises(ValueError, match="äger inte prefixet"):
        spara_onskad_revision(db, 0, (vag,))
    assert _revision(0, vag) == 1
    with pytest.raises(ValueError, match="Granska den nya revisionen"):
        _revision(0, vag)
    with get_db() as db:
        assert las_onskad_revision(db)[0] == 1
    assert publicerare.stam_av()["tillampad_revision"] == 1


def test_otillatet_mal_avvisar_hela_revisionen(publicerare):
    _revision(0, Tjanstevag(1, "bibelord", "primar"))
    assert publicerare.stam_av()["tillampad_revision"] == 1
    _revision(1, Tjanstevag(2, "annat", "sekundar"), Tjanstevag(3, "okand", "ej-godkant"))
    status = publicerare.stam_av()
    assert status["onskad_revision"] == 2
    assert status["tillampad_revision"] == 1
    assert status["fel"] == ["Mål ej-godkant är inte godkänt."]
    assert len(publicerare.caddy.laddningar) == 1


def test_aterstallning_efter_misslyckad_bekraftelse(publicerare):
    _revision(0, Tjanstevag(1, "bibelord", "primar"))
    assert publicerare.stam_av()["tillampad_revision"] == 1
    forra = publicerare.caddy.config
    _revision(1, Tjanstevag(1, "bibelord", "sekundar"))
    publicerare.caddy.fel_efter_laddning = True
    status = publicerare.stam_av()
    assert len(publicerare.caddy.laddningar) == 3
    assert publicerare.caddy.laddningar[1] != forra
    assert publicerare.caddy.config == forra
    assert status["tillampad_revision"] == 1
    assert json.loads(publicerare.journal.read_text())["revision"] == 1
    assert status["fel"] == ["Caddy bekräftade inte revisionen."]
    assert publicerare.stam_av()["tillampad_revision"] == 2


def test_aterkallat_mal_tas_bort_ur_reservvagen(publicerare):
    _revision(0, Tjanstevag(1, "bibelord", "primar"), Tjanstevag(2, "annat", "sekundar"))
    assert publicerare.stam_av()["tillampad_revision"] == 1
    publicerare.register.write_text(json.dumps({"sekundar": {**_MAL, "vard": "stubb2"}}))
    status = publicerare.stam_av()
    assert status["tillampad_revision"] is None
    assert status["fel"] == ["Mål primar är inte godkänt."]
    assert [vag["prefix"] for vag in status["aktiva_vagar"]] == ["annat"]
    assert "/bibelord" not in json.dumps(publicerare.caddy.config)
    assert "/annat" in json.dumps(publicerare.caddy.config)


_INTERN_VAG = "En intern väg får inte ingå i det publika gränssnittet."
_OGILTIG_VAG = "Målet behöver exakta publika vägar och omskrivningar."
_OGILTIG_PORT = "Målet behöver en giltig port."
_OGILTIG_VARD = "Målet behöver ett internt tjänstenamn."


def _med_omskrivning(vag):
    return {"publika_vagar": {**_MAL["publika_vagar"], "/": vag}}


@pytest.mark.parametrize(
    "andring, forvantat_fel",
    [
        pytest.param(_med_omskrivning("/admin"), _INTERN_VAG, id="intern-admin"),
        pytest.param(_med_omskrivning("/Admin"), _INTERN_VAG, id="intern-versalt"),
        pytest.param(_med_omskrivning("/internal/x"), _INTERN_VAG, id="intern-undervag"),
        pytest.param(_med_omskrivning("/metrics"), _INTERN_VAG, id="intern-matvarden"),
        pytest.param(
            {**_med_omskrivning("/status"), "halsovag": "/status"},
            _INTERN_VAG,
            id="intern-halsovag",
        ),
        pytest.param(_med_omskrivning("/a/../widget"), _OGILTIG_VAG, id="syntax-punktsegment"),
        pytest.param(_med_omskrivning("/a*"), _OGILTIG_VAG, id="syntax-jokertecken"),
        pytest.param(_med_omskrivning("/%2e"), _OGILTIG_VAG, id="syntax-procentkodning"),
        pytest.param(_med_omskrivning("/w?x"), _OGILTIG_VAG, id="syntax-fragetecken"),
        pytest.param(
            _med_omskrivning("/w{http.request.host}"),
            _OGILTIG_VAG,
            id="syntax-platshallare",
        ),
        pytest.param(_med_omskrivning("//evil"), _OGILTIG_VAG, id="syntax-dubbla-snedstreck"),
        pytest.param(
            {"publika_vagar": {**_MAL["publika_vagar"], "/assets/*": "/widget"}},
            _OGILTIG_VAG,
            id="syntax-publik-vag",
        ),
        pytest.param({"port": 0}, _OGILTIG_PORT, id="port-noll"),
        pytest.param({"port": True}, _OGILTIG_PORT, id="port-boolesk"),
        pytest.param({"port": "80"}, _OGILTIG_PORT, id="port-text"),
        pytest.param({"halsovag": "healthz"}, "Målet behöver en giltig hälsoväg.", id="halsovag"),
        pytest.param({"vard": "svky"}, _OGILTIG_VARD, id="driftvard-svky"),
        pytest.param({"vard": "localhost"}, _OGILTIG_VARD, id="driftvard-localhost"),
        pytest.param({"vard": "other:80"}, _OGILTIG_VARD, id="vardsyntax-kolon"),
        pytest.param({"vard": "other.example"}, _OGILTIG_VARD, id="vardsyntax-punkt"),
    ],
)
def test_ogiltigt_driftregister_stanger_publicerade_vagar(publicerare, andring, forvantat_fel):
    _revision(0, Tjanstevag(1, "bibelord", "primar"))
    assert publicerare.stam_av()["tillampad_revision"] == 1
    publicerare.register.write_text(json.dumps({"primar": {**_MAL, **andring}}))
    with pytest.raises(ValueError) as fel:
        las_malregister(publicerare.register)
    assert str(fel.value) == "Mål primar har en ogiltig konfiguration."
    assert str(fel.value.__cause__) == forvantat_fel
    status = publicerare.stam_av()
    assert status["fel"] == ["Kunde inte läsa målregistret."]
    assert status["aktiva_vagar"] == []
    assert publicerare.caddy.config == _BAS


def test_publiceraren_verifierar_agaren_aven_vid_direkt_skrivning(publicerare):
    with sqlite3.connect(publicerare.databas) as db:
        db.execute(
            "UPDATE service_route_request SET revision=1, routes_json=?",
            (json.dumps([{"service_id": 1, "prefix": "bibelord", "target_id": "primar"}]),),
        )
    status = publicerare.stam_av()
    assert status["fel"] == ["Tjänsten äger inte prefixet bibelord."]
    assert publicerare.caddy.laddningar == []
