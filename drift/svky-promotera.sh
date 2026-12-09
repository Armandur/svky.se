#!/usr/bin/env bash
# Flyttar den version staging KÖR till produktionen.
#
#   drift/svky-promotera.sh              # visar vad som skulle ske
#   drift/svky-promotera.sh --ja         # gör det
#
# Skillnaden mot en vanlig deploy är kontrollerna, inte kommandona. Utan dem
# vore det här bara ett kortare sätt att skriva docker compose up -d.
set -euo pipefail

ARBETSKATALOG=${SVKY_ARBETSKATALOG:-/home/rasmus/svk-short}
ENVFIL=${SVKY_PROD_ENV:-.env}
STAGING_PROJEKT=${SVKY_STAGING_PROJEKT:-svky-staging}
STAGING_COMPOSE=${SVKY_STAGING_COMPOSE:-docker-compose.staging.yml}
STAGING_ENV=${SVKY_STAGING_ENV:-.env.staging}
HALSA=${SVKY_PROD_HALSA:-https://svky.se/healthz}
BACKUPKATALOG=${SVKY_BACKUPKATALOG:-backups}
VANTA=${SVKY_PROD_VANTA:-60}

cd "$ARBETSKATALOG"
logga() { echo "[$(date -Is)] $*"; }

# --- Förlopp, så driftytan kan visa VAD som händer ----------------------
# Utan det här står sidan tyst i minuter och säger sedan bara att versionen
# är oförändrad - orsaken hamnar i journalen, dit ingen tittar mitt i ett
# byte. Listan är fast och känd i förväg: en lista som växer fram medan
# jobbet kör kan inte svara på hur mycket som återstår.
#
# Rollback står MEDVETET inte i listan. Den hör till felvägen, inte till
# "steg X av N" för en lyckad publicering.
STEGKATALOG=${SVKY_STEGKATALOG:-/var/lib/svky/steg}
STEGFIL="$STEGKATALOG/promotera.json"
STEG_ALLA=(kandidat signatur "reserverade koder" backup "föregående version"
           driftsatt hälsa klar)
STEG_KLARA=()

js() { python3 -c 'import json,sys; print(json.dumps(sys.argv[1]))' "$1" 2>/dev/null || echo null; }

_skriv_steg() {  # _skriv_steg <utfall> <felmening>
    mkdir -p "$STEGKATALOG" 2>/dev/null || return 0
    local pagaende="" klara_json="" alla_json="" f
    for f in "${STEG_ALLA[@]}"; do
        # Det pågående steget är det FÖRSTA som ännu inte är avklarat.
        if [ -z "$pagaende" ] && ! printf '%s\n' "${STEG_KLARA[@]:-}" | grep -qxF "$f"; then
            pagaende=$f
        fi
        alla_json="$alla_json$(js "$f"),"
    done
    for f in "${STEG_KLARA[@]:-}"; do
        [ -n "$f" ] && klara_json="$klara_json$(js "$f"),"
    done
    # Tidsstämpeln uppdateras vid VARJE steg. "startad" ensam rör sig aldrig,
    # och ett dött jobb hade sett pågående ut för evigt.
    local tmp="$STEGFIL.$$"
    {
        printf '{"operation":"promotera","alla":[%s],"klara":[%s],' \
            "${alla_json%,}" "${klara_json%,}"
        printf '"pagaende":%s,"utfall":%s,"fel":%s,"uppdaterad":%s}\n' \
            "$([ -n "$pagaende" ] && [ "${1:-}" = "kor" ] && js "$pagaende" || echo null)" \
            "$(js "${1:-kor}")" "$([ -n "${2:-}" ] && js "$2" || echo null)" "$(js "$(date -Is)")"
    } > "$tmp" 2>/dev/null || return 0
    # Läsbar för ytan, som kör som någon annan. Atomiskt byte: en halvskriven
    # fil är samma sak som ingen fil, fast svårare att förstå.
    chmod 644 "$tmp" 2>/dev/null || true
    mv -f "$tmp" "$STEGFIL" 2>/dev/null || rm -f "$tmp"
}

steg() {
    STEG_KLARA+=("$1")
    # Sista steget avslutar jobbet. Utan det stod utfallet kvar som "kor"
    # för ett jobb som var klart, och felsökningsdatan sa alltså att en
    # avslutad promotering fortfarande pågick.
    if [ ${#STEG_KLARA[@]} -ge ${#STEG_ALLA[@]} ]; then
        _skriv_steg klar
    else
        _skriv_steg kor
    fi
}

avbryt() {
    _skriv_steg fel "$*"
    logga "AVBRUTET: $*"
    exit 1
}

notis() {
    # Driftlarm går till den DELADE ntfy-instansen, inte till en lokal.
    # En larmväg som körs på servern den larmar om tystnar precis när den
    # behövs. Se ~/workspace/infraparm/kapitel/07-notifieringar.md.
    #
    # $1 text, $2 nivå: "ops" (titta idag, prio 3) eller "alert" (väck mig,
    # prio 4). Nivåerna är policyns, inte våra.
    [ -n "${NTFY_URL:-}" ] && [ -n "${NTFY_TOKEN:-}" ] || return 0
    local topic prio
    case "${2:-ops}" in
        alert) topic=svc_alert; prio=4 ;;
        *)     topic=svc_ops;   prio=3 ;;
    esac
    curl -fsS -m 10 -H "Title: svky produktion" -H "Priority: $prio" \
        -H "Authorization: Bearer $NTFY_TOKEN" \
        -d "$1" "$NTFY_URL/$topic" > /dev/null || true
}

# --- 1. Vad kör staging FAKTISKT? ---------------------------------------
# Läs containern, inte env-filen. Filen säger vad någon skrev dit, containern
# vad som verkligen startades - och en kandidat från i förrgår säger
# ingenting om det som körs nu.
STAGING_ID=$(docker compose -p "$STAGING_PROJEKT" -f "$STAGING_COMPOSE" \
    --env-file "$STAGING_ENV" ps -q svky 2>/dev/null || true)
[ -n "$STAGING_ID" ] || avbryt "staging kör inte. Det finns inget att befordra."

KANDIDAT=$(docker inspect --format '{{.Config.Image}}' "$STAGING_ID")
[[ "$KANDIDAT" =~ @sha256:[0-9a-f]{64}$ ]] \
    || avbryt "staging kör inte på en digest utan på '$KANDIDAT'."

COMMIT=$(docker inspect --format \
    '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$STAGING_ID")

NUVARANDE=$(grep -m1 '^SVKY_IMAGE=' "$ENVFIL" | cut -d= -f2- || true)

echo "  Staging kör:   $KANDIDAT"
echo "  Commit:        ${COMMIT:-okänd}"
echo "  Produktionen:  ${NUVARANDE:-inget satt}"

[ "$KANDIDAT" != "$NUVARANDE" ] || { logga "Produktionen kör redan den versionen."; exit 0; }
steg kandidat

# --- 2. Verifiera signaturen IGEN ---------------------------------------
# Kontrollen gjordes när staging bytte, men det var då. Utan den här vore en
# rad i en fil ensam nog att avgöra vad som körs i produktion.
if ! VERIFIERING=$(drift/svky-verifiera.sh "$KANDIDAT" 2>&1); then
    printf '%s\n' "$VERIFIERING" >&2
    avbryt "kunde inte verifiera kandidatens signatur."
fi
echo "  Signatur:      verifierad"
steg signatur

# --- 2b. Krockar kandidatens reserverade koder med befintliga länkar? ---
# Listan över reserverade koder växer när nya sidor tillkommer, och en kod
# som reserveras i efterhand tar en adress någon redan kan ha tryckt på ett
# anslag. Efter bytet skuggar sidan länken och den slutar gå att klicka på -
# tyst, för ingenting i appen märker det.
#
# Listan hämtas ur KANDIDATENS image, för det är den nya versionen som avgör
# vilka koder som blir upptagna. Men FRÅGAN ställs på värden, med samma
# sqlite3 som backupen redan använder.
#
# Databasen monteras alltså INTE in i containern. Det var första ansatsen och
# den föll: SQLite behöver skapa en -shm-fil bredvid en WAL-databas, även för
# att bara läsa, och på en skrivskyddad montering går det inte. Felet syntes
# som "unable to open database file", vilket lika gärna kunde ha varit
# saknad läsrätt.
#
# Bara stdout fångas. Med 2>&1 hamnade appens UserWarning om SECRET_KEY i
# svaret, och en LYCKAD kontroll hade rapporterats som en krock.
#
# Före --ja-grinden, så en torrkörning visar krocken utan att ändra något.
if ! KODER=$(docker run --rm --entrypoint python "$KANDIDAT" -c \
        'import json, sys; sys.path.insert(0, "/app"); from app.config import RESERVED_CODES; print(json.dumps(sorted(RESERVED_CODES)))' \
        2>/dev/null); then
    avbryt "kunde inte läsa reserverade koder ur kandidatens image."
fi

# Bygg SQL:en i python, inte i skalet. Koderna kommer ur vår egen kod, men en
# lista som citeras för hand i bash är fel ställe att lita på det.
# Listan går som ARGUMENT, inte genom en pipe. "python3 -" läser sitt
# program från stdin, så heredocen skriver över pipen och sys.stdin är tom -
# ett fel som ser ut som en trasig kodlista.
if ! HAR_KATALOG=$(sqlite3 -readonly data/links.db \
        "SELECT count(*) FROM sqlite_schema WHERE type='table' AND name='name_registry';" 2>&1); then
    avbryt "kunde inte läsa namnkatalogens schema: $HAR_KATALOG"
fi
case "$HAR_KATALOG" in
    0|1) ;;
    *) avbryt "oväntat svar vid kontroll av namnkatalogens schema." ;;
esac

if ! FRAGA=$(python3 - "$KODER" "$HAR_KATALOG" <<'PY' 2>&1
import json
import sys

koder = json.loads(sys.argv[1])
if not isinstance(koder, list) or not koder:
    raise SystemExit("tom eller trasig kodlista")
i = ",".join("'" + k.replace("'", "''") + "'" for k in koder)
# Meningen byggs i SQL:en. Raden går rakt in i felmeddelandet på
# driftytan, och "links nyheter 3 4" är inte en mening någon kan handla på.
def rad(tabell):
    return (
        f"SELECT '{tabell}: ' || code || ' (status ' || status || "
        f"', ägare ' || COALESCE(owner_id, '-') || ')' "
        f"FROM {tabell} WHERE lower(trim(code, char(9,10,11,12,13,32))) IN ({i})"
    )


fraga = [rad('links'), rad('bundles')]
if sys.argv[2] == "1":
    fraga.append(
        "SELECT 'tjänst: ' || name || ' (post ' || owner_id || ')' "
        f"FROM name_registry WHERE owner_type='service' AND name IN ({i})"
    )
print(" UNION ALL ".join(fraga) + ";")
PY
); then
    avbryt "kunde inte tolka kandidatens kodlista: $FRAGA"
fi

if ! KROCKAR=$(sqlite3 -readonly -separator ' ' data/links.db "$FRAGA" 2>&1); then
    avbryt "kunde inte fråga produktionsdatan om reserverade koder: ${KROCKAR//$'\n'/; }"
fi

if [ -n "$KROCKAR" ]; then
    printf '%s\n' "$KROCKAR" >&2
    notis "Promotion stoppad: kandidaten reserverar koder som redan är tagna." ops
    # Krockarna följer med IN i felmeningen, inte bara till stderr. Meningen
    # är det driftytan visar, och "se ovan" pekar på en journal ingen läser
    # mitt i ett byte. Alla statusar rapporteras: en avaktiverad länk kan
    # ägaren slå på igen, och blir då oåtkomlig utan att någon rört den.
    avbryt "kandidaten reserverar koder som redan finns i produktionen: ${KROCKAR//$'\n'/; }. Byt kod på posten eller ta bort koden ur RESERVED_CODES före befordring."
fi
echo "  Reserverade:   inga krockar"
steg "reserverade koder"

if [ "${1:-}" != "--ja" ]; then
    echo
    echo "Torrkörning. Kör om med --ja för att genomföra."
    exit 0
fi

# --- 3. Färsk backup, och den ska gå att LÄSA ---------------------------
# En backup som inte går att läsa är ingen backup. Kontrollen sker före
# bytet: går den inte igenom ska ingenting ha ändrats.
mkdir -p "$BACKUPKATALOG"
DUMP="$BACKUPKATALOG/links-$(date +%Y%m%d-%H%M%S).db"
sqlite3 data/links.db ".backup '$DUMP'" || avbryt "kunde inte ta backup."
LAGE=$(sqlite3 "$DUMP" "PRAGMA integrity_check;" 2>&1 || true)
[ "$LAGE" = "ok" ] || avbryt "backupen går inte att läsa: $LAGE"
logga "Backup: $DUMP (integrity_check ok)"
steg backup

# --- 4. Logga föregående FÖRE bytet -------------------------------------
# Efteråt är den borta ur env-filen, och vägen tillbaka med den.
logga "Föregående version: ${NUVARANDE:-inget satt}"

# Schemaversionen före bytet. Migrationerna körs av appen vid uppstart, så
# den nya versionen kan hinna flytta schemat innan hälsokontrollen faller -
# och en tyst återgång sätter då den GAMLA appen mot ett NYARE schema.
# Additiva migrationer överlever det, men _drop_col finns och används.
SCHEMA_FORE=$(sqlite3 data/links.db \
    "SELECT COALESCE(MAX(version), 0) FROM schema_version;" 2>/dev/null || echo "?")
logga "Schemaversion före: $SCHEMA_FORE"
steg "föregående version"

# --- 5. Byt -------------------------------------------------------------
TMP=$(mktemp); trap 'rm -f "$TMP"' EXIT
sed "s|^SVKY_IMAGE=.*|SVKY_IMAGE=$KANDIDAT|" "$ENVFIL" > "$TMP"
cp --preserve=mode,ownership "$ENVFIL" "$ENVFIL.forra"
mv "$TMP" "$ENVFIL"; trap - EXIT

docker compose pull -q svky
docker compose up -d svky
steg driftsatt

# --- 6. Hälsa, och tillbaka om den inte kommer --------------------------
# Här är avvägningen den OMVÄNDA mot staging: en trasig produktion får inte
# stå kvar medan någon felsöker. Bara appen rullas tillbaka - databasen
# nedgraderas aldrig automatiskt, för det kan kasta data. Är schemat
# oförenligt med den gamla imagen krävs dumpen från steg 3 och en människa.
for _ in $(seq "$VANTA"); do
    if curl -fs -o /dev/null -m 3 "$HALSA"; then
        steg hälsa
        logga "Produktionen kör $KANDIDAT (commit ${COMMIT:-okänd})"
        steg klar
        exit 0
    fi
    sleep 1
done

logga "FEL: $HALSA svarade inte inom ${VANTA}s."
docker compose logs --tail=60 svky || true

if [ -z "$NUVARANDE" ]; then
    avbryt "föregående version är okänd - produktionen kör den NYA versionen trots misslyckad kontroll."
fi

SCHEMA_EFTER=$(sqlite3 data/links.db \
    "SELECT COALESCE(MAX(version), 0) FROM schema_version;" 2>/dev/null || echo "?")

# Har schemat flyttat sig är en tyst återgång FEL svar. Den gamla appen
# möter då ett schema den inte känner igen, och en migration som tagit bort
# en kolumn går inte att önska tillbaka. Databasen nedgraderas aldrig
# automatiskt - det kan kasta data, och en människa ska välja.
if [ "$SCHEMA_FORE" != "$SCHEMA_EFTER" ]; then
    logga "RULLAR INTE TILLBAKA: schemat gick från $SCHEMA_FORE till $SCHEMA_EFTER."
    logga "Den gamla appen känner inte igen det schemat. Produktionen kör den"
    logga "NYA versionen och är trasig. Detta kräver en människa:"
    logga "  backup före bytet: $DUMP"
    logga "  föregående image:  $NUVARANDE"
    logga "  föregående env:    $ENVFIL.forra"
    notis "Promotion misslyckades OCH schemat ändrades. Manuell åtgärd krävs." alert
    exit 1
fi

logga "Schemat oförändrat ($SCHEMA_FORE). Rullar tillbaka."
mv "$ENVFIL.forra" "$ENVFIL"
docker compose up -d svky
logga "Tillbaka på $NUVARANDE."
exit 1
