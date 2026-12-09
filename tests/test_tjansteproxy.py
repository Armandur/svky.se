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

_BAS = {"apps": {"http": {"servers": {"srv0": {"routes": []}}}}}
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
    )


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


@pytest.mark.parametrize(
    "data",
    [
        {**_MAL, "vard": "other:80"},
        {**_MAL, "publika_vagar": {"/": "/admin"}},
        {**_MAL, "publika_vagar": {"/": "/healthz"}},
        {**_MAL, "publika_vagar": {"/": "/widget", "/assets/*": "/widget"}},
    ],
)
def test_ogiltigt_driftregister_stanger_publicerade_vagar(publicerare, data):
    _revision(0, Tjanstevag(1, "bibelord", "primar"))
    assert publicerare.stam_av()["tillampad_revision"] == 1
    publicerare.register.write_text(json.dumps({"primar": data}))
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
