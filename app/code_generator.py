"""Generering av unika kortlänkskoder.

Alfabet: 30 tecken utan visuellt förvirrande homoglyfer (0/O, 1/l/I).
7 tecken → 30^7 ≈ 21,9 miljarder kombinationer ≈ 34 bitar entropi.
Frågar namnkatalogen för att undvika kollisioner.
"""

import secrets

from app.namnkatalog import reservation

_MAX_ATTEMPTS = 10
# Exkluderar: 0 (O-likhet), 1 (l/I-likhet), 'i' (I-likhet), 'o' (0-likhet)
_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"


def generate_unique_code(db) -> str:
    """Generera en slumpmässig unik 7-teckenskod som inte krockar med
    befintliga reservationer.

    Kastar RuntimeError om ingen unik kod hittas på _MAX_ATTEMPTS försök
    (indikerar fullt namnrymd eller trasigt DB-index).
    """
    for _ in range(_MAX_ATTEMPTS):
        code = "".join(secrets.choice(_ALPHABET) for _ in range(7))
        if reservation(db, code) is None:
            return code
    raise RuntimeError(
        f"Kunde inte generera en unik kod efter {_MAX_ATTEMPTS} försök - "
        "databasen kan vara full eller DB-indexet är skadat."
    )
