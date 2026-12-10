#!/usr/bin/env python3
"""Driftytan för svky.se. Visar läget, kan ingenting.

Läser BARA lägesfilen som samlaren skriver. Ytan har därmed inga rättigheter
alls: ingen dockersocket, ingen systemctl, inga hemligheter. Att läsa vad som
körs kräver dockersocketen, och den som når den kan allt med varje container.

Ett knapptryck skriver en markörfil i begärankatalogen. En systemd path-enhet
ser filen och startar jobbet. Markörer för tjänstemål innehåller ett mål-ID.

Vilken operation som avses avgörs av VILKEN FIL som skrevs, inte av något
ytan skickar. Namnen står i OPERATIONER nedan och kan inte påverkas utifrån -
en begäran med ett okänt namn avvisas innan något skrivs.

Nås bara över tailnet, se docs/staging.md. Ingen inloggning - gränsen är
tailnetet, precis som för Mailpit.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import sys
import tempfile
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

LAGESFIL = Path(os.environ.get("SVKY_LAGESFIL", "/var/lib/svky/lage.json"))
BEGARAN = Path(os.environ.get("SVKY_BEGARAN", "/var/lib/svky/begaran"))
# Begäran försvinner när jobbet STARTAR. Körmarkören ligger kvar tills det är
# klart, och är därför det enda ytan har som svarar på "pågår det något nu".
KORANDE = Path(os.environ.get("SVKY_KORANDE", "/var/lib/svky/korande"))
# Jobbens egen förloppsrapport. Utan den kan ytan bara säga ATT något kör,
# inte var i kedjan det är - och en promotering som stoppas på steg tre ser
# likadan ut som en som hänger på steg sju.
STEGKATALOG = Path(os.environ.get("SVKY_STEGKATALOG", "/var/lib/svky/steg"))
# Färska inloggningslänkar till staging, skrivna av begäran-jobbet. Ytan
# LÄSER den, som allt annat - den kan inte skapa en bricka själv.
INLOGGNINGSFIL = Path(os.environ.get(
    "SVKY_INLOGGNINGSFIL", "/var/lib/svky/inloggningslankar.json"))
PORT = int(os.environ.get("SVKY_DRIFTYTA_PORT", "8002"))

# Adresserna till miljöerna. Förvalen är serverns, men de står i miljön så
# att ett byte av tailnetnamn inte kräver en ny utrullning av skriptet.
LANKAR = [
    ("Produktion", os.environ.get("SVKY_URL_PROD", "https://svky.se")),
    ("Staging", os.environ.get(
        "SVKY_URL_STAGING", "https://svky-server.ussuri-tawny.ts.net:8443")),
    ("Mailpit (stagings post)", os.environ.get(
        "SVKY_URL_MAILPIT", "https://svky-server.ussuri-tawny.ts.net:8444")),
]

# Verb utan argument. Nyckeln ÄR operationen - ytan kan inte peka ut en
# digest, en container eller ett kommando, och vad varje operation gör står
# i systemd-enheten den startar, inte här.
OPERATIONER = {
    "uppdatera": "Kolla efter ny version nu",
    "promotera": "Befordra staging till produktionen",
    "hamta-driftkod": "Hämta driftkod",
    "rulla-ut": "Rulla ut drift/",
    "inloggningslankar": "Nya inloggningslänkar till staging",
}
MALOPERATIONER = {
    "godkann-mal": "Godkänn tjänstemål",
    "aterkalla-mal": "Återkalla tjänstemål",
    "godkann-mal-produktion": "Godkänn tjänstemål i produktion",
    "aterkalla-mal-produktion": "Återkalla tjänstemål i produktion",
}
MAL_ID = re.compile(r"[a-z][a-z0-9-]{0,62}")

# Äldre än så och läget kallas okänt. En frusen fil som säger "allt är bra" är
# värre än ingen fil alls: den ser ut som ett svar.
MAX_ALDER_S = 300
SVENSK_TIDSZON = ZoneInfo("Europe/Stockholm")


def _las_tid(varde) -> datetime | None:
    if not isinstance(varde, str):
        return None
    # systemd lägger till veckodag och UTC kring datumet.
    if systemdtid := re.fullmatch(r"\S+ (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) UTC", varde):
        varde = systemdtid[1] + "+00:00"
    try:
        tid = datetime.fromisoformat(varde)
    except ValueError:
        return None
    return tid if tid.tzinfo is not None else None


def _alder(hamtad: str | None) -> float | None:
    tid = _las_tid(hamtad)
    if tid is None:
        return None
    return (datetime.now(UTC) - tid).total_seconds()


def las_lage() -> tuple[dict, str | None]:
    """(läge, fel). Fel är en läsbar mening, aldrig ett tomt läge som ser friskt ut."""
    try:
        lage = json.loads(LAGESFIL.read_text())
    except FileNotFoundError:
        return {}, f"Lägesfilen {LAGESFIL} finns inte. Har samlaren kört?"
    except (OSError, json.JSONDecodeError) as e:
        return {}, f"Kunde inte läsa {LAGESFIL}: {e}"

    alder = _alder(lage.get("hamtad"))
    if alder is None:
        return lage, "Lägesfilen saknar tidsstämpel, så åldern går inte att bedöma."
    if alder > MAX_ALDER_S:
        return lage, f"Läget är {int(alder // 60)} minuter gammalt. Kör samlaren?"
    return lage, None


def begar(operation: str) -> str | None:
    """Skriver markörfilen. Returnerar ett fel som mening, eller None."""
    if operation not in OPERATIONER:
        return "Okänd operation."
    try:
        BEGARAN.mkdir(parents=True, exist_ok=True)
        markor = BEGARAN / operation
        if markor.exists():
            return "En begäran ligger redan och väntar. Jobbet startar strax."
        markor.touch()
    except OSError as e:
        return f"Kunde inte lägga begäran: {e}"
    return None


def _malversion(rad: dict, sektion: str) -> str:
    return hashlib.sha256(json.dumps([sektion, rad], sort_keys=True).encode()).hexdigest()


def _malsektion(operation: str) -> str:
    return "tjanstemal_produktion" if operation.endswith("-produktion") else "tjanstemal"


def _malrad(data: dict, mal_id: str) -> dict:
    return {
        "upptackt": data.get("upptackta", {}).get(mal_id),
        "godkant": data.get("godkanda", {}).get(mal_id),
    }


def _begar_mal(operation: str, falt: dict) -> tuple[str | None, int]:
    if operation == "godkann-mal-produktion" and falt.get("bekrafta") != ["ja"]:
        return "Kryssa i rutan för att godkänna målet i produktion.", 400
    mal_id, *ovriga = falt.get("mal_id", [""])
    if ovriga or not MAL_ID.fullmatch(mal_id):
        return "Begäran behöver ett giltigt mål-ID.", 400
    try:
        med_lage = LAGESFIL.stat()
        lage, lagefel = las_lage()
    except OSError:
        return "Lägesfilen saknas. Prova när samlaren har uppdaterat läget.", 409
    if lagefel:
        return lagefel, 409
    sektion = _malsektion(operation)
    data = lage.get(sektion) or {}
    rad = _malrad(data, mal_id)
    if not any(rad.values()):
        return "Målet finns inte i lägesfilen.", 404
    if fel := data.get("registerfel") or data.get("publicerare_saknas"):
        return fel, 409
    if operation.startswith("godkann-mal"):
        if rad["godkant"]:
            return "Målet är redan godkänt. Återkalla det först.", 409
        if not rad["upptackt"]:
            return "Målet finns inte bland upptäckta mål i lägesfilen.", 404
        if fel := rad["upptackt"].get("fel"):
            return fel, 400
    elif not rad["godkant"]:
        return "Målet finns inte bland godkända mål i lägesfilen.", 404
    if falt.get("version") != [_malversion(rad, sektion)]:
        return "Läget har ändrats. Granska målet och försök igen.", 409
    try:
        with tempfile.NamedTemporaryFile(dir=BEGARAN, prefix=".mal-") as fil:
            fil.write(mal_id.encode("ascii"))
            fil.flush()
            os.fchmod(fil.fileno(), 0o644)
            efter = LAGESFIL.stat()
            if (efter.st_ino, efter.st_mtime_ns) != (med_lage.st_ino, med_lage.st_mtime_ns):
                return "Lägesfilen har ändrats. Granska målet och försök igen.", 409
            os.link(fil.name, BEGARAN / operation)
    except FileExistsError:
        return "En begäran om samma åtgärd väntar eller körs redan.", 409
    except OSError:
        return "Kunde inte lägga begäran om tjänstemålet.", 409
    return None, 303


def _markorer(katalog: Path) -> set[str]:
    try:
        return {f.name for f in katalog.iterdir()} & (OPERATIONER.keys() | MALOPERATIONER.keys())
    except OSError:
        return set()


def vantande() -> set[str]:
    """Begärt men ännu inte påbörjat."""
    return _markorer(BEGARAN)


def korande() -> set[str]:
    """Påbörjat och inte klart. Enheten lägger markören, ytan bara läser."""
    return _markorer(KORANDE)


def inloggningslankar() -> dict | None:
    """Färska staginglänkar, eller None om jobbet aldrig körts.

    Samma hållning som forlopp(): en halvskriven eller trasig fil behandlas
    som ingen fil. Två inloggningslänkar som inte går att lita på är sämre än
    en knapp som ber dig trycka igen.
    """
    try:
        rad = json.loads(INLOGGNINGSFIL.read_text())
    except (OSError, ValueError):
        return None
    return rad if isinstance(rad, dict) and rad.get("lankar") else None


def forlopp(operation: str) -> dict | None:
    """Jobbets steglista, eller None om jobbet inte rapporterar någon.

    En halvskriven fil ska behandlas som ingen fil. Jobbet byter in sin
    atomiskt, men en trasig fil får aldrig bli det som fäller sidan som ska
    förklara vad som hänt.
    """
    try:
        rad = json.loads((STEGKATALOG / f"{operation}.json").read_text())
    except (OSError, ValueError):
        return None
    return rad if isinstance(rad, dict) and rad.get("alla") else None


def _forloppslista(rad: dict) -> str:
    """Stegen som en lista: avklarade avbockade, pågående markerat.

    Ingen procentbalk. Stegen tar olika lång tid - backupen växer med
    databasen medan signaturkontrollen är konstant - och en balk som står
    stilla är sämre än ingen balk.
    """
    klara = [s for s in rad.get("klara") or [] if isinstance(s, str)]
    pagaende = rad.get("pagaende")
    alla = [s for s in rad["alla"] if isinstance(s, str)]

    punkter = []
    for namn in alla:
        if namn in klara:
            klass, tecken = "klar", "&#10003;"
        elif namn == pagaende:
            klass, tecken = "pagaende", "&#9679;"
        else:
            klass, tecken = "kvar", "&#9675;"
        punkter.append(f'<li class="steg-{klass}">{tecken} {esc(namn)}</li>')

    rubrik = f"Steg {len(klara)} av {len(alla)}"
    if rad.get("uppdaterad"):
        rubrik += f' · uppdaterat {_tid(rad["uppdaterad"])}'
    fel = rad.get("fel")
    felrad = f'<p class="stegfel">{esc(fel)}</p>' if fel else ""
    return (f'<div class="forlopp"><p class="stegrubrik">{rubrik}</p>'
            f'<ol class="steglista">{"".join(punkter)}</ol>{felrad}</div>')


def _alderstext(sekunder: float | None) -> str:
    """Åldern som en mening någon kan handla på."""
    if sekunder is None:
        return "okänd ålder"
    if sekunder < 90:
        return "nyss"
    if sekunder < 5400:
        return f"{round(sekunder / 60)} minuter gamla"
    return f"{round(sekunder / 3600)} timmar gamla"


def esc(x) -> str:
    """html.escape på VAD SOM HELST.

    Lägesfilen skrivs av ett skalskript. Ett fält som blir ett tal eller en
    lista i stället för en sträng fick html.escape att kasta AttributeError,
    och hela sidan dog med tom anslutning - exakt den "ser ut som inget
    hände" resten av koden är byggd för att undvika.
    """
    return html.escape(x if isinstance(x, str) else str(x))


def _v(x) -> str:
    """Ett saknat värde ska SYNAS som saknat, inte som tomrum."""
    return esc(x) if x else '<span class="saknas">okänt</span>'


# Docker, systemd och GitHub svarar på engelska. Sidan gör det inte, och en
# rad som säger "Uppetidssond: active" bredvid "Driftytan i fas" läser som
# två olika verktyg. Översättningen sker HÄR och inte i samlaren: samlaren
# skriver rådata som andra läser, och en översatt lägesfil hade gjort
# jämförelser mot systemds egna ord omöjliga.
#
# Nycklarna krockar inte mellan källorna - "success" betyder lyckades i alla
# tre, och "failed" trasig i båda som använder ordet.
_ORDBOK = {
    # docker inspect .State.Status
    "running": "kör",
    "exited": "avslutad",
    "created": "skapad",
    "restarting": "startar om",
    "removing": "tas bort",
    "paused": "pausad",
    "dead": "död",
    # systemctl is-active
    "active": "aktiv",
    "inactive": "inaktiv",
    "activating": "startar",
    "deactivating": "stängs av",
    "reloading": "laddar om",
    "failed": "trasig",
    # systemctl show Result
    "success": "lyckades",
    "exit-code": "felkod",
    "signal": "avbruten av signal",
    "timeout": "tidsgräns",
    "core-dump": "kraschade",
    "watchdog": "vakthunden slog till",
    "start-limit-hit": "startgränsen nådd",
    "oom-kill": "slut på minne",
    "resources": "resursbrist",
    # GitHub Actions conclusion
    "failure": "misslyckades",
    "cancelled": "avbruten",
    "skipped": "överhoppad",
    "timed_out": "tidsgräns",
    "action_required": "åtgärd krävs",
    "startup_failure": "startfel",
    "neutral": "varken eller",
    "stale": "inaktuell",
    "in_progress": "pågår",
    "queued": "i kö",
}

def _sv(x) -> str:
    """Råvärdet på svenska, eller råvärdet självt om ordet är okänt.

    Ett okänt värde visas OÖVERSATT och inte som "okänt". Verktygen får nya
    lägen ibland, och att svälja ett ord vi inte känner igen hade dolt just
    det som var värt att läsa.
    """
    if not x:
        return '<span class="saknas">okänt</span>'
    ord_ = str(x)
    return esc(_ORDBOK.get(ord_, ord_))


def _tid(x) -> str:
    """Visar en tidsstämpel i svensk lokaltid eller återger råvärdet."""
    tid = _las_tid(x)
    if tid is None:
        return _v(x)
    try:
        return f"{tid.astimezone(SVENSK_TIDSZON):%Y-%m-%d %H:%M:%S} svensk tid"
    except OverflowError:
        return _v(x)


def _driftkort(drift: dict) -> str:
    """Driftytans eget kort.

    Uppgifterna finns redan, men syntes bara som VARNINGAR när något var
    fel. Går allt bra sa sidan ingenting alls om sig själv, medan de andra
    två miljöerna alltid hade ett kort - och då gick frågan "vilken driftkod
    kör den här sidan" inte att svara på utan att något var trasigt.
    """
    efter = drift.get("efter")
    outrullade = drift.get("outrullade")
    olasbara = drift.get("olasbara")

    if efter in (None, "") or olasbara:
        status, klass = "okänt", "fel"
    elif outrullade:
        status, klass = "ej utrullad", "fel"
    elif str(efter) != "0":
        status, klass = "ligger efter", "fel"
    else:
        status, klass = "i fas", "ok"

    return f"""<section class="kort">
  <h2>Driftytan <span class="pill {klass}">{esc(status)}</span></h2>
  <dl>
    <dt>Utcheckning</dt><dd><code>{_v((drift.get("commit") or "")[:8])}</code></dd>
    <dt>Utrullat</dt><dd><code>{_v((drift.get("utrullat") or "")[:8])}</code></dd>
  </dl>
</section>"""


def _kort(rubrik: str, miljo: dict) -> str:
    image = miljo.get("image") or ""
    digest = image.split("@")[-1][:19] + "…" if "@" in image else image
    status = miljo.get("status")
    klass = "ok" if status == "running" else "fel"
    return f"""<section class="kort">
  <h2>{esc(rubrik)} <span class="pill {klass}">{_sv(status)}</span></h2>
  <dl>
    <dt>Digest</dt><dd><code>{_v(digest)}</code></dd>
    <dt>Commit</dt><dd><code>{_v((miljo.get('commit') or '')[:8])}</code></dd>
  </dl>
</section>"""


def _maluppgifter(mal: dict) -> str:
    vagar = "".join(
        f"<li><code>{esc(vag)} → {esc(omskrivning)}</code>"
        f"{' (CORS)' if vag in mal['cors'] else ''}</li>"
        for vag, omskrivning in sorted(mal["publika_vagar"].items())
    )
    return (
        f"<p>{esc(mal['namn'])} · <code>{esc(mal['vard'])}:{mal['port']}</code></p>"
        f"<details><summary>Vägar och hälsa</summary><ul>{vagar}</ul>"
        f"<p>Hälsoväg <code>{esc(mal['halsovag'])}</code></p></details>"
    )


def _digestuppgifter(data: dict) -> str:
    if saknas := data.get("saknas"):
        return f'<p>{esc(saknas)}</p>'
    main = data.get("main") or {}
    kord, last, senaste = data.get("kor"), data.get("last"), main.get("digest")
    if not any((kord, last, main)):
        return f'<p>{esc(data.get("fel") or "Digestuppgifter saknas.")}</p>'

    rader = (
        ("Körande digest", kord),
        ("Compose-lås", last),
        ("Main i GHCR", senaste),
    )
    lista = "".join(
        f'<dt>{namn}</dt><dd><code>{esc(varde)}</code></dd>' if varde
        else f'<dt>{namn}</dt><dd class="saknas">Okänt</dd>'
        for namn, varde in rader
    )
    if main.get("commitlank") and main.get("revision"):
        lista += (
            '<dt>Revision för main</dt>'
            f'<dd><a href="{esc(main["commitlank"])}"><code>{esc(main["revision"])}</code></a></dd>'
        )
    if main.get("hamtad"):
        lista += f'<dt>Kontroll av GHCR</dt><dd>{_tid(main["hamtad"])}</dd>'
    besked = data.get("fel") or main.get("fel")
    information = f'<p class="saknas">{esc(besked)}</p>' if besked else ""

    varningar = []
    if kord and last and kord != last:
        varningar.append("Containern kör en annan digest än Compose-låset.")
    if last and senaste and last != senaste:
        varningar.append("Main i GHCR pekar på en annan digest än Compose-låset.")
    if varningar and data.get("rutin"):
        varningar.append(f'<a href="{esc(data["rutin"])}">Så byter du digest</a>')
    varning = f'<p class="varning">{" ".join(varningar)}</p>' if varningar else ""
    return f'<dl class="maldigestar">{lista}</dl>{information}{varning}'


def _tjanstemal(sektion: str, data: dict, inaktiva: set, lagefel: str | None) -> str:
    produktion = sektion == "tjanstemal_produktion"
    miljo = "produktion" if produktion else "staging"
    rader = []
    idn = data.get("upptackta", {}).keys() | data.get("godkanda", {}).keys()
    for mal_id in sorted(idn):
        rad = _malrad(data, mal_id)
        upptackt, godkant = rad["upptackt"], rad["godkant"]
        operation = "aterkalla-mal" if godkant else "godkann-mal"
        if produktion:
            operation += "-produktion"
        mal = upptackt.get("mal") if upptackt else None
        if godkant and mal and godkant != mal:
            status = "Etiketterna har ändrats. Återkalla innan du godkänner de nya uppgifterna."
        elif godkant and not upptackt and not data.get("upptacktsfel"):
            status = "Containern finns inte på tjänstenätet. Godkännandet står kvar."
        elif godkant:
            status = "Godkänt"
        else:
            status = "Upptäckt"
        fel = upptackt.get("fel") if upptackt else None
        varning = f'<p class="varning">{esc(fel)}</p>' if fel else ""
        uppgifter = _maluppgifter(godkant or mal) if godkant or mal else ""
        if godkant and mal and godkant != mal:
            uppgifter += f"<h4>Upptäckta uppgifter</h4>{_maluppgifter(mal)}"
        knapp = ""
        if godkant or mal:
            verb = "Återkalla" if godkant else "Godkänn"
            namn = f"{verb} i {miljo}" if produktion else verb
            disabled = " disabled" if (
                lagefel or data.get("registerfel") or data.get("publicerare_saknas")
                or operation in inaktiva
            ) else ""
            bekraftelse = (
                '<label class="malbekraftelse">'
                '<input type="checkbox" name="bekrafta" value="ja" required>'
                'Jag vill godkänna målet i produktion</label>'
                if produktion and not godkant else ""
            )
            knapp = f"""<form method="post" action="/begar/{operation}">
              <input type="hidden" name="mal_id" value="{esc(mal_id)}">
              <input type="hidden" name="version" value="{_malversion(rad, sektion)}">
              {bekraftelse}
              <button{disabled} aria-label="{verb} {esc(mal_id)} i {miljo}">{namn}</button>
            </form>"""
        rader.append(
            f'<li><h3>{esc(mal_id) or "Mål utan ID"}</h3><p>{esc(status)}</p>'
            f"{varning}{uppgifter}{_digestuppgifter(data.get('digestar', {}).get(mal_id, {}))}"
            f"{knapp}</li>"
        )
    felrader = "".join(
        f'<p class="varning">{esc(data[nyckel])}</p>'
        for nyckel in ("upptacktsfel", "registerfel") if data.get(nyckel)
    )
    resultat = data.get("resultat") or {}
    kvitto = ""
    if resultat:
        klass = "varning" if resultat.get("fel") else "ok-rad"
        kvitto = (
            f'<p class="{klass}">Senaste begäran. {esc(resultat["besked"])} '
            f'{_tid(resultat.get("tid")) if resultat.get("tid") else ""}</p>'
        )
    if rader:
        lista = '<ul class="mallista">' + "".join(rader) + "</ul>"
    elif felrader or data.get("publicerare_saknas"):
        lista = ""
    else:
        lista = "<p>Samlaren har ännu inga tjänstemål att visa.</p>"
    information = (
        f'<p>{esc(data["publicerare_saknas"])}</p>' if data.get("publicerare_saknas") else ""
    )
    ankare = sektion.replace("_", "-")
    return (f'<section class="kort tjanstemal" id="{ankare}"><h2>Tjänstemål i {miljo}</h2>'
            f'{information}{kvitto}{felrader}{lista}</section>')


def stagingens_besked(exitkod: str) -> str:
    standard = {
        "42": "Utcheckningen ligger efter imagen. Kör Hämta driftkod.",
        "43": "Bygget för utcheckningen är inte klart. Vänta, timern försöker igen.",
        "44": "Imagen saknar en giltig OCI-revision.",
        "45": "Kunde inte läsa imagens OCI-revision.",
        "46": "Kunde inte matcha imagen och utcheckningen. Kontrollera driftkoden.",
        "47": "Kunde inte läsa imagens OCI-revision på grund av nätfel.",
    }.get(exitkod, "")
    if not standard:
        return ""
    try:
        kod, _, text = (STEGKATALOG / "staging-revision.txt").read_text().partition("\n")
    except (OSError, ValueError):
        return standard
    return text.strip() if kod == exitkod and text.strip() else standard


def fragment(besked: str = "", beskedklass: str = "") -> str:
    lage, fel = las_lage()
    prod, stag = lage.get("produktion") or {}, lage.get("staging") or {}
    senaste = lage.get("senaste_bygge")
    upp = lage.get("uppdaterare") or {}
    stagingbesked = stagingens_besked(str(upp.get("exitkod")))
    ci = lage.get("ci")

    # Raderna sorteras efter ALLVAR, inte efter i vilken ordning de råkar
    # byggas. Den kritiska "knapparna fungerar inte" hamnade tidigare mitt i
    # en stapel på sex rader, medan "läget är 30 minuter gammalt" låg överst.
    # Lägst nummer först.
    rader: list[tuple[int, str]] = []

    def lagg(allvar: int, html_: str) -> None:
        if html_:
            rader.append((allvar, html_))

    varning = f'<p class="varning">{esc(fel)}</p>' if fel else ""
    # Egen id, inte bara en klass. JS plockar upp den efter en avvisad
    # begäran, och sidan kan ha andra varningar - att ta den första hade
    # visat fel mening, vilket är sämre än ingen.
    beskedrad = (f'<p id="besked" class="{beskedklass or "info-rad"}">'
                 f'{esc(besked)}</p>' if besked else "")

    kvar = vantande()
    if kvar:
        namn = ", ".join(sorted((OPERATIONER | MALOPERATIONER)[o] for o in kvar))
        beskedrad += (f'<p class="info-rad">Väntar på att köras: {esc(namn)}. '
                      'Sidan uppdateras av sig själv.</p>')

    # Två olika besked, för två olika lägen. "Väntar" betyder att systemd
    # ännu inte plockat upp begäran, "pågår" att jobbet faktiskt kör - och
    # den senare kan vara i flera minuter vid en promotering.
    igang = korande()
    if igang:
        namn = ", ".join(sorted((OPERATIONER | MALOPERATIONER)[o] for o in igang))
        beskedrad += (f'<p class="info-rad">Pågår just nu: {esc(namn)}. '
                      'Sidan uppdateras av sig själv.</p>')

    # Förloppet för de jobb som rapporterar ett. Visas medan jobbet kör, och
    # efteråt bara när det gick fel - ett lyckat jobb har sitt svar i korten
    # ovanför, och en avbockad lista som ligger kvar läser man som pågående.
    stegtext = ""
    stoppade = []
    for operation in sorted(OPERATIONER):
        rad = forlopp(operation)
        if not rad:
            continue
        if operation in igang or rad.get("utfall") == "fel":
            beskedrad += _forloppslista(rad)
        if operation in igang and isinstance(rad.get("pagaende"), str):
            stegtext = rad["pagaende"]
        if rad.get("utfall") == "fel" and operation not in igang:
            stoppade.append(operation)

    # Promoteringen byter version i drift. Den kräver att rutan kryssas i
    # samma post - ett ensamt klick ska inte kunna göra det.
    knappar = f"""<section class="kort atgarder">
  <h2>Åtgärder</h2>
  <form method="post" action="/begar/uppdatera">
    <button type="submit">{esc(OPERATIONER['uppdatera'])}</button>
    <span class="hjalp">Samma jobb som timern, utan att vänta ut de fem minuterna.</span>
  </form>
  <form method="post" action="/begar/hamta-driftkod">
    <button type="submit">{esc(OPERATIONER['hamta-driftkod'])}</button>
    <span class="hjalp">merge --ff-only. Vägrar om något divergerat - lokala
      commitar kastas aldrig. Rullar INTE ut.</span>
  </form>
  <form method="post" action="/begar/rulla-ut">
    <button type="submit">{esc(OPERATIONER['rulla-ut'])}</button>
    <span class="hjalp">Kopierar till /usr/local/bin och /etc/systemd/system,
      laddar om systemd. Bara ett jobb åt gången kan köra.</span>
  </form>
  <form method="post" action="/begar/inloggningslankar">
    <button type="submit">{esc(OPERATIONER['inloggningslankar'])}</button>
    <span class="hjalp">En admin och en vanlig användare, giltiga i ett dygn.
      Genvägen, inte ersättningen - vanliga vägen in är fortfarande att
      beställa en magic link och läsa den i Mailpit.</span>
  </form>
  <form onsubmit="return false" class="kopiera">
    <button type="button" id="kopiera">&#128203; Kopiera felsökningsdata</button>
    <span class="hjalp">Läget och alla synliga meddelanden som text att klistra
      in. Inga hemligheter - samma uppgifter som står på sidan.</span>
  </form>
  <form method="post" action="/begar/promotera" class="farlig">
    <label><input type="checkbox" name="bekrafta" value="ja" required>
      Jag vill byta version i <strong>produktionen</strong></label>
    <button type="submit">{esc(OPERATIONER['promotera'])}</button>
    <span class="hjalp">Tar en backup, verifierar signaturen igen och rullar
      tillbaka om hälsan uteblir. Se docs/staging.md.</span>
  </form>
</section>"""

    # Skillnaden mellan miljöerna är den fråga man oftast kommer hit med.
    if prod.get("image") and stag.get("image"):
        if prod["image"] == stag["image"]:
            diff = '<p class="ok-rad">Produktionen kör samma version som staging.</p>'
        else:
            # Hänvisa till knappen, inte till kommandot. Kommandot finns
            # kvar och fungerar, men ett besked som pekar förbi den åtgärd
            # som står längre ned på samma sida lär en att sidan är gammal.
            # Produktionen är subjektet, inte staging. Det är den som
            # behöver åtgärdas, och den man kom hit för att fråga om.
            diff = ('<p class="info-rad">Produktionen ligger efter staging. '
                    'Befordra med knappen under Åtgärder.</p>')
    else:
        diff = '<p class="varning">Kan inte jämföra miljöerna, en av dem är okänd.</p>'

    # Digesten skrivs UT, inte bara att den skiljer sig. Korten visar staging
    # och produktion med sin digest, och den som felsöker vill kunna jämföra
    # alla tre - "ett nyare finns" går inte att kontrollera mot registret.
    senaste_kort = senaste.split("@")[-1][:19] + "…" if "@" in (senaste or "") else senaste
    if senaste and stag.get("image"):
        nytt = ('<p class="info-rad">Ett nyare bygge finns än det staging kör: '
                f'<code>{esc(senaste_kort)}</code>. '
                + ('</p>' if stagingbesked else 'Staginguppdateraren hämtar det inom fem minuter.</p>')
                if senaste != stag["image"] else
                '<p class="ok-rad">Staging kör senaste bygget, '
                f'<code>{esc(senaste_kort)}</code>.</p>')
    else:
        nytt = '<p class="varning">Kunde inte slå upp senaste bygget i registret.</p>'

    if ci:
        kl = "ok" if ci.get("utfall") == "success" else "fel"
        ci_rad = (f'<p>Senaste bygget på main: '
                  f'<a href="{esc(ci.get("url", "#"))}">'
                  f'<span class="pill {kl}">{_sv(ci.get("utfall"))}</span></a> '
                  f'<code>{_v(ci.get("sha"))}</code> {_tid(ci.get("tid"))}</p>')
    else:
        ci_rad = ('<p class="varning">CI-läget kunde inte hämtas. Det är INTE '
                  'samma sak som att bygget är grönt - ett bygge som faller '
                  'når aldrig den här servern.</p>')

    # En path-enhet som fallerat plockar inte upp något. Utan den här raden
    # ser en död knapp ut som ett långsamt jobb.
    # TVÅ rader, inte en. De slocknar vid olika tillfällen: den första när
    # koden hämtats, den andra först när den rullats ut. Slås de ihop döljs
    # att en hämtning lyckades men utrullningen inte gjordes.
    drift = lage.get("drift") or {}
    efter = drift.get("efter")
    driftrad_okand = driftrad_efter = driftrad_kod = ""
    if efter in (None, ""):
        orsak = drift.get("fel")
        driftrad_okand = ('<p class="varning">Kunde inte jämföra driftkoden mot '
                          'GitHub. Det är inte samma sak som att den är i fas.'
                          + (f' Orsak: <code>{esc(orsak)}</code>' if orsak else "")
                          + "</p>")
    elif str(efter) != "0":
        driftrad_efter = (f'<p class="info-rad">Driftkoden ligger {esc(efter)} '
                          f'commitar efter: <em>{esc(drift.get("amne") or "")}</em>. '
                          'Tryck Hämta driftkod under Åtgärder.</p>')

    olasbara = drift.get("olasbara")
    if olasbara:
        driftrad_kod += (
            f'<p class="varning">Kunde inte JÄMFÖRA: '
            f'<code>{esc(olasbara)}</code>. Filerna är rotägda och '
            'oläsbara för samlaren, så vi vet inte om de är i fas. Installera '
            'dem med <code>sudo install -m 644</code> i stället för '
            '<code>cp</code> - enhetsfiler bär inga hemligheter.</p>')

    outrullade = drift.get("outrullade")
    if outrullade:
        driftrad_kod += (
            f'<p class="varning">Rotägda kopior som INTE matchar utcheckningen: '
            f'<code>{esc(outrullade)}</code>. Servern kör alltså annan '
            'driftkod än repot visar. Tryck Rulla ut drift/ under Åtgärder.</p>')

    trasiga = lage.get("begaran_trasiga")
    trasigrad = (f'<p class="varning">Knapparna fungerar inte: '
                 f'{esc(trasiga)} är inte aktiv. '
                 f'Kör <code>sudo systemctl reset-failed {esc(trasiga)}</code> '
                 f'och starta om den.</p>') if trasiga else ""

    lankrader = "".join(
        f'<li><a href="{esc(u)}">{esc(n)}</a></li>' for n, u in LANKAR)

    # Inloggningslänkarna till staging. ENGÅNGSBRICKOR, så åldern står
    # bredvid dem - två länkar utan ålder är samma frusna fil som las_lage()
    # vägrar visa. Har jobbet aldrig körts säger rutan var knappen finns i
    # stället för att stå tom.
    inlogg = inloggningslankar()
    if inlogg:
        inloggposter = "".join(
            f'<li><a href="{esc(p.get("url"))}">{esc(p.get("roll"))}</a>'
            f' <span class="hjalp">{esc(p.get("epost"))}</span></li>'
            for p in inlogg["lankar"] if isinstance(p, dict))
        alder = _alder(inlogg.get("skapad"))
        # En bränd länk ser likadan ut som en färsk. Säg det rakt ut, och
        # säg det hårdare när de hunnit bli gamla.
        klass = "varning" if alder is not None and alder > 43200 else "hjalp"
        inloggrader = (
            f'<ul class="lankar">{inloggposter}</ul>'
            f'<p class="{klass}">Skapade {esc(_alderstext(alder))}, giltiga i '
            f'{esc(inlogg.get("giltiga_timmar", "?"))} timmar. Varje länk går '
            'att använda EN gång - tryck på knappen igen för nya.</p>')
    else:
        inloggrader = ('<p class="hjalp">Inga skapade än. Tryck '
                       f'<em>{esc(OPERATIONER["inloggningslankar"])}</em> '
                       'under Åtgärder.</p>')

    ures = upp.get("resultat")
    ukl = "ok" if ures == "success" else "fel"
    # "kör just nu" är ett svar, inte en lucka. Utan det här sa sidan okänt
    # varje gång samlaren råkade prova mitt i en körning.
    if upp.get("aktiv") in ("active", "activating"):
        nar = "kör just nu"
    else:
        nar = f"senast {_tid(upp.get('avslutad'))}"

    # 1 svar på det man just gjorde, 2 handling blockerad, 3 kör okänd kod,
    # 4 läget osäkert, 5 något att göra, 6 allt är bra.
    lagg(1, beskedrad)
    lagg(2, trasigrad)
    lagg(3, driftrad_kod)
    lagg(4, varning)
    lagg(4, driftrad_okand)
    lagg(5, driftrad_efter)
    lagg(5, diff if "info-rad" in diff else "")
    lagg(5, nytt if "info-rad" in nytt else "")
    lagg(6, diff if "info-rad" not in diff else "")
    lagg(6, nytt if "info-rad" not in nytt else "")
    radblock = "\n".join(h for _, h in sorted(rader, key=lambda r: r[0]))
    maldata = {sektion: lage.get(sektion) or {}
               for sektion in ("tjanstemal", "tjanstemal_produktion")}
    malresultat = {r["operation"]: r for data in maldata.values()
                   if (r := data.get("resultat")) and r.get("operation") in MALOPERATIONER}
    inaktiva = kvar | {
        op for op in MALOPERATIONER if f"svky-begaran-{op}.path" in (trasiga or "")
    }

    return f"""<div class="sidgrid">
{radblock}
{_kort("Staging", stag)}
{_kort("Produktion", prod)}
{_driftkort(drift)}
{"".join(_tjanstemal(sektion, data, inaktiva, fel) for sektion, data in maldata.items())}
{knappar}
<div class="sidopanel">
<section class="kort automatik">
  <h2>Automatik</h2>
  <p>Staginguppdateraren: <span class="pill {ukl}">{_sv(ures)}</span>
     {nar}, timern: {_sv(upp.get('timer'))}</p>
  {f'<p class="varning">{esc(stagingbesked)}</p>' if stagingbesked else ''}
  <p>Uppetidssonden: {_sv(lage.get('uppetidssond'))}</p>
  {ci_rad}
</section>
<section class="kort">
  <h2>Miljöerna</h2>
  <ul class="lankar">{lankrader}</ul>
</section>
<section class="kort">
  <h2>Logga in i staging</h2>
  {inloggrader}
</section>
</div>
</div>
<p class="hamtad">Läget hämtat {_tid(lage.get('hamtad'))}.</p>
<span id="tillstand" hidden
      data-vantande="{' '.join(sorted(kvar))}"
      data-korande="{' '.join(sorted(igang))}"
      data-steg="{esc(stegtext)}"
      data-stoppade="{' '.join(stoppade)}"
      data-aktiv="{esc(upp.get('aktiv') or '')}"
      data-stagingbesked="{esc(stagingbesked)}"
      data-staging="{esc((stag.get("image") or "").split("@")[-1] if isinstance(stag.get("image"), str) else "")}"
      data-prod="{esc((prod.get("image") or "").split("@")[-1] if isinstance(prod.get("image"), str) else "")}"
      data-efter="{esc(drift.get("efter") or "")}"
      data-malresultat="{esc(json.dumps(malresultat))}"
      data-outrullade="{esc(drift.get("outrullade") or "")}"></span>"""


# RÅ sträng. Utan r-prefixet äter Python JS:ens escapesekvenser: \n blev en
# RIKTIG radbrytning mitt i en JS-sträng, hela skriptet föll på "Invalid or
# unexpected token", och sidan slutade uppdatera sig utan att något syntes.
# Ingen av mina Python-escapes behövs här - det är HTML, CSS och JS.
SKAL = r"""<!doctype html>
<html lang="sv"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>svky.se drift</title>
<style>
 *, *::before, *::after { box-sizing: border-box; }
 body { font-family: system-ui, sans-serif; margin: 0 auto; padding: 1.5rem;
        max-width: 84rem;
        background: #f6f6f8; color: #16161a; line-height: 1.5; }
 h1 { font-size: 1.3rem; margin: 0 0 .3rem; }
 /* ETT rutnät för hela sidan, inte ett per rad. Meddelanden, kort och
    åtgärder delade förut inte kolumnkanter, och sidan såg ut som tre
    olika block ovanpå varandra i stället för en sammanhållen yta. */
 .sidgrid { display: grid; gap: 1rem; grid-template-columns: 1fr; }
 /* Rutnätets gap sätter avståndet. Styckets egen marginal låg ovanpå det
    och gav dubbelt så stort glapp mellan meddelanderaderna som mellan
    korten. */
 .sidgrid > p { margin: 0; }
 @media (min-width: 900px) {
   .sidgrid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
   /* Meddelanderaderna spänner hela bredden, åtgärderna två av tre
      kolumner - då hamnar deras högerkant på samma linje som
      Produktionskortets, och sidopanelen under Driftytan. */
   .sidgrid > .varning, .sidgrid > .ok-rad, .sidgrid > .info-rad,
   .sidgrid > .forlopp, .sidgrid > p { grid-column: 1 / -1; }
   .atgarder { grid-column: span 2; }
 }
 /* Miljöerna sträcks till samma botten som Åtgärder - annars slutar
    kolumnerna på olika höjd och rektangeln får ett hack. */
 .sidopanel { display: grid; gap: 1rem; grid-template-rows: auto 1fr; }
 .kort { background: #fff; border-radius: 10px; padding: 1rem 1.2rem;
         box-shadow: 0 1px 3px rgba(0,0,0,.08); }
 .kort h2 { font-size: 1rem; margin: 0 0 .6rem; display: flex; gap: .6rem;
            align-items: center; }
 .tjanstemal { grid-column: 1 / -1; overflow-wrap: anywhere; }
 #tjanstemal-produktion { border-left: 4px solid #8c2b2b; }
 #tjanstemal-produktion button { background: #8c2b2b; }
 .mallista { list-style: none; padding: 0; margin: 0; display: grid; gap: .75rem; }
 .mallista > li { border-top: 1px solid #e4e4e8; padding-top: .75rem; }
 .mallista h3, .mallista h4, .mallista p { margin: 0 0 .35rem; }
 .mallista h3, .mallista h4 { font-size: .95rem; }
 .mallista details { margin-bottom: .5rem; }
 .mallista summary { cursor: pointer; }
 .maldigestar { display: grid; grid-template-columns: minmax(0, 1fr);
                gap: .15rem 1rem; margin: .6rem 0; }
 .maldigestar dt { font-weight: 600; }
 .maldigestar dd { margin: 0 0 .35rem; min-width: 0; }
 .maldigestar code { overflow-wrap: anywhere; }
 @media (min-width: 700px) {
   .maldigestar { grid-template-columns: max-content minmax(0, 1fr); }
   .maldigestar dd { margin: 0; }
 }
 .mallista button { min-height: 44px; }
 .malbekraftelse { flex-basis: 100%; min-height: 44px; }
 .automatik { padding: .7rem 1rem; box-shadow: none; }
 .automatik h2 { font-size: .9rem; margin-bottom: .3rem; }
 .automatik p { font-size: .82rem; margin: .2rem 0; }
 dl { display: grid; grid-template-columns: auto 1fr; gap: .3rem .8rem; margin: 0; }
 dt { color: #6b6b75; font-size: .8rem; }
 dd { margin: 0; }
 code { font-size: .82rem; word-break: break-all; }
 .pill { font-size: .72rem; padding: 2px 8px; border-radius: 999px;
         text-transform: uppercase; letter-spacing: .04em; }
 .pill.ok { background: #d8f5d8; color: #1a5c1a; }
 .pill.fel { background: #fbdcdc; color: #7a1c1c; }
 /* Mörkare än #9a9aa5: den grå texten låg på pillerns rosa
    bakgrund och nådde inte 4.5:1. */
 .saknas { color: #6b6b75; font-style: italic; }
 .pill .saknas { color: #7a1c1c; }
 .varning { background: #fff6e0; border-left: 4px solid #e0a020;
            padding: .7rem 1rem; border-radius: 6px; }
 .ok-rad, .info-rad { padding: .7rem 1rem; border-radius: 6px; }
 .ok-rad { background: #eaf7ea; border-left: 4px solid #4a9a4a; }
 .info-rad { background: #eaf0fb; border-left: 4px solid #4a72c8; }
 form { margin: 0 0 1rem; display: flex; flex-wrap: wrap; align-items: center; gap: .7rem; }
 form:last-child { margin-bottom: 0; }
 button { font: inherit; padding: .5rem 1rem; border-radius: 7px; border: 0;
          background: #24406e; color: #fff; cursor: pointer; }
 button[disabled] { opacity: .6; cursor: progress; }
 button.arbetar::before { content: ''; display: inline-block; width: .8em;
   height: .8em; margin-right: .5em; vertical-align: -.05em;
   border: 2px solid rgba(255,255,255,.35); border-top-color: #fff;
   border-radius: 50%; animation: snurr .7s linear infinite; }
 @keyframes snurr { to { transform: rotate(360deg); } }
 @media (prefers-reduced-motion: reduce) {
   button.arbetar::before { animation: none; }
 }
 /* Ett pågående jobb ska SYNAS. En grå rad längst upp läser man förbi, och
    då ser ett klick ut som att inget hände. */
 .status.arbetar { color: #24406e; background: #eaf0fb; font-weight: 600;
                   border-left: 4px solid #4a72c8; padding: .4rem .7rem;
                   border-radius: 6px; }
 .status.arbetar::before { content: ''; display: inline-block; width: .75em;
   height: .75em; margin-right: .5em; border: 2px solid rgba(36,64,110,.3);
   border-top-color: #24406e; border-radius: 50%;
   animation: snurr .7s linear infinite; }
 .status.klart { background: #eaf7ea; font-weight: 600; padding: .4rem .7rem;
                 border-left: 4px solid #4a9a4a; border-radius: 6px; }
 .status.tappad { background: #fbdcdc; font-weight: 600; padding: .4rem .7rem;
                  border-left: 4px solid #8c2b2b; border-radius: 6px; }
 @media (prefers-reduced-motion: reduce) {
   .status.arbetar::before { animation: none; }
 }
 .status.klart { color: #1a5c1a; }
 ul.lankar { margin: 0; padding-left: 1.1rem; }
 ul.lankar li { margin: .25rem 0; }
 form.farlig button { background: #8c2b2b; }
 form.kopiera button { background: #4a5568; }
 form.farlig { border-top: 1px solid #eee; padding-top: 1rem; }
 /* Förloppet: en lista, ingen balk. Se _forloppslista. */
 .forlopp { background: #fff; border-radius: 10px; padding: .8rem 1.1rem;
            box-shadow: 0 1px 3px rgba(0,0,0,.08); }
 .stegrubrik { margin: 0 0 .5rem; font-size: .85rem; font-weight: 600;
               color: #24406e; }
 .steglista { list-style: none; margin: 0; padding: 0; display: grid;
              gap: .2rem; font-size: .85rem; }
 .steg-klar { color: #1a5c1a; }
 .steg-pagaende { color: #24406e; font-weight: 600; }
 .steg-kvar { color: #9a9aa5; }
 .stegfel { margin: .6rem 0 0; padding: .5rem .7rem; border-radius: 6px;
            background: #fbdcdc; color: #7a1c1c; font-size: .85rem; }
 .hjalp { font-size: .8rem; color: #6b6b75; flex: 1 1 16rem; min-width: 12rem; }
 .atgarder form { margin-bottom: .6rem; }
 /* Lika breda knappar så villkorstexterna börjar på samma plats. Den
    farliga knappen hålls utanför - den ska inte linjera in i ledet. */
 @media (min-width: 700px) {
   .atgarder form:not(.farlig) button { min-width: 15.5rem; }
 }
 label { font-size: .9rem; display: flex; gap: .4rem; align-items: center; }
 form.farlig label { flex-basis: 100%; }
 .hamtad, .status { color: #6b6b75; font-size: .8rem; }
 .hamtad { margin-top: 1rem; }
 .status.tappad { color: #8c2b2b; }
 #innehall.gammalt { opacity: .55; transition: opacity .2s; }
</style></head><body>
<h1>svky.se drift</h1>
<p class="status" id="status" aria-live="polite">Läget uppdateras automatiskt.</p>
<div id="innehall">__INNEHALL__</div>
<script>
// Fragmentet renderas av SERVERN. Ett JS som byggde sidan själv hade
// behövt samma regler för okänt och degradering en gång till, och två
// uppsättningar av den logiken glider isär - just i de lägen som är svåra.
const innehall = document.getElementById('innehall');
const status = document.getElementById('status');
let missar = 0;
let jobb = null;      // {fore: {...}, operation} medan ett jobb följs
let snabbTill = 0;    // tidpunkt då den täta pollningen slutar

function tillstand() {
  const el = document.getElementById('tillstand');
  return el ? el.dataset
            : {vantande: '', korande: '', steg: '', stoppade: '',
               aktiv: '', staging: ''};
}

function sattStatus(text, klass) {
  status.textContent = text;
  status.className = 'status' + (klass ? ' ' + klass : '');
}

// Jobbet kan vara klart innan första pollningen hinner se det. Utan den här
// bokföringen ser ett lyckat klick likadant ut som ett som inte gick fram,
// och en knapp som inte svarar trycker man igen.
function knappFor(operation) {
  const forms = document.querySelectorAll('form[action="/begar/' + operation + '"]');
  const form = [...forms].find(f => (f.elements.mal_id?.value || '') === (jobb?.malId || ''));
  return form ? form.querySelector('button') : null;
}

// Måste köras efter VARJE fragmentbyte. innerHTML river knappen och bygger
// en ny, så en sparad elementreferens pekar på något som inte längre finns i
// dokumentet - spinnern satt då på ett borttaget element och syntes aldrig.
function applicera() {
  // Formulären får svensk återkoppling även efter att ett nytt fragment har ersatt dem.
  innehall.querySelectorAll('form[action^="/begar/"]').forEach(f => f.noValidate = true);
  if (!jobb) return;
  const knapp = knappFor(jobb.operation);
  if (knapp) { knapp.disabled = true; knapp.classList.add('arbetar'); }
}

function slutaArbeta() {
  if (jobb) {
    const knapp = knappFor(jobb.operation);
    if (knapp) { knapp.disabled = false; knapp.classList.remove('arbetar'); }
  }
  jobb = null;
  snabbTill = 0;
}

function jobbetKor(t) {
  // Körmarkören först: den är den enda signalen som täcker alla fyra
  // operationerna. data-aktiv mäter BARA staginguppdateraren, och sa
  // därför nej för en promotering som pågick för fullt - varpå sidan
  // avkunnade "produktionens version är oförändrad" efter en sekund.
  const namn = (jobb || {}).operation;
  if (namn && (t.korande || '').split(' ').includes(namn)) return true;
  if ((t.vantande || '').split(' ').includes(namn)) return true;
  return jobb && jobb.operation === 'uppdatera'
         && ['active', 'activating'].includes(t.aktiv);
}

function foljUppJobb() {
  if (!jobb) return;
  const t = tillstand();
  // Ett jobb som RAPPORTERAT fel ska inte få beskedet för ett genomfört.
  // "Produktionens version är oförändrad, läs journalen" var tekniskt sant
  // och ändå fel svar: orsaken står nu på sidan, ett stycke ned.
  if ((t.stoppade || '').split(' ').includes(jobb.operation)) {
    sattStatus('Jobbet stoppades. Orsaken står nedan.', 'tappad');
    slutaArbeta();
    return;
  }
  if (jobbetKor(t)) {
    // Sekunderna är svaret på "hänger den?". En promotering tar minuter,
    // och en statusrad som säger samma sak hela tiden ser stillastående ut.
    const s = Math.round((Date.now() - jobb.start) / 1000);
    // Steget om jobbet rapporterar ett. "Jobbet kör… (90 s)" säger inte om
    // det är backupen som tar tid eller hälsokontrollen som aldrig svarar.
    const steg = t.steg ? ': ' + t.steg : '';
    sattStatus('Jobbet kör' + steg + '… (' + s + ' s)', 'arbetar');
    return;
  }

  // Varje operation följer SIN egen storhet. Att alltid jämföra stagings
  // digest gav 'ingen ny version' även när Hämta driftkod just hämtat fyra
  // commitar - ett besked som säger fel sak med självförtroende är sämre än
  // inget besked.
  const f = jobb.fore;
  if (jobb.malId) {
    const r = JSON.parse(t.malresultat || '{}')[jobb.operation];
    const fore = JSON.parse(f.malresultat || '{}')[jobb.operation];
    if (!r || r.tid === fore?.tid || (r.id && r.id !== jobb.malId)) return;
    const prefix = jobb.operation.endsWith('-produktion') ? 'Produktion. ' : '';
    sattStatus(prefix + r.besked, r.fel ? 'tappad' : 'klart');
  } else if (jobb.operation === 'uppdatera') {
    if (t.stagingbesked) {
      sattStatus(t.stagingbesked, 'tappad');
    } else sattStatus(t.staging && t.staging !== f.staging
      ? 'Klart. Staging bytte till ' + t.staging.slice(0, 19) + '…'
      : 'Klart. Ingen ny version - staging kör redan senaste bygget.', 'klart');
  } else if (jobb.operation === 'promotera') {
    sattStatus(t.prod && t.prod !== f.prod
      ? 'Klart. Produktionen kör nu ' + t.prod.slice(0, 19) + '…'
      : 'Klart, men produktionens version är oförändrad. Läs journalen.', 'klart');
  } else if (jobb.operation === 'hamta-driftkod') {
    sattStatus(t.efter !== f.efter
      ? 'Klart. Driftkoden hämtad. Tryck Rulla ut drift/ för att aktivera den.'
      : 'Klart. Ingen ny driftkod att hämta.', 'klart');
  } else if (jobb.operation === 'rulla-ut') {
    sattStatus(!t.outrullade
      ? 'Klart. Alla kopior matchar utcheckningen.'
      : 'Klart, men något matchar fortfarande inte: ' + t.outrullade, 'klart');
  } else {
    sattStatus('Klart.', 'klart');
  }
  slutaArbeta();
}

const svenskLokaltid = new Intl.DateTimeFormat('sv-SE', {
  timeZone: 'Europe/Stockholm', year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
});

function formateraTid(datum) {
  return svenskLokaltid.format(datum) + ' svensk tid';
}

async function hamta(besked) {
  try {
    const svar = await fetch('/fragment' + (besked ? '?besked=' + encodeURIComponent(besked) : ''),
                             {cache: 'no-store'});
    if (!svar.ok) throw new Error('http ' + svar.status);
    innehall.innerHTML = await svar.text();
    innehall.classList.remove('gammalt');
    missar = 0;
    applicera();
    if (jobb) foljUppJobb();
    else sattStatus('Uppdaterad ' + formateraTid(new Date()) + '.');
  } catch (e) {
    missar++;
    innehall.classList.add('gammalt');
    // Ett avbrott MEDAN ett jobb kör är oftast inte ett fel: Rulla ut drift/
    // startar om den här tjänsten, alltså den som ska rapportera. Att kalla
    // det brutet skrämmer i onödan och döljer att jobbet gör sitt.
    if (jobb) {
      sattStatus('Jobbet kör… (servern svarar inte just nu, försök ' +
                 missar + ' - den startar troligen om)', 'arbetar');
    } else {
      // Att sidan står kvar oförändrad ska SYNAS. Tyst gammal data är samma
      // fel som en tom panel: den ser ut som ett svar.
      sattStatus('Kontakten med servern bruten (' + missar +
                 ' försök). Det du ser nedan är gammalt.', 'tappad');
    }
  }
}

applicera();

document.addEventListener('submit', async (e) => {
  const form = e.target.closest('form[action^="/begar/"]');
  if (!form) return;
  e.preventDefault();

  const operation = form.action.split('/begar/')[1];
  const ruta = form.querySelector('input[type=checkbox][required]');
  if (ruta && !ruta.checked) {
    sattStatus(operation === 'godkann-mal-produktion'
      ? 'Kryssa i rutan för att godkänna målet i produktion.'
      : 'Kryssa i rutan först - den här knappen byter version i produktionen.', 'tappad');
    ruta.focus();
    return;
  }
  // Knappen är upptagen tills JOBBET är klart, inte tills POST:en svarat.
  // Ett jobb som tar tio sekunder ska inte se avslutat ut efter tio
  // millisekunder - då trycker man igen.
  const t0 = tillstand();
  const data = new URLSearchParams(new FormData(form));
  jobb = {fore: t0, malId: data.get('mal_id'), operation, start: Date.now()};
  applicera();
  sattStatus('Begäran skickad…', 'arbetar');

  try {
    // URLSearchParams, inte FormData. FormData skickar multipart, och
    // servern läser urlencoded - promoteringens bekräftelseruta försvann
    // då på vägen och begäran avvisades med 400. Utan JS kodar webbläsaren
    // rätt av sig själv, så felet fanns BARA i den här vägen.
    const svar = await fetch(form.action, {
      method: 'POST',
      headers: {'X-Fragment': '1'},
      body: data,
    });
    if (!svar.ok) {
      // Servern skickar tillbaka fragmentet MED sin egen förklaring.
      // Att ersätta den med "Begäran avvisades" hade dolt orsaken.
      slutaArbeta();
      innehall.innerHTML = await svar.text();
      applicera();
      const rad = innehall.querySelector('#besked');
      sattStatus(rad ? rad.textContent.trim() : 'Begäran avvisades.', 'tappad');
      return;
    }
    // Polla tätt en stund. Ett jobb som tar en sekund ska inte behöva
    // vänta tio på att synas.
    snabbTill = Date.now() + 120000;
    await hamta('');
  } catch (e) {
    slutaArbeta();
    sattStatus('Kunde inte skicka begäran: ' + e.message, 'tappad');
  }
});

// Sista utvägen: en knapp får inte sitta upptagen för alltid om jobbet
// aldrig rapporterar sig klart. Två minuter är samma gräns som den täta
// pollningen.
setInterval(() => {
  if (!jobb || !snabbTill || Date.now() <= snabbTill) return;
  // Kör jobbet bevisligen fortfarande får vakten inte slå till. Den gamla
  // gränsen på två minuter var kortare än promoteringens tio, så vakten
  // gav upp mitt i ett fungerande jobb och sidan tystnade.
  if (jobbetKor(tillstand())) { snabbTill = Date.now() + 120000; return; }
  sattStatus('Jobbet svarar inte. Kolla journalen på servern.', 'tappad');
  slutaArbeta();
}, 2000);

// Felsökningsdata. Samlar RÅDATA plus det sidan faktiskt visar - båda
// behövs: rådatan säger vad servern tyckte, meddelandena vad användaren såg,
// och det är skillnaden mellan dem som brukar vara felet.
document.addEventListener('click', async (e) => {
  if (e.target.id !== 'kopiera') return;
  const knapp = e.target;
  const original = knapp.textContent;
  knapp.disabled = true;
  try {
    let rad = '(kunde inte hämtas)';
    try {
      const svar = await fetch('/lage.json', {cache: 'no-store'});
      rad = JSON.stringify(await svar.json(), null, 2);
    } catch (e2) { rad = '(kunde inte hämtas: ' + e2.message + ')'; }

    const synliga = [...innehall.querySelectorAll('.varning, .info-rad, .ok-rad')]
      .map(el => '- ' + el.textContent.trim().replace(/\s+/g, ' '));

    // Förloppet hörde inte med förut, och det var just det man ville visa
    // när ett jobb stannat: WEBBSIDAN sa var det tog stopp, men den
    // kopierade texten sa bara att versionen var oförändrad.
    let steg = '(inget jobb rapporterar steg)';
    let forloppsfel = '';
    try {
      const svar = await fetch('/steg.json', {cache: 'no-store'});
      const rader = await svar.json();
      const namn = Object.keys(rader);
      if (namn.length) {
        steg = namn.map(function (n) {
          const r = rader[n];
          const lista = (r.alla || []).map(function (s) {
            if ((r.klara || []).indexOf(s) >= 0) return '  [x] ' + s;
            if (s === r.pagaende) return '  [>] ' + s;
            return '  [ ] ' + s;
          }).join('\n');
          const tid = /(?:Z|[+-]\d{2}:\d{2})$/.test(r.uppdaterad)
            ? Date.parse(r.uppdaterad) : NaN;
          const uppdaterad = Number.isFinite(tid) ? formateraTid(tid) : r.uppdaterad;
          return n + ' (' + (r.klara || []).length + ' av ' + (r.alla || []).length +
                 ', utfall ' + r.utfall + ', uppdaterad ' + uppdaterad + ')\n' + lista +
                 (r.fel ? '\n  FEL: ' + r.fel : '');
        }).join('\n\n');
      }
    } catch (e4) { forloppsfel = ' (kunde inte hämtas: ' + e4.message + ')'; }

    const t = tillstand();
    const text =
      'svky.se driftyta, felsökningsdata\n' +
      'Kopierad: ' + formateraTid(new Date()) + '\n' +
      'Statusrad: ' + status.textContent.trim() + '\n' +
      'Väntar: ' + (t.vantande || '(inget)') +
      ' | Kör: ' + (t.korande || '(inget)') +
      ' | Stoppade: ' + (t.stoppade || '(inga)') + '\n\n' +
      'MEDDELANDEN PÅ SIDAN\n' +
      (synliga.length ? synliga.join('\n') : '(inga)') + '\n\n' +
      'JOBBENS FÖRLOPP' + forloppsfel + '\n' + steg + '\n\n' +
      'RÅTT LÄGE\n' + rad + '\n';

    try {
      await navigator.clipboard.writeText(text);
      knapp.textContent = 'Kopierat';
    } catch (e3) {
      // clipboard kräver säkert ursprung och kan nekas. Att tiga då vore
      // värre än att visa texten - användaren kan alltid markera själv.
      knapp.textContent = 'Kunde inte kopiera, visar texten';
      const ruta = document.createElement('textarea');
      ruta.value = text;
      ruta.rows = 12;
      ruta.style.cssText = 'width:100%;margin-top:.7rem;font-family:monospace;font-size:.75rem;';
      knapp.closest('form').appendChild(ruta);
      ruta.select();
    }
  } finally {
    knapp.disabled = false;
    setTimeout(() => { knapp.textContent = original; }, 4000);
  }
});

setInterval(() => hamta(), 10000);
setInterval(() => { if (Date.now() < snabbTill) hamta(); }, 1000);
</script>
</body></html>"""


def sida(besked: str = "", beskedklass: str = "") -> str:
    """Hela sidan. Fragmentet bakas in så första laddningen visar läget
    direkt, utan att vänta på ett andra anrop."""
    return SKAL.replace("__INNEHALL__", fragment(besked, beskedklass))


class Handler(BaseHTTPRequestHandler):
    def _svara(self, kropp: bytes, typ: str, kod: int = 200) -> None:
        self.send_response(kod)
        self.send_header("Content-Type", typ)
        self.send_header("Content-Length", str(len(kropp)))
        self.end_headers()
        self.wfile.write(kropp)

    def _nodsida(self, e: Exception) -> None:
        """Sista utvägen. En sida som dör med tom anslutning ser ut som ett
        nätfel, och då felsöker man fel sak - vilket är hela poängen med att
        den här ytan finns."""
        import traceback

        kropp = (
            "<!doctype html><meta charset=utf-8><title>svky.se drift</title>"
            "<body style='font-family:system-ui;padding:1.5rem'>"
            "<h1>Driftytan kunde inte rendera läget</h1>"
            "<p>Sidan lever, men något i lägesfilen gick inte att visa. "
            "Rådata finns på <a href='/lage.json'>/lage.json</a>.</p>"
            f"<pre style='white-space:pre-wrap;font-size:.8rem'>"
            f"{html.escape(traceback.format_exc())}</pre>"
        ).encode()
        self._svara(kropp, "text/html; charset=utf-8", 500)

    def _sida(self, besked: str = "", klass: str = "", kod: int = 200) -> None:
        """Hela sidan, eller bara fragmentet om anroparen är vårt eget JS.

        Skälet: servern VET varför en begäran avvisades - att en enhet
        fallerat, att en markör redan ligger - och JS slängde det svaret och
        skrev "Begäran avvisades". Ett besked som inte säger vad som är fel
        skickar felsökningen till fel ställe.
        """
        if self.headers.get("X-Fragment"):
            self._svara(fragment(besked, klass).encode(),
                        "text/html; charset=utf-8", kod)
        else:
            self._svara(sida(besked, klass).encode(), "text/html; charset=utf-8", kod)

    def do_GET(self):  # noqa: N802
        # GET ändrar ALDRIG något. Samma skäl som e-postlänkarnas
        # skannerskydd: en förhämtning, en historikpost eller en länk någon
        # klistrar in får inte kunna starta ett jobb i produktionen.
        vag, _, fraga = self.path.partition("?")
        vag = vag.rstrip("/")
        if vag == "/halsa":
            self._svara(b'{"ok":true}', "application/json")
        elif vag == "":
            try:
                self._sida()
            except Exception as e:  # noqa: BLE001 - sista utvägen, se _nodsida
                self._nodsida(e)
        elif vag == "/lage.json":
            # Rådata till kopieringsknappen. Innehåller digests, commitar och
            # enhetslägen - inga hemligheter. Samma fil ytan redan renderar,
            # så knappen kan inte visa något användaren inte redan ser.
            try:
                self._svara(LAGESFIL.read_bytes(), "application/json")
            except OSError as e:
                self._svara(json.dumps({"fel": str(e)}).encode(),
                            "application/json", 503)
        elif vag == "/steg.json":
            # Jobbens förlopp, samlat. Kopieringsknappen behöver det: sidan
            # kunde visa var ett jobb stannade, men den kopierade texten
            # sa bara att versionen var oförändrad - och det var texten som
            # skickades vidare när något skulle felsökas.
            rader = {}
            for operation in sorted(OPERATIONER):
                rad = forlopp(operation)
                if rad:
                    rader[operation] = rad
            self._svara(json.dumps(rader, ensure_ascii=False).encode(),
                        "application/json")
        elif vag == "/fragment":
            besked = (parse_qs(fraga).get("besked") or [""])[0]
            try:
                self._svara(fragment(besked, "varning" if besked else "").encode(),
                            "text/html; charset=utf-8")
            except Exception as e:  # noqa: BLE001
                self._nodsida(e)
        else:
            self.send_error(404)

    def do_POST(self):  # noqa: N802
        vag = self.path.rstrip("/")
        if not vag.startswith("/begar/"):
            self.send_error(404)
            return
        operation = vag[len("/begar/"):]

        try:
            langd = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            langd = -1
        if not 0 <= langd <= 4096:
            self._sida("Begäran har fel storlek.", "varning", 400)
            return
        kropp = self.rfile.read(langd).decode("utf-8", "replace")
        falt = parse_qs(kropp, keep_blank_values=True)

        if operation in MALOPERATIONER:
            origin = self.headers.get("Origin")
            host = self.headers.get("Host")
            if self.headers.get("Sec-Fetch-Site") == "cross-site" or (
                origin and origin not in (f"https://{host}", f"http://{host}")
            ):
                self._sida("Öppna driftytan för att begära åtgärden.", "varning", 403)
                return
            fel, kod = _begar_mal(operation, falt)
            if fel:
                self._sida(fel, "varning", kod)
                return
        elif operation not in OPERATIONER:
            self._sida("Okänd åtgärd.", "varning", 404)
            return
        elif operation == "promotera" and falt.get("bekrafta") != ["ja"]:
            self._sida("Kryssa i rutan för att befordra till produktionen.",
                       "varning", 400)
            return
        else:
            fel = begar(operation)
            if fel:
                self._sida(fel, "varning", 409)
                return

        # 303 så en omladdning inte skickar begäran igen.
        self.send_response(303)
        ankare = _malsektion(operation).replace("_", "-")
        self.send_header("Location", f"/#{ankare}" if operation in MALOPERATIONER else "/")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        """Tyst. Journalen ska bära driftrader, inte en accesslogg."""


if __name__ == "__main__":
    # Loopback. Vägen in är tailscale serve, precis som för staging och
    # Mailpit - en öppen port hade varit en väg förbi den gränsen.
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"driftytan lyssnar på 127.0.0.1:{PORT}", file=sys.stderr, flush=True)
    srv.serve_forever()
