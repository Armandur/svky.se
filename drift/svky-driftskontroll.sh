#!/usr/bin/env bash
# Gemensamma kontroller för staginguppdatering och promotering.

natfel() {
    local fel=${1,,}
    [[ "$fel" =~ no\ such\ host|could\ not\ resolve|temporary\ failure\ in\ name\ resolution|network\ is\ unreachable|connection\ (refused|reset|timed\ out)|i/o\ timeout|tls\ handshake\ timeout|context\ deadline\ exceeded ]]
}

commitbesked() {
    local commit=$1 amne origin gitkatalog objektlokalt head svar
    if ! amne=$(git log -1 --format=%s "$commit" -- 2>/dev/null); then
        # Läs vid behov ämnesraden från origin i en tillfällig Git-katalog.
        # HEAD, referenser och index i utcheckningen lämnas orörda.
        gitkatalog="$TMP/amnesrad.git"
        amne="ämnesraden gick inte att läsa"
        if origin=$(git remote get-url origin 2>/dev/null) &&
            head=$(git rev-parse --verify HEAD) &&
            objektlokalt=$(git rev-parse --path-format=absolute --git-path objects) &&
            git init -q --bare "$gitkatalog" &&
            printf '%s\n' "$objektlokalt" > "$gitkatalog/objects/info/alternates"; then
            if svar=$(GIT_TERMINAL_PROMPT=0 timeout 10s git --git-dir="$gitkatalog" \
                fetch -q --no-tags --negotiation-tip="$head" "$origin" "$commit" 2>&1); then
                amne=$(git --git-dir="$gitkatalog" log -1 --format=%s "$commit" --)
            elif natfel "$svar"; then
                amne="nätfel vid läsning av ämnesraden"
            fi
        fi
    fi
    printf '%s (%s)' "${commit:0:8}" "$amne"
}

driftrevision() {
    local revision=$1 lage=$2 head lokal kandidat
    [[ "$revision" =~ ^[0-9a-f]{40}$ ]] || {
        echo "Den verifierade imagen saknar en giltig OCI-revision."
        return 44
    }
    head=$(git rev-parse --verify HEAD) || {
        echo "Kunde inte läsa utcheckningens HEAD."
        return 46
    }
    [ "$head" = "$revision" ] && return 0
    lokal=$(commitbesked "$head")
    kandidat=$(commitbesked "$revision")
    printf 'Utcheckningen har %s. Stagingkandidaten har %s. ' "$lokal" "$kandidat"
    if [ "$lage" = "promotering" ]; then
        if git merge-base --is-ancestor "$revision" "$head" 2>/dev/null; then
            echo "Utcheckningen ligger före staging. Uppdatera och prova staging före promotering."
        else
            echo "Synka utcheckningen och staging till samma commit före promotering."
        fi
        return 1
    fi
    local -a historik=(git)
    if ! git cat-file -e "$revision^{commit}" 2>/dev/null && [ -d "$TMP/amnesrad.git" ]; then
        historik=(git --git-dir="$TMP/amnesrad.git")
    fi
    if "${historik[@]}" merge-base --is-ancestor "$head" "$revision" 2>/dev/null; then
        echo "Kör Hämta driftkod och försök sedan uppdatera staging igen."
        return 42
    fi
    if "${historik[@]}" merge-base --is-ancestor "$revision" "$head" 2>/dev/null; then
        echo "Bygget för $lokal är inte klart. Vänta, timern försöker igen."
        return 43
    fi
    echo "Kunde inte visa att utcheckningen och imagen följer samma historik. Kontrollera driftkoden."
    return 46
}

# Läs de faktiska filerna och jämför med Git, inklusive arbetskopian.
# Compose kör sedan mot kopian med utcheckningen som projektkatalog.
fast_driftfil() {
    local revision=$1 fil=$2 kopia=$3
    if ! git show "$revision:$fil" > "$kopia" || ! cmp -s "$fil" "$kopia"; then
        echo "Driftfilen $fil avviker från $(commitbesked "$revision")."
        return 1
    fi
}

compose_appkontroll() {
    local digest=$1 datakatalog=$2
    shift 2
    # Compose visar miljön inklusive hemligheter. Läs JSON via röret.
    docker compose "$@" config --format json 2>/dev/null |
        python3 -c '
import json
import sys

try:
    app = json.load(sys.stdin)["services"]["svky"]
except (KeyError, ValueError):
    sys.exit("Compose kunde inte läsa tjänsten svky.")

digest, datakatalog = sys.argv[1:]
if app.get("image") != digest or app.get("build"):
    sys.exit("Effektiv Compose använder inte kandidatens digest för svky.")
env = app.get("environment", {})
if env.get("TJANS_PUBLICERING") != "1":
    sys.exit("Effektiv Compose saknar TJANS_PUBLICERING=1 för svky.")
if env.get("DATABASE_PATH", "data/links.db") not in {"data/links.db", "./data/links.db", "/app/data/links.db"}:
    sys.exit("Effektiv Compose använder en annan databas än links.db i /app/data.")
mounts = {m["target"]: m for m in app.get("volumes", [])}
data = mounts.get("/app/data", {})
status = mounts.get("/app/tjanstestatus", {})
if data.get("type") != "bind" or data.get("source") != datakatalog or data.get("read_only"):
    sys.exit("Effektiv Compose måste montera rätt datakatalog skrivbart i /app/data.")
if status.get("type") != "volume" or not status.get("read_only"):
    sys.exit("Effektiv Compose saknar en skrivskyddad statusvolym i /app/tjanstestatus.")
' "$digest" "$datakatalog"
}

compose_apphash() {
    local svar
    svar=$(docker compose "$@" config --hash svky 2>/dev/null) || return 1
    [[ "$svar" =~ ^svky[[:space:]]+([0-9a-f]{64})$ ]] || return 1
    printf '%s\n' "${BASH_REMATCH[1]}"
}

image_revision() {
    docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$1"
}

korande_app() {
    local id=$1 digest=$2 image_id=$3 hash=$4
    [ -n "$id" ] || return 1
    [ "$(docker inspect --format '{{.State.Running}} {{.Config.Image}} {{.Image}} {{index .Config.Labels "com.docker.compose.config-hash"}}' "$id")" \
        = "true $digest $image_id $hash" ]
}

appens_wal() {
    docker exec "$1" sh -ec '
        test "$TJANS_PUBLICERING" = 1 &&
        test -f /app/data/links.db-wal && test -r /app/data/links.db-wal &&
        test -f /app/data/links.db-shm && test -r /app/data/links.db-shm
    '
}

observerad_version() {
    local id lista
    lista=$(docker ps -aq --filter "label=com.docker.compose.project=$1" \
        --filter "label=com.docker.compose.service=svky" \
        --filter "label=com.docker.compose.oneoff=False") || return 1
    if [ -z "$lista" ]; then
        echo "ingen appcontainer"
    else
        while IFS= read -r id; do
            docker inspect --format '{{.Config.Image}} ({{.State.Status}})' "$id" || return 1
        done <<< "$lista"
    fi
}
