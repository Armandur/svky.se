import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest
from fastapi.responses import PlainTextResponse
from itsdangerous import TimestampSigner
from starlette.routing import Route

from app import database, tjanstestatus
from app.auth import COOKIE_NAME, create_session_cookie
from app.config import RESERVED_CODES
from app.csrf import generate_csrf_token
from app.main import app
from app.tjansterevision import las_onskad_revision, las_vagar

LISTA = "/admin/tjanster"
FÖRSTA = "forsta"
ANDRA = "andra"
PREFIX = "dagensord"


@pytest.fixture
def drift(tmp_path, monkeypatch):
    fil = tmp_path / "status.json"
    monkeypatch.setenv("TJANS_STATUSFIL", str(fil))

    def skriv(*mal, tid=None, revision=0, vagar=()):
        fil.write_text(
            json.dumps(
                {
                    "onskad_revision": revision,
                    "tillampad_revision": revision,
                    "aktiva_vagar": vagar,
                    "kontrollerad": (tid or datetime.now(UTC)).isoformat(),
                    "fel": [],
                    "mal": {m: {"namn": f"Provmål {m}", "frisk": True} for m in mal},
                }
            )
        )

    skriv(FÖRSTA, ANDRA)
    return skriv


def _fält(svar, namn):
    träff = re.search(rf'name="{namn}" value="([^"]+)"', svar.text)
    assert träff, svar.text
    return träff[1]


def _skapa(client, prefix=PREFIX, mal=FÖRSTA):
    lista = client.get(LISTA)
    assert lista.status_code == 200
    return client.post(
        LISTA, data={"csrf_token": _fält(lista, "csrf_token"), "prefix": prefix, "target_id": mal}
    )


@pytest.fixture
def utkast(client, admin, drift):
    svar = _skapa(client)
    assert svar.status_code == 303
    return svar.headers["location"]


def _ändra_utkast(client, väg, mal):
    sida = client.get(väg)
    return client.post(
        f"{väg}/utkast",
        data={
            "csrf_token": _fält(sida, "csrf_token"),
            "target_id": mal,
            "utkastversion": _fält(sida, "utkastversion"),
        },
    )


def _formulär(svar):
    return {f: _fält(svar, f) for f in ("csrf_token", "granskning")}


def _granska(client, väg, åtgärd="aktivera"):
    väg = f"{väg}/forhandsvisa/{åtgärd}"
    svar = client.get(väg)
    assert svar.status_code == 200
    return väg, _formulär(svar)


def _revision():
    with database.get_db() as db:
        revision, raw = las_onskad_revision(db)
    return revision, {v.prefix: v.target_id for v in las_vagar(raw)}


@pytest.mark.parametrize(
    ("metod", "suffix"),
    [
        ("GET", ""),
        ("POST", ""),
        ("GET", "/1"),
        ("POST", "/1/utkast"),
        ("GET", "/1/forhandsvisa/aktivera"),
        ("POST", "/1/forhandsvisa/aktivera"),
    ],
)
@pytest.mark.parametrize("vanlig_användare", [False, True])
def test_routes_kräver_admin(client, request, vanlig_användare, metod, suffix):
    if vanlig_användare:
        request.getfixturevalue("inloggad_anvandare")
    svar = client.request(metod, LISTA + suffix)
    assert (svar.status_code, svar.headers.get("location")) == (303, "/login")


@pytest.mark.parametrize(
    ("fält", "meddelande"),
    [
        ({"target_id": "okant"}, "Drift har inte godkänt målet."),
        ({"target_id": "http://stubb:8080"}, "Drift har inte godkänt målet."),
        ({"target_id": "8080"}, "Drift har inte godkänt målet."),
        ({"url": "http://stubb"}, "Formuläret innehåller fel fält."),
        ({"port": "8080"}, "Formuläret innehåller fel fält."),
        ({"rewrite": "/widget"}, "Formuläret innehåller fel fält."),
    ],
)
def test_skapa_avvisar_fri_proxyinput(client, admin, drift, fält, meddelande):
    svar = client.post(
        LISTA,
        data={
            "csrf_token": _fält(client.get(LISTA), "csrf_token"),
            "prefix": PREFIX,
            "target_id": FÖRSTA,
            **fält,
        },
    )
    assert svar.status_code == 400
    assert meddelande in svar.text
    with database.get_db() as db:
        assert db.execute("SELECT COUNT(*) FROM services").fetchone()[0] == 0
        assert db.execute("SELECT 1 FROM name_registry WHERE name=?", (PREFIX,)).fetchone() is None
        detail = db.execute("SELECT detail FROM audit_log WHERE action='tjanst'").fetchone()[0]
        assert json.loads(detail)["utfall"] == "Avvisad"
        assert "http://stubb" not in detail


def test_route_läser_appens_verkliga_vägar(client, admin, drift, monkeypatch):
    provväg = "ny-fast-route"
    assert provväg not in RESERVED_CODES
    monkeypatch.setattr(
        app.router,
        "routes",
        [Route(f"/{provväg}", lambda _: PlainTextResponse("Prov")), *app.routes],
    )
    for kod in ("ADMIN", "static", "mina-lankar", provväg):
        svar = _skapa(client, kod)
        assert svar.status_code == 409
        assert "Prefixet används redan av appen." in svar.text
    assert _revision() == (0, {})
    assert _skapa(client, f"{provväg}-extra").status_code == 303


def test_reservation_hindrar_krock_med_kortlänk_och_andra_utkast(client, admin, drift, utkast):
    with database.get_db() as db:
        db.execute(
            "INSERT INTO links (code, target_url, status) VALUES ('granne', 'https://example.test', 2)"
        )
    for kod in ("  GRANNE  ", f"  {PREFIX.upper()}  "):
        svar = _skapa(client, kod, ANDRA)
        assert svar.status_code == 409
        assert "Prefixet är upptaget." in svar.text
    with database.get_db() as db:
        assert db.execute("SELECT COUNT(*) FROM services").fetchone()[0] == 1
        assert tuple(
            db.execute(
                "SELECT owner_type, owner_id FROM name_registry WHERE name=?", (PREFIX,)
            ).fetchone()
        ) == ("service", int(utkast.rsplit("/", 1)[1]))


def test_två_mål_och_återställning_bara_för_en_tjänst(client, admin, drift, utkast):
    väg, form = _granska(client, utkast)
    assert _revision() == (0, {})
    assert client.post(väg, data=form).status_code == 303
    granne = _skapa(client, "andratjansten", ANDRA).headers["location"]
    granne_väg, granne_form = _granska(client, granne)
    assert client.post(granne_väg, data=granne_form).status_code == 303
    assert _revision() == (2, {PREFIX: FÖRSTA, "andratjansten": ANDRA})

    assert _ändra_utkast(client, utkast, ANDRA).status_code == 303
    väg, form = _granska(client, utkast)
    assert client.post(väg, data=form).status_code == 303
    assert _revision() == (3, {PREFIX: ANDRA, "andratjansten": ANDRA})
    väg, form = _granska(client, utkast, "inaktivera")
    assert client.post(väg, data=form).status_code == 303
    assert _revision() == (4, {"andratjansten": ANDRA})
    assert _skapa(client).status_code == 409

    väg, form = _granska(client, utkast, "aterstall?revision=1")
    assert client.post(väg, data=form).status_code == 303
    assert _revision() == (5, {PREFIX: FÖRSTA, "andratjansten": ANDRA})
    drift(
        FÖRSTA, ANDRA, revision=5, vagar=[{"service_id": 1, "prefix": PREFIX, "target_id": FÖRSTA}]
    )
    sida = client.get(utkast)
    assert sida.status_code == 200
    assert "Revision i Caddy\n    <strong>5</strong>" in sida.text
    assert "Caddy skickar trafiken till <strong>forsta</strong>" in sida.text
    assert "admin@svenskakyrkan.se · Återställ · Begärd" in sida.text
    assert "Återställde revision 1" in sida.text

    väg, form = _granska(client, utkast, "aterstall?revision=4")
    assert client.post(väg, data=form).status_code == 303
    assert _revision() == (6, {"andratjansten": ANDRA})


def test_ändrat_utkast_kräver_ny_granskning(client, utkast):
    väg, form = _granska(client, utkast)
    assert _ändra_utkast(client, utkast, ANDRA).status_code == 303
    svar = client.post(väg, data=form)
    assert svar.status_code == 409
    assert "Granska ändringen igen." in svar.text
    assert "Provmål andra" in svar.text
    assert _revision() == (0, {})
    assert client.post(väg, data=_formulär(svar)).status_code == 303
    assert _revision() == (1, {PREFIX: ANDRA})


def test_andra_tjänstens_publicering_kräver_ny_granskning(client, utkast):
    väg, form = _granska(client, utkast)
    andra = _skapa(client, "andratjansten", ANDRA).headers["location"]
    andra_väg, andra_form = _granska(client, andra)
    assert client.post(andra_väg, data=andra_form).status_code == 303
    assert client.post(väg, data=form).status_code == 409
    assert _revision() == (1, {"andratjansten": ANDRA})


def test_utgången_signatur_kräver_ny_granskning(client, utkast, monkeypatch):
    väg, form = _granska(client, utkast)
    tid = TimestampSigner("test").get_timestamp()
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: tid + 901)
    svar = client.post(väg, data=form)
    assert svar.status_code == 409
    assert "Förhandsvisningen gäller inte längre." in svar.text
    assert _revision() == (0, {})
    assert _formulär(svar)["granskning"] != form["granskning"]


@pytest.mark.parametrize("åtgärd", ["aktivera", "aterstall"])
@pytest.mark.parametrize("hinder", ["återkallat mål", "förlorad reservation"])
def test_läser_om_mål_och_reservation_vid_post(client, drift, utkast, åtgärd, hinder):
    if åtgärd == "aterstall":
        väg, form = _granska(client, utkast)
        assert client.post(väg, data=form).status_code == 303
        väg, form = _granska(client, utkast, "inaktivera")
        assert client.post(väg, data=form).status_code == 303
        åtgärd += "?revision=1"
    väg, form = _granska(client, utkast, åtgärd)
    före = _revision()
    if hinder == "återkallat mål":
        drift(ANDRA)
        meddelande = "Drift har inte godkänt målet."
        kod = 400
    else:
        with database.get_db() as db:
            db.execute("DELETE FROM name_registry WHERE name=?", (PREFIX,))
            db.execute(
                "INSERT INTO links (code, target_url) VALUES (?, 'https://example.test')", (PREFIX,)
            )
        meddelande = "Tjänsten har inte längre rätt till prefixet."
        kod = 409
    svar = client.post(väg, data=form)
    assert svar.status_code == kod
    assert meddelande in svar.text
    assert 'name="granskning"' not in svar.text
    assert _revision() == före


@pytest.mark.parametrize(("extra", "kod"), [(0, 303), (1, 409)])
def test_status_högst_60_sekunder_vid_aktivering(client, drift, utkast, monkeypatch, extra, kod):
    nu = datetime.now(UTC)

    class Klocka(datetime):
        @classmethod
        def now(cls, tz=None):
            return nu

    monkeypatch.setattr(tjanstestatus, "datetime", Klocka)
    väg, form = _granska(client, utkast)
    drift(FÖRSTA, tid=nu - timedelta(seconds=60, microseconds=extra))
    svar = client.post(väg, data=form)
    assert svar.status_code == kod
    if extra:
        assert "Aktuell status saknas." in svar.text
        assert _revision() == (0, {})
    else:
        assert _revision() == (1, {PREFIX: FÖRSTA})


def test_inaktivering_fungerar_vid_trasig_status(client, drift, utkast, monkeypatch, tmp_path):
    väg, form = _granska(client, utkast)
    assert client.post(väg, data=form).status_code == 303
    statusfil = tmp_path / "trasig.json"
    statusfil.write_text("{")
    monkeypatch.setenv("TJANS_STATUSFIL", str(statusfil))
    väg, form = _granska(client, utkast, "inaktivera")
    assert client.post(väg, data=form).status_code == 303
    assert _revision() == (2, {})


def test_inaktivering_och_återställning_kräver_rätt_signatur_och_csrf(client, admin, utkast):
    väg, form = _granska(client, utkast)
    assert client.post(väg, data=form).status_code == 303
    stäng, stäng_form = _granska(client, utkast, "inaktivera")
    assert client.post(stäng, data=form).status_code == 409
    assert client.post(stäng, data={**stäng_form, "csrf_token": "fel"}).status_code == 403
    assert _revision() == (1, {PREFIX: FÖRSTA})
    assert client.post(stäng, data=stäng_form).status_code == 303
    återställ, återställ_form = _granska(client, utkast, "aterstall?revision=1")
    with database.get_db() as db:
        db.execute("INSERT INTO users (email, is_admin) VALUES ('provadmin@example.test', 1)")
        andra_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    client.cookies.set(COOKIE_NAME, create_session_cookie(andra_id, "andra-admins-csrf"))
    assert (
        client.post(
            återställ,
            data={**återställ_form, "csrf_token": generate_csrf_token("andra-admins-csrf")},
        ).status_code
        == 409
    )
    assert _revision() == (2, {})


def test_två_samtidiga_sparningar_använder_skrivlås(client, utkast, monkeypatch):
    väg, form = _granska(client, utkast)
    anslut = database.get_connection
    anslutningar = []

    def spåra():
        db = anslut()
        kommandon = []
        anslutningar.append(kommandon)
        db.set_trace_callback(kommandon.append)
        return db

    monkeypatch.setattr(database, "get_connection", spåra)
    barriär = Barrier(2, timeout=5)

    def skicka(_):
        barriär.wait()
        return client.post(väg, data=form).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(skicka, range(2))) == [303, 409]
    skrivningar = [
        (kommandon, i)
        for kommandon in anslutningar
        for i, kommando in enumerate(kommandon)
        if kommando.lstrip().startswith("UPDATE service_route_request")
    ]
    assert len(skrivningar) == 1
    kommandon, position = skrivningar[0]
    assert "BEGIN IMMEDIATE" in kommandon[:position]
    with database.get_db() as db:
        assert db.execute("SELECT COUNT(*) FROM service_revisions").fetchone()[0] == 1
    assert _revision() == (1, {PREFIX: FÖRSTA})


def test_samtidiga_utkast_skriver_inte_över_varandra(client, utkast):
    sida = client.get(utkast)
    form = {f: _fält(sida, f) for f in ("csrf_token", "utkastversion")}
    barriär = Barrier(2, timeout=5)

    def spara(mål):
        barriär.wait()
        return client.post(f"{utkast}/utkast", data={**form, "target_id": mål}).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        svar = dict(zip((FÖRSTA, ANDRA), pool.map(spara, (FÖRSTA, ANDRA)), strict=True))
    assert sorted(svar.values()) == [303, 409]
    vinnare = next(mål for mål, kod in svar.items() if kod == 303)
    with database.get_db() as db:
        assert tuple(db.execute("SELECT target_id, version FROM service_drafts").fetchone()) == (
            vinnare,
            2,
        )
    assert _revision() == (0, {})
