import json
import re
import sqlite3
from dataclasses import asdict, dataclass

from app.namnkatalog import reservation

MAL_ID = re.compile(r"[a-z][a-z0-9-]{0,62}")


@dataclass(frozen=True)
class Tjanstevag:
    service_id: int
    prefix: str
    target_id: str

    def __post_init__(self):
        from app.validation import validate_code

        if type(self.service_id) is not int or self.service_id < 1:
            raise ValueError("Tjänsten behöver ett giltigt ID.")
        if not isinstance(self.prefix, str) or validate_code(self.prefix):
            raise ValueError("Tjänsten behöver ett giltigt prefix.")
        if not isinstance(self.target_id, str) or not MAL_ID.fullmatch(self.target_id):
            raise ValueError("Tjänsten behöver ett giltigt mål-ID.")


def las_vagar(raw: str) -> tuple[Tjanstevag, ...]:
    data = json.loads(raw)
    if not isinstance(data, list):
        raise ValueError("Revisionen behöver en lista med tjänstevägar.")
    try:
        vagar = tuple(Tjanstevag(**post) for post in data)
    except TypeError as fel:
        raise ValueError("Revisionen innehåller en ogiltig tjänsteväg.") from fel
    if len({vag.prefix for vag in vagar}) != len(vagar):
        raise ValueError("Revisionen innehåller ett prefix flera gånger.")
    if len({vag.service_id for vag in vagar}) != len(vagar):
        raise ValueError("Revisionen innehåller en tjänst flera gånger.")
    return tuple(sorted(vagar, key=lambda vag: vag.prefix))


def kontrollera_reservationer(db: sqlite3.Connection, vagar: tuple[Tjanstevag, ...]) -> None:
    for vag in vagar:
        agare = reservation(db, vag.prefix)
        if agare is None or tuple(agare) != ("service", vag.service_id):
            raise ValueError(f"Tjänsten äger inte prefixet {vag.prefix}.")


def las_onskad_revision(db: sqlite3.Connection) -> tuple[int, str]:
    rad = db.execute(
        "SELECT revision, routes_json FROM service_route_request WHERE singleton=1"
    ).fetchone()
    if rad is None:
        raise ValueError("Önskad revision saknas.")
    revision, vagar_json = rad
    if type(revision) is not int or revision < 0 or not isinstance(vagar_json, str):
        raise ValueError("Önskad revision har ett ogiltigt format.")
    return revision, vagar_json


def spara_onskad_revision(
    db: sqlite3.Connection, forvantad_revision: int, vagar: tuple[Tjanstevag, ...]
) -> int:
    # Anroparen håller skrivlåset och sparar revision, tjänsteposter och auditlogg ihop.
    raw = json.dumps([asdict(vag) for vag in vagar])
    kontrollera_reservationer(db, las_vagar(raw))
    rad = db.execute(
        """UPDATE service_route_request SET revision=revision+1, routes_json=?
           WHERE singleton=1 AND revision=? RETURNING revision""",
        (raw, forvantad_revision),
    ).fetchone()
    if rad is None:
        raise ValueError("Publiceringen har ändrats. Granska den nya revisionen först.")
    return rad[0]


def installera_tjansterevision(db: sqlite3.Connection) -> None:
    db.execute(
        """CREATE TABLE IF NOT EXISTS service_route_request (
            singleton INTEGER PRIMARY KEY CHECK (singleton=1),
            revision INTEGER NOT NULL CHECK (revision>=0),
            routes_json TEXT NOT NULL
        )"""
    )
    db.execute(
        "INSERT OR IGNORE INTO service_route_request (singleton, revision, routes_json)"
        " VALUES (1, 0, '[]')"
    )
