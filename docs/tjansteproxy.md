# Tjänstevägar i staging

Produktions-Caddy fortsätter skicka trafiken till kortlänksappen. Staging har en egen Caddy i Compose-profilen `tjansteproxy`.
Tailscale Serve terminerar TLS. Caddy tar emot trafik från värdens loopbackport och skickar övriga vägar till kortlänksappen.
Stagingens apphälsa och Mailpit behåller sina befintliga loopbackportar.

## Förbered staging

1. Skapa en katalog som drift äger. Sätt `SVKY_STAGING_TARGETS_DIR` till katalogens sökväg i `.env.staging`.

2. Skriv `mal.json` i katalogen. Använd `{}` om drift ännu saknar godkända mål.

3. Ange stagingens publika ursprung i `BASE_URL`. Ta med porten som Tailscale Serve använder.

4. Välj en ledig loopbackport i `SVKY_STAGING_CADDY_PORT`. Förvalet är 8002.

5. Starta `caddy-tjanster` och `publicerare` med Compose-profilen `tjansteproxy` när stagingprovet har klartecken.

6. Kontrollera `/healthz` på Caddys loopbackport. Peka sedan stagingens Tailscale Serve på den porten.

Drift kan peka Tailscale Serve på appens tidigare loopbackport för att återgå till kortlänksappen.
Publiceraren och Caddy delar en Unix-socket. Appen läser statusvolymen med skrivskydd och saknar åtkomst till socketen och målnätet.
Stagingappen håller en SQLite-anslutning öppen så att publiceraren kan läsa databasen via sin skrivskyddade volym.

Staging-Caddy skickar anslutningens adress till appen för rate limiting. Med Tailscale Serve kan flera besökare därför dela gräns.

## Godkänn ett mål

Anslut målcontainern till stagingens interna Compose-nät `svky-staging_tjanster`. Ge containern ett unikt DNS-alias på nätet.
Publicera ingen värdport för målet. Välj en hälsoväg som kan svara utan inloggning.
Ge varje publik väg en fast omskrivning. Låt `/` i registret stå för själva prefixet, till exempel `/bibelord`.

```json
{
  "provmal": {
    "namn": "Tjänst för stagingprovet",
    "vard": "provmal-http",
    "port": 8080,
    "halsovag": "/healthz",
    "publika_vagar": {
      "/": "/widget",
      "/rss.xml": "/rss.xml",
      "/revision": "/widget/revision",
      "/font.woff2": "/assets/font.woff2"
    },
    "cors": ["/revision", "/font.woff2"]
  }
}
```

Byt ut hela `mal.json` atomärt. Skriv den nya filen bredvid den gamla och byt namn inom samma katalog.
Ta bort mål-ID:t ur filen för att återkalla godkännandet. Publiceraren tar bort målets vägar vid nästa avstämning.
Om drift godkänner mål-ID:t igen kan en kvarstående önskad revision publicera målet på nytt.

Om Caddys admin-API är otillgängligt rapporterar publiceraren att den aktiva konfigurationen är okänd.
Vid en brådskande återkallelse kan drift stoppa målcontainern.

Caddy skickar GET och HEAD till de godkända vägarna och bevarar frågeparametrar. Övriga anrop inom prefixet får 404.
Caddy matchar sökvägar utan hänsyn till skiftläge och avkodar `%2f` i prefixet.
Den fasta omskrivningen skickar alltid driftens godkända sökväg till målet, oavsett hur besökaren skrev den publika adressen.
Caddy filtrerar sessionsuppgifter och sätter en CSP-sandlåda som ger widgeten en opak origin. Den avvisar omdirigeringar från målet.
Lista publika resurser som behöver anonyma CORS-svar under `cors`. Det gäller till exempel webbtypsnitt och revisionsanrop.
Skript, stilmallar, bilder, typsnitt och revisionsanrop behöver använda vägar under det valda prefixet.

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
Publiceraren kör `caddy validate`, laddar hela konfigurationen och läser tillbaka den. Vid fel återställer den föregående bekräftade konfiguration.
En tjänst som tappar hälsan får egen felstatus. Kortlänksappen ska fortsätta svara.

## Lokalt prov

Använd den lokala appimagen `ghcr.io/armandur/svky.se:latest` och den cachade Caddy-imagen.
Provet använder appkoden från arbetsytan och en ny SQLite-databas. Det hämtar en ledig lokal port med `svc`.

```sh
SVKY_TJANSTEPROXY_PROV=1 .venv/bin/python -m pytest -q tests/test_tjansteproxy*.py
```

Sätt även `SVKY_TJANSTEPROXY_WEBBLASARE=$HOME/.local/share/shot-venv/bin/python` för Chromium-provet.
