import argparse
import fcntl
import http.client
import json
import logging
import os
import socket
import sqlite3
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from app.namnkatalog import oppna_for_inventering
from app.tjansterevision import (
    Tjanstevag,
    kontrollera_reservationer,
    las_onskad_revision,
    las_vagar,
)
from drift.tjansteproxy.regler import Mal, bygg_config, las_malregister


class CaddyAnslutning(http.client.HTTPConnection):
    def __init__(self, path: Path):
        super().__init__("localhost", timeout=10)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(self.path))


class Caddy:
    def __init__(self, socketfil: Path):
        self.socketfil = socketfil

    def _anropa(self, metod: str, vag: str, data: bytes | None = None) -> bytes:
        anslutning = CaddyAnslutning(self.socketfil)
        try:
            anslutning.request(metod, vag, body=data, headers={"Content-Type": "application/json"})
            svar = anslutning.getresponse()
            body = svar.read()
            if svar.status != 200:
                logging.error("Caddy svarade %s på %s %s: %s", svar.status, metod, vag, body)
                raise RuntimeError(f"Caddy svarade HTTP {svar.status}.")
            return body
        finally:
            anslutning.close()

    def aktiv(self) -> dict:
        return json.loads(self._anropa("GET", "/config/"))

    def ladda(self, config: dict) -> None:
        self._anropa("POST", "/load", json.dumps(config).encode())
        if self.aktiv() != config:
            raise RuntimeError("Caddy bekräftade inte den laddade konfigurationen.")

    def validera(self, config: dict) -> None:
        try:
            resultat = subprocess.run(
                ["caddy", "validate", "--config", "-"],
                input=json.dumps(config),
                text=True,
                capture_output=True,
                timeout=15,
            )
        except subprocess.TimeoutExpired as fel:
            raise RuntimeError("Caddys validering tog för lång tid.") from fel
        if resultat.returncode:
            logging.error("Caddys validering: %s", resultat.stderr)
            raise RuntimeError("Caddy avvisade den genererade konfigurationen.")


def _skriv_json(sokvag: Path, data: dict) -> None:
    with tempfile.NamedTemporaryFile(mode="w", dir=sokvag.parent, delete=False) as fil:
        tillfallig = Path(fil.name)
        try:
            json.dump(data, fil, ensure_ascii=False)
            fil.flush()
            os.fchmod(fil.fileno(), 0o644)
            os.fsync(fil.fileno())
            tillfallig.replace(sokvag)
        finally:
            tillfallig.unlink(missing_ok=True)


@dataclass(frozen=True)
class Tillampad:
    revision: int | None
    vagar: tuple[Tjanstevag, ...]
    malversioner: dict[str, str]

    @classmethod
    def las(cls, sokvag: Path):
        try:
            data = json.loads(sokvag.read_text())
        except FileNotFoundError:
            return cls(None, (), {})
        revision = data["revision"]
        vagar = las_vagar(json.dumps(data["vagar"]))
        malversioner = data["malversioner"]
        if revision is not None and (type(revision) is not int or revision < 0):
            raise ValueError("Journalen saknar ett giltigt revisionsnummer.")
        if not isinstance(malversioner, dict) or set(malversioner) != {
            vag.target_id for vag in vagar
        }:
            raise ValueError("Journalen saknar målversioner.")
        return cls(revision, vagar, malversioner)

    @classmethod
    def fran_revision(cls, revision, vagar, mal):
        return cls(
            revision, vagar, {vag.target_id: mal[vag.target_id].fingeravtryck for vag in vagar}
        )

    def filtrera_mal(self, mal: dict[str, Mal]):
        tillatna = tuple(
            vag
            for vag in self.vagar
            if vag.target_id in mal
            and mal[vag.target_id].fingeravtryck == self.malversioner[vag.target_id]
        )
        if tillatna == self.vagar:
            return self
        return Tillampad.fran_revision(None, tillatna, mal)


def _halsa(mal: Mal) -> dict:
    anslutning = http.client.HTTPConnection(mal.vard, mal.port, timeout=1)
    try:
        anslutning.request("GET", mal.halsovag)
        kod = anslutning.getresponse().status
        return {"frisk": 200 <= kod < 300, "http_status": kod}
    except (OSError, http.client.HTTPException):
        return {"frisk": False, "http_status": None}
    finally:
        anslutning.close()


class Publicerare:
    def __init__(
        self,
        caddy: Caddy,
        bas: dict,
        origin: str,
        databas: Path,
        register: Path,
        journal: Path,
        statusfil: Path,
        *,
        vard: str | None,
    ):
        self.caddy = caddy
        self.bas = bas
        self.origin = origin
        self.databas = databas
        self.register = register
        self.journal = journal
        self.statusfil = statusfil
        self.vard = vard

    def _config(self, tillampad: Tillampad, mal: dict[str, Mal]) -> dict:
        return bygg_config(self.bas, self.origin, tillampad.vagar, mal, vard=self.vard)

    def _ladda_och_spara(self, config: dict, aktiv: dict, tillampad: Tillampad) -> None:
        if config != aktiv:
            self.caddy.validera(config)
            try:
                self.caddy.ladda(config)
                _skriv_json(self.journal, asdict(tillampad))
            except (OSError, RuntimeError, http.client.HTTPException, ValueError):
                if self.caddy.aktiv() != aktiv:
                    self.caddy.ladda(aktiv)
                raise
        else:
            _skriv_json(self.journal, asdict(tillampad))

    def stam_av(self) -> dict:
        revision = None
        fel = []
        tillampad = None
        try:
            mal = las_malregister(self.register)
        except (OSError, ValueError):
            logging.exception("Kunde inte läsa målregistret.")
            mal = {}
            fel.append("Kunde inte läsa målregistret.")
        try:
            try:
                journal = Tillampad.las(self.journal)
            except (KeyError, OSError, TypeError, ValueError):
                logging.exception("Kunde inte läsa publicerarens journal.")
                journal = None
                fel.append("Kunde inte läsa publicerarens journal.")
            senaste = journal.filtrera_mal(mal) if journal else Tillampad(None, (), {})
            aktiv = self.caddy.aktiv()
            reserv = self._config(senaste, mal)
            if reserv != aktiv:
                # Håll återkallade mål utanför reservkonfigurationen.
                self.caddy.validera(reserv)
                self.caddy.ladda(reserv)
            if senaste != journal:
                _skriv_json(self.journal, asdict(senaste))
            tillampad = senaste
            with oppna_for_inventering(self.databas) as db:
                revision, raw = las_onskad_revision(db)
                vagar = las_vagar(raw)
                kontrollera_reservationer(db, vagar)
            if not fel:
                config = bygg_config(self.bas, self.origin, vagar, mal, vard=self.vard)
                kandidat = Tillampad.fran_revision(revision, vagar, mal)
                if kandidat != senaste or config != reserv:
                    self._ladda_och_spara(config, reserv, kandidat)
                tillampad = kandidat
        except (
            KeyError,
            OSError,
            RuntimeError,
            sqlite3.Error,
            ValueError,
            http.client.HTTPException,
        ) as undantag:
            logging.error("Kunde inte stämma av revision %s: %s", revision, undantag)
            # Bekräfta reservvägen även när en laddning eller återställning hann börja.
            if tillampad is not None:
                try:
                    if self.caddy.aktiv() != reserv:
                        tillampad = None
                except (OSError, RuntimeError, ValueError, http.client.HTTPException):
                    tillampad = None
            if isinstance(undantag, (ValueError, RuntimeError)) and not isinstance(
                undantag, json.JSONDecodeError
            ):
                fel.append(str(undantag))
            else:
                fel.append("Publiceraren kunde inte stämma av revisionen.")
        status = {
            "onskad_revision": revision,
            "tillampad_revision": tillampad.revision if tillampad else None,
            "aktiva_vagar": [asdict(vag) for vag in tillampad.vagar] if tillampad else None,
            "fel": fel,
            "mal": {mal_id: {"namn": post.namn, **_halsa(post)} for mal_id, post in mal.items()},
            "kontrollerad": datetime.now(UTC).isoformat(),
        }
        _skriv_json(self.statusfil, status)
        return status


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--en-gang", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    bas = json.loads(
        subprocess.check_output(
            [
                "caddy",
                "adapt",
                "--config",
                "/etc/caddy/Caddyfile",
                "--adapter",
                "caddyfile",
            ],
            text=True,
            timeout=15,
        )
    )
    origin = os.environ["TJANS_PUBLIC_ORIGIN"]
    vard = os.environ["TJANS_CADDY_VARD"] or None
    bygg_config(bas, origin, (), {}, vard=vard)
    arbetsyta = Path("/var/lib/svky-publisher")
    with (arbetsyta / "publicerare.lock").open("a") as las:
        fcntl.flock(las, fcntl.LOCK_EX | fcntl.LOCK_NB)
        publicerare = Publicerare(
            Caddy(Path("/run/svky-caddy/admin.sock")),
            bas,
            origin,
            Path("/databas/links.db"),
            Path("/mal/mal.json"),
            arbetsyta / "senaste.json",
            Path("/status/status.json"),
            vard=vard,
        )
        while True:
            status = publicerare.stam_av()
            if args.en_gang:
                raise SystemExit(bool(status["fel"]))
            time.sleep(5)


if __name__ == "__main__":
    main()
