import json
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.tjansterevision import MAL_ID, las_vagar

STATUS_MAXALDER = timedelta(seconds=60)
_log = logging.getLogger(__name__)


def las_status() -> dict | None:
    fil = Path(os.environ.get("TJANS_STATUSFIL", "/app/tjanstestatus/status.json"))
    try:
        status = json.loads(fil.read_text(encoding="utf-8"))
        tid = datetime.fromisoformat(status["kontrollerad"])
        mal = status["mal"]
        if tid.tzinfo is None or not timedelta(0) <= datetime.now(UTC) - tid <= STATUS_MAXALDER:
            return None
        if (
            not isinstance(mal, dict)
            or not all(
                MAL_ID.fullmatch(nyckel)
                and isinstance(post, dict)
                and isinstance(post.get("namn"), str)
                and bool(post["namn"].strip())
                and type(post.get("frisk")) is bool
                for nyckel, post in mal.items()
            )
            or not isinstance(status["fel"], list)
            or not all(isinstance(text, str) for text in status["fel"])
            or not all(
                status[nyckel] is None or type(status[nyckel]) is int and status[nyckel] >= 0
                for nyckel in ("onskad_revision", "tillampad_revision")
            )
        ):
            raise ValueError("Ogiltigt innehåll i tjänstestatus.")
        if status["aktiva_vagar"] is not None:
            las_vagar(json.dumps(status["aktiva_vagar"]))
        return status
    except FileNotFoundError:
        return None
    except (OSError, KeyError, TypeError, ValueError):
        _log.warning("Kunde inte läsa tjänstestatus.", exc_info=True)
        return None
