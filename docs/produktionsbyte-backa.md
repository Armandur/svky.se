# Backa produktionsbytet

Använd Bash-sessionen från körlistan.

## Återuppta efter ett SSH-avbrott

Om SSH bryts, öppna en ny Bash-session. Använd sökvägen som steget skrev ut. Tillståndsfilen har läge `600`.
Fel ägare, läge eller filtyp betyder att du ska utreda filen innan du läser in den. Kontrollera aktuell drift innan du fortsätter.

```bash
stopp() { printf 'STOPP. %s\n' "$*" >&2 && return 1; }
cd ~/svk-short
umask 077
unset SVKY_IMAGE SVKY_PROD_TARGETS_DIR SVKY_STAGING_TARGETS_DIR COMPOSE_FILE COMPOSE_PROJECT_NAME
read -rp 'Reservkatalog: ' reserv
test ! -L "$reserv/tillstand.sh" &&
    test "$(stat -c '%a:%u' "$reserv/tillstand.sh")" = "600:$(id -u)" &&
    source "$reserv/tillstand.sh" || stopp 'Kontrollera tillståndsfilen.'
```

## Backa driftkoden

Stoppa stagingtimern före återgången. Vänta tills ett eventuellt pågående uppdateringsjobb avslutar. Appen och Caddy kör vidare.
Backvägen förutsätter att de två produktionsenheterna tillkom vid denna utrullning.
Om de fanns tidigare, behåll enheterna och återställ deras tidigare lägen med systemctl.

Lös HEAD är avsiktlig. Då läser tjänsterna den återställda driftkoden. Byt tillbaka till `main` först inför nästa godkända försök.

Vänta vid `active`, `activating` eller `deactivating` för stagingjobbet. Fortsätt först efter `inactive` eller `failed`.

```bash
printf 'Reservkatalog: %s\n' "$reserv"
sudo systemctl stop svky-staging-uppdatera.timer
systemctl is-active svky-staging-uppdatera.service
```

```bash
sudo systemctl disable --now svky-begaran-{godkann,aterkalla}-mal-produktion.path &&
    sudo rm -f /etc/systemd/system/svky-begaran-{godkann,aterkalla}-mal-produktion.path &&
    git switch --detach "$(cat "$reserv/git-fore")" &&
    sudo systemctl start svky-begaran-rulla-ut.service &&
    test "$(cat /var/lib/svky/utrullat)" = "$(cat "$reserv/git-fore")" || stopp 'Utrullningen återgick inte.'
systemctl is-active svky-driftyta.service
```

Vid en annan utrullningsrevision eller inaktiv driftyta, rätta återgången. Kontrollera stagingknapparna i driftytan.
Låt timern stå still tills gammal driftkod och stagingkandidat åter hör ihop. Starta den då igen.

## Backa appen

Om schemalistan ser likadan ut försöker skriptet återställa app och env automatiskt.
Kontrollera då föregående digest och schemalistan från steg 1. Kräv även frisk app, frisk samling och rätt kortlänk.
Skriptet vägrar backa automatiskt om migrationerna ändrade schemat. Läs lägesbeskedet och jämför hela schemalistan med provet.

Om föregående image klarade skrivprovet mot exakt samma schema kan du backa appen med den uppgraderade databasen kvar.
Vid delvis migrerat schema behöver du först prova just det schemat på en kopia. Om provet faller, välj återläsning.
Efter steg 6 följer du [Caddys backväg](#backa-caddy) före appens backväg.

```bash
printf 'Reservkatalog: %s\n' "$reserv"
"${prod[@]}" stop publicerare &&
    korande=$("${prod[@]}" ps -q --status running publicerare) && test -z "$korande" &&
    install -m 600 "$reserv/.env" .env &&
    "${prod[@]}" up -d --no-deps --no-build --pull never svky &&
    (docker inspect -f '{{.Image}}' "$("${prod[@]}" ps -q svky)" | diff - "$reserv/app-image-id") ||
    stopp 'Appen återgick inte till tidigare image.'
```

Om diffen visar fel image eller appen saknar hälsa, rätta återgången. Kontrollera kortlänk och samling på nytt.
Om du väljer återläsning förlorar du ändringar efter backuptidpunkten. Stoppa app, publicerare och eventuella andra skrivare först.
Fel schema, annat än `ok` eller en container som ännu kör stoppar återläsningen.

```bash
printf 'Reservkatalog: %s\n' "$reserv"
read -rp 'Exakt backupfil från promoteringen: ' backup
(
    set -Ee -o pipefail
    trap 'stopp "Återläsningen stannade vid rad $LINENO: $BASH_COMMAND"' ERR
    test -s "$backup"
    sqlite3 -readonly "$backup" 'PRAGMA integrity_check' | grep -x ok
    sqlite3 -readonly "$backup" 'SELECT version FROM schema_version ORDER BY version' | diff - "$reserv/schema-fore"
    "${prod[@]}" stop publicerare svky
    korande=$("${prod[@]}" ps -q --status running publicerare svky)
    test -z "$korande"
    sparad_db=$(mktemp -d "$reserv/databas-fore-aterlasning.XXXXXX")
    printf 'Sparar aktuell databas under %s\n' "$sparad_db"
    sudo install -m 600 data/links.db "$sparad_db/links.db"
    for fil in data/links.db-{wal,shm}; do
        if [[ -e "$fil" ]]; then sudo install -m 600 "$fil" "$sparad_db/"; fi
    done
    sudo install -m 0644 "$backup" data/links.db.aterlasning
    sudo chown "$(cat "$reserv/db-agare")" data/links.db.aterlasning
    sudo rm -f data/links.db-{wal,shm}
    sudo mv -f data/links.db.aterlasning data/links.db
    sqlite3 -readonly data/links.db 'PRAGMA integrity_check' | grep -x ok
    sqlite3 -readonly data/links.db 'SELECT version FROM schema_version ORDER BY version' | diff - "$reserv/schema-fore"
    install -m 600 "$reserv/.env" .env
    "${prod[@]}" up -d --no-deps --no-build --pull never svky
)
```

Efter start ska föregående image, kortlänk och samling svara.
En återläst fil med `0600` stoppar publiceraren. Kontrollera rättigheterna igen vid nästa appbyte.


## Backa Caddy

Stoppa publiceraren först. Starta bara Caddy med den sparade basfilen, Compose-filen och exakt samma lokala image.
Behåll den fungerande appen och båda Caddy-volymerna. En tom image-referens eller felkod stoppar återgången.

```bash
printf 'Reservkatalog: %s\n' "$reserv"
"${prod[@]}" stop publicerare &&
    korande=$("${prod[@]}" ps -q --status running publicerare) && test -z "$korande" &&
    read -r tidigare_ref tidigare_id < "$reserv/caddy-image" && test -n "$tidigare_id" &&
    test "$(docker image inspect -f '{{.Id}}' "$tidigare_id")" = "$tidigare_id" &&
    reservtagg="svky-caddy-fore:${tidigare_id:7:12}" && docker tag "$tidigare_id" "$reservtagg" &&
    printf 'services:\n  caddy:\n    image: %s\n    volumes:\n      - "%s:/etc/caddy/Caddyfile:ro"\n' \
        "$reservtagg" "$reserv/Caddyfile" > "$reserv/caddy-backa.yml" &&
    docker compose --project-directory "$PWD" -p svk-short --env-file .env \
        -f "$reserv/docker-compose.yml" -f "$reserv/caddy-backa.yml" up -d --no-deps --no-build --pull never caddy ||
    stopp 'Kontrollera att publiceraren stannat och att föregående Caddy-image finns.'
docker inspect -f '{{.Image}}' "$("${prod[@]}" ps -q caddy)" | diff - <(printf '%s\n' "$tidigare_id")
```

Om diffen visar fel image-ID, rätta återgången. Upprepa kontrollerna för båda HTTPS-värdarna och kortlänken.
Läs om Caddys ID före ett nytt försök. Ett tomt ID betyder att Caddy saknas eller står stilla.

```bash
caddy_id=$("${prod[@]}" ps -q caddy) && test -n "$caddy_id" &&
    caddy_forprov=0 && spara_tillstand || stopp 'Kunde inte spara Caddys nya container-ID.'
```
