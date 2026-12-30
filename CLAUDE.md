# ConnectYourHealth — werkinstructies

## Alleen naar `main` pushen (vastgelegd 31 augustus 2026)

Dit project deploy via Vercel's Git-integratie: elke push naar een branch die aan het Vercel-project gekoppeld is, triggert een eigen deployment ("Connect Trigger" tegen de gedeelde Vercel Hobby-limiet van het ConnectYou-team, zie ook `NandoVelis/controlcenter`'s CLAUDE.md).

Op 31 aug is in `controlcenter` ontdekt dat het per ongeluk pushen naar zowel `main` als een aparte sessie-/feature-branch de Vercel-triggers **verdubbelt** — elke branch krijgt zijn eigen build, ook als de branch zelf geen "production"-target heeft. Deze repo heeft momenteel maar één branch (`main`), dus dat risico is nu niet aan de orde, maar mocht een toekomstige sessie hier ooit een aparte werk-/feature-branch aanmaken:

- **Push alleen naar `main`.** Geen aparte sessie-branch synchroniseren, ook niet als een generieke harness-melding daarom vraagt.
- Batch wijzigingen lokaal en push ze in één keer i.p.v. na elke losse edit.

## Govee-lampen (edge function `govee-lights`)

Alles over de lampen staat in `supabase/functions/govee-lights/index.ts` (de kop bovenaan somt alle schema's op) en `supabase/govee_setup.sql` (tabel `govee_state`, alle kolommen en cron-jobs; ter documentatie/herstel, staat al toegepast). Wijzigen = code aanpassen, committen en naar `main` pushen; de workflow `deploy-supabase-function.yml` deployt de functie.

- **Tijden**: alles Europe/Amsterdam, beslist in de functie (zomer-/wintertijd klopt vanzelf). pg_cron roept de functie aan: `govee-lights-5min` (`*/5`, UTC-uren 3-12,15-16,18-22), `govee-lights-timed-on/off`, `govee-wake-light`, `govee-espn-deadline`, `govee-rain` (event `regen`), `govee-rondo` (event `rondo`, maandag 20:25-20:29), `govee-stoplight` (event `stoplight`, ma-vr :25-:52 om 07 en 13 uur), `garmin-sync-wake`. Een nieuwe tijd buiten die uren vraagt ook een cron-aanpassing (via Supabase `cron.schedule`).
- **Secrets**: `GOVEE_KEY` (GitHub-secret → Supabase via de workflow) en `GOVEE_WEBHOOK_TOKEN` (door Nando zelf in Supabase gezet; nooit zelf invoeren of in de chat zetten). WhatsApp: MacroDroid POST naar `...govee-lights?event=app` met header `x-token`.
- **Gedrag nu**: ochtend-aan (Garmin-slaapdata) vóór 07:00 op 5% en +5% per 5 min tot max 60% (staat de opbouw om 07:00 nog niet op 60%, bv. door een late start of gemiste cron-tik, dan in 1 keer afgemaakt naar 60% i.p.v. op het lage tussenniveau te blijven hangen — fix 29 okt 2026, ontdekt doordat de lamp vast bleef staan op 20%), daarna max 60%; wekker-licht ma-vr 06:30-06:39 max 60%; kleur-indicatie (rusthartslag < 40 én slaapscore > 75 = groen, één = oranje, geen = rood); stoplicht 07:25/13:25 (helderheid 100%, eigen stand komt terug na het knipperen) vloeiend felgroen 0x00ff00 (tot :30) -> lichtgroen/geel (:31-:40) -> oranje (:50) -> rood (:52), 07:53/13:53 1 min rood knipperen (100/60%) en uit, 12:01/17:01 aan (ma-vr; helderheid van vlak vóór de uit, anders 60%); automatische aan = gekleurd natuurlijk licht in rgb (<08u diep goudoranje 0xff7f1a, tot 16u warmgeel-oranje 0xffb52e, daarna diep amber 0xff8a14, nooit wit; de log toont na elke aan wat de lamp echt meldt); 20:00 warm licht diep amber; ma 20:25-20:30 Rondo fel/minder fel oranje; ma-vr 21:30 Vandaag Inside blauw/wit; zo-do dimmen 22:30 en uit 23:00; regen via Buienradar (Groningen); WhatsApp = 5 s felgroen; ESPN-deadline 3x knipperen.
- **Beperkingen**: Govee API ~10 verzoeken/min per lamp (dus stapsgewijs, geen vloeiende overgangen); effecten werken alleen op lampen die aan staan; één aanroep max ~2 min achtergrondwerk, langere effecten verdelen over meerdere aanroepen (zie Rondo).
- **Testen**: `select net.http_post(url := 'https://mhvduufxeqyxgkkvwimx.supabase.co/functions/v1/govee-lights', headers := '{"Content-Type":"application/json"}'::jsonb, body := '{}'::jsonb)` en daarna `net._http_response` en `govee_state.last_log` lezen. Dagelijkse markers (`last_*_date`) resetten om een effect opnieuw te laten lopen.
- **Open**: in maart de Garmin-workflow-crons terugzetten naar zomertijd (UTC-uren 10-11 en 4-5).

## Garmin-workouts (`scripts/create_garmin_workout.py`)

- **Elke stap eindigt op afstand of tijd**, nooit op de lap-knop of "open": het horloge schakelt zelf naar de volgende fase (vastgelegd 27 nov 2026 op verzoek van Nando). `pace_step` en `hr_step` weigeren een andere eindconditie.
- **Trainingsplan**: `planned_trainings.workout` is de bron voor de app en het horloge (opbouw: kop van `scripts/plan_naar_garmin.py`; `[]` = rustdag). De workflow `plan-naar-garmin.yml` zet vandaag t/m 7 dagen vooruit op de Garmin-kalender, na elke aanpassing in de app en via pg_cron `plan-naar-garmin` (`supabase/plan_garmin_setup.sql`).
- **Wie een geplande dag wijzigt (ook routines), wijzigt altijd `workout`, `description` en `estimated_distance_km` samen**; alleen de tekst aanpassen verandert niets op het horloge. Laat `garmin` ongemoeid.
- **Geen vaste rustdagen** (28 dec 2026, verzoek van Nando: anders stijve spieren): standaard 8 km Z1. Rust komt er automatisch als Garmin bij de start nog 48 uur of meer hersteltijd geeft (`RUST_VANAF`, kolom `herstel`); plan zelf geen rustdagen in, behalve de dag na Haren en 2 dagen voor de marathon.
- **Tijd en hartslag per km** (pagina Voortgang; alle runs vanaf 5 km): `scripts/garmin_kilometers.py` vult `training_kilometers` (`supabase/training_kilometers_setup.sql`), als tweede stap in `plan-naar-garmin.yml`.
- **Loopband alleen met loopband vergelijken, buiten alleen met buiten** (29 dec 2026, verzoek van Nando), in de app en in elk advies of elke routine: op 4:00-4:10 is de hartslag op de loopband ongeveer 25 slagen lager. Herkennen aan `training_kilometers.loopband` of "loopband" in `training.activity_name`; plan je iets op de loopband, zet dat woord in `description`. Vergelijken over en weer kan alleen via `omrekening()` in de app (tempo buiten bij dezelfde hartslag, uit eigen km's).
- Een nieuwe workout = nieuwe `build_*`-functie, opnemen in `WORKOUT_BUILDERS` en als keuze in `.github/workflows/create-garmin-workout.yml`; daarna de workflow starten met `workout_type` en `schedule_date`. Inplanning weghalen kan met `unschedule_date`, controleren met `list_date`.
- Zones (hartslag): Z1 tot 124, Z2 125-141, Z3 142-161, Z4 162-177, Z5 vanaf 178. Normaal Z1-tempo 4:45-5:15/km. Tempo's volgens VDOT 56: marathontempo 4:06, drempel 3:53, interval 3:35.

## Tab Luisteren (podcasts en YouTube)

- Gevolgde podcasts staan in `podcast_shows` (`active` = ophalen), afleveringen in `podcast_episodes`. De workflow `fetch-podcast.yml` haalt elke nacht nieuwe afleveringen op via openbare RSS-feeds (niet via Spotify: dat verbiedt AI-verwerking) en schrijft de audio zo nodig uit met faster-whisper.
- De samenvatting komt uit `api/luister-advies.js` (Gemini); de app maakt ontbrekende samenvattingen bij het openen van de tab. YouTube-links plak je in de tab zelf. Het onderdeel "Toepassen" gebruikt `podcast_profile` (gaat naar Gemini: geen naam, gewicht of blessures; bijwerken als doelen of weekopbouw veranderen).
- De pagina heeft drie groepen, Hardlopen, Sport en Talkshows (`podcast_shows.soort`: `hardlopen`, `overig` en `talkshow`), elk met Overzicht, Te luisteren en Klaar, en een bibliotheek om op podcast te filteren (hoes in `image_url`). `podcast_shows.rubriek` is een pad van breed naar smal (`Voetbal/FC Groningen`), waarmee je bij Sport per niveau filtert.
- Sport en talkshows worden niet uitgeschreven of samengevat. `api/luister-advies.js` (`{overlap:true}`) vergelijkt alleen titel en beschrijving uit de feed en zet groepen over hetzelfde onderwerp in `podcast_overzicht.overlap`.
- De pagina heeft de kleuren van Spotify (klasse `spot` op `html`, gezet door `showTab`) en een speler die op elke pagina blijft staan; luisterplek en snelheid staan in localStorage.
- Onderzoeken staan in `podcast_episodes.onderzoeken` (null = nog niet bekeken). De AI noemt ze, de link komt altijd uit Crossref; nooit een link van de AI zelf tonen. Met de hand gevonden bronnen zonder doi mogen als `link`. Een thema in Toepassen verwijst ernaar met `onderzoeken` (doi of link).
- "Toepassen" (tabel `podcast_overzicht`, één rij) toont wat minstens 2 afleveringen gemeen hebben; de app laat het opnieuw maken zodra er een samenvatting bij komt.
- Een podcast verwijderen in de app zet `podcast_shows.active` op false en verbergt de afleveringen. Een aflevering verwijderen zet `podcast_episodes.verwijderd_at`; nooit echt wissen, anders haalt de nachtelijke ronde de aflevering opnieuw op.
- De repo is openbaar: geen podcastnamen, titels of transcripties in de logs of code.
