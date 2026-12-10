# Staging på svky-servern

Staging ersätter den handstartade dev-stacken som tidigare nåddes på
`100.74.163.31:8000`. Miljön har produktionens säkerhet men ingen av dess
utgående verkningar: all e-post fångas av Mailpit och når aldrig en riktig
mottagare.

Underlaget till upplägget står i backlog-docen "Staging och promotion:
underlag från slöjda.de". TASK-1087 äger resten av kedjan.

## Nås bara över tailnet

Ingen publik DNS-post och inget ACME-certifikat. `tailscale serve` terminerar
TLS på tailnet-adressen med ett certifikat Tailscale ställer ut.

**Portarna 8443 och 8444, inte 443.** Produktionens Caddy publicerar
`443:443`, vilket binder ALLA gränssnitt på värden, tailnet inräknat. En
`tailscale serve` på 443 hade krockat med den, och en förfrågan mot
ts.net-namnet hade i bästa fall besvarats med produktionens certifikat.

## Första gången

```sh
cd ~/svk-short          # utcheckningen, samma som produktionen
                        # (katalognamnet är från före namnbytet och
                        #  byter inte av att repot gjorde det)
cp .env.staging.example .env.staging

# Skapa databaskatalogen SJÄLV, före första starten.
mkdir -p data-staging
```

**Katalogen måste finnas innan stacken startas.** Gör den inte det skapar
Docker den som `root:root`, och imagen kör som `appuser` (uid 1000, se
`USER appuser` i Dockerfile). Appen får då inte skriva och kraschar med
`sqlite3.OperationalError: unable to open database file` - ett fel som pekar
mot databasen när problemet är ägarskapet. Blev det ändå fel:
`sudo chown -R 1000:1000 data-staging`.

Fyll i `.env.staging`: en EGEN `SECRET_KEY` (`openssl rand -hex 32`), aldrig
produktionens. `BASE_URL` ska vara den adress serve publicerar, med `https`.
`SVKY_IMAGE` sätts i nästa steg. `ADMIN_EMAILS` med din adress ger dig
adminrätt direkt, utan en `UPDATE` i sqlite efter varje omstart.

Sätt upp serve en gång:

```sh
sudo tailscale serve --bg --https=8443 http://127.0.0.1:8001
sudo tailscale serve --bg --https=8444 http://127.0.0.1:8025
sudo tailscale serve status
```

Slå **aldrig** på funnel för portarna. Det vore att lägga hela stagingen, och
hela dess brevlåda, på internet.

## Starta och byta version

Skriv digesten i `.env.staging` och kör med `--env-file`, så gäller den för
varje kommando i stället för bara det du råkar sätta variabeln på:

```sh
drift/svky-digest.sh latest          # skriv in resultatet som SVKY_IMAGE

STAGING="-p svky-staging -f docker-compose.staging.yml --env-file .env.staging"
docker compose $STAGING up -d
docker compose $STAGING ps
docker compose $STAGING logs -f svky
```

Utan `--env-file` faller varje anrop på `required variable SVKY_IMAGE is
missing a value`, eftersom compose bara läser `.env` automatiskt - och den
tillhör produktionen.

Filen är fristående, inte ett override-lager, och `-f` är därför obligatorisk.
Glöms den bort startar produktionsstacken i stället, vilket är högljutt fel
och inte tyst fel.

`SVKY_IMAGE` är obligatorisk med `:?`. Stacken vägrar starta odefinierad
hellre än att tyst dra `:latest` - hela poängen med staging är att veta exakt
vilken version som provades.

Varje sida i staging bär en gul markering överst, satt av `MILJO: staging`
i compose-filen. Den styr ingen spärr - att posten fångas beror på
`SMTP_HOST`, inte på markeringen. Glöms `MILJO` bort blir utseendet
produktionens, vilket är rätt håll att fela åt.

- Appen: <https://svky-server.ussuri-tawny.ts.net:8443>
- Brevlådan: <https://svky-server.ussuri-tawny.ts.net:8444>

## Staging uppdaterar sig själv

En timer kollar var femte minut om `:latest` pekar på en ny digest. När
staging redan kör imagen med fungerande WAL-kontroll är timern tyst.

1. Timern verifierar signaturen och hämtar imagen med digesten.
2. Den jämför imagens OCI-revision med Git HEAD. Den kontrollerar också
   driftfilerna mot commitens innehåll.
3. Den kontrollerar effektiv Compose före bytet. Appen måste få rätt
   digest, datakatalog, skrivskyddad statusvolym och `TJANS_PUBLICERING=1`.
4. Den byter env-filen atomärt och startar appen med den kontrollerade
   Compose-filen. Den provar apphälsa och att appen kan läsa WAL-filerna.

Vid versionsglapp visar driftytan att staging väntar på matchande driftkod.
Följ [koderna i produktionskörlistan](produktionsbyte.md#2-hämta-och-rulla-ut-driftkod).
Timern flyttar aldrig utcheckningen.

**Servern hämtar, GitHub pushar inte.** Följden är att GitHub inte har någon
åtkomst alls till värden: inget deploykonto, ingen sudoers-rad, ingen
inkommande ssh. Förtroendeankaret är cosign-signaturen, inte transporten.
Priset är upp till fem minuters fördröjning och att utfallet syns i
journalen i stället för i CI-körningen.

Installera en gång:

```sh
sudo cp drift/systemd/svky-staging-uppdatera.* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now svky-staging-uppdatera.timer
systemctl list-timers svky-staging-uppdatera
```

Ändras enhetsfilerna senare måste de kopieras om - `/etc/systemd/system/`
bär KOPIOR, inte länkar till utcheckningen.

Följ vad den gör:

```sh
journalctl -u svky-staging-uppdatera.service -f
sudo systemctl start svky-staging-uppdatera.service   # kör direkt, utan att vänta
```

Om en kontroll faller efter bytet lämnar timern staging för felsökning.
Journalen visar vilken digest env-filen anger och vilken container Docker
ser. Föregående env-fil ligger kvar som
`.env.staging.forra` för den som ändå vill backa för hand.

Notiser är valfria och kräver `NTFY_URL` och `NTFY_TOKEN` i
`/home/rasmus/.config/ntfy.env`. Utan filen är jobbet tyst.

Larmen går till den DELADE ntfy-instansen, aldrig till en lokal på samma
server - en larmväg som körs på servern den larmar om tystnar precis när den
behövs. Topicerna är policyns `svc_ops` (titta idag) och `svc_alert` (väck
mig), inte egna. Se `~/workspace/infraparm/kapitel/07-notifieringar.md`.

**Bara fel notifieras.** En lyckad stagingdeploy sker vid varje push till main
och kräver ingen handpåläggning. En kanal som mest bär bra nyheter slutar man
öppna.

## Bibelord på staging

Bibelord kör en egen GHCR-image. Drift hämtar imagen med den digest som stagingfilen anger.
Följ [stagingstegen för Bibelord](tjansteproxy.md#bibelord-på-staging-efter-separat-klartecken) för den första starten.
Följ [rutinen för digestbyte](../bibelord-rss/README.md#byt-digest) vid senare byten.

## Att ta en provad version vidare till produktion

Följ [produktionskörlistan](produktionsbyte.md) inför det första bytet för tjänstevägar och Bibelord.
Den går från förberedelser och torrkörning till appbyte, Caddy-byte och aktivering av Bibelord.

Vid senare appbyten använder du promoteringen med samma kontroller av staging, driftkod och backup.
Ny app kräver inget Caddy-byte om Caddys driftkonfiguration är oförändrad.

```sh
drift/svky-promotera.sh
drift/svky-promotera.sh --ja
```

Torrkörningen verifierar signatur, driftrevision, effektiv Compose, backup och namninventering.
Med `--ja` byter skriptet appen och kontrollerar apphälsa och WAL.

Cosign installeras en gång:

```sh
sudo curl -fsSL -o /usr/local/bin/cosign \
  https://github.com/sigstore/cosign/releases/latest/download/cosign-linux-amd64
sudo chmod +x /usr/local/bin/cosign
```

Ingen nyckel lagras någonstans. Signeringen är nyckellös: CI byter GitHubs
kortlivade OIDC-token mot ett certifikat, och verifieringen kontrollerar att
certifikatet är utställt till exakt vårt repository, vår workflowfil och
`main`.

**Bilder byggda före 2026-09-07 har ingen signatur** och avvisas därför. Det
är rätt beteende, men betyder att en rollback till en så gammal digest måste
göras med `docker compose` direkt, förbi skriptet, och med öppna ögon.

Vill du verifiera en enskild digest utan att befordra något:

```sh
drift/svky-verifiera.sh ghcr.io/armandur/svky.se@sha256:<digest>
```

## Databasen

`data-staging/` är stagingens egen katalog och ligger i `.gitignore`.

**Kopiera inte produktionsdatabasen hit.** svky lagrar anställdas
e-postadresser, och tjänsten har inget datainnehåll som kräver verklig data
för att prova en ändring. Seeda med påhittade adresser i stället.

Adminrätt sätts med `ADMIN_EMAILS` i `.env.staging` och gäller från nästa
uppstart. Den ger bara, tar aldrig ifrån - att stryka en adress degraderar
alltså ingen, avsättning sker i adminytan där den syns i audit-loggen.

## Fallgropar

- **En ändrad Caddyfile kräver omstart.** `up -d` jämför Compose-definitionen.
  Det jämför inte innehållet i den monterade filen. Git kan ge filen en ny inode medan containern behåller den gamla.
  Vid en ren filändring, kör `docker compose restart caddy` i produktionsprojektet under ett godkänt avbrott.
  `caddy reload` i den körande containern läser fortfarande filen från den gamla inoden.
  Följ [körlistan](produktionsbyte.md#6-byt-caddy-och-starta-publiceraren) när du inför produktionspubliceraren.
- **Byter tailnetet namn i Tailscale-adminen** slutar certifikaten gälla,
  eftersom de är utställda på FQDN:en. Kör `sudo tailscale serve reset` och
  båda serve-raderna igen, och rätta `BASE_URL` i `.env.staging`.
- **`SMTP_*` hör hemma i compose-filen, inte i `.env.staging`.** Sätts de i
  env-filen vinner de, och då kan staging nå Lettermint.

## Driftytan

Driftytan visar läget och köar begäranden. Samlaren kör varje minut som `rasmus`.
Den frågar Docker och systemd och skriver `/var/lib/svky/lage.json`.
Driftytan läser lägesfilen och har skrivåtkomst till begärankatalogen.

När du godkänner eller återkallar ett tjänstemål skriver driftytan mål-ID:t i en markörfil.
Filnamnet avgör vilken av två fasta åtgärder systemd startar.
Jobbet kör som `rasmus` och kontrollerar att mål-ID:t står i lägesfilen.
Vid godkännande läser jobbet containerns etiketter på nytt och använder publicerarens regler.
Jobbet hittar registerkatalogen via stagingpublicerarens skrivskyddade montering på `/mal`.
Det ersätter `mal.json` atomärt och skriver resultatet. Systemd städar markören och startar samlaren.
Driftytan visar sedan kvittot. Flödet kräver inga nya sudoers-rader.

Installera:

```sh
sudo cp drift/systemd/svky-samla-lage.* drift/systemd/svky-driftyta.service \
  /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now svky-samla-lage.timer svky-driftyta.service
sudo systemctl start svky-samla-lage.service      # fyll filen direkt
sudo tailscale serve --bg --https=8445 http://127.0.0.1:8002
```

Adressen blir <https://svky-server.ussuri-tawny.ts.net:8445>.

**CI-raden kräver en token.** Lägg en fine-grained GitHub-token med ENDAST
`Actions: read` som `SVKY_GITHUB_TOKEN` i `/home/rasmus/.config/svky-drift.env`.
Utan den säger ytan att den inte vet - vilket är sant. Det är inte samma sak som
att bygget är grönt: ett bygge som FALLER når aldrig den här servern, så utan
raden läses tystnad som framgång.

**Ändrar du `svky-driftyta.py` måste kopian rullas ut på nytt** med samma
`install`-rad och en omstart. `/usr/local/bin` bär en kopia, inte en länk -
samma fälla som Caddyfile och systemd-enheterna.

### Driftkoden når servern för hand

Appens kod kommer hit som en signerad image. **Driftkoden gör inte det** -
`drift/` och systemd-enheterna når servern bara genom `git pull` och
`sudo cp`. Ytan visar därför två saker, som slocknar vid OLIKA tillfällen:

- **Hur många commitar utcheckningen ligger efter**, med målcommitens ämnesrad
  så man vet vad som hämtas. Slocknar när koden hämtats.
- **Vilka rotägda kopior som inte matchar utcheckningen.** Slocknar först när
  de rullats ut.

Att slå ihop dem hade dolt att en hämtning lyckades men utrullningen inte
gjordes. Det inträffade 2026-09-07: `StartLimitIntervalSec`-fixen kopierades
aldrig till `/etc/systemd/system/`, `reset-failed` tog bort varningen, och
knapparna kunde dö tyst igen medan sidan såg frisk ut.

Rulla ut efter en hämtning. Följ körlistan när driftytan eller dess enheter har ändrats.

```sh
cd ~/svk-short && git pull
sudo drift/svky-rulla-ut-drift.sh
sudo systemctl start svky-samla-lage.service
systemctl is-active svky-driftyta.service \
  svky-begaran-godkann-mal.path svky-begaran-aterkalla-mal.path \
  svky-begaran-godkann-mal-produktion.path svky-begaran-aterkalla-mal-produktion.path
```

Utrullningsskriptet installerar kopian i `/usr/local/bin`.
Det kopierar två path-enheter per miljö och deras gemensamma tjänstemall.
Det ger registerjobbet rätt att nå markörerna i den befintliga begärankatalogen.
Skriptet läser om systemd, aktiverar path-enheterna och startar om driftytan.
Kontrollera att driftytan och de fyra path-enheterna för tjänstemål är `active`.
Staging behåller sina markörer och sitt senaste kvitto.
Produktionsdelen har egna knappar, markörer och kvitton.
Om produktionspubliceraren saknas visar driftytan det i produktionsdelen.
Trasig Compose i ena miljön kan låsa båda måldelarna. Kontrollera båda konfigurationerna vid fel.

Det finns **två knappar** för det här på driftytan:

- **Hämta driftkod** kör `git fetch` och `merge --ff-only` i utcheckningen.
  Aldrig `reset --hard`: har någon arbetat direkt på servern vägrar den och
  säger det, i stället för att kasta arbetet tyst. Rullar INTE ut.
- **Rulla ut drift/** kopierar till `/usr/local/bin` och
  `/etc/systemd/system`, laddar om systemd och startar om det långlivade.

Att de är TVÅ är mekaniskt, inte prydlighet. Hämtningens enhet är härdad och
får inte skriva i `/usr/local/bin` eller `/etc` - varje sådan skrivning hade
fällt jobbet på filsystemet mitt i, och en halvkörd installation är sämre än
ingen. Och bara ETT jobb åt gången kan vara aktivt, så kedjade jobb är inget
alternativ. Att de är åtskilda ger dessutom att **en fallerad utrullning inte
kan dölja att koden hämtades.**

**Bootstrapen är manuell, en gång.** De nya enheterna når servern bara genom
att du installerar dem för hand - funktionen som tar bort handgreppet behöver
handgreppet för att installera sig själv:

```sh
cd ~/svk-short && git pull
sudo install -m 644 drift/systemd/svky-begaran-hamta-driftkod.* \\
  drift/systemd/svky-begaran-rulla-ut.* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now svky-begaran-hamta-driftkod.path svky-begaran-rulla-ut.path
```

Därefter räcker knapparna.

**Läget kallas okänt efter fem minuter.** En frusen fil som säger att allt är
bra är värre än ingen fil alls, för den ser ut som ett svar.
