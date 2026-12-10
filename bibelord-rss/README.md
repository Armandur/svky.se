# Bibelord i svky.se

GitHub Actions bygger och publicerar Bibelord till `ghcr.io/armandur/bibelord-rss`.
Källkoden och enhetsproven finns i [Armandur/bibelord-rss](https://github.com/Armandur/bibelord-rss).

Under Tjänstemål i driftytan ser du körande digest, Compose-låset och vad GHCR-taggen `main` pekar på.
Driftytan visar tidpunkten för registerkontrollen i svensk lokaltid.
Samlaren återanvänder GHCR-svaret i fem minuter. Vid registerfel visar driftytan okänt.
Samlaren hittar låsen i tjänsternas `compose.staging.yml` och `compose.prod.yml` via etiketten `se.svky.mal.id`.

## Byt digest

1. Hämta den nya digesten från Bibelords GitHub Actions-körning.
2. Spara hela nuvarande `image:`-värdet för miljön som du byter.
3. Ändra `image:` i `compose.staging.yml`. Kör kommandona från svky.se:s reporot med stagingens befintliga `bibelord-rss/.env`.

   ```sh
   fil=bibelord-rss/compose.staging.yml
   docker compose -f "$fil" config --images &&
     docker compose -f "$fil" pull bibelord-rss &&
     docker compose -f "$fil" up -d bibelord-rss
   ```

4. Kontrollera att driftytan visar ett friskt mål. Öppna widgeten och RSS via det aktiva prefixet.
   Kontrollera att Bibelord hämtar en färsk vers enligt [produktionskörlistans prov](../docs/produktionsbyte.md#7-starta-och-aktivera-bibelord).
5. Efter godkänt stagingprov, sätt samma digest i `compose.prod.yml` och upprepa kommandona med `fil=bibelord-rss/compose.prod.yml`.
   Produktion använder den befintliga `bibelord-rss/.env.prod`.

Om provet faller, sätt tillbaka föregående `image:`-värde i miljöns Compose-fil.
Kör `pull` och `up -d` igen. Kontrollera målets hälsa, widgeten och RSS.
Behåll miljöfilen och den namngivna versvolymen under både byte och backning.

### Första bytet från en lokalt byggd image

Spara den körande imagen före första bytet till GHCR. Sätt `fil` till miljöns Compose-fil.
Välj en lokal reservtagg för miljön. Exemplet gäller produktion.

```sh
reserv=svky-prod-bibelord:fore-ghcr
container=$(docker compose -f "$fil" ps -q bibelord-rss) &&
  image=$(docker inspect --format '{{.Image}}' "$container") &&
  docker tag "$image" "$reserv"
```

Om första bytet faller, starta från reservtaggen med samma Compose-projekt.

```sh
printf 'services:\n  bibelord-rss:\n    image: %s\n' "$reserv" |
  docker compose -f "$fil" -f - up --pull never -d bibelord-rss
```
