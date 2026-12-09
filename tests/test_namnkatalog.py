import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event

import pytest

from app import database
from app.config import RESERVED_CODES
from app.main import app
from app.namnkatalog import (
    installera_namnkatalog,
    reservera_tjanstenamn,
    reservation,
)

MAL = "https://www.svenskakyrkan.se/harnosand"


@pytest.fixture
def aldre_databas(tmp_path):
    fil = tmp_path / "aldre.db"
    with sqlite3.connect(fil) as db:
        db.executescript("""
            CREATE TABLE links (id INTEGER PRIMARY KEY, code TEXT UNIQUE, status INTEGER);
            CREATE TABLE bundles (id INTEGER PRIMARY KEY, code TEXT UNIQUE, status INTEGER);
            INSERT INTO links VALUES (1, 'Väntar', 0), (2, 'Aktiv', 1), (3, 'Pausad', 2);
            INSERT INTO bundles VALUES (1, 'Ägarsparad', 3);
        """)
    return fil


def _inventera(fil: Path):
    return subprocess.run(
        [sys.executable, "-m", "app.namninventering", str(fil)],
        capture_output=True,
        text=True,
        timeout=10,
    )


def test_inventerar_alla_statusar_utan_att_skriva(aldre_databas):
    innehall = aldre_databas.read_bytes()
    svar = _inventera(aldre_databas)
    assert svar.returncode == 0, svar.stderr
    assert f"Kontrollerade {len(RESERVED_CODES) + 4} reservationer." in svar.stdout
    assert aldre_databas.read_bytes() == innehall

    with sqlite3.connect(aldre_databas) as db:
        installera_namnkatalog(db)
        assert db.execute(
            "SELECT name, owner_type, owner_id FROM name_registry WHERE owner_type != 'app' ORDER BY name"
        ).fetchall() == [
            ("aktiv", "link", 2),
            ("pausad", "link", 3),
            ("väntar", "link", 1),
            ("Ägarsparad", "bundle", 1),
        ]


def test_krockar_rapporteras_fore_alla_databasandringar(aldre_databas, monkeypatch):
    with sqlite3.connect(aldre_databas) as db:
        db.execute("INSERT INTO bundles VALUES (2, '  AKTIV  ', 3)")
        db.execute("INSERT INTO links VALUES (4, 'HealthZ', 0)")
    innehall = aldre_databas.read_bytes()

    svar = _inventera(aldre_databas)
    assert svar.returncode == 1
    assert "'aktiv': link #2 ('Aktiv', status 1), bundle #2 ('  AKTIV  ', status 3)" in svar.stdout
    assert "'healthz': appväg, link #4 ('HealthZ', status 0)" in svar.stdout
    assert aldre_databas.read_bytes() == innehall

    monkeypatch.setattr(database, "DATABASE_PATH", str(aldre_databas))
    with pytest.raises(RuntimeError, match="Namnkrockar före migrering"):
        database.init_db()
    with sqlite3.connect(aldre_databas) as db, pytest.raises(RuntimeError, match="healthz"):
        installera_namnkatalog(db)
    assert aldre_databas.read_bytes() == innehall


def test_migration_16_kan_tillkomma_efter_17(client, monkeypatch):
    def mig_16(db):
        db.execute("CREATE TABLE prov_16 (id INTEGER PRIMARY KEY)")

    monkeypatch.setattr(database, "MIGRATIONS", [*database.MIGRATIONS, (16, mig_16)])
    database.init_db()
    database.init_db()
    with database.get_db() as db:
        versioner = [
            rad[0]
            for rad in db.execute(
                "SELECT version FROM schema_version WHERE version >= 16 ORDER BY version"
            )
        ]
        assert versioner == [16, 17, 18, 19]


def test_alla_fasta_toppnivavagar_ar_reserverade():
    segment = {route.path.split("/")[1] for route in app.routes}
    assert segment - {"", "{code}"} <= RESERVED_CODES


def _skapa_lank(db, code, owner_id=None, status=1):
    return db.execute(
        "INSERT INTO links (code, target_url, owner_id, status) VALUES (?,?,?,?)",
        (code, MAL, owner_id, status),
    ).lastrowid


def _skapa_samling(db, code, owner_id=None, status=1):
    return db.execute(
        "INSERT INTO bundles (code, name, owner_id, status) VALUES (?,'Provsamling',?,?)",
        (code, owner_id, status),
    ).lastrowid


def test_sqlite_avvisar_dubbelansprak_och_namnbyte(client):
    with database.get_db() as db:
        link_id = _skapa_lank(db, "  Kortlank  ", status=0)
        _skapa_samling(db, "arkiv", status=3)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT OR REPLACE INTO bundles (code, name) VALUES ('KORTLANK','Dublett')")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE links SET code='Arkiv' WHERE id=?", (link_id,))
        with pytest.raises(sqlite3.IntegrityError):
            reservera_tjanstenamn(db, 3, " arkiv ")
        db.execute("UPDATE links SET code='Bytt', status=1 WHERE id=?", (link_id,))
        reservera_tjanstenamn(db, 3, "kortlank")
        with pytest.raises(sqlite3.IntegrityError):
            reservera_tjanstenamn(db, 3, "bytt")
        assert tuple(reservation(db, "kortlank")) == ("service", 3)
        assert tuple(reservation(db, "bytt")) == ("link", link_id)
    assert client.get("/BYTT").headers["location"] == MAL


def test_tva_samtidiga_ansprak_ger_exakt_en_vinnare(client):
    start = Barrier(2)

    def ta_namn(skriv):
        try:
            with database.get_db() as db:
                start.wait(timeout=5)
                skriv(db)
        except sqlite3.IntegrityError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as tradar:
        lank = tradar.submit(ta_namn, lambda db: _skapa_lank(db, "samtidig", status=0))
        tjanst = tradar.submit(ta_namn, lambda db: reservera_tjanstenamn(db, 44, " Samtidig "))
        assert sorted([lank.result(timeout=10), tjanst.result(timeout=10)]) == [False, True]
    with database.get_db() as db:
        assert (
            db.execute("SELECT COUNT(*) FROM name_registry WHERE name='samtidig'").fetchone()[0]
            == 1
        )


def test_inloggad_bestallning_avvisar_inaktiv_samling_och_tjanst(
    client, inloggad_anvandare, hamta_csrf_token
):
    with database.get_db() as db:
        _skapa_samling(db, "inaktiv", inloggad_anvandare["id"], status=3)
        reservera_tjanstenamn(db, 14, "utkast")
    csrf = hamta_csrf_token(client, "/bestall")

    for code in ("INAKTIV", " utkast "):
        assert client.get("/request/check-code", params={"code": code}).json() == {
            "status": "taken"
        }
        svar = client.post("/bestall", data={"code": code, "target_url": MAL, "csrf_token": csrf})
        assert svar.status_code == 422
        assert "Koden är redan tagen" in svar.text
    assert client.get("/request/check-code", params={"code": "fritt"}).json() == {
        "status": "available"
    }


def test_vantande_bestallning_reserverar_namnet(client, hamta_csrf_token, monkeypatch):
    monkeypatch.setattr("app.routes.orders.skicka_verifieringsmail", lambda *args: None)
    csrf = hamta_csrf_token(client, "/bestall")
    svar = client.post(
        "/bestall",
        data={
            "code": "vantande",
            "target_url": MAL,
            "csrf_token": csrf,
            "email": "prov@svenskakyrkan.se",
        },
    )
    assert svar.status_code == 200
    assert client.get("/request/check-code?code=VANTANDE").json() == {
        "status": "taken",
        "takeover_url": "/request/takeover?code=vantande",
    }
    with database.get_db() as db:
        assert db.execute("SELECT status FROM links WHERE code='vantande'").fetchone()[0] == 0


def test_samling_och_samlingspost_med_upptagen_kod(client, inloggad_anvandare, hamta_csrf_token):
    with database.get_db() as db:
        bundle_id = _skapa_samling(db, "samlare", inloggad_anvandare["id"])
        reservera_tjanstenamn(db, 23, "tjanst")
    csrf = hamta_csrf_token(client, "/bestall")
    svar = client.post(
        "/mina-samlingar", data={"name": "En till", "code": "tjanst", "csrf_token": csrf}
    )
    assert svar.status_code == 422
    svar = client.post(
        f"/mina-samlingar/{bundle_id}/items",
        data={
            "title": "En länk",
            "url": MAL,
            "shortcode": "tjanst",
            "csrf_token": csrf,
        },
    )
    assert svar.status_code == 303
    assert "item_error=code_taken" in svar.headers["location"]


def test_admin_skapande_och_ateraktivering(client, admin, hamta_csrf_token):
    with database.get_db() as db:
        _skapa_samling(db, "arkiverad", admin["id"], status=2)
        link_id = _skapa_lank(db, "adminkod", admin["id"], status=2)
        bundle_id = _skapa_samling(db, "samling", admin["id"], status=2)
    csrf = hamta_csrf_token(client, "/admin/links/create")
    svar = client.post(
        "/admin/links/create", data={"target_url": MAL, "code": "arkiverad", "csrf_token": csrf}
    )
    assert svar.status_code == 422
    for route in (f"/admin/links/{link_id}/toggle", f"/admin/bundles/{bundle_id}/disable"):
        assert client.post(route, data={"csrf_token": csrf}).status_code == 303
    assert client.get("/adminkod").status_code == 302
    assert client.get("/samling").status_code == 200


def test_inaktivering_reserverar_namnet_och_agaren_kan_ateraktivera(
    client, inloggad_anvandare, hamta_csrf_token
):
    with database.get_db() as db:
        bundle_id = _skapa_samling(db, "behall", inloggad_anvandare["id"])
    csrf = hamta_csrf_token(client, "/bestall")
    base = f"/mina-samlingar/{bundle_id}"
    assert client.post(f"{base}/deactivate", data={"csrf_token": csrf}).status_code == 303
    assert client.get("/behall").status_code == 404
    assert client.get("/request/check-code?code=behall").json() == {"status": "taken"}
    assert client.post(f"{base}/reactivate", data={"csrf_token": csrf}).status_code == 303
    assert client.get("/behall").status_code == 200


@pytest.mark.parametrize("adminvag", [False, True])
def test_konvertering_i_bada_riktningarna_med_historik(client, request, hamta_csrf_token, adminvag):
    agare = request.getfixturevalue("admin" if adminvag else "inloggad_anvandare")
    with database.get_db() as db:
        link_id = _skapa_lank(db, "konvertera", agare["id"])
    csrf = hamta_csrf_token(client, "/bestall")
    svar = client.post(
        f"/mina-lankar/{link_id}/konvertera-till-samling",
        data={
            "bundle_name": "Ny samling",
            "keep_url": "1",
            "csrf_token": csrf,
        },
    )
    assert svar.status_code == 303
    with database.get_db() as db:
        typ, bundle_id = reservation(db, "konvertera")
        assert typ == "bundle"
        assert db.execute("SELECT status FROM links WHERE id=?", (link_id,)).fetchone()[0] == 3
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE links SET status=1 WHERE id=?", (link_id,))
    assert client.get("/konvertera").status_code == 200

    prefix = "/admin/bundles" if adminvag else "/mina-samlingar"
    svar = client.post(
        f"{prefix}/{bundle_id}/konvertera-till-lankar",
        data={
            "target_url": MAL,
            "csrf_token": csrf,
        },
    )
    assert svar.status_code == 303
    with database.get_db() as db:
        assert tuple(reservation(db, "konvertera")) == ("link", link_id)
        assert db.execute("SELECT status FROM bundles WHERE id=?", (bundle_id,)).fetchone()[0] in (
            2,
            3,
        )
        assert (
            db.execute(
                "SELECT COUNT(*) FROM bundle_items WHERE bundle_id=?", (bundle_id,)
            ).fetchone()[0]
            == 1
        )
    assert client.get("/konvertera").headers["location"] == MAL
    svar = client.post(f"/mina-samlingar/{bundle_id}/reactivate", data={"csrf_token": csrf})
    assert svar.status_code == 409
    assert "Koden hör till den nya posten" in svar.json()["detail"]
    with database.get_db() as db:
        db.execute("UPDATE links SET code='flyttad' WHERE id=?", (link_id,))
        assert (
            db.execute("SELECT code FROM bundles WHERE id=?", (bundle_id,)).fetchone()[0]
            == "flyttad"
        )
        assert reservation(db, "konvertera") is None
        assert _skapa_samling(db, "konvertera", agare["id"]) != bundle_id
    assert client.get("/flyttad").headers["location"] == MAL


def test_annan_post_kan_inte_ta_namnet_mitt_i_konvertering(
    client, inloggad_anvandare, hamta_csrf_token, monkeypatch
):
    from app.routes.user import links

    with database.get_db() as db:
        link_id = _skapa_lank(db, "trots-konvertering", inloggad_anvandare["id"])
    redan_flyttad = Event()
    fortsatta = Event()
    flytta = links.flytta_reservation

    def pausa_mellan_posterna(*args):
        flytta(*args)
        redan_flyttad.set()
        assert fortsatta.wait(timeout=5)

    def annat_ansprak():
        with database.get_db() as db:
            db.execute("PRAGMA busy_timeout=0")
            with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                reservera_tjanstenamn(db, 73, "trots-konvertering")

    monkeypatch.setattr(links, "flytta_reservation", pausa_mellan_posterna)
    csrf = hamta_csrf_token(client, "/bestall")
    with ThreadPoolExecutor(max_workers=2) as tradar:
        konvertering = tradar.submit(
            client.post,
            f"/mina-lankar/{link_id}/konvertera-till-samling",
            data={"bundle_name": "Ny samling", "csrf_token": csrf},
        )
        try:
            assert redan_flyttad.wait(timeout=5)
            tradar.submit(annat_ansprak).result(timeout=5)
        finally:
            fortsatta.set()
        assert konvertering.result(timeout=10).status_code == 303
    with database.get_db() as db:
        assert reservation(db, "trots-konvertering")["owner_type"] == "bundle"
        with pytest.raises(sqlite3.IntegrityError):
            reservera_tjanstenamn(db, 73, "trots-konvertering")


@pytest.mark.parametrize(
    ("route", "data"),
    [
        ("/admin/links/create", {"target_url": MAL}),
        ("/admin/links/1/toggle", {}),
        ("/admin/bundles/1/disable", {}),
        ("/admin/bundles/1/konvertera-till-lankar", {"target_url": MAL}),
    ],
)
def test_adminroutes_nekar_vanlig_anvandare(
    client, inloggad_anvandare, hamta_csrf_token, route, data
):
    csrf = hamta_csrf_token(client, "/bestall")
    svar = client.post(route, data={**data, "csrf_token": csrf})
    assert svar.status_code == 303
    assert svar.headers["location"] == "/login"


@pytest.mark.parametrize(
    ("route", "data"),
    [
        ("/mina-samlingar", {"name": "Ny samling"}),
        ("/mina-samlingar/1/items", {"title": "Länk", "url": MAL}),
        ("/mina-samlingar/1/reactivate", {}),
        ("/mina-samlingar/1/konvertera-till-lankar", {"target_url": MAL}),
        ("/mina-lankar/1/konvertera-till-samling", {"bundle_name": "Ny samling"}),
    ],
)
def test_agarroutes_nekar_utloggad(client, hamta_csrf_token, route, data):
    csrf = hamta_csrf_token(client, "/bestall")
    svar = client.post(route, data={**data, "csrf_token": csrf})
    assert svar.status_code == 303
    assert svar.headers["location"] == "/login"
