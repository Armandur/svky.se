# Ta tjänstevägar och Bibelord till produktion

Kör stegen i ordning på svky-servern i samma Bash-session. Stanna vid `STOPP` eller annat kommandofel och följ stegets backväg.
Planera ett kort avbrott i steg 6 när Compose återskapar Caddy. Det steget påverkar all publik trafik.

## 1. Spara det som kör

1. Kontrollera Compose-versionen och att Git har en ren arbetskopia. Utdata från `git status` betyder lokala ändringar.
   Om Compose är äldre än 5.5.0, stoppa och fråga driftansvarig.
   Docker rättade hashberäkningen för `env_file` i Compose 5.5.0. [Docker Compose 5.5.0](https://github.com/docker/compose/releases/tag/v5.5.0)
   Annat än `700` på reservkatalogen eller `600` på kopiorna betyder att du behöver rätta behörigheten.
   Färre än sex verktyg eller en diff för utrullningsrevisionen stoppar steget.

   ```bash
   stopp() { printf 'STOPP. %s\n' "$*" >&2 && return 1; }
   cd ~/svk-short || stopp 'Fel arbetskatalog.'
   umask 077
   unset SVKY_IMAGE SVKY_PROD_TARGETS_DIR SVKY_STAGING_TARGETS_DIR COMPOSE_FILE COMPOSE_PROJECT_NAME
   for verktyg in git docker sqlite3 jq curl python3
   do
       command -v "$verktyg" || { stopp "Verktyget saknas: $verktyg"; break; }
   done
   composeversion=$(docker compose version --short) &&
       composeversion=${composeversion#v} && printf '%s\n' "$composeversion" &&
       [[ "$composeversion" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] &&
       test "$(printf '%s\n' 5.5.0 "$composeversion" | sort -V | head -n 1)" = 5.5.0 ||
       stopp 'Compose kräver minst 5.5.0. Fråga driftansvarig.'
   gitlage=$(git status --short --untracked-files=no) && test -z "$gitlage" || stopp "Kontrollera Git: $gitlage"
   reserv=$(mktemp -d "$HOME/svky-fore-byte.XXXXXX")
   printf '%s\n' "$reserv"
   prod=(docker compose --project-directory "$PWD" -p svk-short -f docker-compose.yml --env-file .env)
   staging=(docker compose --project-directory "$PWD" -p svky-staging -f docker-compose.staging.yml --env-file .env.staging)
   git rev-parse HEAD > "$reserv/git-fore"
   sudo cat /var/lib/svky/utrullat > "$reserv/utrullat-fore"
   cmp "$reserv/git-fore" "$reserv/utrullat-fore" || stopp 'HEAD och installerad driftkod avviker.'
   install -m 600 .env Caddyfile docker-compose.yml "$reserv/"
   stat -c '%a %n' "$reserv" "$reserv"/{.env,Caddyfile,docker-compose.yml}
   ```

2. Spara körande image och lagring. Om någon container saknas ger `docker inspect` fel.
   Projektet ska vara `svk-short`. `/data` och `/config` ska visa respektive volymnamn nedan.
   Om innehållet i Caddys monterade fil skiljer sig från kopian stoppar du bytet.

   ```bash
   app_id=$("${prod[@]}" ps -q svky)
   caddy_id=$("${prod[@]}" ps -q caddy)
   docker inspect -f '{{.State.Running}} {{index .Config.Labels "com.docker.compose.project"}}' "$app_id" "$caddy_id"
   docker exec "$caddy_id" cat /etc/caddy/Caddyfile | cmp -s - "$reserv/Caddyfile" || stopp 'Körande Caddy använder en annan Caddyfile.'
   docker inspect -f '{{.Config.Image}}' "$app_id" | tee "$reserv/app-digest"
   grep -xF "SVKY_IMAGE=$(cat "$reserv/app-digest")" "$reserv/.env" || stopp 'Körande app och env-filen anger olika image.'
   grep -Ex '.+@sha256:[0-9a-f]{64}' "$reserv/app-digest" || stopp 'Föregående app saknar digest.'
   docker image inspect "$(cat "$reserv/app-digest")" --format '{{.Id}}' | tee "$reserv/app-image-id"
   docker inspect -f '{{.Image}}' "$app_id" | diff - "$reserv/app-image-id"
   docker inspect -f '{{.Config.Image}} {{.Image}}' "$caddy_id" | tee "$reserv/caddy-image"
   docker inspect -f '{{range .Mounts}}{{println .Destination .Type .Name}}{{end}}' "$caddy_id" | tee "$reserv/caddy-volymer"
   grep -xF '/data volume svk-short_caddy_data' "$reserv/caddy-volymer" || stopp 'Fel certifikatvolym på /data.'
   grep -xF '/config volume svk-short_caddy_config' "$reserv/caddy-volymer" || stopp 'Fel konfigurationsvolym på /config.'
   docker exec "$caddy_id" caddy version | tee "$reserv/caddy-version"
   read -r caddyversion _ < "$reserv/caddy-version" &&
       [[ "$caddyversion" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] &&
       test "$(printf '%s\n' v2.11.9 "$caddyversion" | sort -V | tail -n 1)" = v2.11.9 ||
       stopp 'Körande Caddy är nyare än 2.11.9 eller saknar giltigt versionsbesked.'
   sqlite3 -readonly data/links.db 'SELECT version FROM schema_version ORDER BY version' | tee "$reserv/schema-fore"
   test -s "$reserv/schema-fore" || stopp 'Schemalistan är tom.'
   stat -c '%u:%g' data/links.db > "$reserv/db-agare"
   ```

   Kräv `true svk-short` för båda containrarna. En tom schemalista, feldigest eller avvikande image-ID stoppar bytet.
   Stoppa om Caddy är nyare än `2.11.9`, eller om du saknar ett tydligt versionsbesked.
   Behåll båda lokala image-ID:n under hela arbetet. Caddys två volymer innehåller bland annat certifikat och konton.

3. Ange en känd kortkod, dess förväntade Location och en aktiv samlingskod. Använd inga adresser som innehåller hemligheter.

   ```bash
   read -rp 'Kortkod: ' kortkod
   read -rp 'Förväntad Location: ' kortmal
   read -rp 'Samlingskod: ' samling
   kortlank() {
       curl -fsS -o /dev/null -w '%{http_code}\n%header{location}\n' "https://svky.se/$kortkod" |
           diff - <(printf '302\n%s\n' "$kortmal") || stopp 'Kortlänken ger fel status eller Location.'
   }
   kontrollera_dbratt() {
       local fil
       stat -Lc '%A %n' data | grep -E '^d.{8}[xt] ' ||
           { stopp 'data kräver x för other. Kör sudo chmod o+x data.'; return 1; }
       for fil in data/links.db{,-wal,-shm}; do
           test -f "$fil" || { stopp "$fil saknas. Kontrollera TJANS_PUBLICERING och WAL."; return 1; }
           stat -Lc '%A %n' "$fil" | grep -E '^.{7}r' ||
               { stopp "$fil kräver r för other. Kör sudo chmod o+r $fil."; return 1; }
       done
   }
   spara_tillstand() {
       local fil namn
       fil=$(mktemp "$reserv/tillstand.XXXXXX") || { stopp 'Kunde inte skapa tillståndsfilen.'; return 1; }
       {
           for namn in reserv prod staging kortkod kortmal samling commit kandidat caddy_id app_id staging_id ny_caddy caddy_forprov bibel; do
               declare -p "$namn" 2>/dev/null || continue
           done
           declare -f stopp kortlank kontrollera_dbratt spara_tillstand
       } > "$fil" && mv -f "$fil" "$reserv/tillstand.sh" || stopp 'Kunde inte spara tillståndet.'
   }
   spara_tillstand
   kortlank
   curl -fsS -o /dev/null -w '%{http_code}\n' "https://svky.se/$samling"
   ```

   En diff visar fel status eller Location. Samlingen ska ge `200`. Kontrollera även att sidan visar rätt samling.

Om SSH bryts, [läs in tillståndet i en ny Bash-session](produktionsbyte-backa.md#återuppta-efter-ett-ssh-avbrott).

**Backväg.** Avbryt om någon kontroll faller. Produktionen kör vidare. Behåll kopiorna åtkomstskyddade inför nästa försök.

## 2. Hämta och rulla ut driftkod

1. Ange fullständig commit och digest för den version du ska prova i staging. Hämta värdena från det granskade bygget.
   Klicka **Hämta driftkod** i driftytan. Stoppa om HEAD avviker från den granskade commiten.

   ```bash
   printf 'Reservkatalog: %s\n' "$reserv"
   read -rp 'Granskad commit: ' commit
   read -rp 'Granskad image med digest: ' kandidat
   [[ "$commit" =~ ^[0-9a-f]{40}$ && "$kandidat" =~ @sha256:[0-9a-f]{64}$ ]] &&
       test "$(git rev-parse HEAD)" = "$commit" &&
       spara_tillstand || stopp 'Kontrollera commit, kandidat och tillståndsfil.'
   ```

2. Klicka **Rulla ut drift/**, som installerar driftkoden. Vänta tills driftytan kommer tillbaka.
   En annan revision, skillnad i installerade filer, `disabled` eller `inactive` stoppar steget.

   ```bash
   test "$(cat /var/lib/svky/utrullat)" = "$commit" || stopp 'Fel installerad revision.'
   cmp drift/svky-driftyta.py /usr/local/bin/svky-driftyta &&
       cmp drift/systemd/svky-begaran-promotera.service /etc/systemd/system/svky-begaran-promotera.service ||
       stopp 'Installerad driftyta eller promotortjänst avviker.'
   for enhet in svky-begaran-{godkann,aterkalla}-mal-produktion.path; do
       cmp "drift/systemd/$enhet" "/etc/systemd/system/$enhet" &&
           systemctl is-enabled "$enhet" && systemctl is-active "$enhet" ||
           { stopp "Fel installerad enhet eller driftläge: $enhet"; break; }
   done
   ```

   `cmp` ska vara tyst. Varje path-enhet ska ge `enabled` och `active`.
   Trasig Compose i ena miljön kan låsa båda miljöernas måldelar i driftytan.
   Kontrollera därför båda konfigurationerna även om bara stagingdelen visar fel.

3. Uppdatera staging via driftytan. Staginguppdateraren använder koderna nedan. Promoteringen gör en egen kontroll och avbryter med felbesked.

   | Kod | Vad staging hittade | Gör så här |
   | --- | --- | --- |
   | 42 | Utcheckningen ligger efter imagen. | Kör Hämta driftkod. Bekräfta granskad commit och rulla ut driftkoden. Försök sedan igen. |
   | 43 | Utcheckningen ligger före imagen. | Vänta på bygget. Låt timern försöka igen och prova staging när rätt version kör. |
   | 44 | Imagen saknar giltig OCI-revision. | Stoppa. Kontrollera byggstegets revisionsetikett och invänta en ny signerad image. |
   | 45 | Docker eller registret gav inget användbart svar om imagen. | Läs loggen och rätta felet innan du försöker igen. |
   | 46 | Git-historiken eller driftfilerna avviker. | Jämför HEAD, kandidatens revision och filerna mot Git. Lös avvikelsen innan du försöker igen. |
   | 47 | Docker eller registret gav nätfel. | Kontrollera nät och DNS utifrån journalen. Försök igen när anslutningen fungerar. |

   ```bash
   systemctl show -p ExecMainStatus svky-staging-uppdatera.service
   journalctl -u svky-staging-uppdatera.service -n 40 --no-pager
   ```

   Kräv att körande staging matchar steg 3. Prova staging över tailnet före bytet.

**Backväg.** Följ [driftkodens backväg](produktionsbyte-backa.md#backa-driftkoden) om driftytan faller.

## 3. Förprova kandidat och backup

1. Pausa stagingtimern efter att du provat staging. Låt ett pågående jobb avsluta innan du fortsätter.
   Starta inga manuella uppdateringar eller hämtningar av driftkod förrän appbytet är klart.

   ```bash
   printf 'Reservkatalog: %s\n' "$reserv"
   sudo systemctl stop svky-staging-uppdatera.timer
   systemctl is-active svky-staging-uppdatera.service
   "${prod[@]}" config -q
   "${staging[@]}" config -q
   staging_id=$("${staging[@]}" ps -q svky)
   docker inspect -f '{{.Config.Image}}' "$staging_id" | diff - <(printf '%s\n' "$kandidat")
   docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$kandidat" | diff - <(git rev-parse HEAD)
   test "$(git rev-parse HEAD)" = "$commit" && spara_tillstand || stopp 'Kontrollera HEAD och tillståndsfilen.'
   ```

   Ett aktivt stagingjobb, Compose-fel, tom revision eller diff stoppar steget. `config -q` skriver inga miljövärden.

2. Prova den skarpa grinden utan att byta app. Kräv loggrader för godkänd signatur, backup, namninventering och torrkörning.

   ```bash
   drift/svky-promotera.sh
   ```

   `AVBRUTET` eller felkod stoppar steget. Kontrollera stagingcontainern om Compose-hashen avviker.
   En timerkapplöpning har tidigare lämnat staging utan `TJANS_PUBLICERING=1`. Läs värdet i containern och kontrollera WAL.

   ```bash
   "${staging[@]}" exec -T svky printenv TJANS_PUBLICERING | grep -x 1 || stopp 'Stagingappen saknar TJANS_PUBLICERING=1.'
   "${staging[@]}" exec -T svky ls -l /app/data/links.db-{wal,shm}
   ```

   Tomt värde, annat än `1` eller saknade sidofiler betyder fel. Återskapa då bara stagingappen.
   Gör samma sak vid hashfel efter en Compose-uppgradering. Prova staging igen före nästa steg.

   ```bash
   "${staging[@]}" up -d --force-recreate --no-deps --no-build --pull never svky
   staging_id=$("${staging[@]}" ps -q svky)
   docker inspect -f '{{.Config.Image}}' "$staging_id" | diff - <(printf '%s\n' "$kandidat")
   spara_tillstand
   drift/svky-promotera.sh
   ```

3. Ta en egen konsekvent backup för startprovet. Namninventeringen ska godkänna den och `integrity_check` ska ge `ok`.
   Felkod eller en listad namnkrock stoppar bytet. Välj vilken post eller appväg som ska behålla adressen.
   Inaktiva poster reserverar också koden. Planera namnbytet separat. Ta en ny backup efter rättelsen och kör om förprovet.

   ```bash
   prov=$(mktemp -d "$reserv/migration.XXXXXX")
   sqlite3 -readonly data/links.db ".backup '$prov/links.db'"
   sqlite3 "$prov/links.db" 'PRAGMA journal_mode=DELETE'
   sqlite3 -readonly "$prov/links.db" 'PRAGMA integrity_check'
   docker run --rm --pull never --network none --read-only --user "$(id -u):$(id -g)" \
       -v "$prov/links.db:/backup.db:ro" --entrypoint python "$kandidat" -B -m app.namninventering /backup.db
   ```

4. Kör appens uppstart på kopian. Prova att skriva en länk och en samling med båda appversionerna.
   Fel vid initiering, skrivning eller återläsning ger felkod. Båda körningarna ska visa `Skrivprov OK`.

```bash
migreringsprov() {
    docker run --rm -i --pull never --network none --read-only --user "$(id -u):$(id -g)" \
        -e DATABASE_PATH=/prov/links.db -v "$prov:/prov" --entrypoint python "$1" -B - "$2" <<'PY'
import sys
from app.database import get_db, init_db
init_db()
suffix = sys.argv[1]
link = "korlisteprov-lank-" + suffix
bundle = "korlisteprov-samling-" + suffix
with get_db() as db:
    db.execute("INSERT INTO links(code, target_url) VALUES (?, ?)", (link, "https://example.org/"))
    db.execute("INSERT INTO bundles(code, name) VALUES (?, ?)", (bundle, "Körlisteprov"))
with get_db() as db:
    assert db.execute("SELECT target_url FROM links WHERE code=?", (link,)).fetchone()[0] == "https://example.org/"
    assert db.execute("SELECT name FROM bundles WHERE code=?", (bundle,)).fetchone()[0] == "Körlisteprov"
print("Skrivprov OK")
PY
}
migreringsprov "$kandidat" ny &&
    migreringsprov "$(cat "$reserv/app-digest")" gammal &&
    (sqlite3 -readonly "$prov/links.db" 'SELECT version FROM schema_version ORDER BY version' | tee "$reserv/schema-provat") &&
    (grep -xE '17|18|19' "$reserv/schema-provat" | diff - <(printf '17\n18\n19\n')) &&
    (sqlite3 -readonly "$prov/links.db" 'PRAGMA integrity_check' | grep -x ok) || stopp 'Migreringsprovet föll.'
```

Saknat migrationsnummer eller annat än `ok` stoppar bytet. Migration 17 fyller namnkatalogen och skyddar namn med triggers.
Migration 18 skapar revision 0. Migration 19 lägger till tjänsternas admin- och historiktabeller.

**Backväg.** Avbryt vid fel. Kopian påverkar aldrig produktionsdatabasen. Behåll den privat tills du utrett felet.
Starta stagingtimern igen om driftkod och staging är i fas.

## 4. Byt app

Kontrollera HEAD och kandidat igen direkt före bytet. Gör om förprovet vid en diff, annan container eller annan digest.

```bash
printf 'Reservkatalog: %s\n' "$reserv"
test "$(git rev-parse HEAD)" = "$commit" &&
    test -n "$staging_id" && test "$("${staging[@]}" ps -q svky)" = "$staging_id" &&
    (docker inspect -f '{{.Config.Image}}' "$staging_id" | diff - <(printf '%s\n' "$kandidat")) &&
    drift/svky-promotera.sh --ja || stopp 'Kontrollera HEAD, stagingcontainer och promotorns logg.'
```

Skriptet verifierar signatur, driftfiler, effektiv Compose, körande container och namninventering igen.
Det sparar en färsk integritetskontrollerad backup. Skriv upp den exakta sökväg som skriptet visar.
Skriptet byter bara appen och ska avsluta med `Produktionen kör` följt av rätt digest. `AVBRUTET` eller `FEL` stoppar bytet.

**Backväg.** Följ [appens backväg](produktionsbyte-backa.md#backa-appen) vid fel i bytet.

## 5. Verifiera appen

En annan digest, en annan schemalista eller utebliven `200` från `/healthz` stoppar nästa steg.
En diff från kortlänken visar fel status eller Location. Samlingen ska ge `200` och visa rätt innehåll.

```bash
printf 'Reservkatalog: %s\n' "$reserv"
app_id=$("${prod[@]}" ps -q svky)
spara_tillstand
docker inspect -f '{{.Config.Image}}' "$app_id" | diff - <(printf '%s\n' "$kandidat")
sqlite3 -readonly data/links.db 'SELECT version FROM schema_version ORDER BY version' | diff - "$reserv/schema-provat"
curl -fsS -o /dev/null -w '%{http_code}\n' https://svky.se/healthz
kortlank
curl -fsS -o /dev/null -w '%{http_code}\n' "https://svky.se/$samling"
docker exec "$app_id" printenv TJANS_PUBLICERING | grep -x 1 || stopp 'Produktionsappen saknar TJANS_PUBLICERING=1.'
docker exec "$app_id" ls -l /app/data/links.db-{wal,shm}
kontrollera_dbratt
```

Kräv `TJANS_PUBLICERING=1` och båda sidofilerna. Compose kör publiceraren som root med `cap_drop: [ALL]`.
Kontrollera `x` för other på `data` och `r` för other på alla tre databasfiler.
Kontrollen ger `STOPP` med filnamn och chmod-kommando om en rättighet saknas. Rätta och kontrollera igen.

```bash
sudo chmod o+x data
sudo chmod o+r data/links.db{,-wal,-shm}
kontrollera_dbratt
```

SQLite skapar nya sidofiler vid omstart. Kör rättighetskontrollen efter omstart eller återläsning.
När appen och filerna klarar proven kan du starta stagingtimern. Om timern visar `inactive` efter start, rätta felet.

```bash
sudo systemctl start svky-staging-uppdatera.timer
systemctl is-active svky-staging-uppdatera.timer
```

**Backväg.** Vid kvarstående appfel, följ [appens backväg](produktionsbyte-backa.md#backa-appen). Vid fel i tjänsteberedskapen, lämna Caddy i det gamla läget.

## 6. Byt Caddy och starta publiceraren

1. Kontrollera att Caddy fortfarande har samma ID som före appbytet och att appen kör kandidatens digest.
   En saknad socketmontering, fel registerkatalog eller avvikande certifikatvolym stoppar steget.
   Behåll `svk-short_caddy_data` och `svk-short_caddy_config`.
   Ett streck på läspositionen för other innebär att publiceraren saknar läsrätt till Caddyfile. Rätta med `chmod o+r Caddyfile`.

   ```bash
   printf 'Reservkatalog: %s\n' "$reserv"
   ny_caddy=caddy:2.11.9-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0
   caddy_forprov=0
   test -n "$caddy_id" && test "$("${prod[@]}" ps -q caddy)" = "$caddy_id" &&
       test -n "$kandidat" && test -n "$app_id" && test "$("${prod[@]}" ps -q svky)" = "$app_id" &&
       (docker inspect -f '{{.State.Running}} {{.Config.Image}}' "$app_id" | grep -xF "true $kandidat") &&
       kontrollera_dbratt &&
       (stat -c '%A %n' Caddyfile | grep -E '^.{7}r') &&
       ("${prod[@]}" config --format json | jq -e --arg image "$ny_caddy" '
       . as $c | .name == "svk-short" and
       .services.caddy.image == $image and
       ([.services.caddy.volumes[] | select(.target == "/data" or .target == "/config" or .target == "/run/svky-caddy")
           | {key: .target, value: $c.volumes[.source].name}] | from_entries) ==
       {"/data":"svk-short_caddy_data","/config":"svk-short_caddy_config","/run/svky-caddy":"svk-short_caddy_admin"} and
       any(.services.publicerare.volumes[]; .target == "/run/svky-caddy" and .source == "caddy_admin" and .read_only)') &&
       mal=$("${prod[@]}" config --format json | jq -er '.services.publicerare.volumes[] | select(.target == "/mal" and .read_only).source') &&
       stagingmal=$("${staging[@]}" --profile tjansteproxy config --format json | jq -er '.services.publicerare.volumes[] | select(.target == "/mal" and .read_only).source') &&
       test -n "$mal" && test -n "$stagingmal" &&
       mal=$(realpath -m "$mal") && stagingmal=$(realpath -m "$stagingmal") && test "$mal" != "$stagingmal" &&
       mkdir -p -m 755 -- "$mal" && test -w "$mal" && test ! -L "$mal/mal.json" &&
       (test -e "$mal/mal.json" || (set -o noclobber && printf '{}\n' > "$mal/mal.json")) &&
       jq -e '. == {}' "$mal/mal.json" &&
       chmod o+x "$mal" && chmod o+r "$mal/mal.json" &&
       caddy_forprov=1 && spara_tillstand || {
           caddy_forprov=0
           stopp 'Kontrollera kandidatdigest, databasrättigheter, Caddy och målregistret.'
       }
   ```

   Kräv `true` från båda JSON-kontrollerna. `SVKY_PROD_TARGETS_DIR` i `.env` styr katalogen. Förvalet är `./tjanstemal`.
   Utred ett befintligt register med innehåll innan du fortsätter. Skriv aldrig över dess mål.
   Compose skapar socketvolymen. Caddy skapar `/run/svky-caddy/admin.sock` i volymen när containern startar.

2. Hämta Caddys låsta image och bygg publiceraren medan gamla Caddy kör.
   Fel digest i Compose eller utebliven digest i `RepoDigests` stoppar före avbrottet. Detsamma gäller byggfel.
   Återskapa sedan bara Caddy. App-ID ska vara oförändrat. Saknad socket eller annan behörighet än `600 0:0` betyder fel.

   ```bash
   test "${caddy_forprov:-0}" = 1 && test -n "$ny_caddy" && test -n "$app_id" &&
       test "$("${prod[@]}" ps -q caddy)" = "$caddy_id" && test "$("${prod[@]}" ps -q svky)" = "$app_id" &&
       ("${prod[@]}" config --images caddy | grep -xF "$ny_caddy") &&
       "${prod[@]}" pull caddy &&
       (docker image inspect "$ny_caddy" --format '{{range .RepoDigests}}{{println .}}{{end}}' |
           grep -xF -e "caddy@${ny_caddy##*@}" -e "docker.io/library/caddy@${ny_caddy##*@}") &&
       "${prod[@]}" build publicerare &&
       "${prod[@]}" up -d --no-deps caddy &&
       ny_caddy_id=$("${prod[@]}" ps -q caddy) &&
       test -n "$ny_caddy_id" && test "$ny_caddy_id" != "$caddy_id" &&
       test "$("${prod[@]}" ps -q svky)" = "$app_id" &&
       (docker inspect -f '{{.Config.Image}}' "$ny_caddy_id" | grep -xF "$ny_caddy") &&
       ("${prod[@]}" exec -T caddy caddy version | grep -E '^v2\.11\.9 ') &&
       ("${prod[@]}" exec -T caddy sh -ec 'test -S /run/svky-caddy/admin.sock && stat -c "%a %u:%g" /run/svky-caddy/admin.sock' | grep -xF '600 0:0') &&
       (docker inspect -f '{{range .Mounts}}{{println .Destination .Type .Name}}{{end}}' "$ny_caddy_id" |
           grep -xE '/(data|config) volume svk-short_caddy_(data|config)' | sort |
           diff - <(grep -xE '/(data|config) volume svk-short_caddy_(data|config)' "$reserv/caddy-volymer" | sort)) ||
       stopp 'Caddy-bytet nådde inte klart. Kontrollera sista kommandot och körande container.'
   ```

   Kräv Caddy `v2.11.9`, tom volymdiff och en ny Caddy-container. En felaktig volymdiff betyder att du ska backa.

3. Kontrollera HTTPS med vanlig certifikatverifiering för båda värdarna. Ett certifikatfel eller fel status betyder att du ska backa.
   Kräv `200` från hälsa, `301` med bevarad sökväg och frågesträng från www samt kortlänkens `302` och Location.

   ```bash
   curl -fsS -o /dev/null -w '%{http_code}\n' https://svky.se/healthz
   curl -fsS -o /dev/null -w '%{http_code}\n%header{location}\n' 'https://www.svky.se/healthz?prov=1' |
       diff - <(printf '301\nhttps://svky.se/healthz?prov=1\n')
   kortlank
   ```

4. Starta publiceraren. Vänta högst 30 sekunder på status via appens montering.
   Om filen fortfarande saknas eller visar fel revision eller felmeddelande får du `STOPP`.
   Vid `unable to open database file` i publicerarens logg, följ rättighetskontrollen i steg 5.

   ```bash
   statusprov='.onskad_revision == 0 and .tillampad_revision == 0 and .aktiva_vagar == [] and .mal == {} and .fel == []
       and (now - (.kontrollerad | sub("\\.[0-9]+\\+00:00$"; "Z") | sub("\\+00:00$"; "Z") | fromdateiso8601) < 60)'
   if "${prod[@]}" up -d --no-deps --no-build publicerare &&
       timeout 30 bash -o pipefail -c '
           prov=$1
           shift
           until "$@" exec -T svky cat /app/tjanstestatus/status.json 2>/dev/null | jq -e "$prov" >/dev/null 2>&1
           do
               sleep 1
           done
           echo "Tom revision OK."
       ' _ "$statusprov" "${prod[@]}"
   then
       kortlank
   else
       stopp 'Tom revision uteblev. Läs publicerarens logg och sök efter unable to open database file. Vid filfel, kör sudo chmod o+x data och sudo chmod o+r data/links.db{,-wal,-shm}.'
   fi
   ```

   Läs loggen med `"${prod[@]}" logs --tail=40 publicerare`.

**Backväg.** Följ [Caddys backväg](produktionsbyte-backa.md#backa-caddy) vid fel i bytet eller publiceraren.

## 7. Starta och aktivera Bibelord

1. Förbered nyckelfilen när `svk-short_tjanster` finns. Ett saknat eller externt åtkomligt målnät stoppar starten.
   Ange nyckeln i den lokala editorn med avstängda säkerhetskopior. Stäng av eventuell terminalinspelning.

   ```bash
   printf 'Reservkatalog: %s\n' "$reserv"
   (docker network inspect -f '{{.Internal}} {{index .Labels "com.docker.compose.project"}}' svk-short_tjanster |
       grep -xF 'true svk-short') &&
       test ! -L bibelord-rss/.env.prod &&
       (test -e bibelord-rss/.env.prod || install -m 600 /dev/null bibelord-rss/.env.prod) &&
       chmod 600 bibelord-rss/.env.prod &&
       nano --ignorercfiles bibelord-rss/.env.prod &&
       stat -c '%a %n' bibelord-rss/.env.prod &&
       grep -q '^SVK_WEBAPI_KEY=.' bibelord-rss/.env.prod || stopp 'Kontrollera målnät och produktionsnyckel.'
   ```

   Lägg värdet på raden `SVK_WEBAPI_KEY=` i editorn. Kräv `true svk-short`, läge `600` och godkänd tyst nyckelkontroll.
   Skriv aldrig nyckeln i ett kommando. Skriv aldrig ut miljöfilen eller fullständig Compose-konfiguration.

2. Starta produktionsstacken. Felkod, tom cache eller RSS `503` betyder att du ska vänta med aktiveringen.
   Kontrollera första versen och en färsk `checked_at` som ligger efter denna start.
   Om Bibelord redan kör en lokal image, [spara den före första GHCR-bytet](../bibelord-rss/README.md#första-bytet-från-en-lokalt-byggd-image).
   Följ [Bibelords rutin för digestbyte](../bibelord-rss/README.md#byt-digest) vid senare byten.

```bash
bibel=(docker compose -f bibelord-rss/compose.prod.yml)
spara_tillstand && "${bibel[@]}" pull bibelord-rss &&
    starttid=$(date -u +%s) && "${bibel[@]}" up -d bibelord-rss &&
    "${bibel[@]}" exec -T bibelord-rss python -c '
import json, sys, urllib.request, xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
base = "http://127.0.0.1:8080"
assert urllib.request.urlopen(base + "/healthz", timeout=5).status == 200
rss = urllib.request.urlopen(base + "/rss.xml", timeout=5)
assert rss.status == 200 and len(ET.parse(rss).findall("./channel/item")) == 1
entry = json.loads(Path("/data/verse.json").read_text())
assert datetime.fromisoformat(entry["checked_at"]).timestamp() >= int(sys.argv[1])
print(entry["checked_at"], entry["verse"]["reference"])
' "$starttid" || stopp 'Bibelord saknar en färsk vers eller svarar inte.'
```

Om provet faller, läs `"${bibel[@]}" logs --tail=40 bibelord-rss`. Vid 401 eller 403, kontrollera nyckeln med källägaren.

3. Godkänn `bibelord-rss` i **Tjänstemål i produktion** i driftytan. Kräv ett lyckat kvitto i samma sektion.
   Kontrollera sedan friskt mål i [produktionsadmin](https://svky.se/admin/tjanster). Skapa och förhandsvisa prefixet `bibelord`.
   Stoppa om prefixet är upptaget, målet är sjukt eller förhandsvisningen visar fel vägar.
   Aktivera prefixet och vänta tills önskad och tillämpad revision matchar i admin.

   ```bash
   curl -fsS -o /dev/null -w '%{http_code}\n' https://svky.se/bibelord
   curl -fsS https://svky.se/bibelord/rss.xml |
       python3 -c 'import sys, xml.etree.ElementTree as ET; assert len(ET.parse(sys.stdin).findall("./channel/item")) == 1'
   kortlank
   ```

   Widgeten ska ge `200` och visa versen. RSS ska ha en post. Felkod, tom widget eller fel kortlänk kräver backning.
   Följ nästa versbyte. Kontrollera att widgeten och RSS visar den nya versen och att cachen har ny `checked_at`.

**Backväg.** Inaktivera prefixet eller återställ föregående revision i admin. Kontrollera tillämpad revision, borttagen väg och kortlänk.
Återkalla målet i produktionsdelen. Stoppa Bibelord med `"${bibel[@]}" stop bibelord-rss` och behåll versvolymen.

Om socketen faller och vägen ligger kvar, stoppa Bibelord direkt. Stoppa sedan publiceraren och återställ Caddy enligt steg 6.
Kontrollera önskad revision innan du godkänner målet igen. Ett nytt godkännande kan publicera en kvarstående väg direkt.

## 8. Ta bort reservkatalogen efter avslutat byte

Behåll reservkatalogen tills du har bekräftat bytet, följt ett versbyte och avslutat backningsfönstret.
Den innehåller `.env` med hemligheter och provkopian av databasen. Radera katalogen när du inte längre behöver den.
En avvikande sökväg eller en katalog som fortfarande finns ger `STOPP`.

```bash
printf 'Reservkatalog att ta bort: %s\n' "$reserv"
read -rp 'Skriv radera för att ta bort katalogen: ' svar
test "$svar" = radera && [[ "$reserv" == "$HOME"/svky-fore-byte.* && "${reserv#"$HOME"/}" != */* ]] &&
    test -d "$reserv" && test ! -L "$reserv" && rm -r -- "$reserv" &&
    test ! -e "$reserv" || stopp 'Reservkatalogen finns kvar.'
```

## Lokalt provade versioner

Provet använde separata Compose-projekt för appmiljöerna, egna volymer och en syntetisk verskälla. Compose 5.5.0 klarade promoteringsgrinden.

| Del | Revision och image från provet |
| --- | --- |
| Driftkod före byte | `311f86a64fe67f06fa26c196f969781ad5a34ede` |
| Äldre app | `7f321cd4625a158d1fd265ecd03149e8fe7d6631` och `sha256:95e9ea2d04e2f8b16f6cbc6d96a52793b5852d2ab1bfb94fe80f369666bda5ec` |
| Kandidat och ny driftkod | `bd7c417742366a0ceef56bf26c8da34cc0f3526b` och `sha256:c96ec861075d57247a68c51926578221db99d8b4cc1fde6e002017b94ab1870e` |
| Caddy | Från `caddy:2.11.9-alpine` till digestlåst 2.11.9 och tillbaka med samma lagringsvolymer |
| Verktyg vid Caddy-provet | Compose 5.8.1 och jq 1.7 |

Provet körde promotion mot ett lokalt register. Steg 2 och 3 visar hur du läser motsvarande produktionsvärden.

I steg 3 och 4 ersatte provet Cosign med en lokal provdubbel. Gör signaturkontrollen mot registret på servern.
I steg 6 verifierade provet TLS med en lokal rot. Samma certifikat låg kvar efter bytet och backningen.
Kontrollera de riktiga certifikaten vid bytet.

Tailscale och systemd-jobben på servern återstår. Provet installerade driftfiler i en tillfällig katalog och loggade systemctl-anropen.
