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
PROJEKT=${SVKY_PROD_PROJEKT:-svk-short}
COMPOSE=${SVKY_PROD_COMPOSE:-docker-compose.yml}
STAGING_PROJEKT=${SVKY_STAGING_PROJEKT:-svky-staging}
STAGING_COMPOSE=${SVKY_STAGING_COMPOSE:-docker-compose.staging.yml}
STAGING_ENV=${SVKY_STAGING_ENV:-.env.staging}
HALSA=${SVKY_PROD_HALSA:-https://svky.se/healthz}
BACKUPKATALOG=${SVKY_BACKUPKATALOG:-backups}
VANTA=${SVKY_PROD_VANTA:-60}

SKRIPT=$(realpath "${BASH_SOURCE[0]}")
cd "$ARBETSKATALOG"
ARBETSKATALOG=$PWD
source drift/svky-driftskontroll.sh
# Compose ska läsa digesten ur vald env-fil.
unset SVKY_IMAGE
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
STEG_ALLA=(kandidat signatur driftkod backup namninventering "föregående version"
           driftsatt hälsa tjänsteberedskap klar)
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
    if [ "$SKARP" = 1 ]; then _skriv_steg fel "$*"; fi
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

SKARP=0
case "${1:-}" in
    --ja) SKARP=1 ;;
    "") ;;
    *) avbryt "Använd --ja för att genomföra, eller kör utan argument för torrkörning." ;;
esac
steg_om_skarp() { if [ "$SKARP" = 1 ]; then steg "$1"; fi; }

# Samma kataloglås som staging använder. Låset kräver ingen fil på disk.
exec 8< .
flock -n -x 8 || avbryt "En staginguppdatering eller promotering pågår redan."

TMP=$(mktemp -d)
MILJOTMP=
BYTER_ENV=0
FEL="Promoteringen avbröts under bytet."

schema() {
    sqlite3 -readonly "$1" "SELECT version FROM schema_version ORDER BY version;"
}

app_lage() {
    local miljodigest korande
    miljodigest=$(grep -m1 '^SVKY_IMAGE=' "$ENVFIL" | cut -d= -f2-) || miljodigest="okänd"
    korande=$(observerad_version "$PROJEKT" 2>/dev/null) || korande="kunde inte läsa appcontainern"
    echo "$ENVFIL anger $miljodigest. Docker visar $korande. Backup finns i $DUMP och föregående env i $ENVFIL.forra."
}

backa() {
    local efter korande_id
    BACKFEL="Kunde inte bekräfta att föregående app startade."
    logga "FEL: $FEL"
    efter=$(schema data/links.db 2>/dev/null) || efter="okänt"
    if [ "$efter" = "$SCHEMA_FORE" ]; then
        # Stoppa bara en ny container. Den kan annars hinna migrera mellan
        # schemakontrollen och återgången. Läs schemat igen efter stoppet.
        if ! korande_id=$(docker compose "${PROD_ARGS[@]}" ps --all -q svky) ||
            { [ -n "$korande_id" ] && [ "$korande_id" != "$PROD_ID" ] &&
                ! docker stop "$korande_id" >/dev/null; }; then
            BACKFEL="Kunde inte stoppa den nya appen för säker backning."
            return 1
        fi
        efter=$(schema data/links.db 2>/dev/null) || efter="okänt"
    fi
    if [ "$efter" != "$SCHEMA_FORE" ]; then
        printf -v BACKFEL 'RULLAR INTE TILLBAKA. Schemat före var [%s]. Schemat nu är [%s].' \
            "${SCHEMA_FORE//$'\n'/, }" "${efter//$'\n'/, }"
        return 1
    fi

    logga "Schemat är oförändrat. Rullar tillbaka till $NUVARANDE."
    if ! cp --preserve=mode,ownership "$ENVFIL.forra" "$MILJOTMP" ||
        ! mv -f "$MILJOTMP" "$ENVFIL" ||
        ! docker compose "${PROD_ARGS[@]}" up -d --no-deps --no-build --pull never svky; then
        BACKFEL="Kunde inte återställa föregående app."
        return 1
    fi
    korande_id=$(docker compose "${PROD_ARGS[@]}" ps -q svky) || return 1
    [ -n "$korande_id" ] &&
        [ "$(docker inspect --format '{{.State.Running}} {{.Image}}' "$korande_id")" = "true $PROD_IMAGE_ID" ]
}

avsluta() {
    local kod=$?
    trap - EXIT
    trap '' INT TERM
    if [ "$BYTER_ENV" = 1 ]; then
        if backa; then
            logga "Tillbaka på $NUVARANDE."
            _skriv_steg fel "$FEL Appen kör föregående image."
        else
            local lage
            lage=$(app_lage)
            logga "$BACKFEL"
            logga "$lage"
            _skriv_steg fel "$FEL $BACKFEL $lage Manuell åtgärd krävs."
            notis "Promoteringen misslyckades. Manuell åtgärd krävs." alert
        fi
        kod=1
    fi
    if [ -n "$MILJOTMP" ]; then rm -f "$MILJOTMP"; fi
    rm -rf "$TMP"
    exit "$kod"
}
trap avsluta EXIT
trap 'FEL="Promoteringen avbröts av en signal."; logga "$FEL"; exit 1' INT TERM

STAGING_ARGS=(--project-directory "$ARBETSKATALOG" -p "$STAGING_PROJEKT" -f "$STAGING_COMPOSE" --env-file "$STAGING_ENV")
STAGING_ID=$(docker compose "${STAGING_ARGS[@]}" ps -q svky) ||
    avbryt "kunde inte läsa stagings appcontainer."
[ -n "$STAGING_ID" ] || avbryt "staging kör ingen app att promotera."
KANDIDAT=$(docker inspect --format '{{.Config.Image}}' "$STAGING_ID") ||
    avbryt "kunde inte läsa stagings digest."
[[ "$KANDIDAT" =~ @sha256:[0-9a-f]{64}$ ]] ||
    avbryt "staging måste köra en digest för att kunna promotera."
logga "Staging kör $KANDIDAT."
steg_om_skarp kandidat

if ! VERIFIERING=$(drift/svky-verifiera.sh "$KANDIDAT" 2>&1); then
    printf '%s\n' "$VERIFIERING" >&2
    avbryt "kunde inte verifiera kandidatens signatur."
fi
logga "Signaturen håller."
steg_om_skarp signatur

COMMIT=$(image_revision "$KANDIDAT") || avbryt "kunde inte läsa kandidatens OCI-revision."
IMAGE_ID=$(docker image inspect --format '{{.Id}}' "$KANDIDAT") || avbryt "kunde inte läsa kandidatens image-ID."

kontrollera_driftkod() {
    local fel fil
    fel=$(driftrevision "$COMMIT" promotering) || avbryt "$fel"
    for fil in svky-promotera.sh svky-driftskontroll.sh svky-verifiera.sh; do
        fel=$(fast_driftfil "$COMMIT" "drift/$fil" "$TMP/$fil") || avbryt "$fel"
    done
    cmp -s "$SKRIPT" "$TMP/svky-promotera.sh" || avbryt "det körande promotorskriptet avviker från kandidatens commit."
    fel=$(fast_driftfil "$COMMIT" "$COMPOSE" "$TMP/prod.yml") || avbryt "$fel"
    fel=$(fast_driftfil "$COMMIT" "$STAGING_COMPOSE" "$TMP/staging.yml") || avbryt "$fel"
}
kontrollera_driftkod
PROD_ARGS=(--project-directory "$ARBETSKATALOG" -p "$PROJEKT" -f "$TMP/prod.yml" --env-file "$ENVFIL")
STAGING_ARGS=(--project-directory "$ARBETSKATALOG" -p "$STAGING_PROJEKT" -f "$TMP/staging.yml" --env-file "$STAGING_ENV")

kontrollera_staging() {
    local fel hash id
    fel=$(compose_appkontroll "$KANDIDAT" "$ARBETSKATALOG/data-staging" "${STAGING_ARGS[@]}" 2>&1) ||
        avbryt "staging avviker. $fel"
    hash=$(compose_apphash "${STAGING_ARGS[@]}") || avbryt "kunde inte läsa stagings effektiva Compose-hash."
    id=$(docker compose "${STAGING_ARGS[@]}" ps -q svky) || avbryt "kunde inte läsa stagings appcontainer."
    if [ "$id" != "$STAGING_ID" ] || ! korande_app "$id" "$KANDIDAT" "$IMAGE_ID" "$hash"; then
        avbryt "stagings körande app avviker från den kontrollerade kandidaten eller effektiv Compose. Starta om och prova staging."
    fi
}
kontrollera_staging
if ! KONTROLL=$(SVKY_IMAGE="$KANDIDAT" compose_appkontroll "$KANDIDAT" "$ARBETSKATALOG/data" "${PROD_ARGS[@]}" 2>&1); then
    avbryt "produktionens Compose avviker. $KONTROLL"
fi
steg_om_skarp driftkod

NUVARANDE=$(grep -m1 '^SVKY_IMAGE=' "$ENVFIL" | cut -d= -f2-) || avbryt "föregående digest saknas i $ENVFIL."
[[ "$NUVARANDE" =~ @sha256:[0-9a-f]{64}$ ]] || avbryt "föregående image måste vara låst till en digest."
PROD_ID=$(docker compose "${PROD_ARGS[@]}" ps -q svky) || avbryt "kunde inte läsa produktionens appcontainer."
PROD_IMAGE_ID=$(docker image inspect --format '{{.Id}}' "$NUVARANDE") || avbryt "föregående image saknas lokalt."
if [ -z "$PROD_ID" ] ||
    [ "$(docker inspect --format '{{.State.Running}} {{.Config.Image}} {{.Image}}' "$PROD_ID")" != "true $NUVARANDE $PROD_IMAGE_ID" ]; then
    avbryt "produktionens körande app avviker från $ENVFIL. Kontrollera appen före promotering."
fi
if [ "$NUVARANDE" = "$KANDIDAT" ]; then
    PROD_HASH=$(compose_apphash "${PROD_ARGS[@]}") || avbryt "kunde inte läsa produktionens effektiva Compose-hash."
    if ! korande_app "$PROD_ID" "$KANDIDAT" "$IMAGE_ID" "$PROD_HASH" || ! appens_wal "$PROD_ID"; then
        avbryt "produktionen har samma digest men avvikande appkonfiguration eller WAL-filer."
    fi
    logga "Produktionen kör redan den versionen."
    if [ "$SKARP" = 1 ]; then _skriv_steg klar; fi
    exit 0
fi

# Hämta före backupen, så en lång pull inte förlänger glappet mellan
# namninventeringen och bytet. Produktionen kör vidare vid pullfel.
if [ "$SKARP" = 1 ] && ! SVKY_IMAGE="$KANDIDAT" docker compose "${PROD_ARGS[@]}" pull -q svky; then
    avbryt "kunde inte hämta kandidatens image. $ENVFIL och produktionens app är kvar på $NUVARANDE."
fi

# SQLite kopierar en ögonblicksbild, inklusive ändringar i källans WAL.
# Gör kopian fristående innan containeranvändaren öppnar den skrivskyddat.
if ! sqlite3 -readonly data/links.db ".backup '$TMP/links.db'"; then
    avbryt "kunde inte ta backup av produktionsdatabasen."
fi
if ! LAGE=$(sqlite3 "$TMP/links.db" "PRAGMA journal_mode=DELETE; PRAGMA integrity_check;" 2>&1) ||
    [ "$LAGE" != $'delete\nok' ]; then
    avbryt "backupen går inte att läsa. $LAGE"
fi
chmod 600 "$TMP/links.db"
SCHEMA_FORE=$(schema "$TMP/links.db") || avbryt "kunde inte läsa hela schemalistan i backupen."
logga "Backupens integrity_check är godkänd."
steg_om_skarp backup

if INVENTERING=$(docker run --rm --pull never --network none --read-only \
    --user "$(id -u):$(id -g)" --mount "type=bind,src=$TMP/links.db,dst=/backup.db,readonly" \
    --entrypoint python "$KANDIDAT" -B -m app.namninventering /backup.db 2>"$TMP/inventering-fel"); then
    printf '%s\n' "$INVENTERING"
else
    KOD=$?
    if [ "$KOD" = 1 ] && [ -n "$INVENTERING" ]; then
        avbryt "kandidatens namninventering hittade en krock. ${INVENTERING//$'\n'/ }"
    fi
    printf '%s\n' "$INVENTERING" >&2
    cat "$TMP/inventering-fel" >&2
    avbryt "kandidatens namninventering gick inte att köra mot backupen. ${INVENTERING//$'\n'/ }"
fi
steg_om_skarp namninventering

if [ "$SKARP" = 0 ]; then
    logga "Torrkörning. Kör om med --ja för att genomföra."
    exit 0
fi

kontrollera_driftkod
kontrollera_staging
SCHEMA_LIVE=$(schema data/links.db) || avbryt "kunde inte läsa produktionens schema före bytet."
[ "$SCHEMA_LIVE" = "$SCHEMA_FORE" ] ||
    avbryt "produktionen ändrade schemalistan medan backupen provades. Kör promoteringen igen."

mkdir -p "$BACKUPKATALOG"
DUMP=$(mktemp "$BACKUPKATALOG/links-$(date +%Y%m%d-%H%M%S)-XXXXXX.db") ||
    avbryt "kunde inte skapa den permanenta backupfilen."
cp "$TMP/links.db" "$DUMP" || avbryt "kunde inte spara backupen i $DUMP."
logga "Backup finns i $DUMP."
logga "Föregående version är $NUVARANDE. Schemalistan är [${SCHEMA_FORE//$'\n'/, }]."
steg_om_skarp "föregående version"

MILJOTMP=$(mktemp "$ENVFIL.XXXXXX")
cp --preserve=mode,ownership "$ENVFIL" "$MILJOTMP"
sed "s|^SVKY_IMAGE=.*|SVKY_IMAGE=$KANDIDAT|" "$ENVFIL" > "$MILJOTMP"
cp --preserve=mode,ownership "$ENVFIL" "$ENVFIL.forra"
BYTER_ENV=1
FEL="Kunde inte byta $ENVFIL."
mv -f "$MILJOTMP" "$ENVFIL"
FEL="Kunde inte kontrollera eller starta appen med den nya imagen."
KONTROLL=$(compose_appkontroll "$KANDIDAT" "$ARBETSKATALOG/data" "${PROD_ARGS[@]}" 2>&1) ||
    { FEL="$FEL $KONTROLL"; exit 1; }
PROD_HASH=$(compose_apphash "${PROD_ARGS[@]}")
docker compose "${PROD_ARGS[@]}" up -d --no-deps --no-build --pull never svky
steg driftsatt

FEL="Produktionen svarade inte på hälsokontrollen inom ${VANTA}s."
for ((i = 0; i < VANTA; i++)); do
    NY_ID=$(docker compose "${PROD_ARGS[@]}" ps -q svky) || break
    if korande_app "$NY_ID" "$KANDIDAT" "$IMAGE_ID" "$PROD_HASH" &&
        curl -fs -o /dev/null -m 3 "$HALSA"; then
        steg hälsa
        if ! appens_wal "$NY_ID"; then
            FEL="Appen svarar, men kontrollen av TJANS_PUBLICERING och läsbara WAL/SHM-filer föll."
            exit 1
        fi
        steg tjänsteberedskap
        BYTER_ENV=0
        logga "Produktionen kör $KANDIDAT ($(commitbesked "$COMMIT"))."
        steg klar
        exit 0
    fi
    sleep 1
done
docker compose "${PROD_ARGS[@]}" logs --tail=60 svky || true
exit 1
