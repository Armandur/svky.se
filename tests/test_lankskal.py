import re

import pytest

from app.database import get_db
from app.namnkatalog import flytta_reservation, reservation

KOD = "provskal"
MAL = "https://www.svenskakyrkan.se/harnosand"


def _skapa_lankskal(agare, status, tema="rich"):
    with get_db(write_lock=True) as db:
        lank_id = db.execute(
            "INSERT INTO links (code, target_url, owner_id, status) VALUES (?, ?, ?, 3)",
            (KOD, MAL, agare["id"]),
        ).lastrowid
        flytta_reservation(db, "link", lank_id, "bundle", None)
        samling_id = db.execute(
            "INSERT INTO bundles (code, name, owner_id, status, theme) VALUES (?, ?, ?, ?, ?)",
            (KOD, "Provsamling", agare["id"], status, tema),
        ).lastrowid
    return lank_id, samling_id


@pytest.mark.parametrize("route", ["/admin/links", "/admin/links/{lank_id}"])
@pytest.mark.parametrize(
    ("status", "text"),
    [(1, "Samling (aktiv)"), (2, "Samling (avaktiverad)"), (3, "Samling (avaktiverad)")],
)
def test_admin_visar_samlingen_i_stallet_for_ateraktivering(client, admin, route, status, text):
    lank_id, samling_id = _skapa_lankskal(admin, status)
    svar = client.get(route.format(lank_id=lank_id))
    assert svar.status_code == 200
    assert f'action="/admin/links/{lank_id}/toggle"' not in svar.text
    assert re.search(
        rf'<a href="/admin/bundles/{samling_id}"[^>]*>\s*{re.escape(text)}\s*</a>', svar.text
    )


@pytest.mark.parametrize(
    ("status", "besked"),
    [
        (1, "Länken blev samlingen"),
        (2, "En administratör avaktiverade samlingen. Kontakta en administratör."),
        (3, "På samlingens sida kan du återaktivera den eller göra om den till kortlänk."),
    ],
)
def test_agaren_ser_samlingssidan_och_ratt_besked(client, inloggad_anvandare, status, besked):
    lank_id, samling_id = _skapa_lankskal(inloggad_anvandare, status)
    svar = client.get("/mina-lankar")
    assert svar.status_code == 200
    assert f'action="/mina-lankar/{lank_id}/reactivate"' not in svar.text
    assert "Kontakta en administratör om du vill återaktivera den" not in svar.text
    assert re.search(
        rf'Länken blev samlingen\s*<a href="/mina-samlingar/{samling_id}"[^>]*>svky.se/{KOD}</a>',
        svar.text,
    )
    assert besked in svar.text


@pytest.mark.parametrize("status", [2, 3])
def test_admin_far_ratt_besked_vid_ateraktiveringsforsok(client, admin, hamta_csrf_token, status):
    lank_id, samling_id = _skapa_lankskal(admin, status)
    csrf = hamta_csrf_token(client, "/admin/links/create")
    svar = client.post(f"/admin/links/{lank_id}/toggle", data={"csrf_token": csrf})
    assert svar.status_code == 303
    lista = client.get(svar.headers["location"])
    assert lista.status_code == 200
    assert f"Koden hör till samlingen svky.se/{KOD}" in re.sub(r"<[^>]+>", "", lista.text)
    assert "Konvertera samlingen om koden ska bli en kortlänk igen." in lista.text
    assert "konverterats till en aktiv samling" not in lista.text
    with get_db() as db:
        assert tuple(reservation(db, KOD)) == ("bundle", samling_id)
        assert db.execute("SELECT status FROM links WHERE id=?", (lank_id,)).fetchone()[0] == 3
    konvertering = client.post(
        f"/admin/bundles/{samling_id}/konvertera-till-lankar",
        data={"target_url": MAL, "csrf_token": csrf},
    )
    assert konvertering.status_code == 303
    with get_db() as db:
        assert tuple(reservation(db, KOD)) == ("link", lank_id)


@pytest.mark.parametrize("tema", ["rich", "swish"])
@pytest.mark.parametrize("status", [2, 3])
def test_samlingssidan_ger_agaren_atgarder_efter_status(client, inloggad_anvandare, tema, status):
    _, samling_id = _skapa_lankskal(inloggad_anvandare, status, tema)
    svar = client.get(f"/mina-samlingar/{samling_id}")
    assert svar.status_code == 200
    for action in ("reactivate", "konvertera-till-lankar"):
        assert (f'action="/mina-samlingar/{samling_id}/{action}"' in svar.text) == (status == 3)
    if status == 2:
        assert "Kontakta en administratör" in svar.text


def test_agaren_kan_inte_konvertera_adminavaktiverad_samling(
    client, inloggad_anvandare, hamta_csrf_token
):
    _, samling_id = _skapa_lankskal(inloggad_anvandare, 2)
    csrf = hamta_csrf_token(client, "/bestall")
    svar = client.post(
        f"/mina-samlingar/{samling_id}/konvertera-till-lankar",
        data={
            "target_url": MAL,
            "csrf_token": csrf,
        },
    )
    assert svar.status_code == 403
    assert "Kontakta en administratör" in svar.text
    with get_db() as db:
        assert tuple(reservation(db, KOD)) == ("bundle", samling_id)
