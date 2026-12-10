# Tjänstevägar i produktion och staging

Produktions-Caddy tar emot HTTPS för `svky.se` och `www.svky.se`.
Publiceraren lägger tjänstevägarna under `svky.se`, före kortlänksappens proxy.
`www.svky.se` ger 301 till `https://svky.se` med samma sökväg och frågesträng.
Caddys automatiska omdirigering från HTTP till HTTPS gäller för båda värdarna.

Staging har en egen Caddy i Compose-profilen `tjansteproxy`.
Tailscale Serve terminerar TLS. Caddy tar emot trafik från värdens loopbackport och skickar övriga vägar till kortlänksappen.
Stagingens apphälsa och Mailpit behåller sina befintliga loopbackportar.

## Produktionsbyte

Följ [produktionskörlistan](produktionsbyte.md) när du inför tjänstevägar och Bibelord.
Den beskriver Caddys avbrott, återanvändning av certifikatvolymerna och hur du backar bytet.

Produktions-Caddy och publiceraren läser samma `Caddyfile` och använder Caddy 2.11.9 med samma digest.
De är de enda containrarna som delar admin-socketen. Socketen har rättighet `0600`.
Produktionspubliceraren läser `./data` via en skrivskyddad montering. Appen håller SQLite WAL-filerna öppna.
Publiceraren läser mål från `${SVKY_PROD_TARGETS_DIR:-./tjanstemal}/mal.json`.
För första starten förbereder drift en egen registerkatalog med `{}` i `mal.json`.
Produktionsprojektet äger målnätet `svk-short_tjanster` och separata volymer för socket, journal och status.
Appen ligger på appnätet. Den läser statusvolymen med skrivskydd.

När Caddy skriver om `X-Forwarded-For` använder den adressen från klientens anslutning.
Publiceraren använder `https://svky.se` i tjänsternas CSP.

## Förbered staging

1. Skapa en katalog som drift äger. Sätt `SVKY_STAGING_TARGETS_DIR` till katalogens sökväg i `.env.staging`.

2. Ge användaren `rasmus` skrivåtkomst till katalogen. Jobbet skapar `mal.json` vid det första godkännandet.

3. Ange stagingens publika ursprung i `BASE_URL`. Ta med porten som Tailscale Serve använder.

4. Välj en ledig loopbackport i `SVKY_STAGING_CADDY_PORT`. Förvalet är 8003, eftersom driftytan har 8002.

5. Starta `caddy-tjanster` och `publicerare` med Compose-profilen `tjansteproxy` när stagingprovet har klartecken.

6. Kontrollera `/healthz` på Caddys loopbackport. Peka sedan stagingens Tailscale Serve på den porten.

Drift kan peka Tailscale Serve på appens tidigare loopbackport för att återgå till kortlänksappen.
Publiceraren och Caddy delar en Unix-socket. Appen läser statusvolymen med skrivskydd och saknar åtkomst till socketen och målnätet.
Stagingappen håller en SQLite-anslutning öppen så att publiceraren kan läsa databasen via sin skrivskyddade volym.

Staginguppdateraren uppdaterar bara apptjänsten `svky`. Drift uppdaterar Caddy och publiceraren manuellt efter klartecken och installation av driftkoden.
Hämta den låsta Caddy-imagen och bygg om publiceraren i samma Compose-projekt. Kommandona förutsätter att stagingappen kör.

```sh
docker compose -p svky-staging -f docker-compose.staging.yml --env-file .env.staging \
  --profile tjansteproxy pull caddy-tjanster
docker compose -p svky-staging -f docker-compose.staging.yml --env-file .env.staging \
  --profile tjansteproxy up -d --no-deps --build caddy-tjanster publicerare
```

Staging-Caddy skickar anslutningens adress till appen för rate limiting. Med Tailscale Serve kan flera besökare därför dela gräns.

## Godkänn ett mål i staging eller produktion

Anslut målcontainern till miljöns interna Compose-nät.
Staging använder `svky-staging_tjanster`. Produktion använder `svk-short_tjanster`.
Ge containern ett unikt DNS-alias på nätet.
Publicera ingen värdport för målet. Välj en hälsoväg som kan svara utan inloggning.
Ange målets uppgifter som etiketter i tjänstens Compose-fil. Följande exempel visar ett mål med två publika vägar.

```yaml
labels:
  se.svky.mal.id: provmal
  se.svky.mal.namn: Tjänst för stagingprovet
  se.svky.mal.vard: provmal-http
  se.svky.mal.port: "8080"
  se.svky.mal.halsovag: /healthz
  se.svky.mal.publika_vagar: '{"/":"/widget","/revision":"/widget/revision"}'
  se.svky.mal.cors: '["/revision"]'
```

Ge varje publik väg en fast omskrivning. Nyckeln `/` står för själva prefixet, till exempel `/bibelord`.
Ange CORS som en JSON-lista. Utelämna etiketten om tjänsten saknar resurser som behöver CORS.
Bibelords [Compose-fil för staging](../bibelord-rss/compose.staging.yml) visar alla etiketter.
Compose-filen anger samma tjänstemål som imagen. Driftytan läser containerns sammanslagna etiketter.

1. Starta tjänsten med `docker compose up -d` i rätt miljö.
   Öppna **Tjänstemål i staging** eller **Tjänstemål i produktion** i driftytan.
2. Vänta tills målet dyker upp. Samlaren läser tjänstenätet varje minut.
3. Granska värdnamn, port och publika vägar. Klicka på **Godkänn** i staging.
   I produktion kryssar du i rutan och klickar på **Godkänn i produktion**.
   Läs kvittot under **Senaste begäran** i samma miljö.
4. Förhandsvisa och aktivera en tjänsteväg i miljöns admin med det godkända mål-ID:t.

Använd **Återkalla** eller **Återkalla i produktion** för att ta bort ett godkännande.
Publiceraren tar då bort målets vägar vid nästa avstämning.
Om containern försvinner visar driftytan att den saknas. Godkännandet ligger kvar tills du återkallar det.
Om etiketterna ändras visar ytan båda uppsättningarna. Återkalla godkännandet innan du godkänner de nya uppgifterna.
Om du godkänner ett mål-ID igen kan en kvarstående önskad revision publicera målet på nytt.
Staging och produktion har egna målregister, även när samma mål-ID finns i båda.
Jobbet kräver en körande publicerare i rätt Compose-projekt och på rätt målnät.
Jobbet läser förväntad registerkälla från miljöns Compose-fil och miljöfil.
Ange stagingens register i `.env.staging` med `SVKY_STAGING_TARGETS_DIR`.
Ange produktionens register i `.env` med `SVKY_PROD_TARGETS_DIR`.
Publicerarens skrivskyddade bindmontering på `/mal` måste peka på den förväntade katalogen.
Jobbet avvisar en korsad eller gemensam registerkatalog.
Följ [driftkodens steg i produktionskörlistan](produktionsbyte.md#2-hämta-och-rulla-ut-driftkod) före produktionsgodkännandet.

Om Caddys admin-API är otillgängligt rapporterar publiceraren att den aktiva konfigurationen är okänd.
Vid en brådskande återkallelse kan drift stoppa målcontainern.

Caddy skickar GET och HEAD till de godkända vägarna och bevarar frågeparametrar. Övriga anrop inom prefixet får 404.
Caddy matchar sökvägar utan hänsyn till skiftläge och avkodar `%2f` i prefixet.
Den fasta omskrivningen skickar alltid driftens godkända sökväg till målet, oavsett hur besökaren skrev den publika adressen.
Caddy filtrerar sessionsuppgifter och sätter en CSP-sandlåda som ger widgeten en opak origin. Den avvisar omdirigeringar från målet.
Lista publika resurser som behöver anonyma CORS-svar under `cors`. Det gäller till exempel webbtypsnitt och revisionsanrop.
Skript, stilmallar, bilder, typsnitt och revisionsanrop behöver använda vägar under det valda prefixet.
Caddy sätter `X-Forwarded-Prefix` till det publicerade prefixet, med inledande snedstreck. Det ersätter klientens eventuella värde.

## Kontrakt med admin

Spara utkastets namn med `reservera_tjanstenamn`. Behåll reservationen medan Caddy kan använda prefixet.
Anropa `spara_onskad_revision` inom samma skrivtransaktion som adminåtgärden och auditloggen.
Skicka föregående granskad revisions nummer och alla aktiva tjänstevägar som `Tjanstevag`-poster.
Välj bara mål-ID:n som fortfarande finns i statusfilens `mal`. Publiceraren kontrollerar driftens godkännande igen.
Återställning eller inaktivering skapar en ny önskad revision.

Appen läser `/app/tjanstestatus/status.json`.

| Fält | Innehåll |
|---|---|
| `onskad_revision` | Revisionsnumret i SQLite. `null` om publiceraren inte kan läsa det. |
| `tillampad_revision` | Numret på den bekräftade hela revisionen. Vid en reservkonfiguration utan komplett revision är värdet `null`. |
| `aktiva_vagar` | Vägar Caddy har bekräftat. `null` betyder okänt. En tom lista betyder att Caddy saknar tjänstevägar. |
| `fel` | Lista med svenska felmeddelanden. |
| `mal` | Godkända mål-ID:n med `namn`, `frisk` och `http_status`. Vid anslutningsfel är HTTP-status `null`. |
| `kontrollerad` | Tidpunkt för avstämningen i UTC. |

Admin visar tillämpad revision och hälsa när statusen är högst 60 sekunder gammal.
Om aktuell status saknas kan admin fortfarande begära inaktivering.
Admin väljer ett godkänt mål i listan. Publiceraren kontrollerar driftregistret igen innan Caddy laddar revisionen.

Öppna **Admin → Tjänster** för att spara ett utkast och förhandsvisa aktiveringen.
Förhandsvisningen gäller i 15 minuter. Granska igen om utkastet eller den begärda revisionen har ändrats.
**Återställ revision** begär en ny revision för den valda tjänsten. Övriga tjänster behåller sina vägar.
Auditloggen visar vem som begärde ändringen, när den begärdes och om appen tog emot den.

Vid start laddar Caddy grundkonfigurationen. Publiceraren läser journalen och tar bort återkallade mål ur reservkonfigurationen.
Den jämför därefter reservkonfigurationen med vad Caddy kör. Sedan läser den hela önskade revisionen i en SQLite-transaktion.
Vid ändring kör publiceraren `caddy validate`, laddar hela konfigurationen och läser tillbaka den.
Caddy behåller föregående konfiguration vid en avvisad laddning.
Om bekräftelsen brister försöker publiceraren återställa den föregående kända konfigurationen.
En tjänst som tappar hälsan får egen felstatus. Kortlänksappen ska fortsätta svara.

## Lokalt prov

Använd den lokala appimagen `ghcr.io/armandur/svky.se:latest` och cacha Compose-filernas låsta Caddy-image.
Provet använder appkoden från arbetsytan och en ny SQLite-databas. Det hämtar en ledig lokal port med `svc`.

```sh
SVKY_TJANSTEPROXY_PROV=1 .venv/bin/python -m pytest -q tests/test_tjansteproxy*.py
```

Sätt även `SVKY_TJANSTEPROXY_WEBBLASARE=$HOME/.local/share/shot-venv/bin/python` för Chromium-provet.

Produktionsprovet använder en lokal CA och separata provvolymer. Det jämför TLS-värdarna och lagringen före och efter laddning.
Provet använder ett stagingprojekt samtidigt för att kontrollera att miljöernas status och tjänstevägar hålls isär.

### Bibelord i lokal Compose

Provet hämtar Bibelords låsta GHCR-image och använder en syntetisk källa på det interna målnätet.
Admin publicerar samma container under `/bibelord` och `/andraord` och publicerar sedan ett separat testmål.
Provet kontrollerar widgeten med tom cache, RSS-varianterna och ett versbyte i öppna widgetar vid 390 och 1280 pixlar.
Det stoppar Bibelord, inaktiverar prefixet, startar tjänsten och återställer revisionen från admin.
Grannlänken ska ge samma HTTP 302 och Location under hela förloppet.

Produktionsprovet använder samma volym när det återskapar containern. Det provar också upptäckt med enbart imagens tjänstemålsetiketter.

```sh
SVKY_TJANSTEPROXY_PROV=1 \
SVKY_TJANSTEPROXY_WEBBLASARE="$HOME/.local/share/shot-venv/bin/python" \
  .venv/bin/python -m pytest -q -s tests/test_bibelord_prod_compose.py tests/test_tjansteproxy_compose.py -k bibelord
```

Kompatibilitetsprovet använde Chromium 53.0.2785.0 på det interna målnätet via Caddy.
Vid 1280 × 900 laddade båda Spectral-filerna och widgeten anpassade textstorleken.
Den öppna widgeten hämtade revisionen med `Origin: null` och visade nästa provvers efter den ordinarie minutkontrollen.

### Bibelord på staging efter separat klartecken

1. Ledaren inväntar lokalt test och merge-OK. Ledaren tar sedan ett separat beslut om staging.
2. Ledaren pushar den mergade versionen efter pushklartecken. Stagingtimern hämtar och verifierar appens signerade image.
3. Drift hämtar driftkoden för samma commit via driftytan. Drift förbereder staging enligt början av dokumentet.
4. Drift skapar `bibelord-rss/.env` på stagingvärden med filrättighet `0600` och sätter `SVK_WEBAPI_KEY`.
   Git ignorerar filen. Compose läser den när Bibelord startar.
   Bibelord skickar nyckeln i HTTP-huvudet `SvkAuthSvc-ApiKey`.
   Webbplatsens OpenAPI dokumenterar huvudet för Enheter v2. Stödet för `/api-v3/bibleword` är obekräftat.
   [OpenAPI för Enheter v2](https://www.svenskakyrkan.se/webapi/api-v2/swagger/Enheterv2/swagger.json)
5. Drift startar stagingprofilens Caddy och publicerare. Det skapar målnätet `svky-staging_tjanster`.
6. Drift hämtar GHCR-imagen och startar Bibelord med kommandona nedan.
   Tjänsten behöver utgående DNS och HTTPS på port 443 till `www.svenskakyrkan.se`.
   Det separata källnätet ger utgående trafik. Målcontainern publicerar ingen värdport.
7. Drift granskar och godkänner `bibelord-rss` i driftytan.
8. Drift kontrollerar appens `/healthz` på Caddys loopbackport och Bibelords hälsa i publicerarens statusfil.
   Drift pekar sedan om Tailscale Serve på 8443 till den porten. Mailpit behåller sin port.
9. En stagingadmin förhandsvisar och aktiverar prefixet `bibelord` med mål-ID `bibelord-rss`. Rasmus provar länkarna över tailnet.
10. Drift verifierar huvudstödet genom att kontrollera att Bibelord hämtar en vers från källan efter start.
    Prova med tom cache och kontrollera att RSS går från HTTP 503 till 200 eller börjar direkt med 200.
    Om källan svarar HTTP 401 eller 403 anger Bibelords logg att källan avvisade API-nyckeln.

```sh
docker compose -p svky-staging -f docker-compose.staging.yml --env-file .env.staging \
  --profile tjansteproxy up -d --build caddy-tjanster publicerare
docker compose -f bibelord-rss/compose.staging.yml pull bibelord-rss &&
  docker compose -f bibelord-rss/compose.staging.yml up -d bibelord-rss
```

Efter godkännandet och hälsokontrollen pekar drift Serve till Caddy. Exemplet använder Caddys loopbackport 8003.

```sh
curl -fsS http://127.0.0.1:8003/healthz
sudo tailscale serve --bg --https=8443 http://127.0.0.1:8003
sudo tailscale serve status
```

Vid källfel behåller Bibelord den senaste giltiga versen. Om nyckeln saknas i miljön loggar tjänsten det och hoppar över källanropen.
Med tom cache visar widgeten reservtext med HTTP 200. RSS svarar med HTTP 503 tills tjänsten har en vers.
Hälsoadressen mäter om tjänsten svarar. Kontrollera RSS eller widgeten för att se om källhämtningen har gett en vers.
I staging väljer admin prefixet. `BIBELORD_PUBLIC_PREFIX` är reserv för en annan proxy som saknar `X-Forwarded-Prefix`.

På staging återstår att kontrollera signerad version, vägval genom Tailscale Serve och HTTPS-svar från den riktiga adressen.
Prova med två tailnet-klienter om de delar gräns för anrop. Kontrollera verklig källhämtning och ett dygnsskifte.
Om provet behöver backa, inaktivera tjänsten och peka tillbaka Serve till appens gamla loopbackport.
Om källprovet misslyckas, inaktivera Bibelords prefix i admin.
Stoppa sedan Bibelord med `docker compose -f bibelord-rss/compose.staging.yml stop`.
Inför ett separat produktionsbeslut återstår prov på fysisk PLAYipp-spelare, stöd från källägaren, villkor för återpublicering och utsedd driftansvarig.

### Bibelord i produktion

[Produktionsstacken](../bibelord-rss/compose.prod.yml) använder projektet `svky-prod-bibelord` och versvolymen `svky-prod-bibelord_verses`.
Produktions-Caddy når Bibelord på port 8080 via `svk-short_tjanster`. Bibelord saknar värdport.
Källnätet ger utgående DNS och HTTPS till `www.svenskakyrkan.se` på port 443.
Compose ger källnätet generell utgående trafik.

Följ [Bibelord-steget i produktionskörlistan](produktionsbyte.md#7-starta-och-aktivera-bibelord).
Där finns kommandon för nyckelfilen, prov med första versen och återgång.
