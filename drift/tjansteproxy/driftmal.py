"""Samlar tjänstemål och hanterar driftytans två registerbegäranden."""

import argparse
import fcntl
import json
import logging
import os
import re
import stat
import subprocess
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from drift.tjansteproxy.regler import MAL_ID, Mal, tolka_malregister

NAT = "svky-staging_tjanster"
PUBLICERARE = "svky-staging-publicerare-1"
ETIKETT = "se.svky.mal."
REGISTER = "mal.json"
RESULTAT = "tjanstemal-resultat.json"
OPERATIONER = ("godkann-mal", "aterkalla-mal")
FILLASNING = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def _docker(*argument):
    svar = subprocess.run(["docker", *argument], capture_output=True, check=True, timeout=8)
    return json.loads(svar.stdout)


def _registerkatalog() -> Path:
    try:
        [container] = _docker("inspect", "--type", "container", PUBLICERARE)
    except (subprocess.SubprocessError, OSError, ValueError) as fel:
        raise ValueError("Kunde inte hitta stagingpubliceraren. Kör den?") from fel
    if not container["State"]["Running"]:
        raise ValueError("Stagingpubliceraren kör inte.")
    etiketter = container["Config"].get("Labels") or {}
    if (
        etiketter.get("com.docker.compose.project") != "svky-staging"
        or etiketter.get("com.docker.compose.service") != "publicerare"
    ):
        raise ValueError("Containern är inte stagingpubliceraren.")
    for monterad in container["Mounts"]:
        if (
            monterad.get("Destination") == "/mal"
            and monterad.get("Type") == "bind"
            and monterad.get("RW") is False
            and Path(monterad["Source"]).is_absolute()
        ):
            return Path(monterad["Source"])
    raise ValueError("Stagingpubliceraren saknar skrivskyddad registerkatalog på /mal.")


@contextmanager
def _oppna_katalog(sokvag: Path):
    if not sokvag.is_absolute() or ".." in sokvag.parts:
        raise ValueError("Katalogen behöver en absolut sökväg utan föräldrasegment.")
    flaggor = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flaggor)
    try:
        for delnamn in sokvag.parts[1:]:
            ny = os.open(delnamn, flaggor, dir_fd=fd)
            os.close(fd)
            fd = ny
        yield fd
    finally:
        os.close(fd)


def _las_register(katalog: int) -> dict:
    try:
        fd = os.open(REGISTER, FILLASNING, dir_fd=katalog)
    except FileNotFoundError:
        return {}
    except OSError as fel:
        raise ValueError("Kunde inte öppna mal.json som en vanlig fil.") from fel
    with os.fdopen(fd, encoding="utf-8") as fil:
        if not stat.S_ISREG(os.fstat(fil.fileno()).st_mode):
            raise ValueError("Målregistret måste vara en vanlig fil.")
        return {id_: asdict(mal) for id_, mal in tolka_malregister(json.load(fil)).items()}


def _skriv_json(katalog: int, namn: str, data: dict):
    tidigare = None
    with suppress(FileNotFoundError):
        tidigare = os.stat(namn, dir_fd=katalog, follow_symlinks=False)
    if tidigare is not None and not stat.S_ISREG(tidigare.st_mode):
        raise ValueError(f"{namn} måste vara en vanlig fil.")

    temp = f".{namn}.{uuid4().hex}"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=katalog)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fil:
            json.dump(data, fil, ensure_ascii=False, indent=2)
            fil.write("\n")
            fil.flush()
            mode = 0o644
            if tidigare is not None:
                mode = stat.S_IMODE(tidigare.st_mode)
                ny = os.fstat(fd)
                if (ny.st_uid, ny.st_gid) != (tidigare.st_uid, tidigare.st_gid):
                    try:
                        os.fchown(fd, tidigare.st_uid, tidigare.st_gid)
                    except OSError as fel:
                        logging.warning("Kunde inte bevara ägare och grupp för %s. %s", namn, fel)
            os.fchmod(fd, mode)
            os.fsync(fil.fileno())
        os.replace(temp, namn, src_dir_fd=katalog, dst_dir_fd=katalog)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temp, dir_fd=katalog)


def _mal_fran_etiketter(etiketter: dict) -> Mal:
    port = etiketter.get(ETIKETT + "port", "")
    try:
        vagar = json.loads(etiketter.get(ETIKETT + "publika_vagar", "null"))
        cors = json.loads(etiketter.get(ETIKETT + "cors", "[]"))
    except ValueError as fel:
        raise ValueError("Publika vägar och CORS behöver giltig JSON.") from fel
    return Mal(
        namn=etiketter.get(ETIKETT + "namn", ""),
        vard=etiketter.get(ETIKETT + "vard", ""),
        port=int(port) if re.fullmatch(r"[0-9]{1,5}", port) else 0,
        halsovag=etiketter.get(ETIKETT + "halsovag", ""),
        publika_vagar=vagar,
        cors=cors,
    )


def _upptack() -> dict:
    try:
        [nat] = _docker("network", "inspect", NAT)
        idn = list((nat.get("Containers") or {}).keys())
        containrar = _docker("inspect", "--type", "container", *idn) if idn else []
    except (subprocess.SubprocessError, OSError, ValueError) as fel:
        raise ValueError("Kunde inte läsa containrar på stagingens tjänstenät.") from fel
    anslutna = []
    namn_agare = {}
    for container in containrar:
        anslutning = container["NetworkSettings"]["Networks"].get(NAT)
        if not container["State"]["Running"] or not anslutning:
            continue
        anslutna.append(container)
        namn = (anslutning.get("Aliases") or []) + (anslutning.get("DNSNames") or [])
        for alias in [*namn, container["Name"].lstrip("/")]:
            namn_agare.setdefault(alias.lower(), set()).add(container["Id"])

    upptackta = {}
    for container in anslutna:
        etiketter = container["Config"].get("Labels") or {}
        if not any(namn.startswith(ETIKETT) for namn in etiketter):
            continue
        mal_id = etiketter.get(ETIKETT + "id", "")
        try:
            if not MAL_ID.fullmatch(mal_id):
                raise ValueError("Målet behöver ett giltigt mål-ID.")
            if mal_id in upptackta:
                raise ValueError("Flera containrar använder samma mål-ID.")
            mal = _mal_fran_etiketter(etiketter)
            if namn_agare.get(mal.vard) != {container["Id"]}:
                raise ValueError("Värdnamnet behöver vara unikt för containern på tjänstenätet.")
        except ValueError as fel:
            upptackta[mal_id[:100]] = {"fel": str(fel)}
        else:
            upptackta[mal_id] = {"mal": asdict(mal), "container": container["Id"]}
    return upptackta


def samla(tillstand: Path) -> dict:
    data = {}
    try:
        data["upptackta"] = _upptack()
    except ValueError as fel:
        data["upptacktsfel"] = str(fel)
    try:
        with _oppna_katalog(_registerkatalog()) as katalog:
            data["godkanda"] = _las_register(katalog)
    except (OSError, ValueError) as fel:
        data["registerfel"] = f"Kunde inte läsa målregistret. {fel}"
    try:
        data["resultat"] = json.loads((tillstand / RESULTAT).read_text())
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        data["resultat"] = {"besked": "Kunde inte läsa senaste begärans resultat.", "fel": True}
    return data


def _las_markor(markor: Path) -> tuple[str, int]:
    try:
        with _oppna_katalog(markor.parent) as katalog:
            fd = os.open(markor.name, FILLASNING, dir_fd=katalog)
            with os.fdopen(fd, "rb") as fil:
                egenskaper = os.fstat(fil.fileno())
                if not stat.S_ISREG(egenskaper.st_mode):
                    raise ValueError("Begäran måste vara en vanlig markörfil.")
                mal_id = fil.read(64).decode("ascii")
    except (OSError, UnicodeError) as fel:
        raise ValueError("Kunde inte läsa begäran som en vanlig markörfil.") from fel
    if not MAL_ID.fullmatch(mal_id):
        raise ValueError("Begäran innehåller ett ogiltigt mål-ID.")
    return mal_id, egenskaper.st_mtime_ns


def _las_lage(fil: Path, markortid: int) -> dict:
    with fil.open(encoding="utf-8") as lagefil:
        if os.fstat(lagefil.fileno()).st_mtime_ns > markortid:
            raise ValueError("Lägesfilen har ändrats. Granska målet och försök igen.")
        lage = json.load(lagefil)
    return lage.get("tjanstemal") or {}


def _andra_register(operation: str, mal_id: str, lage: dict) -> str:
    upptackt = lage.get("upptackta", {}).get(mal_id)
    godkant = lage.get("godkanda", {}).get(mal_id)
    if operation == "godkann-mal" and not upptackt:
        raise ValueError("Målet finns inte bland upptäckta mål i lägesfilen.")
    if operation == "aterkalla-mal" and not godkant:
        raise ValueError("Målet finns inte bland godkända mål i lägesfilen.")
    with _oppna_katalog(_registerkatalog()) as katalog:
        register = _las_register(katalog)
        if operation == "godkann-mal":
            if mal_id in register:
                raise ValueError("Målet är redan godkänt. Återkalla det först.")
            aktuell = _upptack().get(mal_id)
            if not aktuell:
                raise ValueError("Containern finns inte längre på tjänstenätet.")
            if aktuell.get("fel"):
                raise ValueError(aktuell["fel"])
            if aktuell != upptackt:
                raise ValueError(
                    "Målets container eller etiketter har ändrats. Granska målet igen."
                )
            register[mal_id] = aktuell["mal"]
            besked = f"Mål {mal_id} är godkänt."
        else:
            if register.get(mal_id) != godkant:
                raise ValueError("Godkännandet har ändrats. Granska målet och försök igen.")
            del register[mal_id]
            besked = f"Mål {mal_id} är återkallat."
        tolka_malregister(register)
        _skriv_json(katalog, REGISTER, register)
    return besked


def kor_begaran(operation: str, markorer: Path, lagesfil: Path) -> int:
    tillstand = lagesfil.parent
    meddelande = {"operation": operation, "id": "", "fel": False}
    with _oppna_katalog(tillstand) as katalog, ExitStack() as resurser:
        try:
            try:
                fd = os.open(
                    "tjanstemal.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=katalog
                )
                las = resurser.enter_context(os.fdopen(fd, "rb"))
                fcntl.flock(las, fcntl.LOCK_EX)
            except OSError as fel:
                raise ValueError("Kunde inte låsa målregistret. Kontrollera låsfilen.") from fel
            mal_id, markortid = _las_markor(markorer / operation)
            meddelande["id"] = mal_id
            lage = _las_lage(lagesfil, markortid)
            meddelande["besked"] = _andra_register(operation, mal_id, lage)
        except (OSError, ValueError) as fel:
            meddelande.update(fel=True, besked=f"Begäran gick inte att utföra. {fel}")
        meddelande["tid"] = datetime.now(UTC).isoformat()
        _skriv_json(katalog, RESULTAT, meddelande)
    print(meddelande["besked"])
    return int(meddelande["fel"])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("samla", *OPERATIONER))
    args = parser.parse_args()
    lage = Path(os.environ.get("SVKY_LAGESFIL", "/var/lib/svky/lage.json"))
    if args.operation == "samla":
        print(json.dumps(samla(lage.parent)))
        return 0
    markorer = Path(os.environ.get("SVKY_BEGARAN", "/var/lib/svky/begaran"))
    return kor_begaran(args.operation, markorer, lage)


if __name__ == "__main__":
    raise SystemExit(main())
