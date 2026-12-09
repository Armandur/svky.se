"""Swish-betallänkar: QR-strängen och applänken.

Modulen bygger BARA de två strängarna. Ritningen ligger i app/qr.py, och
inget här rör Swish Handel-API, certifikat eller betalningsuppföljning - vi
skickar aldrig något till mpc.getswish.net.

Formaten kommer från Swish "Guide Swish QR code design specification" v1.7.2
avsnitt 6.1, och från den implementation som är i drift i slöjda.de. Se
docs/swish-qr.md, som är den kanoniska specen och rättar två fel i det
ursprungliga underlaget.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from urllib.parse import quote, quote_plus, urlencode

# Vad betalaren får ändra i appen efter skanning. Bit satt betyder REDIGERBAR,
# alltså tvärtom mot vad namnet "lock" antyder. Utelämnad mask tolkas som 0,
# vilket låser allt.
#
# Masken låser INTE mottagaren när något annat fält är fritt. Mätt på telefon
# 2026-09-08: en skannad kod med mask 2 låter betalaren byta nummer, precis
# som applänken. Bara mask 0 håller numret.
REDIGERBAR_MOTTAGARE = 1
REDIGERBART_BELOPP = 2
REDIGERBART_MEDDELANDE = 4

# Swish-appen visar och sparar bara 50 tecken, medan schemat för QR-API:t
# anger 70. Den snävare gränsen är den som gäller för det användaren ser.
MAX_MEDDELANDE = 50


class Swishfel(ValueError):
    """Indata som inte går att koda."""


@dataclass(frozen=True)
class Swishbetalning:
    """En betalning som ska bli en kod och en länk.

    `belopp` är kronor som sträng eller None. None betyder att betalaren
    fyller i själv, och då MÅSTE beloppet vara redigerbart - en låst tom
    summa går inte att betala.
    """

    mottagare: str
    belopp: str | None = None
    meddelande: str | None = None
    redigerbar_mottagare: bool = False
    redigerbart_belopp: bool = False
    redigerbart_meddelande: bool = False
    tillat_90_nummer: bool = field(default=False, kw_only=True)

    def normaliserad(self) -> Swishbetalning:
        """Samma betalning med fälten på sin lagringsform.

        "070-123 45 67" och "0701234567" är samma nummer, "100" och "100,00"
        samma belopp - men bara den ena formen går att jämföra mot en tryckt
        lapp. Anropas före den sparas, aldrig i kodningen: qr_strang() och
        applank() normaliserar redan var för sig.
        """
        return replace(
            self,
            mottagare=rensa_mottagare(self.mottagare, tillat_90_nummer=self.tillat_90_nummer),
            belopp=_kronor(self.belopp) or None,
            meddelande=_meddelande(self.meddelande) or None,
        )

    def mask(self) -> int:
        return (
            (REDIGERBAR_MOTTAGARE if self.redigerbar_mottagare else 0)
            + (REDIGERBART_BELOPP if self.redigerbart_belopp else 0)
            + (REDIGERBART_MEDDELANDE if self.redigerbart_meddelande else 0)
        )


def rensa_mottagare(varde: str, *, tillat_90_nummer: bool = False) -> str:
    siffror = "".join(t for t in (varde or "") if t.isdigit())
    if len(siffror) == 10:
        return siffror
    if tillat_90_nummer:
        if (
            len(siffror) == 7
            and siffror.isascii()
            and siffror.startswith("90")
            and all(t.isdigit() or t.isspace() or t == "-" for t in varde)
        ):
            return siffror
        raise Swishfel("Ange tio siffror eller ett sjusiffrigt nummer som börjar på 90.")
    raise Swishfel("Swish-numret ska vara tio siffror.")


def _kronor(belopp: str | None) -> str:
    """Beloppet på QR-strängens form: två decimaler och decimalkomma.

    Swish vill ha 100,00 och inte 100. Applänken vill däremot ha hela kronor
    utan komma, så de två formaten får inte blandas ihop - se applank().

    Ören går bra, både 149,50 och 149.50. Fler än två decimaler AVVISAS i
    stället för att avrundas: den som skriver 10,999 får annars en tryckt
    kod på 11 kronor utan att veta om det.
    """
    if belopp in (None, ""):
        return ""
    text = str(belopp).strip().replace(",", ".")
    heltal, punkt, decimaler = text.partition(".")
    if punkt and len(decimaler) > 2:
        raise Swishfel("Beloppet kan ha högst två decimaler, alltså ören.")
    try:
        tal = float(text)
    except ValueError:
        raise Swishfel("Beloppet går inte att tolka som ett tal.") from None
    if tal <= 0:
        raise Swishfel("Beloppet måste vara större än noll.")
    if tal >= 1_000_000:
        raise Swishfel("Beloppet är för stort.")
    return f"{tal:.2f}".replace(".", ",")


def formatera_mottagare(varde: str | None) -> str:
    """Numret grupperat för läsning: 1231234567 blir 123 123 45 67.

    Swish egen gruppering, 3-3-2-2, och samma för mobilnummer: 0701234567
    blir 070 123 45 67. Ett format och inte två - den som ska knappa in tio
    siffror behöver dem uppdelade, inte veta vilken sorts nummer det är.

    Bara för visning i samlingar. De sparar mottagare med tio siffror
    utan mellanslag, se rensa_mottagare().

    Något annat än tio siffror lämnas orört i stället för att grupperas fel.
    Allt som skrivs via gränssnittet är normaliserat, men en rad som ändrats
    direkt i databasen ska visas som den står och inte i en gruppering som
    ljuger om innehållet.
    """
    siffror = "".join(t for t in (varde or "") if t.isdigit())
    if len(siffror) != 10 or siffror != (varde or ""):
        return varde or ""
    return f"{siffror[:3]} {siffror[3:6]} {siffror[6:8]} {siffror[8:]}"


def _meddelande(text: str | None) -> str:
    return (text or "").strip()[:MAX_MEDDELANDE]


def _kontrollera(betalning: Swishbetalning, *, tillat_90_nummer: bool = False) -> str:
    """Det som gör en kod obetalbar, fångat före den ritas.

    En tryckt kod går inte att rätta i efterhand, så felen ska mötas i
    beställningen och inte på anslagstavlan.

    Mottagaren prövas FÖRST. Är numret fel är det numret man vill höra om,
    inte beloppet - ett elvasiffrigt nummer och en tom summa gav förut ett
    felmeddelande om beloppet, och den som läste det letade på fel rad.
    """
    mottagare = rensa_mottagare(betalning.mottagare, tillat_90_nummer=tillat_90_nummer)
    if not betalning.belopp and not betalning.redigerbart_belopp:
        raise Swishfel("En kod utan förifyllt belopp måste låta betalaren fylla i det själv.")
    return mottagare


def qr_strang(betalning: Swishbetalning) -> str:
    """Innehållet i QR-koden.

    Formen är C<mottagare>;<belopp>;<meddelande>;<mask>. Tomma fält behålls
    som tom sträng mellan semikolonen, alltså C1231234567;;;6 för en gåva.
    """
    mottagare = _kontrollera(betalning, tillat_90_nummer=betalning.tillat_90_nummer)
    belopp = _kronor(betalning.belopp)
    # Act Svenska kyrkans publicerade 90-nummer använder plus för mellanslag.
    koda = quote_plus if len(mottagare) == 7 else quote
    meddelande = koda(_meddelande(betalning.meddelande), safe="")
    return f"C{mottagare};{belopp};{meddelande};{betalning.mask()}"


def _amt(kronor: str) -> str:
    """Beloppet som Swish egen generator skriver det i URL:en.

    Punkt som decimaltecken, och EFTERFÖLJANDE NOLLOR BORTA. Uppmätt mot
    api.swish.nu 2026-09-10 över fem belopp: 10,00 blir 10, 99,90 blir 99.9
    och 149,55 blir 149,55.

    Att bara stryka ".00" räcker inte - då blir 149,50 kvar som 149.50, vilket
    Swish aldrig skriver. Skillnaden är troligen betydelselös för appen, men
    formatet är odokumenterat och vi vet sedan tidigare att den är kinkig med
    just talformat: strängen "1.0" i stället för talet 1 bröt applänken helt.
    Att avvika från facit utan skäl är en risk vi inte behöver ta.
    """
    text = kronor.replace(",", ".")
    return text.rstrip("0").rstrip(".") if "." in text else text


def url_strang(betalning: Swishbetalning) -> str:
    """Swish eget URL-format för QR-koder som telefonens kamera kan läsa.

    Parametrarnas ordning och ``edit``-värden kommer från Swish egen
    generator. Mottagaren kan inte markeras som redigerbar i formatet.

    ``edit`` tål BARA namnen ``amt`` och ``msg``. Ett okänt namn i listan
    gör att appen öppnas utan att fylla i någonting alls - inte ens de
    fält som stavats rätt. Mätt på telefon 2026-09-11 med ``sw``,
    ``payee`` och ``all``, se mätning 7 i docs/swish-applankens-format.md.
    Felet syns inte i koden: den ritas, den skannas, appen öppnas. Det
    märks först när någon ska betala. Lägg alltså inte till fler namn här.
    """
    mottagare = _kontrollera(betalning, tillat_90_nummer=betalning.tillat_90_nummer)
    ar_90_nummer = len(mottagare) == 7
    parametrar = [("sw", mottagare)]

    belopp = _kronor(betalning.belopp)
    if belopp:
        parametrar.extend((("amt", _amt(belopp)), ("cur", "SEK")))

    meddelande = _meddelande(betalning.meddelande)
    if meddelande:
        parametrar.append(("msg", meddelande))

    redigerbara = []
    if betalning.redigerbart_belopp and (belopp or not ar_90_nummer):
        redigerbara.append("amt")
    if betalning.redigerbart_meddelande:
        redigerbara.append("msg")
    if redigerbara:
        parametrar.append(("edit", ",".join(redigerbara)))

    parametrar.append(("src", "qr"))
    if ar_90_nummer:
        # Swish eget QR-API utelämnar amt från edit vid tomt belopp.
        fraga = urlencode(parametrar, safe=",()", quote_via=quote)
    else:
        fraga = urlencode(parametrar, safe=",")
    return "https://app.swish.nu/1/p/sw/?" + fraga


def applank(betalning: Swishbetalning) -> str:
    """swish://payment?data=<URL-kodad JSON>.

    Formatet är inte dokumenterat av Swish utan härlett ur appen, därav den
    egna funktionen: byts det ut rör ändringen bara den här koden.

    Prövat 2026-09-09 att i stället använda https://app.swish.nu, som är en
    riktig Universal Link för Swish-appen. Appen öppnas, men TOM - nyttolasten
    når den inte. Se docs/swish-applankens-format.md mätning 5. Schemat står
    alltså kvar, och nästa person behöver inte pröva om.

    VARNING: så fort något fält bär editable går MOTTAGAREN att ändra i
    appen, oavsett vad payee säger. Mätt 2026-09-08, och editable: false på
    payee hjälper inte. En applänk med fria fält låter alltså den som
    klickar peka om betalningen till ett annat nummer.

    Detsamma gäller den SKANNADE koden. Rättat 2026-09-08 efter mätning på
    telefon: låsmasken i qr_strang styr vilka fält appen öppnar för
    redigering, men den fäster inte mottagaren. Bara en betalning där alla
    fält är låsta håller numret. Docstringen påstod tidigare att QR-koden
    var det säkra valet för tryck - det stämde inte.

    En gåva med fritt belopp uttrycks genom att amount-nyckeln UTELÄMNAS
    helt. Appen öppnas då med ett tomt beloppsfält och meddelandet kvar.
    Uppmätt på telefon 2026-09-08: tom sträng, noll och null fungerar alla
    sämre eller inte alls, och strängen "0" tvingar givaren att ändra från
    noll med en varning om att en krona är minsta belopp.
    """
    mottagare = _kontrollera(betalning)
    # version är TALET 1, inte strängen "1.0". Uppmätt på telefon
    # 2026-09-08: en länk med strängen öppnar Swish men fyller inte i
    # någonting, och det är den enda skillnaden mellan en länk som
    # fungerar och en som inte gör det. docs/swish-qr.md påstod motsatsen
    # och är rättad.
    data: dict[str, object] = {
        "version": 1,
        "payee": {"value": mottagare},
    }
    if betalning.redigerbar_mottagare:
        data["payee"]["editable"] = True  # type: ignore[index]

    belopp = _kronor(betalning.belopp)
    if belopp:
        # Ett TAL, och hela beloppet inklusive ören. Tidigare skickades
        # bara heltalsdelen som sträng, så 149,50 blev 149 och femtio öre
        # försvann tyst.
        tal = float(belopp.replace(",", "."))
        data["amount"] = {"value": int(tal) if tal == int(tal) else tal}
        if betalning.redigerbart_belopp:
            data["amount"]["editable"] = True  # type: ignore[index]
    # Utan belopp utelämnas nyckeln helt. Se docstringen.

    text = _meddelande(betalning.meddelande)
    if text:
        data["message"] = {"value": text}
        if betalning.redigerbart_meddelande:
            data["message"]["editable"] = True  # type: ignore[index]

    # separators utan mellanslag: länken hamnar i en href och i en QR-kod,
    # och varje tecken kostar där.
    nyttolast = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    return f"swish://payment?data={quote(nyttolast, safe='')}"


KODFORMAT = {"c": qr_strang, "url": url_strang}


def valj_format(varde: str | None) -> str:
    """Ett känt format, med C-formatet som säkert förval.

    Enda stället fallbacken bor. Ett tomt eller trasigt värde ur databasen
    eller en frågesträng får aldrig nå KODFORMAT-uppslaget direkt - en
    publik bildroute ska inte kunna falla på en KeyError för att en kolumn
    bär skräp.
    """
    return varde if varde in KODFORMAT else "c"


def kodstrang(betalning: Swishbetalning, kodformat: str | None) -> str:
    """QR-strängen i det format som begärts, eller C om det inte känns igen."""
    return KODFORMAT[valj_format(kodformat)](betalning)


def betalning_ur_rad(rad) -> Swishbetalning:
    """En sparad swishpost som betalning.

    Raden kommer ur swish_items och bär samma fält som formuläret, men med
    heltal 0/1 där dataklassen vill ha bool.
    """
    return Swishbetalning(
        mottagare=rad["mottagare"],
        belopp=rad["belopp"] or None,
        meddelande=rad["meddelande"] or None,
        redigerbar_mottagare=bool(rad["fri_mottagare"]),
        redigerbart_belopp=bool(rad["fritt_belopp"]),
        redigerbart_meddelande=bool(rad["fritt_meddelande"]),
    )


def fria_falt(betalning: Swishbetalning) -> tuple[str, ...]:
    """Vad betalaren FAKTISKT kan ändra i appen.

    Inte samma sak som kryssrutorna. Så fort något fält är fritt går
    mottagaren att ändra också, mätt på telefon 2026-09-08 och lika sant
    för den skannade koden som för applänken. Kryssrutan för mottagaren
    styr bit 1 i låsmasken, inte vad appen tillåter.

    Regeln bor här och inte i ett gränssnitt, för den gäller varje ställe
    som visar en betalning: generatorn, samlingen och det som kommer sedan.

    Fälten kommer i den ordning formuläret har dem.
    """
    if betalning.mask() == 0:
        return ()

    fria = []
    if betalning.redigerbart_belopp:
        fria.append("belopp")
    if betalning.redigerbart_meddelande:
        fria.append("meddelande")
    # Mottagaren sist och alltid: den går att ändra, oavsett kryssruta.
    fria.append("mottagare")
    return tuple(fria)
