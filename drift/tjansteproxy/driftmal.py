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
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from drift.tjansteproxy.regler import MAL_ID, Mal, tolka_malregister
from drift.tjansteproxy.tjanstedigest import CACHEFIL, samla_digestar


@dataclass(frozen=True)
class Miljo:
    namn: str
    projekt: str
    composefil: str
    envfil: str
    lagesnyckel: str
    resultat: str
    tjanstecompose: str | None = None

    @property
    def nat(self) -> str:
        return f"{self.projekt}_tjanster"


STAGING = Miljo(
    "Staging",
    "svky-staging",
    "docker-compose.staging.yml",
    ".env.staging",
    "tjanstemal",
    "tjanstemal-resultat.json",
    "compose.staging.yml",
)
PRODUKTION = Miljo(
    "Produktion",
    "svk-short",
    "docker-compose.yml",
    ".env",
    "tjanstemal_produktion",
    "tjanstemal-produktion-resultat.json",
    "compose.prod.yml",
)
MILJOER = (STAGING, PRODUKTION)
PUBLICERARE = "publicerare"
ETIKETT = "se.svky.mal."
REGISTER = "mal.json"
OPERATIONER = {
    "godkann-mal": STAGING,
    "aterkalla-mal": STAGING,
    "godkann-mal-produktion": PRODUKTION,
    "aterkalla-mal-produktion": PRODUKTION,
}
SAMLINGAR = {"samla": STAGING, "samla-produktion": PRODUKTION}
MAX_ALDER_S = 300
FILLASNING = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


class PublicerareSaknas(ValueError):
    pass


def _docker(*argument):
    svar = subprocess.run(["docker", *argument], capture_output=True, check=True, timeout=8)
    return json.loads(svar.stdout)


def _forvantad_registerkatalog(miljo: Miljo) -> Path:
    try:
        config = _docker(
            "compose",
            "-p",
            miljo.projekt,
            "-f",
            miljo.composefil,
            "--env-file",
            miljo.envfil,
            "config",
            "--no-env-resolution",
            "--format",
            "json",
            PUBLICERARE,
        )
        [montering] = [
            volym
            for volym in config["services"][PUBLICERARE]["volumes"]
            if volym["target"] == "/mal"
        ]
        if montering["type"] == "bind" and montering.get("read_only") is True:
            kalla = Path(montering["source"])
            if kalla.is_absolute():
                return kalla
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError):
        pass
    # Compose-utdata och fel kan innehålla värden från miljöfilen.
    raise ValueError(f"{miljo.namn} saknar en giltig registerkälla i Compose.")


def _registerkatalog(miljo: Miljo) -> Path:
    try:
        [container] = _docker("inspect", "--type", "container", f"{miljo.projekt}-{PUBLICERARE}-1")
    except (subprocess.SubprocessError, OSError, ValueError):
        raise PublicerareSaknas(f"{miljo.namn} har ingen tillgänglig publicerare.") from None
    if not container["State"]["Running"]:
        raise PublicerareSaknas(f"Publiceraren kör inte i {miljo.namn.lower()}.")
    etiketter = container["Config"].get("Labels") or {}
    if (
        etiketter.get("com.docker.compose.project") != miljo.projekt
        or etiketter.get("com.docker.compose.service") != PUBLICERARE
    ):
        raise ValueError(f"Publiceraren har fel Compose-etiketter för {miljo.namn.lower()}.")
    andra_miljon = PRODUKTION if miljo == STAGING else STAGING
    natverk = container["NetworkSettings"]["Networks"]
    if miljo.nat not in natverk or andra_miljon.nat in natverk:
        raise ValueError(f"Publiceraren har fel målnät för {miljo.namn.lower()}.")
    forvantad = _forvantad_registerkatalog(miljo)
    annan = _forvantad_registerkatalog(andra_miljon)
    try:
        delad = forvantad == annan or (
            forvantad.exists() and annan.exists() and forvantad.samefile(annan)
        )
    except OSError:
        raise ValueError("Kunde inte jämföra miljöernas registerkataloger.") from None
    if delad:
        raise ValueError("Staging och produktion behöver varsin registerkatalog.")
    for monterad in container["Mounts"]:
        if (
            monterad.get("Destination") == "/mal"
            and monterad.get("Type") == "bind"
            and monterad.get("RW") is False
        ):
            if Path(monterad["Source"]) != forvantad:
                raise ValueError(
                    f"Publiceraren använder fel registerkatalog för {miljo.namn.lower()}."
                )
            return forvantad
    raise ValueError(f"{miljo.namn} saknar en skrivskyddad registerkatalog på /mal.")


@contextmanager
def _oppna_katalog(sokvag: Path):
    if not sokvag.is_absolute() or ".." in sokvag.parts:
        raise ValueError("Katalogen behöver en absolut sökväg utan föräldrasegment.")
    flaggor = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flaggor)
    try:
        try:
            for delnamn in sokvag.parts[1:]:
                ny = os.open(delnamn, flaggor, dir_fd=fd)
                os.close(fd)
                fd = ny
        except OSError:
            raise OSError("Kunde inte öppna katalogen.") from None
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


def _upptack(miljo: Miljo, containrar_per_mal: dict | None = None) -> dict:
    try:
        [nat] = _docker("network", "inspect", miljo.nat)
        idn = list((nat.get("Containers") or {}).keys())
        containrar = _docker("inspect", "--type", "container", *idn) if idn else []
    except (subprocess.SubprocessError, OSError, ValueError) as fel:
        raise ValueError(f"Kunde inte läsa tjänstenätet för {miljo.namn.lower()}.") from fel
    anslutna = []
    namn_agare = {}
    for container in containrar:
        anslutning = container["NetworkSettings"]["Networks"].get(miljo.nat)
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
            if containrar_per_mal is not None:
                containrar_per_mal.pop(mal_id[:100], None)
        else:
            upptackta[mal_id] = {"mal": asdict(mal), "container": container["Id"]}
            if containrar_per_mal is not None:
                containrar_per_mal[mal_id] = container
    return upptackta


def samla(tillstand: Path, miljo: Miljo) -> dict:
    data = {}
    containrar = {}
    try:
        with _oppna_katalog(_registerkatalog(miljo)) as katalog:
            data["godkanda"] = _las_register(katalog)
    except PublicerareSaknas as fel:
        data["publicerare_saknas"] = str(fel)
    except (OSError, ValueError) as fel:
        data["registerfel"] = f"Kunde inte läsa målregistret. {fel}"
    if miljo == STAGING or "publicerare_saknas" not in data:
        try:
            data["upptackta"] = _upptack(miljo, containrar)
        except ValueError as fel:
            data["upptacktsfel"] = str(fel)
    mal_idn = data.get("upptackta", {}).keys() | data.get("godkanda", {}).keys()

    def skriv_cache(cache):
        with _oppna_katalog(tillstand) as katalog:
            _skriv_json(katalog, CACHEFIL, cache)

    data["digestar"] = samla_digestar(
        mal_idn, containrar, miljo.tjanstecompose, tillstand, _docker, skriv_cache
    )
    try:
        data["resultat"] = json.loads((tillstand / miljo.resultat).read_text())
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


def _las_lage(fil: Path, markortid: int, miljo: Miljo) -> dict:
    with fil.open(encoding="utf-8") as lagefil:
        if os.fstat(lagefil.fileno()).st_mtime_ns > markortid:
            raise ValueError("Lägesfilen har ändrats. Granska målet och försök igen.")
        lage = json.load(lagefil)
    try:
        hamtad = datetime.fromisoformat(lage["hamtad"])
        alder = (datetime.now(UTC) - hamtad).total_seconds()
    except (KeyError, TypeError, ValueError):
        raise ValueError("Lägesfilen saknar en giltig tidsstämpel.") from None
    if alder > MAX_ALDER_S:
        raise ValueError("Lägesfilen är för gammal. Granska målet efter nästa uppdatering.")
    return lage.get(miljo.lagesnyckel) or {}


def _andra_register(operation: str, mal_id: str, lage: dict, miljo: Miljo) -> str:
    upptackt = lage.get("upptackta", {}).get(mal_id)
    godkant = lage.get("godkanda", {}).get(mal_id)
    godkann = operation.startswith("godkann-mal")
    if godkann and not upptackt:
        raise ValueError("Målet finns inte bland upptäckta mål i lägesfilen.")
    if not godkann and not godkant:
        raise ValueError("Målet finns inte bland godkända mål i lägesfilen.")
    with _oppna_katalog(_registerkatalog(miljo)) as katalog:
        register = _las_register(katalog)
        if godkann:
            if mal_id in register:
                raise ValueError("Målet är redan godkänt. Återkalla det först.")
            aktuell = _upptack(miljo).get(mal_id)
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
    miljo = OPERATIONER[operation]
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
            lage = _las_lage(lagesfil, markortid, miljo)
            meddelande["besked"] = _andra_register(operation, mal_id, lage, miljo)
        except (OSError, ValueError) as fel:
            meddelande.update(fel=True, besked=f"Begäran gick inte att utföra. {fel}")
        meddelande["tid"] = datetime.now(UTC).isoformat()
        _skriv_json(katalog, miljo.resultat, meddelande)
    print(meddelande["besked"])
    return int(meddelande["fel"])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=(*SAMLINGAR, *OPERATIONER))
    args = parser.parse_args()
    lage = Path(os.environ.get("SVKY_LAGESFIL", "/var/lib/svky/lage.json"))
    if args.operation in SAMLINGAR:
        print(json.dumps(samla(lage.parent, SAMLINGAR[args.operation])))
        return 0
    markorer = Path(os.environ.get("SVKY_BEGARAN", "/var/lib/svky/begaran"))
    return kor_begaran(args.operation, markorer, lage)


if __name__ == "__main__":
    raise SystemExit(main())
