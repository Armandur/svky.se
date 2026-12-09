import argparse
import sqlite3
from pathlib import Path

from app.namnkatalog import inventera_namn, namnkrockar, oppna_for_inventering


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Kontrollera namnkrockar utan att ändra databasen."
    )
    parser.add_argument("databas", type=Path)
    args = parser.parse_args()
    try:
        with oppna_for_inventering(args.databas) as db:
            namn = inventera_namn(db)
    except sqlite3.Error as error:
        print(f"Kunde inte läsa databasen: {error}")
        return 2
    print(f"Kontrollerade {sum(map(len, namn.values()))} reservationer.")
    if krockar := namnkrockar(namn):
        print("\n".join(krockar))
        return 1
    print("Inga namnkrockar.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
