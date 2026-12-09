import sqlite3
import string
from contextlib import closing, contextmanager
from pathlib import Path

from app.config import RESERVED_CODES

_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
_POSTTYPER = {"link": "links", "bundle": "bundles"}
NAMNET_UPPTAGET = "Koden är redan tagen. Välj en annan."
KONVERTERAD = "Koden hör till den nya posten. Öppna den för att ändra status."


def normalisera_namn(code: str) -> str:
    return code.strip(string.whitespace).translate(_ASCII_LOWER)


@contextmanager
def oppna_for_inventering(path: Path):
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        yield db


def _normaliserad_sql(column: str) -> str:
    # Samma ASCII-regel i SQLite som i Python. Nya kortkoder har ASCII-format.
    return f"lower(trim({column}, char(9,10,11,12,13,32)))"


def samling_for_lankkod_sql(column: str) -> str:
    return f"""
        LEFT JOIN name_registry kodreservation
          ON kodreservation.name={_normaliserad_sql(column)}
         AND kodreservation.owner_type='bundle'
        LEFT JOIN bundles kodsamling ON kodsamling.id=kodreservation.owner_id
    """


def reservation(db: sqlite3.Connection, code: str) -> sqlite3.Row | None:
    return db.execute(
        "SELECT owner_type, owner_id FROM name_registry WHERE name=?",
        (normalisera_namn(code),),
    ).fetchone()


def har_reservation(db: sqlite3.Connection, owner_type: str, owner_id: int) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM name_registry WHERE owner_type=? AND owner_id=?",
            (owner_type, owner_id),
        ).fetchone()
        is not None
    )


def reservera_tjanstenamn(db: sqlite3.Connection, owner_id: int, code: str) -> str:
    # Anropas när tjänsteutkastet sparas, i samma transaktion som tjänsteposten.
    from app.validation import validate_code

    name = normalisera_namn(code)
    if error := validate_code(name):
        raise ValueError(error)
    db.execute(
        """INSERT INTO name_registry (name, owner_type, owner_id) VALUES (?, 'service', ?)
           ON CONFLICT (owner_type, owner_id) DO UPDATE SET name=excluded.name""",
        (name, owner_id),
    )
    return name


def flytta_reservation(
    db: sqlite3.Connection, kalltyp: str, kall_id: int, maltyp: str, mal_id: int | None
) -> None:
    # Källan är inaktiv och anroparen håller skrivlåset. En ny målrad tar
    # reservationen genom INSERT-triggern. En befintlig målrad återanvänds.
    if mal_id is None:
        db.execute(
            "DELETE FROM name_registry WHERE owner_type=? AND owner_id=?", (kalltyp, kall_id)
        )
    else:
        db.execute(
            """UPDATE name_registry SET owner_type=?, owner_id=?
               WHERE owner_type=? AND owner_id=?""",
            (maltyp, mal_id, kalltyp, kall_id),
        )


def konvertera_samling_till_kortlank(
    db: sqlite3.Connection, bundle: sqlite3.Row | dict, target_url: str, status: int
) -> None:
    code = bundle["code"]
    old_link = db.execute("SELECT id FROM links WHERE code=?", (code,)).fetchone()
    link_id = old_link["id"] if old_link else None
    db.execute(
        "UPDATE bundles SET status=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (status, bundle["id"]),
    )
    flytta_reservation(db, "bundle", bundle["id"], "link", link_id)
    if link_id is not None:
        db.execute(
            "UPDATE links SET target_url=?, owner_id=?, status=1 WHERE id=?",
            (target_url, bundle["owner_id"], link_id),
        )
    else:
        db.execute(
            "INSERT INTO links (code, target_url, owner_id, status) VALUES (?,?,?,1)",
            (code, target_url, bundle["owner_id"]),
        )


def _finns_tabell(db: sqlite3.Connection, table: str) -> bool:
    return (
        db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)).fetchone()
        is not None
    )


def inventera_namn(db: sqlite3.Connection) -> dict[str, list[str]]:
    namn: dict[str, list[str]] = {normalisera_namn(code): ["appväg"] for code in RESERVED_CODES}
    if _finns_tabell(db, "name_registry"):
        for key, typ, post_id in db.execute(
            "SELECT name, owner_type, owner_id FROM name_registry WHERE owner_type <> 'app'"
        ):
            namn.setdefault(key, []).append(f"{typ} #{post_id}")
        return namn

    for typ, tabell in _POSTTYPER.items():
        if not _finns_tabell(db, tabell):
            continue
        for code, post_id, status in db.execute(
            f"SELECT code, id, status FROM {tabell} ORDER BY id"
        ):
            beskrivning = f"{typ} #{post_id} ({code!r}, status {status})"
            namn.setdefault(normalisera_namn(code), []).append(beskrivning)
    return namn


def namnkrockar(namn: dict[str, list[str]]) -> list[str]:
    return [f"{key!r}: {', '.join(agare)}" for key, agare in sorted(namn.items()) if len(agare) > 1]


def kontrollera_namn(db: sqlite3.Connection) -> None:
    if krockar := namnkrockar(inventera_namn(db)):
        raise RuntimeError("Namnkrockar före migrering:\n" + "\n".join(krockar))


def synka_appnamn(db: sqlite3.Connection) -> None:
    namn = {normalisera_namn(code) for code in RESERVED_CODES}
    befintliga = {
        name for (name,) in db.execute("SELECT name FROM name_registry WHERE owner_type='app'")
    }
    db.executemany(
        "DELETE FROM name_registry WHERE name=? AND owner_type='app'",
        [(name,) for name in sorted(befintliga - namn)],
    )
    db.executemany(
        "INSERT INTO name_registry (name, owner_type) VALUES (?, 'app')",
        [(name,) for name in sorted(namn - befintliga)],
    )


def installera_namnkatalog(db: sqlite3.Connection) -> None:
    db.execute("BEGIN IMMEDIATE")
    kontrollera_namn(db)
    db.execute("""
        CREATE TABLE name_registry (
            name TEXT PRIMARY KEY NOT NULL CHECK (name = lower(trim(name, char(9,10,11,12,13,32)))),
            owner_type TEXT NOT NULL CHECK (owner_type IN ('app', 'link', 'bundle', 'service')),
            owner_id INTEGER CHECK ((owner_type = 'app') = (owner_id IS NULL)),
            UNIQUE (owner_type, owner_id)
        )
    """)
    synka_appnamn(db)
    for typ, tabell in _POSTTYPER.items():
        db.execute(f"""
            INSERT INTO name_registry (name, owner_type, owner_id)
            SELECT {_normaliserad_sql("code")}, '{typ}', id FROM {tabell}
        """)
        _installera_posttriggers(db, typ, tabell)


def _installera_posttriggers(db: sqlite3.Connection, typ: str, tabell: str) -> None:
    nytt_namn = _normaliserad_sql("NEW.code")
    gammalt_namn = _normaliserad_sql("OLD.code")
    gammal_agare = f"owner_type='{typ}' AND owner_id=OLD.id"
    ny_agare = f"owner_type='{typ}' AND owner_id=NEW.id"
    tvillingtyp = "bundle" if typ == "link" else "link"
    tvillingtabell = _POSTTYPER[tvillingtyp]
    db.execute(f"""
        CREATE TRIGGER {tabell}_name_before_insert BEFORE INSERT ON {tabell}
        BEGIN
            SELECT RAISE(ABORT, 'namnet är upptaget') WHERE EXISTS (
                SELECT 1 FROM name_registry WHERE name={nytt_namn} OR ({ny_agare})
            );
        END
    """)
    db.execute(f"""
        CREATE TRIGGER {tabell}_name_insert AFTER INSERT ON {tabell}
        BEGIN
            INSERT INTO name_registry (name, owner_type, owner_id)
            VALUES ({nytt_namn}, '{typ}', NEW.id);
        END
    """)
    # När ägaren byter kod följer historikraden med. Annars skulle det
    # tidigare namnet lämnas ledigt i katalogen men låst av tabellens UNIQUE.
    db.execute(f"""
        CREATE TRIGGER {tabell}_history_name_update BEFORE UPDATE OF code, id ON {tabell}
        WHEN (NEW.code IS NOT OLD.code OR NEW.id IS NOT OLD.id)
            AND NOT EXISTS (SELECT 1 FROM name_registry WHERE {gammal_agare})
        BEGIN
            SELECT RAISE(ABORT, 'posten saknar reservation')
            WHERE NEW.id IS NOT OLD.id OR NOT EXISTS (
                SELECT 1 FROM name_registry n JOIN {tvillingtabell} t ON t.id=n.owner_id
                WHERE n.name={gammalt_namn} AND n.owner_type='{tvillingtyp}' AND t.code=NEW.code
            );
        END
    """)
    db.execute(f"""
        CREATE TRIGGER {tabell}_name_update AFTER UPDATE OF code, id ON {tabell}
        WHEN (NEW.code IS NOT OLD.code OR NEW.id IS NOT OLD.id)
            AND EXISTS (SELECT 1 FROM name_registry WHERE {gammal_agare})
        BEGIN
            SELECT RAISE(ABORT, 'namnet är upptaget') WHERE EXISTS (
                SELECT 1 FROM name_registry
                WHERE (name={nytt_namn} OR ({ny_agare})) AND NOT ({gammal_agare})
            );
            UPDATE {tvillingtabell} SET code=NEW.code
            WHERE NEW.code IS NOT OLD.code AND code=OLD.code
                AND NOT EXISTS (
                    SELECT 1 FROM name_registry
                    WHERE owner_type='{tvillingtyp}' AND owner_id={tvillingtabell}.id
                );
            UPDATE name_registry SET name={nytt_namn}, owner_id=NEW.id WHERE {gammal_agare};
        END
    """)
    db.execute(f"""
        CREATE TRIGGER {tabell}_name_activate BEFORE UPDATE OF status ON {tabell}
        WHEN NEW.status IN (0, 1) AND NEW.status IS NOT OLD.status
        BEGIN
            SELECT RAISE(ABORT, 'posten saknar reservation') WHERE NOT EXISTS (
                SELECT 1 FROM name_registry
                WHERE name={gammalt_namn} AND {gammal_agare}
            );
        END
    """)
    db.execute(f"""
        CREATE TRIGGER {tabell}_name_delete AFTER DELETE ON {tabell}
        BEGIN
            DELETE FROM name_registry WHERE {gammal_agare};
        END
    """)
