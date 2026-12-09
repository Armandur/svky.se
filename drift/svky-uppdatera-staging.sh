#!/usr/bin/env bash
# Håller staging i fas med :latest. Körs av en timer, se drift/systemd/.
#
# Servern HÄMTAR, GitHub pushar inte. Följden är att GitHub inte har någon
# åtkomst alls till den här värden - inget deploykonto, ingen sudoers-rad,
# ingen inkommande ssh. Förtroendeankaret är cosign-signaturen, inte
# transporten, och den kontrollen ägde vi redan.
#
# Gör ingenting när digesten är oförändrad. Tyst i det normalfallet, så att
# en rad i journalen betyder att något faktiskt hände.
set -euo pipefail

ARBETSKATALOG=${SVKY_ARBETSKATALOG:-/home/rasmus/svk-short}
ENVFIL=${SVKY_STAGING_ENV:-.env.staging}
PROJEKT=${SVKY_STAGING_PROJEKT:-svky-staging}
COMPOSE=${SVKY_STAGING_COMPOSE:-docker-compose.staging.yml}
HALSA=${SVKY_STAGING_HALSA:-http://127.0.0.1:8001/healthz}
TAGG=${SVKY_STAGING_TAGG:-latest}
VANTA=${SVKY_STAGING_VANTA:-60}
OSIGNERAD_FIL=${SVKY_STAGING_OSIGNERAD_FIL:-/var/lib/svky/osignerad-sedan}
OSIGNERAD_TROSKEL=${SVKY_STAGING_OSIGNERAD_TROSKEL:-900}

SKRIPT=$(realpath "${BASH_SOURCE[0]}")
cd "$ARBETSKATALOG"
ARBETSKATALOG=$PWD
source drift/svky-driftskontroll.sh
unset SVKY_IMAGE

# Ett jobb åt gången. Timern kan fyra medan föregående körning väntar på
# health, och två samtidiga byten av samma stack är inget att felsöka.
exec 9>"${SVKY_STAGING_LASFIL:-/tmp/svky-uppdatera-staging.las}"
if ! flock -n 9; then
    echo "En körning pågår redan, hoppar över."
    exit 0
fi
exec 8< .
if ! flock -n -x 8; then
    echo "En promotering pågår redan, hoppar över."
    exit 0
fi

logga() { echo "[$(date -Is)] $*"; }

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
    curl -fsS -m 10 -H "Title: svky staging" -H "Priority: $prio" \
        -H "Authorization: Bearer $NTFY_TOKEN" \
        -d "$1" "$NTFY_URL/$topic" > /dev/null || true
}

TMP=$(mktemp -d)
MILJOTMP=
BYTER_ENV=0
FEL="Staginguppdateringen avbröts."
avsluta() {
    local kod=$? miljodigest korande
    trap - EXIT
    trap '' INT TERM
    if [ "$BYTER_ENV" = 1 ]; then
        miljodigest=$(grep -m1 '^SVKY_IMAGE=' "$ENVFIL" | cut -d= -f2-) || miljodigest="okänd"
        korande=$(observerad_version "$PROJEKT" 2>/dev/null) || korande="kunde inte läsa appcontainern"
        logga "FEL: $FEL"
        logga "$ENVFIL anger $miljodigest. Docker visar $korande."
        if [ -f "$ENVFIL.forra" ]; then logga "Föregående env finns i $ENVFIL.forra."; fi
        notis "Staginguppdateringen misslyckades. Läget finns i journalen." alert
    fi
    if [ -n "$MILJOTMP" ]; then rm -f "$MILJOTMP"; fi
    rm -rf "$TMP"
    exit "$kod"
}
trap avsluta EXIT
trap 'FEL="Staginguppdateringen avbröts av en signal."; logga "$FEL"; exit 1' INT TERM

# Driftytan läser beskedet för samma exitkod som systemd rapporterar.
avvisa_revision() {
    local kod=$1 besked=$2 katalog=${SVKY_STEGKATALOG:-/var/lib/svky/steg} fil
    logga "AVVISAD: $besked"
    if mkdir -p "$katalog" && fil=$(mktemp "$katalog/.staging-revision.XXXXXX"); then
        if ! { printf '%s\n%s\n' "$kod" "$besked" > "$fil" &&
            chmod 644 "$fil" && mv -f "$fil" "$katalog/staging-revision.txt"; }; then
            rm -f "$fil"
        fi
    fi
    exit "$kod"
}

hamtningsfel() {
    printf '%s\n' "$2" >&2
    if natfel "$2"; then
        avvisa_revision 47 "$1 Nätfel vid kontakt med Docker eller registret."
    fi
    avvisa_revision 45 "$1"
}

kontrollera_revision() {
    local besked
    if ! COMMIT=$(image_revision "$NY" 2>"$TMP/hamtningsfel"); then
        hamtningsfel "Kunde inte läsa imagens OCI-revision." "$(cat "$TMP/hamtningsfel")"
    fi
    besked=$(driftrevision "$COMMIT" staging) || avvisa_revision "$?" "$besked"
}

if ! NY=$(drift/svky-digest.sh "$TAGG" 2>"$TMP/hamtningsfel"); then
    hamtningsfel "Kunde inte slå upp stagingimagen." "$(cat "$TMP/hamtningsfel")"
fi

NUVARANDE=$(grep -m1 '^SVKY_IMAGE=' "$ENVFIL" 2>/dev/null | cut -d= -f2- || true)
COMPOSE_ARGS=(--project-directory "$ARBETSKATALOG" -p "$PROJEKT" -f "$COMPOSE" --env-file "$ENVFIL")
if [ "$NY" = "$NUVARANDE" ]; then
    ID=$(docker compose "${COMPOSE_ARGS[@]}" ps -q svky 2>/dev/null) ||
        { logga "FEL: kunde inte läsa stagings appcontainer."; exit 1; }
    if [ -n "$ID" ] &&
        [ "$(docker inspect --format '{{.State.Running}} {{.Config.Image}}' "$ID")" = "true $NY" ] &&
        appens_wal "$ID"; then
        kontrollera_revision
        exit 0
    fi
    logga "Env-filen anger $NY. Staging behöver starta om för att köra imagen med WAL."
else
    logga "Ny version: $NY (hade $NUVARANDE)"
fi

# Glöm väntetiden när :latest pekar på en annan digest. Annars kan en gammal
# tidpunkt få nästa image att larma direkt.
if [ -f "$OSIGNERAD_FIL" ]; then
    read -r VANTANDE_DIGEST _ < "$OSIGNERAD_FIL" || VANTANDE_DIGEST=
    if [ "$VANTANDE_DIGEST" != "$NY" ]; then
        if ! rm -f "$OSIGNERAD_FIL"; then
            logga "FEL: kunde inte städa $OSIGNERAD_FIL. Staging rörs inte."
            notis "Kunde inte städa staginguppdaterarens signaturminne." alert
            exit 1
        fi
    fi
fi

# Verifiera FÖRE bytet. En osignerad image ska inte kunna nå ens staging -
# annars vore signeringen bara en ritual på produktionssidan.
#
# Meddelandet säger INTE att signaturen saknas. Ett verktyg som inte kunde
# köra och en signatur som inte fanns ger båda ett rött svar här, och att
# gissa mellan dem skickar felsökningen åt fel håll: första gången det här
# föll var orsaken en skrivskyddad hemkatalog, inte en osignerad image.
# Verifierarens egen utdata får därför följa med till journalen.
if ! VERIFIERING=$(drift/svky-verifiera.sh "$NY" 2>&1); then
    printf '%s\n' "$VERIFIERING" >&2

    if [[ "$VERIFIERING" == *"no signatures found"* ]]; then
        NU=$(date +%s)
        VANTANDE_DIGEST=
        OSIGNERAD_SEDAN=
        if [ -f "$OSIGNERAD_FIL" ]; then
            read -r VANTANDE_DIGEST OSIGNERAD_SEDAN < "$OSIGNERAD_FIL" || true
        fi

        if [ "$VANTANDE_DIGEST" = "$NY" ] \
            && [[ "$OSIGNERAD_SEDAN" =~ ^[0-9]+$ ]] \
            && (( NU - OSIGNERAD_SEDAN >= OSIGNERAD_TROSKEL )); then
            logga "AVVISAD: $NY har saknat signatur i minst ${OSIGNERAD_TROSKEL}s. Staging rörs inte."
            notis "En ny image saknar fortfarande signatur. Staging kör vidare på den gamla." alert
        else
            if [ "$VANTANDE_DIGEST" != "$NY" ] \
                || ! [[ "$OSIGNERAD_SEDAN" =~ ^[0-9]+$ ]]; then
                if ! printf '%s %s\n' "$NY" "$NU" > "$OSIGNERAD_FIL"; then
                    logga "AVVISAD: signaturen saknas och väntetiden kunde inte sparas. Staging rörs inte."
                    notis "En ny image saknar signatur och väntetiden kunde inte sparas." alert
                    exit 1
                fi
            fi
            logga "AVVISAD: signaturen för $NY finns inte ännu. Väntar före alert. Staging rörs inte."
        fi
    else
        logga "AVVISAD: kunde inte verifiera $NY. Staging rörs inte."
        notis "Kunde inte verifiera en ny image. Staging kör vidare på den gamla." alert
    fi
    exit 1
fi

if ! rm -f "$OSIGNERAD_FIL"; then
    logga "FEL: kunde inte städa $OSIGNERAD_FIL efter verifiering. Staging rörs inte."
    notis "Kunde inte städa staginguppdaterarens signaturminne." alert
    exit 1
fi

if ! docker pull -q "$NY" 2>"$TMP/hamtningsfel"; then
    hamtningsfel "Kunde inte hämta stagingimagen." "$(cat "$TMP/hamtningsfel")"
fi
kontrollera_revision
for fil in svky-uppdatera-staging.sh svky-driftskontroll.sh svky-verifiera.sh svky-digest.sh; do
    if ! KONTROLL=$(fast_driftfil "$COMMIT" "drift/$fil" "$TMP/$fil"); then
        avvisa_revision 46 "$KONTROLL"
    fi
done
if ! KONTROLL=$(fast_driftfil "$COMMIT" "$COMPOSE" "$TMP/staging.yml"); then
    avvisa_revision 46 "$KONTROLL"
fi
if ! cmp -s "$SKRIPT" "$TMP/svky-uppdatera-staging.sh"; then
    avvisa_revision 46 "Det körande staginguppdaterarskriptet avviker från kandidatens commit."
fi

COMPOSE_ARGS=(--project-directory "$ARBETSKATALOG" -p "$PROJEKT" -f "$TMP/staging.yml" --env-file "$ENVFIL")
if ! KONTROLL=$(SVKY_IMAGE="$NY" compose_appkontroll "$NY" "$ARBETSKATALOG/data-staging" "${COMPOSE_ARGS[@]}" 2>&1); then
    logga "AVVISAD: $KONTROLL"
    exit 1
fi
KONTROLL=$(driftrevision "$COMMIT" staging) || avvisa_revision "$?" "$KONTROLL"
IMAGE_ID=$(docker image inspect --format '{{.Id}}' "$NY")

MILJOTMP=$(mktemp "$ENVFIL.XXXXXX")
cp --preserve=mode,ownership "$ENVFIL" "$MILJOTMP"
if grep -q '^SVKY_IMAGE=' "$ENVFIL"; then
    sed "s|^SVKY_IMAGE=.*|SVKY_IMAGE=$NY|" "$ENVFIL" > "$MILJOTMP"
else
    printf '\nSVKY_IMAGE=%s\n' "$NY" >> "$MILJOTMP"
fi
if [ "$NUVARANDE" != "$NY" ]; then
    cp --preserve=mode,ownership "$ENVFIL" "$ENVFIL.forra"
fi
BYTER_ENV=1
FEL="Kunde inte byta $ENVFIL."
mv -f "$MILJOTMP" "$ENVFIL"
FEL="Kunde inte kontrollera eller starta staging med den nya imagen."
KONTROLL=$(compose_appkontroll "$NY" "$ARBETSKATALOG/data-staging" "${COMPOSE_ARGS[@]}" 2>&1) ||
    { FEL="$FEL $KONTROLL"; exit 1; }
HASH=$(compose_apphash "${COMPOSE_ARGS[@]}")
docker compose "${COMPOSE_ARGS[@]}" up -d --no-build svky

FEL="Staging svarade inte på hälsokontrollen inom ${VANTA}s."
for _ in $(seq "$VANTA"); do
    # -fs, inte -fsS. Loopen frågar en gång i sekunden medan appen startar,
    # och -S skriver ut varje misslyckat försök. Journalen fylldes då med
    # "Recv failure" mitt i en LYCKAD deploy, vilket lär en att läsa förbi
    # röda rader. Utfallet loggas i stället en gång, efter loopen.
    ID=$(docker compose "${COMPOSE_ARGS[@]}" ps -q svky) || break
    if korande_app "$ID" "$NY" "$IMAGE_ID" "$HASH" && curl -fs -o /dev/null -m 3 "$HALSA"; then
        if ! appens_wal "$ID"; then
            FEL="Staging svarar, men kontrollen av TJANS_PUBLICERING och läsbara WAL/SHM-filer föll."
            exit 1
        fi
        # Ingen notis vid lyckad uppdatering. Den sker vid varje push till
        # main, och policyns nivå "titta idag" kräver handpåläggning - det
        # gör en lyckad deploy inte. En kanal som mest bär bra nyheter
        # slutar man öppna. Journalen har raden.
        BYTER_ENV=0
        logga "Staging kör $NY"
        exit 0
    fi
    sleep 1
done

# Staging rullas INTE tillbaka. Det är platsen där en trasig version ska få
# synas, ingen drabbas, och en återgång hade städat bort just det man
# behöver läsa. Föregående env-fil ligger kvar som .forra för den som ändå
# vill backa för hand.
docker compose "${COMPOSE_ARGS[@]}" logs --tail=60 svky || true
exit 1
