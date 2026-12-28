#!/usr/bin/env python3
"""Synchroniseert Garmin Connect-metrics (VO2max, HRV, rust-hartslag, slaap,
trainingsstatus), trainingsactiviteiten en gewicht naar Supabase.

Nu Tredict's API betaalde toegang vereist (status 402) en Runalyze's
activiteiten/lichaamsmetingen-endpoints een Supporter/Premium-abonnement
vereisen (403), is dit de enige nog werkende, gratis bron voor training +
gewicht -- niet meer alleen een aanvulling op de vitals-fallback.

Draait als GitHub Actions-workflow (.github/workflows/auto-sync-garmin.yml),
niet als Supabase edge function -- de onofficiele garminconnect-library
gebruikt curl_cffi (browser-TLS-fingerprint-imitatie) om Garmin's
bot-detectie te omzeilen, wat in de Deno-edge-function-omgeving niet
te repliceren is.

Login-sessietokens worden na een geslaagde login opgeslagen in de
garmin_session-tabel (Supabase), zodat niet elke run opnieuw met
gebruikersnaam/wachtwoord ingelogd hoeft te worden (kleiner risico op
MFA-verzoeken/rate-limiting). Vereist Multi-Factor-Authenticatie bij de
EERSTE login? Start de workflow dan handmatig via "Run workflow" in GitHub
Actions met de mfa_code-input ingevuld (code uit je e-mail/authenticator-app).
Alle volgende (geplande) runs hergebruiken daarna de opgeslagen sessie.

Sinds okt 2026 bestaat Garmin's officiele, self-service "Personal API" ook --
zet de GitHub Actions-secret GARMIN_PERSONAL_API_KEY en dit script gebruikt
die automatisch i.p.v. de onofficiele garminconnect-login hierboven (geen
MFA/sessiebeheer/curl_cffi meer nodig). Zonder die secret blijft de
garminconnect-login hierboven de fallback. Zie PersonalApiClient hieronder.
"""
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from garminconnect import Garmin, GarminConnectAuthenticationError
import requests

AMSTERDAM = ZoneInfo("Europe/Amsterdam")

# Garmin's nieuwe (okt 2026) officiele, self-service "Personal API"
# (developer.garmin.com/gc-developer-program/personal/) -- gebruikt i.p.v.
# de onofficiele garminconnect-library (hierboven) zodra GARMIN_PERSONAL_API_KEY
# gezet is, met de oude email/wachtwoord-login als fallback zolang dat niet
# zo is. Paden hieronder zijn bevestigd tegen de officiele swagger-docs
# (developer.garmin.com/gc-developer-program/personal/swagger-docs/,
# gecontroleerd 24 okt 2026) -- deze API heeft GEEN endpoint voor VO2max,
# trainingstatus/trainingsbelasting (ACWR e.d.) of een agenda/calendar-
# service (geplande trainingen). Die drie dingen blijven dus leeg zodra
# deze sleutel actief is: vo2max/trainingstatus-kolommen houden via de
# bestaande carry-forward-logica hun laatst bekende waarde (zie
# existing_preserved in main()), en de geplande-trainingen-sync wordt
# expliciet overgeslagen i.p.v. per ongeluk de bestaande rijen te wissen.
GARMIN_PERSONAL_API_BASE = "https://personal.connectapi.garmin.com"
GARMIN_PERSONAL_API_TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"


class GarminPersonalApiError(Exception):
    pass


def obtain_personal_api_token(api_key, retries=3, backoff_seconds=5):
    # Garmin's eigen token-endpoint geeft met enige regelmaat een transiente
    # 5xx (Server Error) terug die bij een directe retry meestal al verdwijnt
    # -- ontdekt 7 dec 2026 doordat dit elk uur draait en dus meerdere keren
    # per dag een "Run failed"-mail opleverde voor iets dat bij Garmin zelf
    # lag, niet in deze code. Alleen 5xx wordt herhaald; een 4xx (bv. een
    # ongeldige sleutel) is niet transient en faalt meteen zoals voorheen.
    last_error = None
    for attempt in range(1, retries + 1):
        resp = requests.post(
            f"{GARMIN_PERSONAL_API_BASE}{GARMIN_PERSONAL_API_TOKEN_PATH}",
            headers={"Authorization": f"ApiKey {api_key}", "Accept": "*/*"},
            timeout=20,
        )
        if resp.status_code >= 500 and attempt < retries:
            last_error = requests.exceptions.HTTPError(
                f"{resp.status_code} Server Error (poging {attempt}/{retries})", response=resp
            )
            time.sleep(backoff_seconds * attempt)
            continue
        resp.raise_for_status()
        token = resp.text.strip()
        if not token:
            raise GarminPersonalApiError("Garmin Personal API gaf een lege bearer-token terug")
        return token
    raise last_error


class PersonalApiClient:
    """Dunne wrapper rond de Personal API die dezelfde methode-namen/-vormen
    teruggeeft als garminconnect.Garmin hieronder, zodat main() zelf
    ongewijzigd blijft -- alleen login() kiest welke van de twee clients
    gebruikt wordt."""

    def __init__(self, api_key):
        self.token = obtain_personal_api_token(api_key)
        self.session = requests.Session()
        self.session.headers["Authorization"] = f"Bearer {self.token}"

    def _get(self, path, params=None):
        resp = self.session.get(f"{GARMIN_PERSONAL_API_BASE}{path}", params=params, timeout=20)
        resp.raise_for_status()
        return resp.json()

    def get_rhr_daily(self, start_date, end_date):
        start = datetime.strptime(start_date, "%Y-%m-%d").date()
        end = datetime.strptime(end_date, "%Y-%m-%d").date()
        rows, d = [], start
        while d <= end:
            hr = self._get("/wellness-service/wellness/dailyHeartRate", {"date": d.isoformat()})
            rows.append({
                "calendarDate": d.isoformat(),
                "restingHeartRate": hr.get("restingHeartRate") if isinstance(hr, dict) else None,
            })
            d += timedelta(days=1)
        return rows

    def get_hrv_data_range(self, start_date, end_date):
        data = self._get(f"/hrv-service/hrv/daily/{start_date}/{end_date}")
        if isinstance(data, dict):
            return data.get("hrvSummaries") or data.get("hrvSummary") or []
        return data if isinstance(data, list) else []

    def get_sleep_daily(self, start_date, end_date):
        start = datetime.strptime(start_date, "%Y-%m-%d").date()
        end = datetime.strptime(end_date, "%Y-%m-%d").date()
        rows, d = [], start
        while d <= end:
            values = self._get("/sleep-service/sleep/dailySleep", {"date": d.isoformat()})
            if isinstance(values, dict) and values.get("sleepScore") is None:
                # Personal API nest de totaalscore onder sleepScores.overall.value
                # i.p.v. een los top-level "sleepScore"-veld (onofficiele API-vorm).
                values["sleepScore"] = (values.get("sleepScores") or {}).get("overall", {}).get("value")
            rows.append({"calendarDate": d.isoformat(), "values": values})
            d += timedelta(days=1)
        return rows

    def get_max_metrics_range(self, start_date, end_date):
        # VO2max/trainingstatus staan NIET in Garmin's officiele Personal
        # API-swagger (developer.garmin.com/gc-developer-program/personal/
        # swagger-docs/, gecontroleerd 24 okt 2026) -- dus geen gok-endpoint
        # meer aanroepen (die altijd 404 zou geven), gewoon direct leeg
        # teruggeven. De bestaande carry-forward-logica in main()
        # (existing_preserved) houdt de laatst bekende vo2max/
        # trainingstatus-waarden hierdoor vast i.p.v. ze leeg te maken.
        return []

    def get_training_status(self, calendar_date):
        return None

    def get_stats(self, calendar_date):
        # Aparte, bevestigde stappen-endpoint (StepsDailyStatDTO) i.p.v. het
        # gokken op veldnamen in de geneste v2/dailysummaries-respons.
        steps_data = self._get(
            "/usersummary-service/stats/steps/daily/{0}/{0}".format(calendar_date)
        )
        steps_rows = steps_data if isinstance(steps_data, list) else (steps_data or {}).get("stats") or []
        steps_row = steps_rows[0] if steps_rows else {}
        total_steps = None
        for key in ("totalSteps", "steps", "value"):
            if steps_row.get(key) is not None:
                total_steps = steps_row[key]
                break

        # Kcal-totalen (totaal/actief/rust) staan niet in een eigen daily-
        # stat-endpoint -- alleen genest in v2/dailysummaries, onder
        # data[0].calories.{burnedResting,burnedActive,burnedTotal}
        # (bevestigd via GARMIN_DEBUG_RAW-logging op 24 okt 2026).
        summary_data = self._get(
            "/usersummary-service/v2/dailysummaries",
            {"startDate": calendar_date, "endDate": calendar_date},
        )
        summary_rows = summary_data if isinstance(summary_data, list) else (summary_data or {}).get("data") or []
        summary_row = summary_rows[0] if summary_rows else {}
        calories = summary_row.get("calories") or {}
        # Body Battery: de Personal API heeft (nog) geen losse "nachtelijke
        # verandering"-waarde zoals de onofficiele API die via de slaapdata
        # gaf -- v2/dailysummaries geeft wel een dag-breed chargedValue/
        # drainedValue (sinds 00:00 lokale tijd), dat verschil is de beste
        # beschikbare benadering i.p.v. de kolom permanent leeg te laten.
        body_battery = summary_row.get("bodyBattery") or {}
        bb_change = None
        if body_battery.get("chargedValue") is not None or body_battery.get("drainedValue") is not None:
            bb_change = (body_battery.get("chargedValue") or 0) - (body_battery.get("drainedValue") or 0)
        return {
            "totalSteps": total_steps,
            "totalKilocalories": calories.get("burnedTotal"),
            "activeKilocalories": calories.get("burnedActive"),
            "bmrKilocalories": calories.get("burnedResting"),
            "bodyBatteryChange": bb_change,
        }

    def get_activities_by_date(self, start_date, end_date, activity_type=None):
        params = {"startDate": start_date, "endDate": end_date, "start": 0, "limit": 200}
        if activity_type:
            params["activityType"] = activity_type
        data = self._get("/activitylist-service/activities/search/activities", params)
        return data if isinstance(data, list) else (data or {}).get("activityList") or []

    def get_body_composition(self, start_date, end_date):
        data = self._get(f"/weight-service/weight/range/{start_date}/{end_date}", {"includeAll": "true"})
        if isinstance(data, list):
            return {"dateWeightList": data}
        if isinstance(data, dict):
            for key in ("dateWeightList", "weightList", "weightMeasurements"):
                if key in data:
                    return {"dateWeightList": data[key]}
        return {"dateWeightList": []}

    def get_scheduled_workouts(self, year, month):
        # Geen calendar-service in de officiele Personal API-swagger --
        # geplande trainingen (Garmin-agenda) zijn via deze API niet op te
        # halen. NotImplementedError (i.p.v. gewoon leeg teruggeven) zodat
        # main() dit expliciet kan overslaan -- anders zou sync_planned_
        # trainings elke lege respons als "geen training gepland" lezen en
        # alle planned_trainings-rijen actief wegstrepen.
        raise NotImplementedError("Geplande trainingen (calendar-service) bestaan niet in de Personal API")

    def get_activity(self, activity_id):
        # Details van een losse activiteit, voor het cijfer en gevoel dat je na
        # een run op je horloge invult (staat niet in de activiteitenlijst).
        return self._get(f"/activity-service/activity/{activity_id}")

    def get_activity_splits(self, activity_id):
        # Bevestigd GEEN endpoint op de Personal API (personal.connectapi.
        # garmin.com) -- 20 dec 2026 geprobeerd op het pad dat de onofficiele
        # garminconnect-library/Garmin Connect-webapp gebruikt
        # (activity-service/activity/{id}/splits), maar dat geeft op de
        # Personal API 404 terug (bevestigd in de GitHub Actions-run-logs).
        # Zelfde categorie als get_scheduled_workouts/get_max_metrics_range
        # hierboven: per-lap tempo/hartslag (nodig voor cardiac-drift/
        # fueling-analyse) is via deze API niet op te halen. NotImplementedError
        # i.p.v. een kapot verzoek doen, zodat main() dit kan overslaan en de
        # (misleidende) "laps": null niet meer in raw terechtkomt.
        raise NotImplementedError("Per-lap splits bestaan niet in de Personal API (bevestigd: 404 op het webapp-pad)")

# Zelfde sportnaam-mapping als de (nu grotendeels buiten werking) Tredict-sync
# (supabase/functions/sync-tredict/index.ts), zodat activity_type-waarden in
# de "training"-tabel niet plots anders heten afhankelijk van de bron.
SPORT_TYPE_MAP = {
    "running": "hardlopen",
    "track_running": "hardlopen",
    "trail_running": "hardlopen",
    "treadmill_running": "hardlopen",
    "cycling": "fietsen",
    "road_biking": "fietsen",
    "indoor_cycling": "fietsen",
    "mountain_biking": "fietsen",
    "swimming": "zwemmen",
    "lap_swimming": "zwemmen",
    "open_water_swimming": "zwemmen",
    "strength_training": "sportschool",
    "fitness_equipment": "sportschool",
    "indoor_cardio": "sportschool",
}

# Gebruikt de service-role-sleutel (GitHub Actions-secret
# SUPABASE_SERVICE_ROLE_KEY, zie auto-sync-garmin.yml) i.p.v. de publieke
# publishable key -- de garmin_*-tabellen staan nu dicht met RLS
# ("to authenticated"), en deze Action logt niet in als een echte gebruiker,
# dus heeft de service-role-sleutel nodig om de RLS-check te omzeilen.
SUPABASE_URL = "https://mhvduufxeqyxgkkvwimx.supabase.co"
SUPABASE_SERVICE_ROLE_KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"]


def supabase_headers():
    return {
        "apikey": SUPABASE_SERVICE_ROLE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
        "Content-Type": "application/json",
    }


def load_session(owner):
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/garmin_session",
        headers=supabase_headers(),
        params={"owner": f"eq.{owner}", "select": "session_json"},
        timeout=15,
    )
    resp.raise_for_status()
    rows = resp.json()
    if rows and rows[0].get("session_json"):
        return rows[0]["session_json"]
    return None


def save_session(owner, session_json):
    resp = requests.post(
        f"{SUPABASE_URL}/rest/v1/garmin_session",
        headers={**supabase_headers(), "Prefer": "resolution=merge-duplicates"},
        json={"owner": owner, "session_json": session_json, "updated_at": date.today().isoformat()},
        timeout=15,
    )
    if not resp.ok:
        print(f"WAARSCHUWING: sessie opslaan mislukt ({resp.status_code}): {resp.text[:300]}")


def upsert_metrics(owner, rows):
    if not rows:
        return
    resp = requests.post(
        f"{SUPABASE_URL}/rest/v1/garmin_metrics",
        headers={**supabase_headers(), "Prefer": "resolution=merge-duplicates"},
        json=rows,
        timeout=30,
    )
    if not resp.ok:
        raise RuntimeError(f"Opslaan garmin_metrics mislukt ({resp.status_code}): {resp.text[:500]}")


def load_existing_raw(owner, week_start, today):
    # PostgREST's merge-duplicates doet een kolom-voor-kolom upsert, geen
    # JSON-merge op de 'raw'-kolom zelf -- dus zonder dit vooraf op te halen
    # overschrijft elke run 'raw' met alleen de bronnen die DEZE run iets
    # opleverden voor die datum. Voor een datum die niet meer "vandaag" is
    # (dus geen training_status/stats/run_activities meer krijgt) wiste dat
    # stilzwijgend eerder opgeslagen keys zoals "stats" (Garmin's dagtotaal-
    # kcal) zodra de dag voorbij was -- precies de reden dat er geen
    # historische dagtotalen bewaard bleven. Door de bestaande 'raw' als
    # startpunt te gebruiken (i.p.v. een lege dict) blijven eerder
    # opgeslagen keys behouden totdat een latere run ze expliciet vervangt.
    #
    # steps_training en de trainingsbelasting-kolommen (training_load_acute/
    # chronic/ratio, acwr_status, training_feedback, training_balance_feedback,
    # training_status) hebben hetzelfde probleem: die worden alleen gevuld
    # voor "vandaag" (via today_run_activities resp. de eenmalige
    # get_training_status-call hieronder), dus een gewone kolom op
    # None-default zou ze bij de eerstvolgende run alweer wissen zodra de dag
    # niet meer "vandaag" is -- precies wat zowel "Stappen (excl. hardlopen)"
    # als de trainingsbelasting-cijfers elke dag opnieuw leeg liet zien.
    # Daarom ook deze kolommen vooraf ophalen en als startpunt gebruiken, net
    # als 'raw'.
    preserved_cols = [
        "steps_training", "training_status", "training_feedback",
        "training_load_acute", "training_load_chronic", "training_load_ratio",
        "acwr_status", "training_balance_feedback", "vo2max",
    ]
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/garmin_metrics",
        headers=supabase_headers(),
        params={
            "owner": f"eq.{owner}",
            "metric_date": f"gte.{week_start.isoformat()}",
            "select": "metric_date,raw," + ",".join(preserved_cols),
        },
        timeout=15,
    )
    resp.raise_for_status()
    result = {}
    for r in resp.json():
        preserved = {col: r.get(col) for col in preserved_cols}
        result[r["metric_date"]] = (r.get("raw") or {}, preserved)
    return result


def load_profile(owner):
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/profiles",
        headers=supabase_headers(),
        params={"owner": f"eq.{owner}", "select": "birth_date,height_cm"},
        timeout=15,
    )
    resp.raise_for_status()
    rows = resp.json()
    return rows[0] if rows else {}


def load_overridden_dates(owner):
    # Dagen die handmatig gecorrigeerd zijn (bv. een fout gesynchroniseerde
    # activiteit) mogen niet stilzwijgend weer overschreven worden -- zelfde
    # regel als de Tredict-sync.
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/training",
        headers=supabase_headers(),
        params={"owner": f"eq.{owner}", "manual_override": "eq.true", "select": "training_date"},
        timeout=15,
    )
    resp.raise_for_status()
    return {r["training_date"] for r in resp.json()}


def latest_weight_before(owner, date_str):
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/weight",
        headers=supabase_headers(),
        params={
            "owner": f"eq.{owner}",
            "weight_date": f"lte.{date_str}",
            "select": "kg",
            "order": "weight_date.desc",
            "limit": "1",
        },
        timeout=15,
    )
    resp.raise_for_status()
    rows = resp.json()
    return rows[0]["kg"] if rows else 63


def upsert_weight(owner, rows):
    if not rows:
        return
    # De "weight"-tabel heeft een losse "id"-kolom als primary key (i.t.t.
    # garmin_metrics, waar owner+metric_date de primary key zelf is) --
    # zonder expliciete on_conflict probeert PostgREST te conflicten op "id"
    # i.p.v. de echte unieke combinatie owner+weight_date, wat een 409
    # "duplicate key" opleverde in plaats van een update.
    resp = requests.post(
        f"{SUPABASE_URL}/rest/v1/weight",
        headers={**supabase_headers(), "Prefer": "resolution=merge-duplicates"},
        params={"on_conflict": "owner,weight_date"},
        json=rows,
        timeout=30,
    )
    if not resp.ok:
        raise RuntimeError(f"Opslaan gewicht mislukt ({resp.status_code}): {resp.text[:500]}")


def upsert_planned_trainings(owner, rows):
    if not rows:
        return
    resp = requests.post(
        f"{SUPABASE_URL}/rest/v1/planned_trainings",
        headers={**supabase_headers(), "Prefer": "resolution=merge-duplicates"},
        params={"on_conflict": "owner,training_date"},
        json=rows,
        timeout=30,
    )
    if not resp.ok:
        raise RuntimeError(f"Opslaan planned_trainings mislukt ({resp.status_code}): {resp.text[:500]}")


def delete_planned_training(owner, date_str):
    resp = requests.delete(
        f"{SUPABASE_URL}/rest/v1/planned_trainings",
        headers=supabase_headers(),
        params={"owner": f"eq.{owner}", "training_date": f"eq.{date_str}"},
        timeout=15,
    )
    if not resp.ok:
        print(f"  WAARSCHUWING: verwijderen planned_trainings {date_str} mislukt ({resp.status_code}): {resp.text[:300]}")


def extract_distance_km(entry):
    """Probeert de geplande afstand direct uit het kalender-entry te lezen
    (Garmin geeft dit soms al top-level mee voor structured workouts), anders
    door de embedded stappen (indien aanwezig) bij elkaar op te tellen. Voor
    de calendarItems-vorm (itemType=workout) blijkt dit in de praktijk
    zelden gevuld -- zie parse_km_from_title hieronder voor de werkende bron."""
    for key in ("estimatedDistanceInMeters", "totalDistance", "distanceInMeters", "distanceMeter"):
        val = entry.get(key)
        if val:
            return round(val / 1000, 2)
    segments = entry.get("workoutSegments") or (entry.get("workout") or {}).get("workoutSegments") or []
    total_m = 0
    for seg in segments:
        for step in seg.get("workoutSteps") or []:
            cond = step.get("endCondition") or {}
            if cond.get("conditionTypeKey") == "distance":
                total_m += step.get("endConditionValue") or 0
    return round(total_m / 1000, 2) if total_m else None


# Titels met deze woorden noemen alleen het hoofdblok (drempel/interval/
# race-tempo), niet de losse tijd-gestuurde warming-up/cooling-down erom
# heen (bv. "10 km drempel" = 10 km tempo + ~15 min in-/uitlopen die niet in
# de titel staan). Op verzoek (12 okt) een vaste +3 km als ruwe schatting
# voor die ontbrekende in-/uitloop -- Garmin's workout-detail-endpoint geeft
# een 404 voor deze workout-ID's, dus de exacte stappen zijn niet op te
# halen om dit precies te berekenen.
BLOCK_ONLY_KEYWORDS = ("drempel", "race-tempo", "wedstrijdtempo", "taper", "sharpening", "interval")


def parse_km_from_title(title):
    """De titel van een workout-calendarItem bevat zelf meestal de afstand als
    platte tekst (bv. "12 km Z2", "15 km HM surge/float", "16 km generale
    (12 km op 3:53/km)" -- de EERSTE "N km" in de titel is steeds de
    (hoofdblok- of totaal-)afstand, betrouwbaarder dan de (vrijwel altijd
    lege) gestructureerde afstandvelden. "hm"/"halve marathon" en "marathon"
    als los woord worden als veelgebruikte afkortingen herkend. Een
    "NxNNNNm"-patroon (bv. "6x1000m") zonder los genoemde km-afstand wordt
    als hoofdblok-afstand uitgerekend."""
    if not title:
        return None
    t = title.lower()
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*km\b", title, re.IGNORECASE)
    if m:
        main_km = float(m.group(1).replace(",", "."))
        if any(k in t for k in BLOCK_ONLY_KEYWORDS):
            return round(main_km + 3, 1)
        return main_km
    reps_m = re.search(r"(\d+)\s*x\s*(\d+)\s*m\b", t)
    if reps_m:
        reps, per_rep = int(reps_m.group(1)), int(reps_m.group(2))
        return round(reps * per_rep / 1000 + 3, 1)
    if re.search(r"\bhm\b", t) or "halve marathon" in t:
        return 21.1
    if re.search(r"\bmarathon\b", t):
        return 42.2
    return None


def sync_planned_trainings(garmin, owner, today, window_days=14):
    """Leest exact wat er in Garmin's agenda gepland staat voor de komende
    window_days dagen en zet dat in planned_trainings (voor de "verwachte
    kcal"-berekening in de app) -- i.p.v. dat handmatig bij te houden. Dagen
    in het venster zonder Garmin-training worden expliciet leeggemaakt, zodat
    een verwijderde/verzette training niet als stale rij blijft hangen."""
    dates_in_window = [(today + timedelta(days=i)).isoformat() for i in range(window_days)]
    end_date = today + timedelta(days=window_days - 1)
    months = {(today.year, today.month), (end_date.year, end_date.month)}

    entries_by_date = {}
    for y, m in months:
        scheduled = safe(garmin.get_scheduled_workouts, y, m)
        entries = scheduled if isinstance(scheduled, list) else (scheduled or {}).get("calendarItems") or []
        for entry in entries:
            # Alleen itemType "workout" telt als geplande training -- de
            # calendarItems-array bevat ook "event" (races), "weight"
            # (weegmomenten), "activity" (al voltooide trainingen) en "nap".
            # Zie dump_raw_month in create_garmin_workout.py, die dit
            # itemType-onderscheid blootlegde (het echte veld bleek
            # calendarItems te zijn, niet workouts/scheduledWorkouts).
            if entry.get("itemType") != "workout":
                continue
            d = (
                entry.get("calendarDate") or entry.get("date") or
                entry.get("startDate") or entry.get("workoutDate")
            )
            if not d:
                continue
            entries_by_date.setdefault(d[:10], entry)

    rows, cleared = [], 0
    for d_str in dates_in_window:
        entry = entries_by_date.get(d_str)
        if entry is None:
            delete_planned_training(owner, d_str)
            cleared += 1
            continue
        # "title" is het echte veld voor calendarItems (workoutName/name
        # bestaan hier niet -- die namen klopten bij de oude, verkeerde
        # aanname over de API-vorm).
        name = entry.get("title") or entry.get("workoutName") or entry.get("name") or "Training"
        distance_km = extract_distance_km(entry) or parse_km_from_title(name)
        rows.append({
            "owner": owner, "training_date": d_str,
            "description": name, "estimated_distance_km": distance_km,
        })
    upsert_planned_trainings(owner, rows)
    print(f"  Geplande trainingen (Garmin-agenda): {len(rows)} dag(en) met training, {cleared} dag(en) leeggemaakt.")


FEEL_KEYS = ("directWorkoutRpe", "directWorkoutFeel")


def load_known_feel(owner, start):
    """Al eerder opgehaald cijfer/gevoel per activityId, want elke sync
    vervangt de trainingsrijen en zou deze waarden anders weggooien."""
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/training",
        headers=supabase_headers(),
        params={
            "owner": f"eq.{owner}",
            "training_date": f"gte.{start.isoformat()}",
            "select": "id:raw->>activityId,rpe:raw->directWorkoutRpe,feel:raw->directWorkoutFeel",
        },
        timeout=15,
    )
    resp.raise_for_status()
    return {
        r["id"]: {k: v for k, v in zip(FEEL_KEYS, (r["rpe"], r["feel"])) if v is not None}
        for r in resp.json() if r.get("id")
    }


def add_feel(garmin, act, known, today):
    """Zet cijfer (10-100) en gevoel (0-100) op de activiteit. Vraagt de
    details alleen op voor recente activiteiten zonder cijfer. Geeft False
    terug als Garmin de details weigert, zodat de rest niet ook faalt."""
    activity_id = str(act.get("activityId") or "")
    if not activity_id:
        return True
    if known.get(activity_id):
        act.update(known[activity_id])
        return True
    start = (act.get("startTimeLocal") or "")[:10]
    if start < (today - timedelta(days=2)).isoformat():
        return True
    try:
        detail = garmin.get_activity(activity_id) or {}
    except Exception as e:  # noqa: BLE001 -- extraatje, mag de sync nooit stoppen
        print(f"  Gevoel na training ophalen mislukt: {type(e).__name__}")
        return False
    summary = detail.get("summaryDTO") or detail
    found = {k: summary[k] for k in FEEL_KEYS if summary.get(k) is not None}
    act.update(found)
    print(f"  Gevoel na training {start}: {'gevonden' if found else 'niet ingevuld of niet meegestuurd'}")
    return True


def replace_training_for_date(owner, date_str, rows):
    # manual_override=true rijen (bv. handmatig gelogde padel-sessies, die
    # nooit via Garmin binnenkomen) NIET verwijderen -- anders veegt een
    # latere Garmin-sync voor diezelfde datum zo'n handmatige rij stilletjes
    # weg zodra de echte Garmin-activiteit (bv. een hardloop-sessie) alsnog
    # binnenkomt. Bug gevonden 5 nov 2026.
    resp = requests.delete(
        f"{SUPABASE_URL}/rest/v1/training",
        headers=supabase_headers(),
        params={"owner": f"eq.{owner}", "training_date": f"eq.{date_str}", "manual_override": "eq.false"},
        timeout=15,
    )
    if not resp.ok:
        raise RuntimeError(f"Verwijderen training mislukt ({resp.status_code}): {resp.text[:500]}")
    if not rows:
        return
    resp = requests.post(
        f"{SUPABASE_URL}/rest/v1/training",
        headers=supabase_headers(),
        json=rows,
        timeout=30,
    )
    if not resp.ok:
        raise RuntimeError(f"Opslaan training mislukt ({resp.status_code}): {resp.text[:500]}")


def calculate_age(birth_date, at_date):
    age = at_date.year - birth_date.year
    if (at_date.month, at_date.day) < (birth_date.month, birth_date.day):
        age -= 1
    return age


# Zelfde Mifflin-St Jeor-formule als de Tredict-sync (calculateBMR) -- losse
# stappen tellen apart mee via extraKcalFromSteps in index.html.html.
#
# Activiteitsfactor op 22 sept verlaagd van x1.2 naar x1.13: data-analyse
# over 12 dagen (10-21 sept, chat) liet zien dat "mijn formule" gemiddeld
# ~4,3% boven Garmin's eigen dagtotaal lag. Bij het uitrekenen wat de bron
# van dat verschil was, bleek een aanpassing van de stappenformule geen
# stabiele verklaring (impliciete kcal/stap liep dag-op-dag uiteen van
# 0,00006 tot 0,00051 -- geen consistent patroon), terwijl x1.13 i.p.v.
# x1.2 (stappenformule ongewijzigd) de resterende dagelijkse afwijking
# terugbracht tot een vrij nauwe, willekeurig verdeelde bandbreedte
# (±125 kcal). Duidt op een iets zuiniger rustverbranding dan de generieke
# "sedentair"-factor 1.2 veronderstelt.
#
# Op 24 sept verder verlaagd naar x1.11: met de afterburn-bonus erbij
# (zie de anaerobic_bonus hierboven) lag het gemiddelde verschil over
# 14 dagen (10-23 sept) nog op +28 kcal/dag t.o.v. Garmin's dagtotaal --
# geen duidelijke correlatie met stappen of aerobisch trainingseffect
# gevonden (dus geen reden om die formules aan te passen), dus die
# resterende kleine bias volledig op de rustfactor afgeboekt. x1.11
# brengt het gemiddelde vrijwel exact op 0. Op verzoek verder herijken
# als de wekelijkse kalibratieroutine over een paar weken iets anders
# laat zien.
def calculate_rest_kcal(weight_kg, height_cm, birth_date, at_date):
    age = calculate_age(birth_date, at_date)
    bmr = 10 * weight_kg + 6.25 * height_cm - 5 * age + 5
    return round(bmr * 1.11)


def login(owner, email, password, mfa_code, personal_api_key):
    if personal_api_key:
        print("Inloggen bij Garmin's Personal API (officiele sleutel, okt 2026)...")
        client = PersonalApiClient(personal_api_key)
        print("Ingelogd bij Garmin Personal API.")
        return client

    # return_on_mfa/prompt_mfa horen bij de Garmin(...)-constructor in deze
    # library-versie, niet bij login() zelf. Met prompt_mfa ingesteld (als er
    # een mfa_code is meegegeven) rondt garmin.login() een eventuele
    # MFA-uitdaging in één keer af -- geen aparte resume_login()-stap nodig.
    # Zonder mfa_code laten we prompt_mfa leeg: als MFA dan alsnog vereist is,
    # gooit de library een GarminConnectAuthenticationError, die we hieronder
    # opvangen met een duidelijke instructie.
    prompt_mfa = (lambda: mfa_code) if mfa_code else None
    garmin = Garmin(email=email, password=password, prompt_mfa=prompt_mfa)

    # garmin.login(tokenstore=...) accepteert zowel een bestandspad als de
    # sessie-JSON direct als string, en valt automatisch terug op een verse
    # wachtwoord-login als de opgeslagen sessie verlopen/ongeldig is -- dus
    # één aanroep dekt "hergebruik sessie", "verse login" en "MFA-login" alle drie.
    stored_session = load_session(owner)
    try:
        garmin.login(tokenstore=stored_session)
    except GarminConnectAuthenticationError as e:
        if "mfa" in str(e).lower():
            print(
                "MFA vereist maar geen (geldige) mfa_code opgegeven. Start deze workflow "
                "handmatig via 'Run workflow' in GitHub Actions met de mfa_code-input "
                "ingevuld (code uit je Garmin-e-mail/authenticator-app)."
            )
            sys.exit(1)
        raise

    print("Ingelogd bij Garmin Connect (sessie hergebruikt of vers ingelogd).")
    save_session(owner, garmin.client.dumps())
    return garmin


def safe(fn, *args):
    try:
        return fn(*args)
    except Exception as e:
        print(f"  (kon {fn.__name__} niet ophalen: {e})")
        return None


def main():
    owner = os.environ["GARMIN_OWNER"]
    personal_api_key = os.environ.get("GARMIN_PERSONAL_API_KEY") or None
    email = os.environ.get("GARMIN_EMAIL")
    password = os.environ.get("GARMIN_PASSWORD")
    mfa_code = os.environ.get("GARMIN_MFA_CODE") or None

    garmin = login(owner, email, password, mfa_code, personal_api_key)

    # Trainingstatus/trainingsbelasting (ACWR e.d.) bestaat niet in de
    # Personal API (bevestigd tegen de officiele swagger-docs, 25 okt 2026)
    # -- op verzoek alsnog de oude, onofficiele garminconnect-login gebruiken
    # puur voor dit ene datapunt (zelfde sessie-hergebruik-tabel als
    # sync_fitage.py's terugschrijf-actie), met de rest van de sync op de
    # nieuwe API. Faalt dit (bv. MFA/sessie verlopen), dan blijft dit
    # datapunt gewoon leeg i.p.v. de hele sync te laten crashen.
    training_status_client = garmin
    if personal_api_key:
        try:
            training_status_client = login(owner, email, password, mfa_code, None)
        except Exception as e:
            print(f"  WAARSCHUWING: kon niet inloggen bij de oude Garmin-login voor trainingstatus ({e}) -- overgeslagen.")
            training_status_client = None

    today = date.today()
    week_start = today - timedelta(days=7)

    print("Metrics ophalen...")
    rhr = safe(garmin.get_rhr_daily, week_start.isoformat(), today.isoformat())
    hrv = safe(garmin.get_hrv_data_range, week_start.isoformat(), today.isoformat())
    sleep = safe(garmin.get_sleep_daily, week_start.isoformat(), today.isoformat())
    max_metrics = safe(garmin.get_max_metrics_range, week_start.isoformat(), today.isoformat())
    training_status = safe(training_status_client.get_training_status, today.isoformat()) if training_status_client else None
    # Vroeger alleen voor "vandaag" opgehaald -- maar Garmin's dagtotaal-kcal
    # (totalKilocalories/activeKilocalories/bmrKilocalories) is de enige
    # betrouwbare bron voor het WERKELIJKE dagverbruik (i.t.t. onze eigen
    # vaste BMR x1.2-schatting, die dag-op-dag-variatie in NEAT/stappen
    # volledig mist -- tot 400 kcal verschil op een drukke dag). Nu voor elke
    # dag in het 7-dagen-venster los opgehaald (Garmin's endpoint accepteert
    # elke datum, niet alleen vandaag), zodat elke sync-run de hele week
    # zelfhelend terugvult i.p.v. dat alleen "vandaag" een momentopname krijgt
    # die de volgende run alweer overschrijft.
    stats_by_date = {}
    d = week_start
    while d <= today:
        stats_by_date[d.isoformat()] = safe(garmin.get_stats, d.isoformat())
        d += timedelta(days=1)
    today_run_activities = safe(garmin.get_activities_by_date, today.isoformat(), today.isoformat(), "running")
    for name, val in [("rhr", rhr), ("hrv", hrv), ("sleep", sleep), ("max_metrics", max_metrics)]:
        if not isinstance(val, list):
            print(f"  (let op: {name} kwam terug als {type(val).__name__} i.p.v. een lijst -- ruwe vorm: {str(val)[:300]})")

    # Elke bron heeft een net iets andere (en niet volledig gedocumenteerde)
    # vorm; we proberen defensief de bekende velden te vinden en bewaren
    # daarnaast altijd de ruwe respons in de 'raw'-kolom, zodat niets
    # verloren gaat ook als een van deze extracties net niet klopt.
    per_date = {}
    existing_by_date = safe(load_existing_raw, owner, week_start, today) or {}

    # PostgREST's bulk-insert (POST met een JSON-array) eist dat elk object
    # exact dezelfde keys heeft ("All object keys must match") -- dus elke
    # rij begint met alle kolommen expliciet op None, in plaats van dat een
    # rij alleen de kolommen krijgt waarvoor toevallig data gevonden is.
    def bucket(d):
        existing_raw, existing_preserved = existing_by_date.get(d) or ({}, {})
        return per_date.setdefault(d, {
            "owner": owner,
            "metric_date": d,
            # vo2max is een traag veranderende waarde -- behoud de laatst
            # bekende stand i.p.v. terug te vallen op None zodra
            # get_max_metrics_range voor die dag niets teruggeeft (zie
            # vangnet hieronder voor waarom dat is gaan gebeuren).
            "vo2max": existing_preserved.get("vo2max"),
            "resting_hr": None,
            "hrv": None,
            "sleep_minutes": None,
            "sleep_score": None,
            "body_battery_max": None,
            "hrv_status": None,
            "sleep_quality": None,
            "body_battery_change": None,
            "respiration": None,
            "steps_total": None,
            # Deze kolommen worden alleen gevuld voor "vandaag" (training-
            # status/steps_training hieronder) -- start met de eerder
            # opgeslagen waarde i.p.v. None, zie load_existing_raw hierboven
            # voor waarom (anders wist elke run dit zodra de dag niet meer
            # "vandaag" is).
            "training_status": existing_preserved.get("training_status"),
            "training_feedback": existing_preserved.get("training_feedback"),
            "training_load_acute": existing_preserved.get("training_load_acute"),
            "training_load_chronic": existing_preserved.get("training_load_chronic"),
            "training_load_ratio": existing_preserved.get("training_load_ratio"),
            "acwr_status": existing_preserved.get("acwr_status"),
            "training_balance_feedback": existing_preserved.get("training_balance_feedback"),
            "steps_training": existing_preserved.get("steps_training"),
            "garmin_total_kcal": None,
            "garmin_active_kcal": None,
            "garmin_bmr_kcal": None,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            # Start met wat al opgeslagen stond i.p.v. leeg -- zie
            # load_existing_raw hierboven voor waarom.
            "raw": dict(existing_raw),
        })

    if isinstance(rhr, list):
        for entry in rhr:
            d = entry.get("calendarDate") or entry.get("date")
            if not d:
                continue
            row = bucket(d)
            row["resting_hr"] = entry.get("value") or entry.get("restingHeartRate")
            row["raw"]["rhr"] = entry

    if isinstance(hrv, list):
        for entry in hrv:
            d = entry.get("calendarDate") or entry.get("date")
            if not d:
                continue
            row = bucket(d)
            row["hrv"] = entry.get("lastNightAvg") or entry.get("weeklyAvg") or entry.get("value")
            row["raw"]["hrv"] = entry

    # De slaap-respons zet de eigenlijke metingen genest onder "values"
    # (i.p.v. los op het top-niveau van elk dag-object) -- en bevat daar ook
    # meteen een eigen HRV- en rust-hartslagmeting (avgOvernightHrv /
    # restingHeartRate), die als vangnet dienen als de losse hrv/rhr-oproepen
    # voor die dag niets opleveren.
    if isinstance(sleep, list):
        for entry in sleep:
            d = entry.get("calendarDate") or entry.get("date")
            if not d:
                continue
            values = entry.get("values") or entry
            row = bucket(d)
            sleep_seconds = values.get("totalSleepTimeInSeconds") or values.get("sleepTimeSeconds")
            row["sleep_minutes"] = round(sleep_seconds / 60) if sleep_seconds else None
            row["sleep_score"] = values.get("sleepScore")
            if row["hrv"] is None:
                row["hrv"] = values.get("avgOvernightHrv") or values.get("hrv7dAverage")
            if row["resting_hr"] is None:
                row["resting_hr"] = values.get("restingHeartRate")
            row["hrv_status"] = values.get("hrvStatus")
            row["sleep_quality"] = values.get("sleepScoreQuality")
            row["body_battery_change"] = values.get("bodyBatteryChange")
            row["respiration"] = values.get("respiration")
            row["raw"]["sleep"] = entry

    if isinstance(max_metrics, list):
        for entry in max_metrics:
            d = entry.get("calendarDate") or entry.get("date")
            if not d:
                continue
            row = bucket(d)
            generic = entry.get("generic") or {}
            vo2 = entry.get("vo2MaxPreciseValue") or entry.get("vo2MaxValue") or generic.get("vo2MaxPreciseValue") or generic.get("vo2MaxValue")
            if vo2 is not None:
                row["vo2max"] = vo2
            row["raw"]["max_metrics"] = entry

    if training_status:
        row = bucket(today.isoformat())
        row["training_status"] = str(
            training_status.get("trainingStatus") or training_status.get("status") or training_status
        )[:200]
        # Vangnet voor VO2max: staat ook in de training-status-respons
        # (mostRecentVO2Max). get_max_metrics_range bleek sinds 20 sept
        # structureel een lege lijst terug te geven (geen foutmelding, dus
        # onopgemerkt) -- waardoor vo2max voor alle dagen leeg bleef. Dit
        # vangnet vult daarom niet meer alleen "vandaag", maar elke dag in
        # dit venster die nog geen waarde heeft (vo2max verandert traag,
        # dus de meest recente bekende stand is een redelijke schatting
        # voor de laatste dagen i.p.v. helemaal leeg).
        most_recent_vo2 = (training_status.get("mostRecentVO2Max") or {}).get("generic") or {}
        fallback_vo2 = most_recent_vo2.get("vo2MaxPreciseValue") or most_recent_vo2.get("vo2MaxValue")
        if fallback_vo2 is not None:
            for d_str, r in per_date.items():
                if r["vo2max"] is None:
                    r["vo2max"] = fallback_vo2

        # Garmin's eigen equivalent van ATL/CTL/ACWR (Runalyze-achtige
        # trainingsbelasting-metrics) zit genest onder een per-apparaat key
        # (deviceId) -- we pakken gewoon het eerste/primaire apparaat.
        latest_status_by_device = (
            (training_status.get("mostRecentTrainingStatus") or {}).get("latestTrainingStatusData") or {}
        )
        status_entry = next(iter(latest_status_by_device.values()), None)
        if status_entry:
            row["training_feedback"] = status_entry.get("trainingStatusFeedbackPhrase")
            acute = status_entry.get("acuteTrainingLoadDTO") or {}
            row["training_load_acute"] = acute.get("dailyTrainingLoadAcute")
            row["training_load_chronic"] = acute.get("dailyTrainingLoadChronic")
            row["training_load_ratio"] = acute.get("dailyAcuteChronicWorkloadRatio")
            row["acwr_status"] = acute.get("acwrStatus")

        balance_by_device = (
            (training_status.get("mostRecentTrainingLoadBalance") or {}).get("metricsTrainingLoadBalanceDTOMap") or {}
        )
        balance_entry = next(iter(balance_by_device.values()), None)
        if balance_entry:
            row["training_balance_feedback"] = balance_entry.get("trainingBalanceFeedbackPhrase")

        row["raw"]["training_status"] = training_status

    def as_int(value):
        # Garmin's stats-endpoint geeft deze kcal/stappen-velden soms terug
        # als float (bv. 735.0) -- de kolommen zijn integer, en PostgREST
        # wijst "735.0" af als integer-invoer, dus altijd afronden.
        return round(value) if value is not None else None

    for d_str, stats in stats_by_date.items():
        if not stats:
            continue
        row = bucket(d_str)
        row["steps_total"] = as_int(stats.get("totalSteps"))
        row["garmin_total_kcal"] = as_int(stats.get("totalKilocalories"))
        row["garmin_active_kcal"] = as_int(stats.get("activeKilocalories"))
        row["garmin_bmr_kcal"] = as_int(stats.get("bmrKilocalories"))
        # Alleen overschrijven als de Personal API dit meegaf (sleutel ontbreekt
        # op het onofficiele garminconnect-pad, waar body_battery_change al via
        # de slaapdata hierboven gevuld wordt -- dit zou die anders stilletjes
        # leeg maken).
        if stats.get("bodyBatteryChange") is not None:
            row["body_battery_change"] = stats["bodyBatteryChange"]
        row["raw"]["stats"] = stats

    if isinstance(today_run_activities, list):
        row = bucket(today.isoformat())
        run_steps = sum(a.get("steps") or 0 for a in today_run_activities)
        row["steps_training"] = as_int(run_steps) if today_run_activities else None
        row["raw"]["run_activities_steps"] = run_steps

    rows = list(per_date.values())
    print(f"{len(rows)} dag(en) met metrics gevonden, opslaan in Supabase...")
    upsert_metrics(owner, rows)

    # ---- GEWICHT ----
    print("Gewicht ophalen...")
    body_comp = safe(garmin.get_body_composition, week_start.isoformat(), today.isoformat())
    # Amsterdam-tijd i.p.v. UTC voor de datumconversie -- anders kan een
    # weging laat op de avond per ongeluk op "morgen" belanden. En per datum
    # maar 1 rij (laatste meting van die dag wint): als Garmin ooit 2x
    # dezelfde dag teruggeeft, crasht een bulk-upsert met 2 rijen op dezelfde
    # conflict-sleutel anders ("ON CONFLICT DO UPDATE command cannot affect
    # row a second time") -- zelfde reden waarom de Tredict-sync dit ook al
    # via een Map per datum oplost.
    weight_by_date = {}
    if isinstance(body_comp, dict):
        for entry in body_comp.get("dateWeightList") or []:
            grams = entry.get("weight")
            if not grams:
                continue
            d = entry.get("calendarDate")
            if not d:
                ts = entry.get("date")
                if not ts:
                    continue
                d = datetime.fromtimestamp(ts / 1000, tz=AMSTERDAM).date().isoformat()
            weight_by_date[d] = round(grams / 1000, 1)
    weight_rows = [{"owner": owner, "weight_date": d, "kg": kg} for d, kg in weight_by_date.items()]
    if weight_rows:
        print(f"  {len(weight_rows)} gewichtmeting(en) gevonden, opslaan...")
        upsert_weight(owner, weight_rows)
    else:
        print("  geen gewichtmetingen gevonden (geen gekoppelde weegschaal, of niets nieuws deze week).")

    # ---- TRAINING (activiteiten) ----
    print("Trainingsactiviteiten ophalen...")
    profile = safe(load_profile, owner) or {}
    env_suffix = owner.upper()
    birth_date_str = profile.get("birth_date") or os.environ.get(f"BIRTHDATE_{env_suffix}") or "1990-01-01"
    height_cm = float(profile.get("height_cm") or os.environ.get(f"HEIGHT_CM_{env_suffix}") or 175)
    birth_date = datetime.strptime(birth_date_str, "%Y-%m-%d").date()
    overridden_dates = safe(load_overridden_dates, owner) or set()

    activities = safe(garmin.get_activities_by_date, week_start.isoformat(), today.isoformat())
    activities_by_date = {}
    known_feel = safe(load_known_feel, owner, week_start)
    # Zonder de bekende waarden liever alles opnieuw opvragen dan niets.
    known_feel, feel_ok = known_feel or {}, True
    if isinstance(activities, list):
        for act in activities:
            start_local = act.get("startTimeLocal") or act.get("startTimeGMT")
            if not start_local:
                continue
            d = start_local[:10]
            if d in overridden_dates:
                continue
            activity_type = ((act.get("activityType") or {}).get("typeKey")) or "misc"
            distance_m = act.get("distance") or 0
            duration_s = act.get("duration") or 0
            # Op verzoek 20 dec 2026: per-lap tempo+hartslag erbij (voor
            # cardiac-drift/fueling-analyse, bv. gel-momenten elke 30 min) --
            # alleen voor hardlopen/fietsen/zwemmen (activityId bestaat voor
            # alle types, maar laps zijn voor krachttraining e.d. niet
            # zinvol). safe() voorkomt dat een mislukt lap-verzoek de hele
            # sync laat crashen; de activiteit zelf blijft dan gewoon zonder
            # "laps" in raw, net als voorheen.
            activity_id = act.get("activityId")
            if feel_ok or known_feel.get(str(activity_id)):
                feel_ok = add_feel(garmin, act, known_feel, today) and feel_ok
            if activity_id and activity_type not in ("strength_training", "fitness_equipment", "indoor_cardio"):
                laps = safe(garmin.get_activity_splits, activity_id)
                if laps is not None:
                    act["laps"] = laps
            # Extra Garmin-detail alvast opgeslagen voor later (nog niet
            # getoond in de app) -- fietsen gebruikt een andere cadans-
            # veldnaam dan hardlopen, vandaar de dubbele .get().
            activities_by_date.setdefault(d, []).append({
                "name": act.get("activityName") or activity_type,
                "kcal": round(act.get("calories") or 0),
                "km": round(distance_m / 1000, 2) if distance_m else 0,
                "duration_minutes": round(duration_s / 60, 1) if duration_s else 0,
                "type": SPORT_TYPE_MAP.get(activity_type, activity_type),
                "avg_heartrate": act.get("averageHR"),
                "max_heartrate": act.get("maxHR"),
                "elevation_gain_m": act.get("elevationGain"),
                "avg_cadence": act.get("averageRunningCadenceInStepsPerMinute") or act.get("averageBikingCadenceInRevPerMinute"),
                "training_effect_aerobic": act.get("aerobicTrainingEffect"),
                "training_effect_anaerobic": act.get("anaerobicTrainingEffect"),
                "vo2max_estimate": act.get("vO2MaxValue"),
                "raw": act,
            })

    if not activities_by_date:
        print("  geen activiteiten gevonden in dit venster.")
    for d, acts in activities_by_date.items():
        activity_kcal_sum = sum(a["kcal"] for a in acts)
        # "Afterburn"-bonus (EPOC) voor zware/anaerobe trainingen: data-analyse
        # over 12 dagen (22 sept, chat) liet zien dat mijn formule op dagen
        # met een anaeroob trainingseffect >0 gemiddeld ~67 kcal te laag
        # uitkwam t.o.v. Garmin's eigen dagtotaal, tegen ~-34 kcal (al zo
        # goed als kloppend) op dagen zonder anaeroob effect. Een combinatie
        # met max-hartslag gaf op zo'n klein sample (3-4 harde dagen) een
        # instabiele/overfitte fit, dus voorlopig alleen dit ene signaal.
        # Coëfficiënt (25 kcal/punt) is een ruwe, naar boven afgeronde schatting
        # van de gefitte ~23 -- wordt elke week herijkt, zie de
        # "Wekelijkse kcal-formule kalibratie"-routine.
        anaerobic_bonus = sum(round((a.get("training_effect_anaerobic") or 0) * 25) for a in acts)
        weight_kg = safe(latest_weight_before, owner, d) or 63
        at_date = datetime.strptime(d, "%Y-%m-%d").date()
        rest_kcal = calculate_rest_kcal(weight_kg, height_cm, birth_date, at_date)
        total_kcal = rest_kcal + activity_kcal_sum + anaerobic_bonus
        training_rows = [{
            "owner": owner,
            "training_date": d,
            "activity_name": a["name"],
            "kcal": a["kcal"],
            "km": a["km"],
            "duration_minutes": a["duration_minutes"],
            "activity_type": a["type"],
            "avg_heartrate": a["avg_heartrate"],
            "max_heartrate": a["max_heartrate"],
            "elevation_gain_m": a["elevation_gain_m"],
            "avg_cadence": a["avg_cadence"],
            "training_effect_aerobic": a["training_effect_aerobic"],
            "training_effect_anaerobic": a["training_effect_anaerobic"],
            "vo2max_estimate": a["vo2max_estimate"],
            "raw": a["raw"],
            "rest_kcal": rest_kcal,
            "total_kcal": total_kcal,
        } for a in acts]
        replace_training_for_date(owner, d, training_rows)
        print(f"  {d}: {len(training_rows)} activiteit(en) weggeschreven ({activity_kcal_sum} kcal training, {total_kcal} kcal totaal)")

    # Dagen zonder Garmin-activiteit kregen tot nu toe helemaal geen rij in
    # "training" -- rest_kcal/total_kcal (de rustverbranding-formule achter
    # "Totaal verbrand") werd dan alleen gevuld als iemand de app handmatig
    # opende voor die datum (saveTraining's eigen tak voor activities.length
    # === 0). Nu synct dit elke run ook zelf voor elke dag in het venster
    # zonder activiteit en zonder handmatige override, zodat rustdagen niet
    # afhankelijk zijn van een appbezoek. Dezelfde eigen BMR x1.2-formule als
    # hierboven, geen wijziging aan die berekening zelf.
    d = week_start
    while d <= today:
        d_str = d.isoformat()
        if d_str not in activities_by_date and d_str not in overridden_dates:
            weight_kg = safe(latest_weight_before, owner, d_str) or 63
            rest_kcal = calculate_rest_kcal(weight_kg, height_cm, birth_date, d)
            replace_training_for_date(owner, d_str, [{
                "owner": owner,
                "training_date": d_str,
                "activity_name": None,
                "kcal": None,
                "km": None,
                "activity_type": None,
                "rest_kcal": rest_kcal,
                "total_kcal": rest_kcal,
            }])
            print(f"  {d_str}: geen activiteit (rustdag), rest_kcal/total_kcal={rest_kcal} weggeschreven")
        d += timedelta(days=1)

    # ---- GEPLANDE TRAININGEN (voor "verwachte kcal") ----
    if isinstance(garmin, PersonalApiClient):
        # Geen calendar-service in de Personal API -- NIET aanroepen: anders
        # leest sync_planned_trainings elke lege respons als "geen training
        # gepland" en streept het alle bestaande planned_trainings-rijen
        # actief weg (zie get_scheduled_workouts hierboven).
        print("Geplande trainingen (Garmin-agenda): overgeslagen, bestaat niet in de Personal API.")
    else:
        print("Geplande trainingen (Garmin-agenda) ophalen...")
        safe(sync_planned_trainings, garmin, owner, today)

    print("Klaar.")


if __name__ == "__main__":
    main()
