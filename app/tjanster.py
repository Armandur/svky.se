import json
import sqlite3

from app.namnkatalog import normalisera_namn, reservation, reservera_tjanstenamn
from app.tjansterevision import Tjanstevag, las_vagar, spara_onskad_revision

UPPTAGET = "Prefixet är upptaget. Välj ett annat."
PREFIX_KROCK = "Prefixet används redan av appen. Välj ett annat."
SAKNAR_PREFIX = "Tjänsten har inte längre rätt till prefixet."
MAL_SAKNAS = "Drift har inte godkänt målet. Välj ett mål i listan."
STATUS_SAKNAS = "Aktuell status saknas. Öppna sidan igen om en stund."
GRANSKA_IGEN = "Förhandsvisningen gäller inte längre. Granska ändringen igen."

_TJÄNSTSQL = """
    SELECT s.id, s.prefix, d.target_id AS utkast, d.version AS utkastversion,
           r.revision, r.target_id, r.aktiv
      FROM services s
      JOIN service_drafts d ON d.service_id=s.id
      LEFT JOIN service_revisions r ON r.revision=(
           SELECT MAX(sr.revision) FROM service_revisions sr WHERE sr.service_id=s.id
      )
"""


class Tjanstefel(Exception):
    def __init__(self, meddelande: str, statuskod: int = 409):
        super().__init__(meddelande)
        self.statuskod = statuskod


def installera_tjanster(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS services (
            id INTEGER PRIMARY KEY,
            prefix TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS service_drafts (
            service_id INTEGER PRIMARY KEY REFERENCES services(id),
            target_id TEXT,
            version INTEGER NOT NULL DEFAULT 1
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS service_revisions (
            revision INTEGER PRIMARY KEY,
            service_id INTEGER NOT NULL REFERENCES services(id),
            target_id TEXT NOT NULL,
            aktiv INTEGER NOT NULL CHECK (aktiv IN (0, 1))
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS service_history
        ON service_revisions (service_id, revision DESC)
    """)


def lista_tjanster(db):
    return db.execute(_TJÄNSTSQL + "ORDER BY s.prefix, s.id").fetchall()


def hamta_tjanst(db, service_id):
    return db.execute(_TJÄNSTSQL + "WHERE s.id=?", (service_id,)).fetchone()


def kontrollera_prefix(db, prefix, appnamn, service_id=None):
    from app.validation import validate_code

    if prefix in appnamn:
        raise Tjanstefel(PREFIX_KROCK)
    if fel := validate_code(prefix):
        raise Tjanstefel(fel.replace("Koden", "Prefixet"), 400)
    agare = reservation(db, prefix)
    if service_id is None:
        if agare is not None:
            raise Tjanstefel(UPPTAGET)
    elif agare is None or tuple(agare) != ("service", service_id):
        raise Tjanstefel(SAKNAR_PREFIX)


def kontrollera_mal(status, target_id):
    if status is None:
        raise Tjanstefel(STATUS_SAKNAS)
    mal = status["mal"].get(target_id)
    if mal is None:
        raise Tjanstefel(MAL_SAKNAS, 400)
    return mal


def skapa_utkast(db, prefix, target_id, appnamn, status):
    prefix = normalisera_namn(prefix)
    kontrollera_prefix(db, prefix, appnamn)
    kontrollera_mal(status, target_id)
    service_id = db.execute("INSERT INTO services (prefix) VALUES (?)", (prefix,)).lastrowid
    reservera_tjanstenamn(db, service_id, prefix)
    db.execute(
        "INSERT INTO service_drafts (service_id, target_id) VALUES (?, ?)", (service_id, target_id)
    )
    return service_id


def byt_utkast(db, tjanst, target_id, utkastversion, status):
    if str(tjanst["utkastversion"]) != utkastversion:
        raise Tjanstefel(GRANSKA_IGEN)
    kontrollera_mal(status, target_id)
    db.execute(
        "UPDATE service_drafts SET target_id=?, version=version+1 WHERE service_id=?",
        (target_id, tjanst["id"]),
    )


def historik(db, service_id):
    return db.execute(
        """SELECT revision, target_id, aktiv FROM service_revisions
           WHERE service_id=? ORDER BY revision DESC""",
        (service_id,),
    ).fetchall()


def skapa_revision(db, granskat, raw):
    service_id = granskat["service_id"]
    vagar = tuple(vag for vag in las_vagar(raw) if vag.service_id != service_id)
    aktiv = granskat["aktiv"]
    if aktiv:
        vagar += (Tjanstevag(service_id, granskat["prefix"], granskat["target_id"]),)
    try:
        revision = spara_onskad_revision(db, granskat["onskad_revision"], vagar)
    except ValueError as fel:
        raise Tjanstefel("Kontrollera tjänsternas prefix och granska ändringen igen.") from fel
    db.execute(
        "INSERT INTO service_revisions VALUES (?, ?, ?, ?)",
        (revision, service_id, granskat["target_id"], aktiv),
    )
    if granskat["atgard"] == "aktivera":
        db.execute(
            "UPDATE service_drafts SET target_id=NULL, version=version+1 WHERE service_id=?",
            (service_id,),
        )
    return revision


def logga(db, admin_id, atgard, service_id, **detaljer):
    db.execute(
        "INSERT INTO audit_log (action, actor_id, detail) VALUES ('tjanst', ?, ?)",
        (admin_id, json.dumps({"service_id": service_id, "atgard": atgard, **detaljer})),
    )


def audit(db, service_id):
    return [
        {**json.loads(rad["detail"]), "email": rad["email"], "tid": rad["created_at"]}
        for rad in db.execute(
            """SELECT a.detail, a.created_at, u.email FROM audit_log a
               LEFT JOIN users u ON u.id=a.actor_id
               WHERE a.action='tjanst'
                 AND json_extract(CASE WHEN json_valid(a.detail) THEN a.detail END, '$.service_id')=?
               ORDER BY a.id DESC""",
            (service_id,),
        )
    ]
