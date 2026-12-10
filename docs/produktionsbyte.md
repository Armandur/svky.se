# Ta tjänstevägar och Bibelord till produktion

Kör stegen i ordning på svky-servern i samma Bash-session. Stanna vid första avvikelsen och följ stegets backväg.
Planera ett kort avbrott i steg 6 när Compose återskapar Caddy. Det steget påverkar all publik trafik.

## 1. Spara det som kör

1. Kontrollera Compose-versionen och att Git har en ren arbetskopia. Utdata från `git status` betyder lokala ändringar.
   Stoppa om Compose-versionen är minst 2.22.0 och äldre än 5.5.0.
   Docker rättade hashberäkningen för `env_file` i Compose 5.5.0. [Docker Compose 5.5.0](https://github.com/docker/compose/releases/tag/v5.5.0)
   Annat än `700` på reservkatalogen eller `600` på kopiorna betyder att du behöver rätta behörigheten.
   Färre än sex verktyg eller en diff för utrullningsrevisionen stoppar steget.

   ```bash
   cd ~/svk-short
   umask 077
   unset SVKY_IMAGE SVKY_PROD_TARGETS_DIR SVKY_STAGING_TARGETS_DIR COMPOSE_FILE COMPOSE_PROJECT_NAME
   for verktyg in git docker sqlite3 jq curl python3
   do
       command -v "$verktyg" || break
   done
   docker compose version --short
   git status --short --untracked-files=no
   reserv=$(mktemp -d "$HOME/svky-fore-byte.XXXXXX")
   printf '%s\n' "$reserv"
   prod=(docker compose --project-directory "$PWD" -p svk-short -f docker-compose.yml --env-file .env)
   staging=(docker compose --project-directory "$PWD" -p svky-staging -f docker-compose.staging.yml --env-file .env.staging)
   git rev-parse HEAD > "$reserv/git-fore"
   sudo cat /var/lib/svky/utrullat > "$reserv/utrullat-fore"
   cmp "$reserv/git-fore" "$reserv/utrullat-fore"
   install -m 600 .env Caddyfile docker-compose.yml "$reserv/"
   stat -c '%a %n' "$reserv" "$reserv"/{.env,Caddyfile,docker-compose.yml}
   ```

2. Spara körande image och lagring. Om någon container saknas ger `docker inspect` fel.
   Projektet ska vara `svk-short`. `/data` och `/config` ska visa respektive volymnamn nedan.

   ```bash
   app_id=$("${prod[@]}" ps -q svky)
   caddy_id=$("${prod[@]}" ps -q caddy)
   docker inspect -f '{{.State.Running}} {{index .Config.Labels "com.docker.compose.project"}}' "$app_id" "$caddy_id"
   docker inspect -f '{{.Config.Image}}' "$app_id" | tee "$reserv/app-digest"
   grep -xF "SVKY_IMAGE=$(cat "$reserv/app-digest")" "$reserv/.env"
   grep -Ex '.+@sha256:[0-9a-f]{64}' "$reserv/app-digest"
   docker image inspect "$(cat "$reserv/app-digest")" --format '{{.Id}}' | tee "$reserv/app-image-id"
   docker inspect -f '{{.Image}}' "$app_id" | diff - "$reserv/app-image-id"
   docker inspect -f '{{.Config.Image}} {{.Image}}' "$caddy_id" | tee "$reserv/caddy-image"
   docker inspect -f '{{range .Mounts}}{{println .Destination .Type .Name}}{{end}}' "$caddy_id" | tee "$reserv/caddy-volymer"
   grep -xF '/data volume svk-short_caddy_data' "$reserv/caddy-volymer"
   grep -xF '/config volume svk-short_caddy_config' "$reserv/caddy-volymer"
   docker exec "$caddy_id" caddy version | tee "$reserv/caddy-version"
   sqlite3 -readonly data/links.db 'SELECT version FROM schema_version ORDER BY version' | tee "$reserv/schema-fore"
   test -s "$reserv/schema-fore"
   stat -c '%u:%g' data/links.db > "$reserv/db-agare"
   ```

   Kräv `true svk-short` för båda containrarna. En tom schemalista, feldigest eller avvikande image-ID stoppar bytet.
   Stoppa om Caddy är nyare än `2.11.4`, eller om du saknar ett tydligt versionsbesked.
   Behåll båda lokala image-ID:n under hela arbetet. Caddys två volymer innehåller bland annat certifikat och konton.

3. Ange en känd kortkod, dess förväntade Location och en aktiv samlingskod. Använd inga adresser som innehåller hemligheter.

   ```bash
   read -rp 'Kortkod: ' kortkod
   read -rp 'Förväntad Location: ' kortmal
   read -rp 'Samlingskod: ' samling
   kortlank() {
       curl -fsS -o /dev/null -w '%{http_code}\n%header{location}\n' "https://svky.se/$kortkod" |
           diff - <(printf '302\n%s\n' "$kortmal")
   }
   kortlank
   curl -fsS -o /dev/null -w '%{http_code}\n' "https://svky.se/$samling"
   ```

   En diff visar fel status eller Location. Samlingen ska ge `200`. Kontrollera även att sidan visar rätt samling.

**Backväg.** Avbryt om någon kontroll faller. Produktionen kör vidare. Behåll kopiorna åtkomstskyddade inför nästa försök.

## 2. Hämta och rulla ut driftkod

1. Ange fullständig commit och digest för den version du ska prova i staging. Hämta värdena från det granskade bygget.
   Klicka **Hämta driftkod** i driftytan. Stoppa om HEAD avviker från den granskade commiten.

   ```bash
   read -rp 'Granskad commit: ' commit
   read -rp 'Granskad image med digest: ' kandidat
   [[ "$commit" =~ ^[0-9a-f]{40}$ && "$kandidat" =~ @sha256:[0-9a-f]{64}$ ]]
   test "$(git rev-parse HEAD)" = "$commit"
   ```

2. Klicka **Rulla ut drift/**, som installerar driftkoden. Vänta tills driftytan kommer tillbaka.
   En annan revision, skillnad i installerade filer, `disabled` eller `inactive` stoppar steget.

   ```bash
   test "$(cat /var/lib/svky/utrullat)" = "$commit"
   cmp drift/svky-driftyta.py /usr/local/bin/svky-driftyta
   cmp drift/systemd/svky-begaran-promotera.service /etc/systemd/system/svky-begaran-promotera.service
   for enhet in svky-begaran-{godkann,aterkalla}-mal-produktion.path; do
       cmp "drift/systemd/$enhet" "/etc/systemd/system/$enhet"
       systemctl is-enabled "$enhet"
       systemctl is-active "$enhet"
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

**Backväg.** Stoppa stagingtimern före återgången. Vänta tills ett eventuellt pågående uppdateringsjobb avslutar. Appen och Caddy kör vidare.
Backvägen förutsätter att de två produktionsenheterna tillkom vid denna utrullning.
Om de fanns tidigare, behåll enheterna och återställ deras tidigare lägen med systemctl.

Vänta vid `active`, `activating` eller `deactivating` för stagingjobbet. Fortsätt först efter `inactive` eller `failed`.

```bash
sudo systemctl stop svky-staging-uppdatera.timer
systemctl is-active svky-staging-uppdatera.service
```

```bash
sudo systemctl disable --now svky-begaran-{godkann,aterkalla}-mal-produktion.path
sudo rm -f /etc/systemd/system/svky-begaran-{godkann,aterkalla}-mal-produktion.path
git switch --detach "$(cat "$reserv/git-fore")"
sudo systemctl start svky-begaran-rulla-ut.service
test "$(cat /var/lib/svky/utrullat)" = "$(cat "$reserv/git-fore")"
systemctl is-active svky-driftyta.service
```

Vid en annan utrullningsrevision eller inaktiv driftyta, rätta återgången. Kontrollera stagingknapparna i driftytan.
Låt timern stå still tills gammal driftkod och stagingkandidat åter hör ihop. Starta den då igen.

## 3. Förprova kandidat och backup

1. Pausa stagingtimern efter att du provat staging. Låt ett pågående jobb avsluta innan du fortsätter.
   Starta inga manuella uppdateringar eller hämtningar av driftkod förrän appbytet är klart.

   ```bash
   sudo systemctl stop svky-staging-uppdatera.timer
   systemctl is-active svky-staging-uppdatera.service
   "${prod[@]}" config -q
   "${staging[@]}" config -q
   staging_id=$("${staging[@]}" ps -q svky)
   docker inspect -f '{{.Config.Image}}' "$staging_id" | diff - <(printf '%s\n' "$kandidat")
   docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$kandidat" | diff - <(git rev-parse HEAD)
   test "$(git rev-parse HEAD)" = "$commit"
   ```

   Ett aktivt stagingjobb, Compose-fel, tom revision eller diff stoppar steget. `config -q` skriver inga miljövärden.

2. Prova den skarpa grinden utan att byta app. Kräv loggrader för godkänd signatur, backup, namninventering och torrkörning.

   ```bash
   drift/svky-promotera.sh
   ```

   `AVBRUTET` eller felkod stoppar steget. Om staging har fel Compose-hash, börja med att kontrollera stagingcontainern.
   En timerkapplöpning har tidigare lämnat staging utan `TJANS_PUBLICERING=1`. Läs värdet i containern och kontrollera WAL.

   ```bash
   "${staging[@]}" exec -T svky printenv TJANS_PUBLICERING
   "${staging[@]}" exec -T svky ls -l /app/data/links.db-{wal,shm}
   ```

   Tomt värde, annat än `1` eller saknade sidofiler betyder fel. Återskapa då bara stagingappen och prova staging igen.

   ```bash
   "${staging[@]}" up -d --no-deps --no-build --pull never svky
   staging_id=$("${staging[@]}" ps -q svky)
   docker inspect -f '{{.Config.Image}}' "$staging_id" | diff - <(printf '%s\n' "$kandidat")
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
   migreringsprov "$kandidat" ny
   migreringsprov "$(cat "$reserv/app-digest")" gammal
   sqlite3 -readonly "$prov/links.db" 'SELECT version FROM schema_version ORDER BY version' | tee "$reserv/schema-provat"
   grep -xE '17|18|19' "$reserv/schema-provat" | diff - <(printf '17\n18\n19\n')
   sqlite3 -readonly "$prov/links.db" 'PRAGMA integrity_check'
   ```

   Saknat migrationsnummer eller annat än `ok` stoppar bytet. Migration 17 fyller namnkatalogen och skyddar namn med triggers.
   Migration 18 skapar revision 0. Migration 19 lägger till tjänsternas admin- och historiktabeller.

**Backväg.** Avbryt vid fel. Kopian påverkar aldrig produktionsdatabasen. Behåll den privat tills du utrett felet.
Starta stagingtimern igen om driftkod och staging är i fas.

## 4. Byt app

Kontrollera HEAD och kandidat igen direkt före bytet. Gör om förprovet vid en diff, annan container eller annan digest.

```bash
test "$(git rev-parse HEAD)" = "$commit"
test "$("${staging[@]}" ps -q svky)" = "$staging_id"
docker inspect -f '{{.Config.Image}}' "$staging_id" | diff - <(printf '%s\n' "$kandidat")
drift/svky-promotera.sh --ja
```

Skriptet verifierar signatur, driftfiler, effektiv Compose, körande container och namninventering igen.
Det sparar en färsk integritetskontrollerad backup. Skriv upp den exakta sökväg som skriptet visar.
Skriptet byter bara appen och ska avsluta med `Produktionen kör` följt av rätt digest. `AVBRUTET` eller `FEL` stoppar bytet.

**Backväg.** Om schemalistan ser likadan ut försöker skriptet återställa app och env automatiskt.
Kontrollera då föregående digest och schemalistan från steg 1. Kräv även frisk app, frisk samling och rätt kortlänk.
Skriptet vägrar backa automatiskt om migrationerna ändrade schemat. Läs lägesbeskedet och jämför hela schemalistan med provet.

Om föregående image klarade skrivprovet mot exakt samma schema kan du backa appen med den uppgraderade databasen kvar.
Vid delvis migrerat schema behöver du först prova just det schemat på en kopia. Om provet faller, välj återläsning.
Efter steg 6 stoppar du publiceraren och återställer Caddy innan du backar appen.

```bash
"${prod[@]}" stop publicerare
install -m 600 "$reserv/.env" .env
"${prod[@]}" up -d --no-deps --no-build --pull never svky
docker inspect -f '{{.Image}}' "$("${prod[@]}" ps -q svky)" | diff - "$reserv/app-image-id"
```

Om diffen visar fel image eller appen saknar hälsa, rätta återgången. Kontrollera kortlänk och samling på nytt.
Om du väljer återläsning förlorar du ändringar efter backuptidpunkten. Stoppa app, publicerare och eventuella andra skrivare först.
Fel schema, annat än `ok` eller en container som ännu kör stoppar återläsningen.

```bash
read -rp 'Exakt backupfil från promoteringen: ' backup
test -s "$backup"
sqlite3 -readonly "$backup" 'PRAGMA integrity_check'
sqlite3 -readonly "$backup" 'SELECT version FROM schema_version ORDER BY version' | diff - "$reserv/schema-fore"
"${prod[@]}" stop publicerare svky
"${prod[@]}" ps -q --status running publicerare svky
```

```bash
sparad_db=$(mktemp -d "$reserv/databas-fore-aterlasning.XXXXXX")
sudo install -m 600 data/links.db "$sparad_db/links.db"
for fil in data/links.db-{wal,shm}; do
    [[ ! -e "$fil" ]] || sudo install -m 600 "$fil" "$sparad_db/"
done
sudo install -m 0644 "$backup" data/links.db.aterlasning
sudo chown "$(cat "$reserv/db-agare")" data/links.db.aterlasning
sudo rm -f data/links.db-{wal,shm}
sudo mv -f data/links.db.aterlasning data/links.db
sqlite3 -readonly data/links.db 'PRAGMA integrity_check'
sqlite3 -readonly data/links.db 'SELECT version FROM schema_version ORDER BY version' | diff - "$reserv/schema-fore"
install -m 600 "$reserv/.env" .env
"${prod[@]}" up -d --no-deps --no-build --pull never svky
```

Efter start ska föregående image, kortlänk och samling svara.
En återläst fil med `0600` stoppar publiceraren. Kontrollera rättigheterna igen vid nästa appbyte.

## 5. Verifiera appen

En annan digest, en annan schemalista eller utebliven `200` från `/healthz` stoppar nästa steg.
En diff från kortlänken visar fel status eller Location. Samlingen ska ge `200` och visa rätt innehåll.

```bash
app_id=$("${prod[@]}" ps -q svky)
docker inspect -f '{{.Config.Image}}' "$app_id" | diff - <(printf '%s\n' "$kandidat")
sqlite3 -readonly data/links.db 'SELECT version FROM schema_version ORDER BY version' | diff - "$reserv/schema-provat"
curl -fsS -o /dev/null -w '%{http_code}\n' https://svky.se/healthz
kortlank
curl -fsS -o /dev/null -w '%{http_code}\n' "https://svky.se/$samling"
docker exec "$app_id" printenv TJANS_PUBLICERING
docker exec "$app_id" ls -l /app/data/links.db-{wal,shm}
stat -c '%A %n' data data/links.db{,-wal,-shm}
```

Kräv `TJANS_PUBLICERING=1` och båda sidofilerna. Compose kör publiceraren som root med `cap_drop: [ALL]`.
Kontrollera `x` för other på `data` och `r` för other på alla tre databasfiler.
Vid saknade rättigheter visar sista gruppen i `stat` ett streck på motsvarande plats. Rätta och kontrollera igen.

```bash
sudo chmod o+x data
sudo chmod o+r data/links.db{,-wal,-shm}
stat -c '%A %n' data data/links.db{,-wal,-shm}
```

SQLite skapar nya sidofiler vid omstart. Kör rättighetskontrollen efter omstart eller återläsning.
När appen och filerna klarar proven kan du starta stagingtimern. Om timern visar `inactive` efter start, rätta felet.

```bash
sudo systemctl start svky-staging-uppdatera.timer
systemctl is-active svky-staging-uppdatera.timer
```

**Backväg.** Vid kvarstående appfel, följ [appens backväg](#4-byt-app). Vid fel i tjänsteberedskapen, lämna Caddy i det gamla läget.

## 6. Byt Caddy och starta publiceraren

1. Kontrollera att Caddy fortfarande har samma ID som före appbytet. Kontrollera effektiva monteringar före avbrottet.
   En saknad socketmontering, fel registerkatalog eller avvikande certifikatvolym stoppar steget.
   Behåll `svk-short_caddy_data` och `svk-short_caddy_config`.
   Ett streck på läspositionen för other innebär att publiceraren saknar läsrätt till Caddyfile. Rätta med `chmod o+r Caddyfile`.

   ```bash
   test "$("${prod[@]}" ps -q caddy)" = "$caddy_id"
   stat -c '%A %n' Caddyfile
   "${prod[@]}" config --format json | jq -e '
       . as $c | .name == "svk-short" and
       ([.services.caddy.volumes[] | select(.target == "/data" or .target == "/config" or .target == "/run/svky-caddy")
           | {key: .target, value: $c.volumes[.source].name}] | from_entries) ==
       {"/data":"svk-short_caddy_data","/config":"svk-short_caddy_config","/run/svky-caddy":"svk-short_caddy_admin"} and
       any(.services.publicerare.volumes[]; .target == "/run/svky-caddy" and .source == "caddy_admin" and .read_only)'
   mal=$("${prod[@]}" config --format json | jq -er '.services.publicerare.volumes[] | select(.target == "/mal" and .read_only).source')
   stagingmal=$("${staging[@]}" --profile tjansteproxy config --format json | jq -er '.services.publicerare.volumes[] | select(.target == "/mal").source')
   test -n "$mal" && test -n "$stagingmal" && test "$(realpath -m "$mal")" != "$(realpath -m "$stagingmal")"
   mkdir -p -m 755 -- "$mal"
   test -w "$mal" && test ! -L "$mal/mal.json"
   test -e "$mal/mal.json" || ( set -o noclobber && printf '{}\n' > "$mal/mal.json" )
   jq -e '. == {}' "$mal/mal.json"
   chmod o+x "$mal"
   chmod o+r "$mal/mal.json"
   ```

   Kräv `true` från båda JSON-kontrollerna. `SVKY_PROD_TARGETS_DIR` i `.env` styr katalogen. Förvalet är `./tjanstemal`.
   Utred ett befintligt register med innehåll innan du fortsätter. Skriv aldrig över dess mål.
   Compose skapar socketvolymen. Caddy skapar `/run/svky-caddy/admin.sock` i volymen när containern startar.

2. Hämta Caddys låsta image och bygg publiceraren medan gamla Caddy kör. Felkod stoppar före avbrottet.
   Återskapa sedan bara Caddy. App-ID ska vara oförändrat. Saknad socket eller annan behörighet än `600 0:0` betyder fel.

   ```bash
   "${prod[@]}" pull caddy
   "${prod[@]}" build publicerare
   "${prod[@]}" up -d --no-deps caddy
   test "$("${prod[@]}" ps -q caddy)" != "$caddy_id"
   test "$("${prod[@]}" ps -q svky)" = "$app_id"
   "${prod[@]}" exec -T caddy caddy version
   "${prod[@]}" exec -T caddy sh -ec 'test -S /run/svky-caddy/admin.sock && stat -c "%a %u:%g" /run/svky-caddy/admin.sock'
   docker inspect -f '{{range .Mounts}}{{println .Destination .Type .Name}}{{end}}' "$("${prod[@]}" ps -q caddy)" |
       grep -xE '/(data|config) volume svk-short_caddy_(data|config)' | sort |
       diff - <(grep -xE '/(data|config) volume svk-short_caddy_(data|config)' "$reserv/caddy-volymer" | sort)
   ```

   Kräv Caddy `v2.11.4`, tom volymdiff och en ny Caddy-container. En felaktig volymdiff betyder att du ska backa.

3. Kontrollera HTTPS med vanlig certifikatverifiering för båda värdarna. Ett certifikatfel eller fel status betyder att du ska backa.
   Kräv `200` från hälsa, `301` med bevarad sökväg och frågesträng från www samt kortlänkens `302` och Location.

   ```bash
   curl -fsS -o /dev/null -w '%{http_code}\n' https://svky.se/healthz
   curl -fsS -o /dev/null -w '%{http_code}\n%header{location}\n' 'https://www.svky.se/healthz?prov=1' |
       diff - <(printf '301\nhttps://svky.se/healthz?prov=1\n')
   kortlank
   ```

4. Starta publiceraren. Läs status via appens montering. En saknad fil, `null`, en annan revision eller ett fel stoppar steget.
   Vänta på `true` innan du går vidare.

   ```bash
   "${prod[@]}" up -d --no-deps --no-build publicerare
   "${prod[@]}" exec -T svky cat /app/tjanstestatus/status.json |
       jq -e '.onskad_revision == 0 and .tillampad_revision == 0 and .aktiva_vagar == [] and .mal == {} and .fel == []
           and (now - (.kontrollerad | sub("\\.[0-9]+\\+00:00$"; "Z") | sub("\\+00:00$"; "Z") | fromdateiso8601) < 60)'
   kortlank
   ```

**Backväg.** Stoppa publiceraren först. Starta bara Caddy med den sparade basfilen, Compose-filen och exakt samma lokala image.
Behåll den fungerande appen och båda Caddy-volymerna. En tom image-referens eller felkod stoppar återgången.

```bash
"${prod[@]}" stop publicerare
read -r tidigare_ref tidigare_id < "$reserv/caddy-image"
test "$(docker image inspect -f '{{.Id}}' "$tidigare_id")" = "$tidigare_id"
reservtagg="svky-caddy-fore:${tidigare_id:7:12}"
docker tag "$tidigare_id" "$reservtagg"
printf 'services:\n  caddy:\n    image: %s\n    volumes:\n      - "%s:/etc/caddy/Caddyfile:ro"\n' "$reservtagg" "$reserv/Caddyfile" > "$reserv/caddy-backa.yml"
docker compose --project-directory "$PWD" -p svk-short --env-file .env \
    -f "$reserv/docker-compose.yml" -f "$reserv/caddy-backa.yml" up -d --no-deps --no-build --pull never caddy
docker inspect -f '{{.Image}}' "$("${prod[@]}" ps -q caddy)" | diff - <(printf '%s\n' "$tidigare_id")
```

Om diffen visar fel image-ID, rätta återgången. Upprepa kontrollerna för båda HTTPS-värdarna och kortlänken.

## 7. Starta och aktivera Bibelord

1. Förbered nyckelfilen när `svk-short_tjanster` finns. Ett saknat eller externt åtkomligt målnät stoppar starten.
   Ange nyckeln i den lokala editorn med avstängda säkerhetskopior. Stäng av eventuell terminalinspelning.

   ```bash
   docker network inspect -f '{{.Internal}} {{index .Labels "com.docker.compose.project"}}' svk-short_tjanster
   test -e bibelord-rss/.env.prod || install -m 600 /dev/null bibelord-rss/.env.prod
   chmod 600 bibelord-rss/.env.prod
   nano --ignorercfiles bibelord-rss/.env.prod
   stat -c '%a %n' bibelord-rss/.env.prod
   grep -q '^SVK_WEBAPI_KEY=.' bibelord-rss/.env.prod
   ```

   Lägg värdet på raden `SVK_WEBAPI_KEY=` i editorn. Kräv `true svk-short`, läge `600` och godkänd tyst nyckelkontroll.
   Skriv aldrig nyckeln i ett kommando. Skriv aldrig ut miljöfilen eller fullständig Compose-konfiguration.

2. Starta produktionsstacken. Felkod, tom cache eller RSS `503` betyder att du ska vänta med aktiveringen.
   Kontrollera första versen och en färsk `checked_at` som ligger efter denna start.
   Vid `PermissionError` för källfilerna, ge other läsrätt på `feed.py` och läs- och sökrätt under `widget/`.

   ```bash
   starttid=$(date -u +%s)
   bibel=(docker compose -f bibelord-rss/compose.prod.yml)
   "${bibel[@]}" up -d --build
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
   ' "$starttid"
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

## Lokalt provade versioner

Provet använde separata Compose-projekt för appmiljöerna, egna volymer och en syntetisk verskälla. Compose 5.5.0 klarade promoteringsgrinden.

| Del | Revision och image från provet |
| --- | --- |
| Driftkod före byte | `311f86a64fe67f06fa26c196f969781ad5a34ede` |
| Äldre app | `7f321cd4625a158d1fd265ecd03149e8fe7d6631` och `sha256:95e9ea2d04e2f8b16f6cbc6d96a52793b5852d2ab1bfb94fe80f369666bda5ec` |
| Kandidat och ny driftkod | `bd7c417742366a0ceef56bf26c8da34cc0f3526b` och `sha256:c96ec861075d57247a68c51926578221db99d8b4cc1fde6e002017b94ab1870e` |
| Caddy | Från 2.10.2 till 2.11.4 med samma lagringsvolymer |

Provet körde promotion mot ett lokalt register. Steg 2 och 3 visar hur du läser motsvarande produktionsvärden.

I steg 3 och 4 ersatte provet Cosign med en lokal provdubbel. Gör signaturkontrollen mot registret på servern.
I steg 6 verifierade provet TLS med en lokal rot. Kontrollera de riktiga certifikaten vid bytet.
Tailscale och systemd-jobben på servern återstår. Provet installerade driftfiler i en tillfällig katalog och loggade systemctl-anropen.
