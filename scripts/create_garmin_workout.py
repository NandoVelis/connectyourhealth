#!/usr/bin/env python3
"""Maakt een gestructureerde hardlooptraining aan in Garmin Connect
(zichtbaar in de Garmin Connect-app en te syncen naar het horloge).

Gebruikt dezelfde login-aanpak (sessie-hergebruik via de garmin_session-
tabel) als sync_garmin.py, dus ook dit draait als GitHub Actions-workflow
i.p.v. een Supabase edge function (curl_cffi/bot-detectie-omzeiling werkt
niet in Deno).

Eenmalig aangemaakt op verzoek: 15 km progressief (5x3 km oplopend in
tempo, met hartslagzones als referentie per blok).
"""
import os
import sys

from garminconnect import Garmin, GarminConnectAuthenticationError
import requests

# Zelfde login-/sessie-opslaglogica als sync_garmin.py -- zie dat bestand
# voor de uitleg waarom sessie-hergebruik nodig is (MFA/rate-limiting) en
# waarom hier de service-role-sleutel (GitHub Actions-secret
# SUPABASE_SERVICE_ROLE_KEY) nodig is i.p.v. de publieke publishable key.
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
        json={"owner": owner, "session_json": session_json},
        timeout=15,
    )
    if not resp.ok:
        print(f"WAARSCHUWING: sessie opslaan mislukt ({resp.status_code}): {resp.text[:300]}")


def login(owner, email, password, mfa_code):
    prompt_mfa = (lambda: mfa_code) if mfa_code else None
    garmin = Garmin(email=email, password=password, prompt_mfa=prompt_mfa)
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


def pace_to_speed(min_per_km, sec_per_km):
    """min:sec per km -> snelheid in m/s (Garmin's interne eenheid voor
    pace-doelen, ook al toont de app het weer terug als tempo)."""
    return 1000.0 / (min_per_km * 60 + sec_per_km)


def pace_step(step_order, step_type_id, step_type_key, display_order,
              condition, value, slow_pace, fast_pace, hr_note=None, description=None):
    """Eén stap met een tempo-bandbreedte (langzaamste..snelste tempo, als
    (min, sec)-tuples) en optioneel een hartslagzone als toelichting.

    condition: "distance" (value in meter) of "time" (value in seconden).
    Garmin's structured-workout-schema ondersteunt geen twee live-doelen
    (tempo EN hartslag) tegelijk op één stap -- tempo is hier het sturende
    doel (zichtbaar als balk op het horloge), de hartslagzone staat erbij
    in de stap-omschrijving zodat je 'm ter referentie ziet.

    Gebruikt bewust de rauwe Garmin-API-waarden i.p.v. de ConditionType/
    TargetType-enums van de library: die enums bleken tussen lokaal en de
    GitHub Actions-runner (zelfde library-versie) inconsistent -- de
    runner miste TargetType.SPEED terwijl die er lokaal wel was.

    Let op (gevonden 5 okt, via een screenshot van een echte stap op het
    horloge): de library's eigen ConditionType-klasse zet DISTANCE=1, maar
    Garmin's live server interpreteert conditionTypeId=1 als lap.button --
    elke "distance"-stap verscheen daardoor als "Druk op de knop Lap"
    i.p.v. automatisch door te schakelen. De juiste, server-kloppende
    waarde voor distance is 3 (1=lap.button, 2=time, 3=distance).
    """
    from garminconnect.workout import ExecutableStep

    # Elke stap moet op afstand of tijd eindigen zodat het horloge zelf naar de
    # volgende fase schakelt (nooit een lap-knop of 'open' stap).
    if condition not in ("distance", "time"):
        raise ValueError(f"Stap-eindconditie '{condition}' niet toegestaan: kies 'distance' of 'time'")
    cond_id, cond_key = (3, "distance") if condition == "distance" else (2, "time")
    full_description = " · ".join(p for p in [description, f"HS {hr_note}" if hr_note else None] if p)
    extra = {"description": full_description} if full_description else {}
    return ExecutableStep(
        stepOrder=step_order,
        stepType={"stepTypeId": step_type_id, "stepTypeKey": step_type_key, "displayOrder": display_order},
        endCondition={
            "conditionTypeId": cond_id,
            "conditionTypeKey": cond_key,
            "displayOrder": 3,
            "displayable": True,
        },
        endConditionValue=float(value),
        targetType={
            "workoutTargetTypeId": 5,
            "workoutTargetTypeKey": "speed.zone",
            "displayOrder": 5,
        },
        # targetValueOne = ondergrens (laagste snelheid = langzaamste tempo),
        # targetValueTwo = bovengrens (hoogste snelheid = snelste tempo) --
        # Garmin's gebruikelijke min/max-volgorde voor een snelheidszone.
        targetValueOne=pace_to_speed(*slow_pace),
        targetValueTwo=pace_to_speed(*fast_pace),
        **extra,
    )


def hr_step(step_order, step_type_id, step_type_key, display_order,
            condition, value, hr_low, hr_high, description=None):
    """Eén stap met een hartslag-bandbreedte als sturend doel (i.p.v. tempo)
    -- gebruikt voor de Noorse 4x4-methode, waar de intervallen bewust op
    hartslag i.p.v. tempo gestuurd worden (zo blijft het protocol consistent
    ongeacht terrein/vermoeidheid, precies het idee achter de methode).

    condition: "distance" (value in meter) of "time" (value in seconden).
    hr_low/hr_high: bpm-grenzen. Zelfde rauwe-Garmin-API-waarden-aanpak als
    pace_step hierboven (workoutTargetTypeId 4 = heart.rate.zone) i.p.v. de
    library-enums, om dezelfde reden (inconsistent tussen lokaal/CI). Zelfde
    5 okt-fix als pace_step: conditionTypeId voor distance is 3, niet 1
    (1 = lap.button op Garmin's live server, zie pace_step-docstring)."""
    from garminconnect.workout import ExecutableStep

    if condition not in ("distance", "time"):
        raise ValueError(f"Stap-eindconditie '{condition}' niet toegestaan: kies 'distance' of 'time'")
    cond_id, cond_key = (3, "distance") if condition == "distance" else (2, "time")
    extra = {"description": description} if description else {}
    return ExecutableStep(
        stepOrder=step_order,
        stepType={"stepTypeId": step_type_id, "stepTypeKey": step_type_key, "displayOrder": display_order},
        endCondition={
            "conditionTypeId": cond_id,
            "conditionTypeKey": cond_key,
            "displayOrder": 3,
            "displayable": True,
        },
        endConditionValue=float(value),
        targetType={
            "workoutTargetTypeId": 4,
            "workoutTargetTypeKey": "heart.rate.zone",
            "displayOrder": 4,
        },
        targetValueOne=float(hr_low),
        targetValueTwo=float(hr_high),
        **extra,
    )


def build_norwegian_4x4():
    """Noorse 4x4-methode: 4x 4 min op 90-95% maxHF (162-171bpm, maxHF 180)
    met 3 min actief herstel (rustige jog) ertussen. Op verzoek, 23 sept --
    hartslaggestuurd i.p.v. tempogestuurd, want dat is het hele punt van de
    methode (consistent effort ongeacht terrein/vermoeidheid)."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment, create_cooldown_step

    WARMUP_STEP_TYPE, INTERVAL_STEP_TYPE, RECOVERY_STEP_TYPE = 1, 3, 4

    steps = [pace_step(1, WARMUP_STEP_TYPE, "warmup", 1, "time", 900.0,
                        slow_pace=(5, 15), fast_pace=(4, 25), hr_note="< 140",
                        description="Warming-up")]
    order = 2
    for i in range(1, 5):
        steps.append(hr_step(order, INTERVAL_STEP_TYPE, "interval", 3, "time", 240,
                              hr_low=162, hr_high=171,
                              description=f"Herhaling {i}/4 (90-95% maxHF)"))
        order += 1
        if i < 4:
            steps.append(pace_step(order, RECOVERY_STEP_TYPE, "recovery", 4, "time", 180,
                                    slow_pace=(6, 0), fast_pace=(5, 20),
                                    description="Actief herstel (rustige jog)"))
            order += 1
    steps.append(create_cooldown_step(600.0, step_order=order))  # 10 min rustig uitlopen, HS < 140

    total_secs = int(900 + 4 * 240 + 3 * 180 + 600)

    return RunningWorkout(
        workoutName="Hardlopen: Noorse 4x4 (90-95% maxHF)",
        estimatedDurationInSecs=total_secs,
        description=(
            "15 min inlopen (4:25-5:15/km, HS<140), dan 4x4 min op 162-171bpm "
            "(90-95% maxHF 180) met 3 min actief herstel (jog, 5:20-6:00/km) "
            "ertussen, 10 min rustig uitlopen (HS<140)."
        ),
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=steps,
            )
        ],
    )


def build_five_by_three_progressive():
    """15 km progressief: 5x3 km oplopend in tempo, met hartslagzones als
    referentie per blok (opgegeven specificatie, 19 sept)."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment, create_cooldown_step

    WARMUP_STEP_TYPE, INTERVAL_STEP_TYPE = 1, 3  # Garmin's eigen stepType-ID's

    warmup = pace_step(1, WARMUP_STEP_TYPE, "warmup", 1, "time", 600.0,
                        slow_pace=(5, 22), fast_pace=(4, 52), hr_note="< 140",
                        description="Warming-up")
    block1 = pace_step(2, INTERVAL_STEP_TYPE, "interval", 3, "distance", 3000,
                        slow_pace=(4, 9), fast_pace=(4, 1), hr_note="~150")
    block2 = pace_step(3, INTERVAL_STEP_TYPE, "interval", 3, "distance", 3000,
                        slow_pace=(4, 6), fast_pace=(3, 58), hr_note="158-163")
    block3 = pace_step(4, INTERVAL_STEP_TYPE, "interval", 3, "distance", 3000,
                        slow_pace=(4, 4), fast_pace=(3, 56), hr_note="163-166")
    block4 = pace_step(5, INTERVAL_STEP_TYPE, "interval", 3, "distance", 3000,
                        slow_pace=(4, 1), fast_pace=(3, 53), hr_note="166-169")
    block5 = pace_step(6, INTERVAL_STEP_TYPE, "interval", 3, "distance", 3000,
                        slow_pace=(3, 56), fast_pace=(3, 48), hr_note="169-173")
    cooldown = create_cooldown_step(300.0, step_order=7)  # 5 min rustig uitlopen, HS < 140

    total_secs = int(
        600
        + 3000 / pace_to_speed(4, 5) + 3000 / pace_to_speed(4, 2)
        + 3000 / pace_to_speed(4, 0) + 3000 / pace_to_speed(3, 57)
        + 3000 / pace_to_speed(3, 52) + 300
    )

    return RunningWorkout(
        workoutName="Hardlopen: 15 km progressief (5x3 km, HS-gestuurd)",
        estimatedDurationInSecs=total_secs,
        description=(
            "10 min inlopen (4:52-5:22/km, HS<140), dan 5x3 km oplopend in tempo: "
            "4:01-4:09 (HS~150) / 3:58-4:06 (HS 158-163) / 3:56-4:04 (HS 163-166) / "
            "3:53-4:01 (HS 166-169) / 3:48-3:56 (HS 169-173), 5 min rustig uitlopen (HS<140)."
        ),
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=[warmup, block1, block2, block3, block4, block5, cooldown],
            )
        ],
    )


def build_interval_6x1000():
    """Dinsdag: 6x1000m op 3:35/km (VDOT 56 I-tempo), met hersteljog ertussen.
    Alle stappen hebben een afstand-/tijd-eindconditie (geen lap.button), dus
    het horloge schakelt zelf door -- geen laptoets nodig."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment, create_cooldown_step

    WARMUP_STEP_TYPE, INTERVAL_STEP_TYPE, RECOVERY_STEP_TYPE = 1, 3, 4

    steps = [pace_step(1, WARMUP_STEP_TYPE, "warmup", 1, "time", 900.0,
                        slow_pace=(5, 15), fast_pace=(4, 25), hr_note="< 140",
                        description="Warming-up")]
    order = 2
    for i in range(1, 7):
        steps.append(pace_step(order, INTERVAL_STEP_TYPE, "interval", 3, "distance", 1000,
                                slow_pace=(3, 40), fast_pace=(3, 30), hr_note="170-175",
                                description=f"Herhaling {i}/6"))
        order += 1
        if i < 6:
            steps.append(pace_step(order, RECOVERY_STEP_TYPE, "recovery", 4, "distance", 400,
                                    slow_pace=(6, 0), fast_pace=(5, 20),
                                    description="Hersteljog"))
            order += 1
    steps.append(create_cooldown_step(600.0, step_order=order))  # 10 min rustig uitlopen, HS < 140

    total_secs = int(900 + 6 * (1000 / pace_to_speed(3, 35)) + 5 * (400 / pace_to_speed(5, 40)) + 600)

    return RunningWorkout(
        workoutName="Hardlopen: 6x1000m interval (3:35/km)",
        estimatedDurationInSecs=total_secs,
        description=(
            "15 min inlopen (4:25-5:15/km, HS<140), dan 6x1000m op 3:30-3:40/km "
            "(HS 170-175) met 400m hersteljog (5:20-6:00/km) ertussen, "
            "10 min rustig uitlopen (HS<140)."
        ),
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=steps,
            )
        ],
    )


def build_4x1000_race_pace():
    """Dinsdag 6 okt (sharpening-week voor 4 mijl-wedstrijd 11 okt): 5x1000m
    op 3:45/km (dicht tegen het 4 mijl-doeltempo van 3:43/km aan) i.p.v.
    volle I-tempo (3:35) -- race-specifiek, op verzoek uitgebreid van 4
    naar 5 herhalingen op 5 okt, met een iets langere uitloop zodat het
    totaal (net als donderdag) op ~12 km uitkomt."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment, create_cooldown_step

    WARMUP_STEP_TYPE, INTERVAL_STEP_TYPE, RECOVERY_STEP_TYPE = 1, 3, 4

    steps = [pace_step(1, WARMUP_STEP_TYPE, "warmup", 1, "time", 900.0,
                        slow_pace=(5, 15), fast_pace=(4, 25), hr_note="< 140",
                        description="Warming-up")]
    order = 2
    for i in range(1, 6):
        steps.append(pace_step(order, INTERVAL_STEP_TYPE, "interval", 3, "distance", 1000,
                                slow_pace=(3, 47), fast_pace=(3, 43), hr_note="~165-170",
                                description=f"Herhaling {i}/5 (wedstrijdtempo)"))
        order += 1
        if i < 5:
            steps.append(pace_step(order, RECOVERY_STEP_TYPE, "recovery", 4, "distance", 400,
                                    slow_pace=(6, 0), fast_pace=(5, 20),
                                    description="Hersteljog"))
            order += 1
    steps.append(create_cooldown_step(700.0, step_order=order))  # ~11.7 min rustig uitlopen, HS < 140

    total_secs = int(900 + 5 * (1000 / pace_to_speed(3, 45)) + 4 * (400 / pace_to_speed(5, 40)) + 700)

    return RunningWorkout(
        workoutName="Hardlopen: 5x1000m wedstrijdtempo (3:43-3:47/km, 12 km totaal)",
        estimatedDurationInSecs=total_secs,
        description=(
            "15 min inlopen (4:25-5:15/km, HS<140), dan 5x1000m op 3:43-3:47/km "
            "(doeltempo 4 mijl-wedstrijd 11 okt) met 400m hersteljog (5:20-6:00/km) "
            "ertussen, ~12 min rustig uitlopen (HS<140), totaal ~12 km."
        ),
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=steps,
            )
        ],
    )


def build_4x500_sharpening():
    """Donderdag 8 okt (3 dagen voor de 4 mijl-wedstrijd): 5x500m scherp op
    3:30/km met volledige rust, totaal ~12 km -- op verzoek uitgebreid van
    4x500m/3:20-3:25 naar 5x500m/3:30 met langere in-/uitloop op 5 okt, om
    op 12 km totaalvolume uit te komen zonder de herhalingen zelf te hard
    te maken vlak voor de wedstrijd."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment, create_cooldown_step

    WARMUP_STEP_TYPE, INTERVAL_STEP_TYPE, RECOVERY_STEP_TYPE = 1, 3, 4

    steps = [pace_step(1, WARMUP_STEP_TYPE, "warmup", 1, "time", 1200.0,
                        slow_pace=(5, 15), fast_pace=(4, 25), hr_note="< 140",
                        description="Warming-up")]
    order = 2
    for i in range(1, 6):
        steps.append(pace_step(order, INTERVAL_STEP_TYPE, "interval", 3, "distance", 500,
                                slow_pace=(3, 32), fast_pace=(3, 28),
                                description=f"Herhaling {i}/5 (scherp)"))
        order += 1
        if i < 5:
            steps.append(pace_step(order, RECOVERY_STEP_TYPE, "recovery", 4, "distance", 500,
                                    slow_pace=(6, 30), fast_pace=(5, 30),
                                    description="Volledige hersteljog"))
            order += 1
    steps.append(create_cooldown_step(900.0, step_order=order))  # 15 min rustig uitlopen, HS < 140

    total_secs = int(1200 + 5 * (500 / pace_to_speed(3, 30)) + 4 * (500 / pace_to_speed(6, 0)) + 900)

    return RunningWorkout(
        workoutName="Hardlopen: 5x500m scherpte (3:28-3:32/km, 12 km totaal)",
        estimatedDurationInSecs=total_secs,
        description=(
            "20 min inlopen (4:25-5:15/km, HS<140), dan 5x500m op 3:28-3:32/km "
            "met 500m volledige hersteljog (5:30-6:30/km) ertussen -- scherpte/"
            "beenspeed voor de 4 mijl-wedstrijd (11 okt), geen conditietraining. "
            "15 min rustig uitlopen (HS<140), totaal ~12 km."
        ),
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=steps,
            )
        ],
    )


def build_tempo_10k_355():
    """Donderdag: 10 km aaneengesloten op 3:55/km (verlaagd t.o.v. de
    oorspronkelijke 12 km op 3:53 -- op verzoek iets minder scherp)."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment, create_cooldown_step

    WARMUP_STEP_TYPE, INTERVAL_STEP_TYPE = 1, 3

    warmup = pace_step(1, WARMUP_STEP_TYPE, "warmup", 1, "time", 900.0,
                        slow_pace=(5, 15), fast_pace=(4, 25), hr_note="< 140",
                        description="Warming-up")
    tempo = pace_step(2, INTERVAL_STEP_TYPE, "interval", 3, "distance", 10000,
                       slow_pace=(3, 58), fast_pace=(3, 52), hr_note="165-168",
                       description="Drempeltempo")
    cooldown = create_cooldown_step(600.0, step_order=3)  # 10 min rustig uitlopen, HS < 140

    total_secs = int(900 + 10000 / pace_to_speed(3, 55) + 600)

    return RunningWorkout(
        workoutName="Hardlopen: 10 km drempel (3:55/km)",
        estimatedDurationInSecs=total_secs,
        description=(
            "15 min inlopen (4:25-5:15/km, HS<140), dan 10 km aaneengesloten "
            "op 3:52-3:58/km (HS 165-168), 10 min rustig uitlopen (HS<140)."
        ),
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=[warmup, tempo, cooldown],
            )
        ],
    )


def build_long_run_24k():
    """Zaterdag: 24 km rustige duurloop (E-tempo, geen harde HS-eis)."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment

    INTERVAL_STEP_TYPE = 3  # één aaneengesloten blok op E-tempo

    long_run = pace_step(1, INTERVAL_STEP_TYPE, "interval", 1, "distance", 24000,
                          slow_pace=(5, 15), fast_pace=(4, 25), hr_note="< 155",
                          description="Duurloop")

    total_secs = int(24000 / pace_to_speed(5, 0))

    return RunningWorkout(
        workoutName="Hardlopen: 24 km duurloop (rustig)",
        estimatedDurationInSecs=total_secs,
        description="24 km rustig op 4:25-5:15/km, HS < 155.",
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=[long_run],
            )
        ],
    )


def build_long_run_24k_progressive():
    """Zaterdag 17 okt (week 1 van het halve-marathon-Assen-schema, geen
    hersteltussenweek -- maar 2 echte trainingsweken voor de taper, dus ook
    de lange duurloop krijgt inhoud): 24 km, waarvan de laatste 8 km op
    HM-tempo (3:50-3:56/km), de eerste 16 km rustig."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment

    INTERVAL_STEP_TYPE = 3

    easy = pace_step(1, INTERVAL_STEP_TYPE, "interval", 1, "distance", 16000,
                      slow_pace=(5, 15), fast_pace=(4, 25), hr_note="< 155",
                      description="Rustig")
    race_pace = pace_step(2, INTERVAL_STEP_TYPE, "interval", 3, "distance", 8000,
                           slow_pace=(3, 56), fast_pace=(3, 50), hr_note="~165-170",
                           description="HM-tempo (laatste 8 km)")

    total_secs = int(16000/pace_to_speed(5, 0) + 8000/pace_to_speed(3, 53))

    return RunningWorkout(
        workoutName="Hardlopen: 24 km progressief (laatste 8 km op 3:53/km)",
        estimatedDurationInSecs=total_secs,
        description=(
            "16 km rustig op 4:25-5:15/km (HS<155), dan laatste 8 km op "
            "3:50-3:56/km (HM-doeltempo, HS~165-170). Progressieve long run, "
            "geen aparte cooling-down."
        ),
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=[easy, race_pace],
            )
        ],
    )


def build_hm_surge_float():
    """15 km HM-tempo surge/float: 2 km inlopen op 4:40/km, dan 4x (2 km op
    HM-tempo 3:53/km + 1 km float-herstel), waarbij het laatste blok een
    dubbele float (2 km i.p.v. 1 km) heeft als afsluiting. Exact 15 km
    totaal: 2 + (2+1)x3 + (2+2) = 15. Op verzoek, 23 sept.

    Surge = tempo leidend (HM-tempo als doel, HS is alleen een bovengrens-
    check -- sneller dan het doeltempo mag zolang HS onder LT2 blijft, zie
    analyse 26 sept van de eerste uitvoering).
    Float = hartslag leidend i.p.v. tempo (heart.rate.zone-doel, doel <150
    bpm) -- het gaat er niet om een vaste pace aan te houden, maar om zo
    laag mogelijk te komen binnen die kilometer, ook als dat trager is dan
    4:40/km. Eerste uitvoering liet zien dat de floats bij een vast
    tempo-doel niet meer onder 155 kwamen vanaf blok 2/3 (152->156->157),
    vandaar de omzetting naar een HS-doel i.p.v. tempo-doel. 150 gekozen
    i.p.v. 155 (dichter tegen wat toch al haalbaar bleek, geen scherp doel)
    of Z2-top 141 (niet haalbaar binnen 1 km na een surge, en niet het punt
    van een float) -- 150 was aantoonbaar haalbaar in blok 1 en geeft in
    blok 2/3 een concrete stimulans om door te blijven zakken."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment

    WARMUP_STEP_TYPE, INTERVAL_STEP_TYPE, RECOVERY_STEP_TYPE = 1, 3, 4

    steps = [pace_step(1, WARMUP_STEP_TYPE, "warmup", 1, "distance", 2000,
                        slow_pace=(4, 43), fast_pace=(4, 37),
                        description="Inlopen op float-tempo")]
    order = 2
    for i in range(1, 5):
        steps.append(pace_step(order, INTERVAL_STEP_TYPE, "interval", 3, "distance", 2000,
                                slow_pace=(3, 56), fast_pace=(3, 50),
                                description=(f"Blok {i}/4: HM-tempo leidend -- HS is bovengrens-check "
                                             "(mag oplopen richting ~173-177, niet harder pushen dan dat)")))
        order += 1
        float_km = 2000 if i == 4 else 1000
        steps.append(hr_step(order, RECOVERY_STEP_TYPE, "recovery", 4, "distance", float_km,
                              hr_low=100, hr_high=150,
                              description=(f"Blok {i}/4: float-herstel -- HS leidend, doel <150. "
                                           "Geen tempo-doel: loop zo nodig trager dan 4:40/km om er "
                                           "echt onder te komen, in plaats van tempo vast te houden.")))
        order += 1

    total_secs = int(2000 / pace_to_speed(4, 40) + 4 * (2000 / pace_to_speed(3, 53)) + 3 * (1000 / pace_to_speed(4, 40)) + 2000 / pace_to_speed(4, 40))

    return RunningWorkout(
        workoutName="Hardlopen: 15 km HM surge/float (3:53 + HS<150)",
        estimatedDurationInSecs=total_secs,
        description=(
            "2 km inlopen op 4:40/km, dan 4x (2 km op 3:50-3:56/km HM-tempo + "
            "1 km float-herstel op HS-doel <150 i.p.v. tempo-doel), laatste float 2 km "
            "i.p.v. 1 km. Totaal 15 km, geen aparte cooling-down (laatste float doet die rol). "
            "Surge = tempo leidend (HS is bovengrens ~173-177, sneller dan doeltempo mag). "
            "Float = HS leidend (doel <150, tempo is hier een gevolg, niet een doel)."
        ),
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=steps,
            )
        ],
    )


def build_strides(order_start, reps=5, final_cooldown_secs=None):
    """5x (100m stride op ~3:00/km + 300m jog-herstel), afstandgebaseerd
    (geen lap.button, schakelt zelf door) -- korte versnellingen voor
    beenspeed/loopeconomie, geen aerobe belasting (vandaar losse, brede
    tempoband i.p.v. een harde HS-eis). Zonder final_cooldown_secs is dit
    exact 2 km (5x 100m+300m). Met final_cooldown_secs vervangt een formele
    cooling-down-stap (tijdgebaseerd) de laatste 300m-jog na de 5e stride."""
    from garminconnect.workout import create_cooldown_step

    RECOVERY_STEP_TYPE = 4
    INTERVAL_STEP_TYPE = 3
    steps = []
    order = order_start
    for i in range(1, reps + 1):
        steps.append(pace_step(order, INTERVAL_STEP_TYPE, "interval", 3, "distance", 100,
                                slow_pace=(3, 20), fast_pace=(2, 40),
                                description=f"Stride {i}/{reps}"))
        order += 1
        if i == reps and final_cooldown_secs:
            steps.append(create_cooldown_step(float(final_cooldown_secs), step_order=order))
        else:
            steps.append(pace_step(order, RECOVERY_STEP_TYPE, "recovery", 4, "distance", 300,
                                    slow_pace=(6, 0), fast_pace=(5, 20),
                                    description="Jog-herstel"))
        order += 1
    return steps, order


def build_easy_with_strides(total_km, workout_name, final_cooldown_secs=None):
    """Rustige duurloop met de laatste 2 km strides (5x 100m/300m-blok, zie
    build_strides) -- de rest van de afstand aaneengesloten op E-tempo.
    total_km is de totale afstand incl. het 2 km strides-blok (bij een
    final_cooldown_secs komt de tijdgebaseerde cooling-down er nog bovenop)."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment

    INTERVAL_STEP_TYPE = 3
    easy_km = total_km - 2

    easy = pace_step(1, INTERVAL_STEP_TYPE, "interval", 1, "distance", easy_km * 1000,
                      slow_pace=(5, 15), fast_pace=(4, 25), hr_note="< 140",
                      description="Rustig")
    stride_steps, _ = build_strides(2, final_cooldown_secs=final_cooldown_secs)

    total_secs = int(
        easy_km * 1000 / pace_to_speed(5, 0)
        + 4 * (100 / pace_to_speed(3, 0) + 300 / pace_to_speed(5, 40))
        + 100 / pace_to_speed(3, 0)
        + (final_cooldown_secs if final_cooldown_secs else 300 / pace_to_speed(5, 40))
    )

    cooldown_note = (
        f", dan {final_cooldown_secs/60:.0f} min cooling-down (HS<140)" if final_cooldown_secs else ""
    )
    return RunningWorkout(
        workoutName=workout_name,
        estimatedDurationInSecs=total_secs,
        description=(
            f"{easy_km} km rustig op 4:25-5:15/km (HS<140), dan 5x (100m stride "
            f"op ~2:40-3:20/km + 300m jog-herstel op 5:20-6:00/km) -- laatste 2 km{cooldown_note}."
        ),
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=[easy] + stride_steps,
            )
        ],
    )


def build_easy_10k_strides():
    """Vrijdag: 10 km rustig met laatste 2 km strides, na de 5e stride een
    tijdgebaseerde cooling-down van 5 min i.p.v. de normale 300m-jog. Op
    verzoek, 23-24 sept."""
    return build_easy_with_strides(10, "Hardlopen: 10 km rustig + strides", final_cooldown_secs=300.0)


def build_easy_8k_strides():
    """Maandag: 8 km rustig met laatste 2 km strides. Op verzoek, 23 sept."""
    return build_easy_with_strides(8, "Hardlopen: 8 km rustig + strides")


def build_long_run_18k():
    """Zondag: 18 km rustige duurloop (E-tempo, geen harde HS-eis). Op
    verzoek, 23 sept."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment

    INTERVAL_STEP_TYPE = 3

    long_run = pace_step(1, INTERVAL_STEP_TYPE, "interval", 1, "distance", 18000,
                          slow_pace=(5, 15), fast_pace=(4, 25), hr_note="< 155",
                          description="Duurloop")

    total_secs = int(18000 / pace_to_speed(5, 0))

    return RunningWorkout(
        workoutName="Hardlopen: 18 km duurloop (rustig)",
        estimatedDurationInSecs=total_secs,
        description="18 km rustig op 4:25-5:15/km, HS < 155.",
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=[long_run],
            )
        ],
    )


def build_recovery_8k_z1():
    """Maandag 2 nov: eerste loopje na de halve marathon Assen (recovery-
    week) -- 8 km puur Z1, geen strides/kwaliteit. Op verzoek 1 nov."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment

    INTERVAL_STEP_TYPE = 3

    easy = pace_step(1, INTERVAL_STEP_TYPE, "interval", 1, "distance", 8000,
                      slow_pace=(5, 15), fast_pace=(4, 45), hr_note="Z1, rustig",
                      description="Rustig uitlopen (recovery-week)")

    total_secs = int(8000 / pace_to_speed(5, 0))

    return RunningWorkout(
        workoutName="Hardlopen: 8 km Z1 (recovery na HM Assen)",
        estimatedDurationInSecs=total_secs,
        description="8 km puur Z1 op 4:45-5:15/km, geen strides of kwaliteit -- eerste loopje in de recovery-week na de halve marathon Assen.",
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=[easy],
            )
        ],
    )


def build_4mile_pace_test():
    """4 mijl race-tempotest: 10 min inlopen, dan 4x 1 mijl op 6:00/mijl
    (3:44/km, doel sub 24 min -- zelfde tempo als het racedoel "4 Mijl,
    sub 24" in race_goals), 10 min uitlopen. Op verzoek, 23 sept."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment, create_cooldown_step

    WARMUP_STEP_TYPE, INTERVAL_STEP_TYPE = 1, 3
    MILE_M = 1609.34

    steps = [pace_step(1, WARMUP_STEP_TYPE, "warmup", 1, "time", 600.0,
                        slow_pace=(5, 15), fast_pace=(4, 25), hr_note="< 140",
                        description="Warming-up")]
    order = 2
    for i in range(1, 5):
        steps.append(pace_step(order, INTERVAL_STEP_TYPE, "interval", 3, "distance", MILE_M,
                                slow_pace=(3, 46), fast_pace=(3, 42),
                                description=f"Mijl {i}/4 op 6:00/mijl (doel 24 min totaal)"))
        order += 1
    steps.append(create_cooldown_step(600.0, step_order=order))  # 10 min rustig uitlopen, HS < 140

    total_secs = int(600 + 4 * (MILE_M / pace_to_speed(3, 44)) + 600)

    return RunningWorkout(
        workoutName="Hardlopen: 4 mijl op 6:00/mijl (doel 24:00)",
        estimatedDurationInSecs=total_secs,
        description=(
            "10 min inlopen (4:25-5:15/km, HS<140), dan 4x 1 mijl op "
            "3:42-3:46/km (6:00/mijl, doel 24 min totaal), 10 min rustig uitlopen (HS<140)."
        ),
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=steps,
            )
        ],
    )


def build_generale_16k_race_pace():
    """Donderdag 22 okt (piekweek voor de halve marathon Assen, 1 nov):
    generale repetitie -- 16 km totaal met 12 km aaneengesloten op
    3:53/km (HM-doeltempo, doel 1:22:00 over 21,1 km), 2 km in-/uitlopen
    erom heen. Uit het bestaande weekschema (training_plan_weeks)."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment

    WARMUP_STEP_TYPE, INTERVAL_STEP_TYPE, COOLDOWN_STEP_TYPE = 1, 3, 2

    warmup = pace_step(1, WARMUP_STEP_TYPE, "warmup", 1, "distance", 2000,
                        slow_pace=(5, 15), fast_pace=(4, 25), hr_note="< 140",
                        description="Inlopen")
    race_pace = pace_step(2, INTERVAL_STEP_TYPE, "interval", 3, "distance", 12000,
                           slow_pace=(3, 56), fast_pace=(3, 50), hr_note="~165-170",
                           description="HM-tempo (generale)")
    cooldown = pace_step(3, COOLDOWN_STEP_TYPE, "cooldown", 2, "distance", 2000,
                          slow_pace=(5, 15), fast_pace=(4, 25), hr_note="< 140",
                          description="Uitlopen")

    total_secs = int(2000/pace_to_speed(4, 50) + 12000/pace_to_speed(3, 53) + 2000/pace_to_speed(4, 50))

    return RunningWorkout(
        workoutName="Hardlopen: 16 km generale (12 km op 3:53/km)",
        estimatedDurationInSecs=total_secs,
        description=(
            "2 km inlopen (4:25-5:15/km, HS<140), dan 12 km aaneengesloten op "
            "3:50-3:56/km (HM-doeltempo, HS~165-170), 2 km uitlopen (4:25-5:15/km, "
            "HS<140). Generale repetitie voor halve marathon Assen (1 nov, doel 1:22:00)."
        ),
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=[warmup, race_pace, cooldown],
            )
        ],
    )


def build_4x1000_taper():
    """Dinsdag 27 okt (taperweek voor de halve marathon Assen, 1 nov):
    4x1000m op HM-tempo (3:50-3:56/km) met volledige hersteljog -- scherpte
    vasthouden zonder vermoeidheid op te bouwen, dus lichter dan de
    sharpening-sessies voor de 4 mijl (minder herhalingen, ruimere rust)."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment, create_cooldown_step

    WARMUP_STEP_TYPE, INTERVAL_STEP_TYPE, RECOVERY_STEP_TYPE = 1, 3, 4

    steps = [pace_step(1, WARMUP_STEP_TYPE, "warmup", 1, "time", 900.0,
                        slow_pace=(5, 15), fast_pace=(4, 25), hr_note="< 140",
                        description="Warming-up")]
    order = 2
    for i in range(1, 5):
        steps.append(pace_step(order, INTERVAL_STEP_TYPE, "interval", 3, "distance", 1000,
                                slow_pace=(3, 56), fast_pace=(3, 50), hr_note="~165-170",
                                description=f"Herhaling {i}/4 (HM-tempo, taper)"))
        order += 1
        if i < 4:
            steps.append(pace_step(order, RECOVERY_STEP_TYPE, "recovery", 4, "distance", 400,
                                    slow_pace=(6, 30), fast_pace=(5, 30),
                                    description="Volledige hersteljog"))
            order += 1
    steps.append(create_cooldown_step(600.0, step_order=order))  # 10 min rustig uitlopen, HS < 140

    total_secs = int(900 + 4 * (1000 / pace_to_speed(3, 53)) + 3 * (400 / pace_to_speed(6, 0)) + 600)

    return RunningWorkout(
        workoutName="Hardlopen: 4x1000m taper (3:50-3:56/km)",
        estimatedDurationInSecs=total_secs,
        description=(
            "15 min inlopen (4:25-5:15/km, HS<140), dan 4x1000m op 3:50-3:56/km "
            "(HM-tempo) met 400m volledige hersteljog (5:30-6:30/km) ertussen -- "
            "taperweek, scherpte vasthouden zonder te vermoeien. "
            "10 min rustig uitlopen (HS<140)."
        ),
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=steps,
            )
        ],
    )


def build_3k_race_pace():
    """Donderdag 29 okt (taperweek, 3 dagen voor de halve marathon Assen):
    korte sharpening -- 3 km aaneengesloten op 3:53/km (HM-doeltempo),
    kort en licht, puur beenspeed/ritmegevoel vasthouden."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment, create_cooldown_step

    WARMUP_STEP_TYPE, INTERVAL_STEP_TYPE = 1, 3

    warmup = pace_step(1, WARMUP_STEP_TYPE, "warmup", 1, "time", 600.0,
                        slow_pace=(5, 15), fast_pace=(4, 25), hr_note="< 140",
                        description="Warming-up")
    race_pace = pace_step(2, INTERVAL_STEP_TYPE, "interval", 3, "distance", 3000,
                           slow_pace=(3, 56), fast_pace=(3, 50), hr_note="~165-170",
                           description="HM-tempo (sharpening)")
    cooldown = create_cooldown_step(600.0, step_order=3)  # 10 min rustig uitlopen, HS < 140

    total_secs = int(600 + 3000 / pace_to_speed(3, 53) + 600)

    return RunningWorkout(
        workoutName="Hardlopen: 3 km op 3:53/km (taper sharpening)",
        estimatedDurationInSecs=total_secs,
        description=(
            "10 min inlopen (4:25-5:15/km, HS<140), dan 3 km aaneengesloten op "
            "3:50-3:56/km (HM-doeltempo), 10 min rustig uitlopen (HS<140). "
            "Kort en licht -- taperweek, 3 dagen voor halve marathon Assen."
        ),
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=[warmup, race_pace, cooldown],
            )
        ],
    )


def build_shakeout_pre_race():
    """Zaterdag 31 okt (1 dag voor de halve marathon Assen, 1 nov): heel
    lichte shakeout -- 2 km rustig + 4x100m strides. Geen training, puur
    losmaken en beenspeed activeren vlak voor de wedstrijd."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment

    INTERVAL_STEP_TYPE = 3
    easy = pace_step(1, INTERVAL_STEP_TYPE, "interval", 1, "distance", 2000,
                      slow_pace=(5, 15), fast_pace=(4, 25), hr_note="< 140",
                      description="Rustig")
    stride_steps, _ = build_strides(2, reps=4)

    total_secs = int(
        2000 / pace_to_speed(5, 0)
        + 3 * (100 / pace_to_speed(3, 0) + 300 / pace_to_speed(5, 40))
        + 100 / pace_to_speed(3, 0) + 300 / pace_to_speed(5, 40)
    )

    return RunningWorkout(
        workoutName="Hardlopen: shakeout pre-race (2 km + 4x100m strides)",
        estimatedDurationInSecs=total_secs,
        description=(
            "2 km rustig op 4:25-5:15/km (HS<140), dan 4x (100m stride op "
            "~2:40-3:20/km + 300m jog-herstel). Geen training -- losmaken "
            "vlak voor de halve marathon Assen (1 nov)."
        ),
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=[easy] + stride_steps,
            )
        ],
    )


def build_long_run_z2_27k():
    """Lange duurloop Z2, 25-30km (middenpunt 27,5km) -- vaste zaterdag-
    sessie in het Almgren-blok op 50% volume (zie training_plan.plan_json
    key almgren_blok_50pct), op verzoek 2 nov."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment

    INTERVAL_STEP_TYPE = 3

    long_run = pace_step(1, INTERVAL_STEP_TYPE, "interval", 1, "distance", 27500,
                          slow_pace=(4, 45), fast_pace=(4, 25), hr_note="140-155 (Z2)",
                          description="Lange duurloop Z2")

    total_secs = int(27500 / pace_to_speed(4, 35))

    return RunningWorkout(
        workoutName="Hardlopen: lange duurloop Z2 (25-30 km)",
        estimatedDurationInSecs=total_secs,
        description="25-30 km op 4:25-4:45/km, HS 140-155 (Z2) -- vaste zaterdagsessie Almgren-blok.",
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=[long_run],
            )
        ],
    )


def build_monday_pm_12_5k_z1_eelde():
    """Maandag-PM-run naar Eelde (ouders eten), onderdeel van de dubbele
    Z1-dag in het Almgren-blok -- 12,5km Z1, aansluitend krachttraining.
    Op verzoek 2 nov."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment

    INTERVAL_STEP_TYPE = 3

    easy = pace_step(1, INTERVAL_STEP_TYPE, "interval", 1, "distance", 12500,
                      slow_pace=(5, 15), fast_pace=(4, 45), hr_note="< 140 (Z1)",
                      description="Rustig naar Eelde")

    total_secs = int(12500 / pace_to_speed(5, 0))

    return RunningWorkout(
        workoutName="Hardlopen: 12,5 km Z1 naar Eelde",
        estimatedDurationInSecs=total_secs,
        description="12,5 km rustig op 4:45-5:15/km, HS<140 (Z1) -- naar Eelde, aansluitend eten bij ouders + krachttraining.",
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=[easy],
            )
        ],
    )


def build_threshold_marathon_block():
    """Wekelijkse drempelsessie (T, 3:53/km) in het Almgren-blok -- 2km
    inlopen, 8km aaneengesloten op drempeltempo, 2km uitlopen. Op verzoek
    2 nov."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment

    WARMUP_STEP_TYPE, INTERVAL_STEP_TYPE, COOLDOWN_STEP_TYPE = 1, 3, 2

    warmup = pace_step(1, WARMUP_STEP_TYPE, "warmup", 1, "distance", 2000,
                        slow_pace=(5, 15), fast_pace=(4, 25), hr_note="< 140",
                        description="Inlopen")
    threshold = pace_step(2, INTERVAL_STEP_TYPE, "interval", 3, "distance", 8000,
                           slow_pace=(3, 56), fast_pace=(3, 50), hr_note="167-169 (drempel)",
                           description="Drempeltempo")
    cooldown = pace_step(3, COOLDOWN_STEP_TYPE, "cooldown", 2, "distance", 2000,
                          slow_pace=(5, 15), fast_pace=(4, 25), hr_note="< 140",
                          description="Uitlopen")

    total_secs = int(2000/pace_to_speed(4, 50) + 8000/pace_to_speed(3, 53) + 2000/pace_to_speed(4, 50))

    return RunningWorkout(
        workoutName="Hardlopen: drempelsessie 8km (3:50-3:56/km)",
        estimatedDurationInSecs=total_secs,
        description="2km inlopen (4:25-5:15/km, HS<140), 8km aaneengesloten op 3:50-3:56/km (HS 167-169), 2km uitlopen. Wekelijkse drempelsessie Almgren-blok.",
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=[warmup, threshold, cooldown],
            )
        ],
    )


def build_threshold_marathon_block_2x5k():
    """Verzwaarde wekelijkse drempelsessie in het Almgren-blok: 2km
    inlopen, 2x5km op drempeltempo met korte jog-rust, 2km uitlopen --
    verving de kortere 1x8km-versie (build_threshold_marathon_block) op
    verzoek 2 nov (8km drempel was te mager voor een marathon-specifiek
    blok)."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment

    WARMUP_STEP_TYPE, INTERVAL_STEP_TYPE, RECOVERY_STEP_TYPE, COOLDOWN_STEP_TYPE = 1, 3, 4, 2

    warmup = pace_step(1, WARMUP_STEP_TYPE, "warmup", 1, "distance", 2000,
                        slow_pace=(5, 15), fast_pace=(4, 25), hr_note="< 140",
                        description="Inlopen")
    rep1 = pace_step(2, INTERVAL_STEP_TYPE, "interval", 3, "distance", 5000,
                      slow_pace=(3, 56), fast_pace=(3, 50), hr_note="167-169 (drempel)",
                      description="Herhaling 1/2 (drempeltempo)")
    recovery = pace_step(3, RECOVERY_STEP_TYPE, "recovery", 4, "distance", 1000,
                          slow_pace=(6, 0), fast_pace=(5, 20),
                          description="Jog-herstel")
    rep2 = pace_step(4, INTERVAL_STEP_TYPE, "interval", 3, "distance", 5000,
                      slow_pace=(3, 56), fast_pace=(3, 50), hr_note="167-169 (drempel)",
                      description="Herhaling 2/2 (drempeltempo)")
    cooldown = pace_step(5, COOLDOWN_STEP_TYPE, "cooldown", 2, "distance", 2000,
                          slow_pace=(5, 15), fast_pace=(4, 25), hr_note="< 140",
                          description="Uitlopen")

    total_secs = int(2000/pace_to_speed(4, 50) + 2*(5000/pace_to_speed(3, 53)) + 1000/pace_to_speed(5, 40) + 2000/pace_to_speed(4, 50))

    return RunningWorkout(
        workoutName="Hardlopen: drempelsessie 2x5km (3:50-3:56/km)",
        estimatedDurationInSecs=total_secs,
        description="2km inlopen (4:25-5:15/km, HS<140), 2x5km op 3:50-3:56/km (HS 167-169) met 1km jog-herstel, 2km uitlopen. Wekelijkse drempelsessie Almgren-blok (verzwaard t.o.v. de 1x8km-versie).",
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=[warmup, rep1, recovery, rep2, cooldown],
            )
        ],
    )


def build_easy_10k_mp_finish():
    """Rustige duurloop met marathontempo-afsluiting: 8km Z1 + 2km op
    marathontempo (M, 4:06/km) -- tweede, lichtere kwaliteitsprikkel in de
    week naast de drempelsessie, op verzoek 2 nov."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment

    EASY_STEP_TYPE, INTERVAL_STEP_TYPE = 1, 3

    easy = pace_step(1, EASY_STEP_TYPE, "warmup", 1, "distance", 8000,
                      slow_pace=(5, 15), fast_pace=(4, 25), hr_note="< 140 (Z1)",
                      description="Rustig")
    mp_finish = pace_step(2, INTERVAL_STEP_TYPE, "interval", 3, "distance", 2000,
                           slow_pace=(4, 10), fast_pace=(4, 2), hr_note="marathontempo",
                           description="Marathontempo-afsluiting")

    total_secs = int(8000/pace_to_speed(5, 0) + 2000/pace_to_speed(4, 6))

    return RunningWorkout(
        workoutName="Hardlopen: 10km, laatste 2km op marathontempo",
        estimatedDurationInSecs=total_secs,
        description="8km rustig (4:25-5:15/km, HS<140), laatste 2km op marathontempo (4:02-4:10/km) -- lichte tweede kwaliteitsprikkel, Almgren-blok.",
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=[easy, mp_finish],
            )
        ],
    )


def build_z2_z3_steady_13k():
    """Dinsdag in het Almgren-blok: gecontroleerd Z2-Z3-tempo, geen vaste
    rustdag maar ook geen drempel -- op verzoek 2 nov (herstructurering:
    di/do/za op Z2-Z3, zo/ma/wo op Z1)."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment

    INTERVAL_STEP_TYPE = 3

    steady = pace_step(1, INTERVAL_STEP_TYPE, "interval", 1, "distance", 13000,
                        slow_pace=(4, 25), fast_pace=(4, 5), hr_note="145-165 (Z2-Z3)",
                        description="Gecontroleerd tempo Z2-Z3")

    total_secs = int(13000 / pace_to_speed(4, 15))

    return RunningWorkout(
        workoutName="Hardlopen: 13km Z2-Z3 gecontroleerd tempo",
        estimatedDurationInSecs=total_secs,
        description="13km op 4:05-4:25/km, HS 145-165 (Z2-Z3) -- gecontroleerd, geen drempel.",
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=[steady],
            )
        ],
    )


def build_easy_11k_z1():
    """Woensdag in het Almgren-blok: pure Z1-rustdag (geen drempel meer,
    die is verplaatst naar donderdag). Op verzoek 2 nov."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment

    INTERVAL_STEP_TYPE = 3

    easy = pace_step(1, INTERVAL_STEP_TYPE, "interval", 1, "distance", 11000,
                      slow_pace=(5, 15), fast_pace=(4, 45), hr_note="< 140 (Z1)",
                      description="Rustig")

    total_secs = int(11000 / pace_to_speed(5, 0))

    return RunningWorkout(
        workoutName="Hardlopen: 11km Z1 rustig",
        estimatedDurationInSecs=total_secs,
        description="11km op 4:45-5:15/km, HS<140 (Z1).",
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=[easy],
            )
        ],
    )


def build_easy_14k_z1():
    """Rustige 14 km Z1 als test na de kuit-/knieklacht (27 nov 2026): jouw
    normale Z1-tempo (4:45-5:15/km), hartslag onder 124 als controle. Eén stap
    op afstand, dus het horloge schakelt zelf (geen lap-knop)."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment

    INTERVAL_STEP_TYPE = 3

    easy = pace_step(1, INTERVAL_STEP_TYPE, "interval", 1, "distance", 14000,
                      slow_pace=(5, 15), fast_pace=(4, 45), hr_note="< 124 (Z1)",
                      description="Rustig, stop bij de eerste last aan de voorkant van de knie")

    total_secs = int(14000 / pace_to_speed(5, 0))

    return RunningWorkout(
        workoutName="Hardlopen: 14 km Z1 rustig (test na knieklacht)",
        estimatedDurationInSecs=total_secs,
        description="14 km op 4:45-5:15/km, hartslag onder 124 (Z1). Vlak, liefst in rondjes dichtbij huis. Stop bij de eerste last aan de voorkant van de knie.",
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=[easy],
            )
        ],
    )


def build_thursday_z2z3_threshold_block():
    """Donderdag in het Almgren-blok, vóór padel 19:00: Z2-Z3 met een
    drempelblok erin -- 3km Z2-Z3 inlopen, 4km op drempeltempo, 3km
    Z2-Z3 uitlopen. Op verzoek 2 nov."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment

    WARMUP_STEP_TYPE, INTERVAL_STEP_TYPE, COOLDOWN_STEP_TYPE = 1, 3, 2

    warmup = pace_step(1, WARMUP_STEP_TYPE, "warmup", 1, "distance", 3000,
                        slow_pace=(4, 25), fast_pace=(4, 5), hr_note="145-165 (Z2-Z3)",
                        description="Z2-Z3 inlopen")
    threshold = pace_step(2, INTERVAL_STEP_TYPE, "interval", 3, "distance", 4000,
                           slow_pace=(3, 56), fast_pace=(3, 50), hr_note="167-169 (drempel)",
                           description="Drempelblok")
    cooldown = pace_step(3, COOLDOWN_STEP_TYPE, "cooldown", 2, "distance", 3000,
                          slow_pace=(4, 25), fast_pace=(4, 5), hr_note="145-165 (Z2-Z3)",
                          description="Z2-Z3 uitlopen")

    total_secs = int(3000/pace_to_speed(4, 15) + 4000/pace_to_speed(3, 53) + 3000/pace_to_speed(4, 15))

    return RunningWorkout(
        workoutName="Hardlopen: 10km Z2-Z3 met drempelblok (vóór padel)",
        estimatedDurationInSecs=total_secs,
        description="3km Z2-Z3 inlopen (4:05-4:25/km), 4km op drempeltempo (3:50-3:56/km, HS167-169), 3km Z2-Z3 uitlopen. Vóór padel 19:00.",
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=[warmup, threshold, cooldown],
            )
        ],
    )


def build_hm_race_day_plan():
    """Zaterdag 1 nov, wedstrijddag halve marathon Assen: vast tempo
    3:50-3:56/km (3:53/km-doel, 1:22:00 over 21,1 km) in blokken van 3 km,
    met een hartslag-referentie per blok die bewust onder 173 blijft tot
    km 16 en daarna mag oplopen -- op verzoek 1 nov, als keuzeoptie naast
    het losse pacing-schema in de chat."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment

    INTERVAL_STEP_TYPE = 3

    blocks = [
        (3000, "158-164", "0-3 km"),
        (3000, "161-166", "3-6 km"),
        (3000, "163-168", "6-9 km"),
        (3000, "165-170", "9-12 km"),
        (3000, "167-172", "12-15 km"),
        (1000, "169-172", "15-16 km"),
        (2000, "173-178", "16-18 km"),
        (3000, "176-181", "18-21 km"),
    ]
    steps = []
    order = 1
    for meters, hr_note, label in blocks:
        steps.append(pace_step(order, INTERVAL_STEP_TYPE, "interval", 3, "distance", meters,
                                slow_pace=(3, 56), fast_pace=(3, 50), hr_note=hr_note,
                                description=f"Wedstrijdtempo {label}"))
        order += 1
    steps.append(pace_step(order, INTERVAL_STEP_TYPE, "interval", 3, "distance", 100,
                            slow_pace=(3, 30), fast_pace=(2, 50), hr_note="alles wat je nog hebt",
                            description="21-21,1 km (sprint naar de finish)"))

    total_secs = int(sum(meters / pace_to_speed(3, 53) for meters, _, _ in blocks) + 100 / pace_to_speed(3, 10))

    return RunningWorkout(
        workoutName="Halve marathon PR 1.22 plan",
        estimatedDurationInSecs=total_secs,
        description=(
            "Vast tempo 3:50-3:56/km door de hele race (doel 1:22:00 over 21,1 km), "
            "in blokken van 3 km met een hartslag-referentie die onder 173 blijft tot "
            "km 16 en daarna mag oplopen. Laatste 100m: sprint naar de finish."
        ),
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=steps,
            )
        ],
    )


def build_wisselduurloop_4x2km_1km():
    """Spontane pauze-training, 5 nov: 4x (2km tempo 4:09/km + 1km rust op
    hartslag <140) = 12km, i.p.v. de geplande rustdag (alleen padel 19:00).
    Rust-stappen op verzoek van pace naar hartslag <140 omgezet (pace-rust
    gaf geen echt herstel, ongeacht het gekozen tempo)."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment

    INTERVAL_STEP_TYPE, RECOVERY_STEP_TYPE = 3, 4

    steps = []
    order = 1
    for i in range(1, 5):
        steps.append(pace_step(order, INTERVAL_STEP_TYPE, "interval", 3, "distance", 2000,
                                slow_pace=(4, 20), fast_pace=(4, 0),
                                description=f"Tempo {i}/4 (4:09/km)"))
        order += 1
        steps.append(hr_step(order, RECOVERY_STEP_TYPE, "recovery", 4, "distance", 1000,
                              hr_low=120, hr_high=139,
                              description=f"Rust {i}/4 (HS < 140)"))
        order += 1

    total_secs = int(4 * (2000 / pace_to_speed(4, 9) + 1000 / pace_to_speed(5, 0)))

    return RunningWorkout(
        workoutName="Hardlopen: wisselduurloop Z2-Z3 4x(2km tempo + 1km rust)",
        estimatedDurationInSecs=total_secs,
        description=(
            "4x (2km op 4:09/km, Z2-Z3 + 1km rust op HS < 140) = 12km, pauze-training."
        ),
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=steps,
            )
        ],
    )


def build_long_run_33k_mp_floats():
    """Zaterdag 14 nov, lange duurloop met MP-blokken: 2km WU Z1, 3km Z2,
    dan 3x7km op marathontempo (4:09/km) met 2km Z2-floats tussen de
    herhalingen (geen float na de laatste), 3km CD Z2 -- 33km totaal
    (+10% t.o.v. de standaard ~30km lange duurloop). Op verzoek 12 nov."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment

    WARMUP_STEP_TYPE, COOLDOWN_STEP_TYPE, INTERVAL_STEP_TYPE, RECOVERY_STEP_TYPE = 1, 2, 3, 4

    steps = []
    order = 1

    steps.append(pace_step(order, WARMUP_STEP_TYPE, "warmup", 1, "distance", 2000,
                            slow_pace=(5, 15), fast_pace=(4, 45), hr_note="< 140 (Z1)",
                            description="Inlopen Z1"))
    order += 1

    steps.append(pace_step(order, INTERVAL_STEP_TYPE, "interval", 3, "distance", 3000,
                            slow_pace=(4, 45), fast_pace=(4, 25), hr_note="140-155 (Z2)",
                            description="Opbouw Z2"))
    order += 1

    for i in range(1, 4):
        steps.append(pace_step(order, INTERVAL_STEP_TYPE, "interval", 3, "distance", 7000,
                                slow_pace=(4, 13), fast_pace=(4, 5), hr_note="~165-170 (marathontempo)",
                                description=f"MP-blok {i}/3 (4:09/km)"))
        order += 1
        if i < 3:
            steps.append(pace_step(order, RECOVERY_STEP_TYPE, "recovery", 4, "distance", 2000,
                                    slow_pace=(4, 45), fast_pace=(4, 25), hr_note="140-155 (Z2)",
                                    description=f"Float {i}/2 (Z2)"))
            order += 1

    steps.append(pace_step(order, COOLDOWN_STEP_TYPE, "cooldown", 2, "distance", 3000,
                            slow_pace=(4, 45), fast_pace=(4, 25), hr_note="140-155 (Z2)",
                            description="Uitlopen Z2"))

    total_secs = int(
        2000 / pace_to_speed(5, 0)
        + 3000 / pace_to_speed(4, 35)
        + 3 * 7000 / pace_to_speed(4, 9)
        + 2 * 2000 / pace_to_speed(4, 35)
        + 3000 / pace_to_speed(4, 35)
    )

    return RunningWorkout(
        workoutName="Hardlopen: lange duurloop 33km met 3x7km MP",
        estimatedDurationInSecs=total_secs,
        description=(
            "2km WU Z1 (4:45-5:15/km) - 3km Z2 (4:25-4:45/km) - 3x7km op 4:05-4:13/km "
            "(marathontempo) met 2km Z2-floats ertussen - 3km CD Z2. 33km totaal, +10%."
        ),
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=steps,
            )
        ],
    )


def build_z2_z3_wisselduurloop_11k():
    """Donderdag 12 nov: 2km WU Z2 (HS<140) - 3km Z3 op 4:10/km - 1km Z2
    (HS<140) - 3km Z3 op 4:10/km - 2km CD Z2 = 11km. Op verzoek 12 nov."""
    from garminconnect.workout import RunningWorkout, WorkoutSegment

    WARMUP_STEP_TYPE, COOLDOWN_STEP_TYPE, INTERVAL_STEP_TYPE, RECOVERY_STEP_TYPE = 1, 2, 3, 4

    warmup = hr_step(1, WARMUP_STEP_TYPE, "warmup", 1, "distance", 2000,
                      hr_low=120, hr_high=139, description="Inlopen Z2 (HS < 140)")
    tempo1 = pace_step(2, INTERVAL_STEP_TYPE, "interval", 3, "distance", 3000,
                        slow_pace=(4, 14), fast_pace=(4, 6), hr_note="Z3",
                        description="Tempo 1/2 (4:10/km)")
    recovery = hr_step(3, RECOVERY_STEP_TYPE, "recovery", 4, "distance", 1000,
                        hr_low=120, hr_high=139, description="Herstel Z2 (HS < 140)")
    tempo2 = pace_step(4, INTERVAL_STEP_TYPE, "interval", 3, "distance", 3000,
                        slow_pace=(4, 14), fast_pace=(4, 6), hr_note="Z3",
                        description="Tempo 2/2 (4:10/km)")
    cooldown = pace_step(5, COOLDOWN_STEP_TYPE, "cooldown", 2, "distance", 2000,
                          slow_pace=(4, 45), fast_pace=(4, 25), hr_note="140-155 (Z2)",
                          description="Uitlopen Z2")

    total_secs = int(
        2000 / pace_to_speed(5, 0)
        + 3000 / pace_to_speed(4, 10)
        + 1000 / pace_to_speed(5, 0)
        + 3000 / pace_to_speed(4, 10)
        + 2000 / pace_to_speed(4, 35)
    )

    return RunningWorkout(
        workoutName="Hardlopen: Z2-Z3 wisselduurloop 11km",
        estimatedDurationInSecs=total_secs,
        description=(
            "2km WU Z2 (HS<140) - 3km Z3 4:10/km - 1km Z2 (HS<140) - 3km Z3 4:10/km - "
            "2km CD Z2 (4:25-4:45/km). 11km totaal."
        ),
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                workoutSteps=[warmup, tempo1, recovery, tempo2, cooldown],
            )
        ],
    )


WORKOUT_BUILDERS = {
    "progressive_15k": build_five_by_three_progressive,
    "hm_race_day_plan": build_hm_race_day_plan,
    "recovery_8k_z1": build_recovery_8k_z1,
    "long_run_z2_27k": build_long_run_z2_27k,
    "monday_pm_12_5k_z1_eelde": build_monday_pm_12_5k_z1_eelde,
    "threshold_marathon_block": build_threshold_marathon_block,
    "threshold_marathon_block_2x5k": build_threshold_marathon_block_2x5k,
    "easy_10k_mp_finish": build_easy_10k_mp_finish,
    "z2_z3_steady_13k": build_z2_z3_steady_13k,
    "easy_11k_z1": build_easy_11k_z1,
    "easy_14k_z1": build_easy_14k_z1,
    "thursday_z2z3_threshold_block": build_thursday_z2z3_threshold_block,
    "interval_6x1000": build_interval_6x1000,
    "tempo_10k_355": build_tempo_10k_355,
    "long_run_24k": build_long_run_24k,
    "norwegian_4x4": build_norwegian_4x4,
    "hm_surge_float": build_hm_surge_float,
    "4mile_pace_test": build_4mile_pace_test,
    "easy_10k_strides": build_easy_10k_strides,
    "easy_8k_strides": build_easy_8k_strides,
    "long_run_18k": build_long_run_18k,
    "4x1000_race_pace": build_4x1000_race_pace,
    "4x500_sharpening": build_4x500_sharpening,
    "long_run_24k_progressive": build_long_run_24k_progressive,
    "generale_16k_race_pace": build_generale_16k_race_pace,
    "4x1000_taper": build_4x1000_taper,
    "3k_race_pace": build_3k_race_pace,
    "shakeout_pre_race": build_shakeout_pre_race,
    "wisselduurloop_4x2km_1km": build_wisselduurloop_4x2km_1km,
    "long_run_33k_mp_floats": build_long_run_33k_mp_floats,
    "z2_z3_wisselduurloop_11k": build_z2_z3_wisselduurloop_11k,
}


def unschedule_workout_on_date(garmin, date_str):
    """Haalt alle ingeplande trainingen op voor de maand van date_str en
    verwijdert elke training die exact op date_str staat (de training zelf
    -- de 'template' -- blijft bestaan, alleen de kalenderinplanning wordt
    verwijderd). Robuust tegen wisselende veldnamen in Garmin's respons
    (calendarDate/date, workoutScheduleId/id)."""
    from datetime import date as date_cls

    d = date_cls.fromisoformat(date_str)
    scheduled = garmin.get_scheduled_workouts(d.year, d.month)
    entries = scheduled if isinstance(scheduled, list) else (scheduled or {}).get("calendarItems") or []
    removed = 0
    for entry in entries:
        entry_date = (
            entry.get("calendarDate") or entry.get("date") or
            entry.get("startDate") or entry.get("workoutDate")
        )
        if not entry_date or entry_date[:10] != date_str:
            continue
        scheduled_id = (
            entry.get("workoutScheduleId") or entry.get("scheduleId") or
            entry.get("id") or entry.get("scheduledWorkoutId")
        )
        if not scheduled_id:
            print(f"  (kon geen scheduled_workout_id vinden in entry: {entry})")
            continue
        garmin.unschedule_workout(scheduled_id)
        name = entry.get("workoutName") or entry.get("name") or "?"
        print(f"  Verwijderd van kalender: '{name}' op {date_str} (scheduleId={scheduled_id}).")
        removed += 1
    if removed == 0:
        print(f"  Geen ingeplande training gevonden op {date_str}.")
    return removed


def list_scheduled_workouts_on_date(garmin, date_str):
    """Alleen-lezen: print exact wat er in Garmin's agenda staat op date_str,
    zonder iets te wijzigen. Zelfde robuuste veldnaam-aanpak als
    unschedule_workout_on_date."""
    from datetime import date as date_cls

    d = date_cls.fromisoformat(date_str)
    scheduled = garmin.get_scheduled_workouts(d.year, d.month)
    entries = scheduled if isinstance(scheduled, list) else (scheduled or {}).get("calendarItems") or []
    found = 0
    for entry in entries:
        entry_date = (
            entry.get("calendarDate") or entry.get("date") or
            entry.get("startDate") or entry.get("workoutDate")
        )
        if not entry_date or entry_date[:10] != date_str:
            continue
        name = entry.get("workoutName") or entry.get("name") or "?"
        scheduled_id = (
            entry.get("workoutScheduleId") or entry.get("scheduleId") or
            entry.get("id") or entry.get("scheduledWorkoutId")
        )
        workout_id = entry.get("workoutId") or entry.get("workoutID")
        print(f"  Gepland op {date_str}: '{name}' (scheduleId={scheduled_id}, workoutId={workout_id})")
        found += 1
    if found == 0:
        print(f"  Niets gepland gevonden op {date_str}.")
    return found


def dump_raw_month(garmin, year_month):
    """Debug-hulpmiddel: analyseert de respons van get_scheduled_workouts voor
    een maand (YYYY-MM) -- het echte veld bleek 'calendarItems' te zijn
    (i.p.v. workouts/scheduledWorkouts/items), met verschillende itemType's
    (event, weight, workout, ...). Print per itemType een samenvatting +
    volledige inhoud van alle niet-event/weight items, zodat we precies zien
    wat de "losse trainingen" (oranje balkjes in de Garmin-app) zijn."""
    import json as json_mod
    from collections import Counter
    year, month = (int(x) for x in year_month.split("-"))
    scheduled = garmin.get_scheduled_workouts(year, month)
    items = (scheduled or {}).get("calendarItems") or []
    print(f"  {len(items)} calendarItems gevonden voor {year_month}.")
    print(f"  itemType-verdeling: {dict(Counter(i.get('itemType') for i in items))}")
    for item in items:
        if item.get("itemType") in ("event", "weight"):
            continue
        print(f"  --- {item.get('date')} (itemType={item.get('itemType')}) ---")
        print(f"  {json_mod.dumps(item, default=str)[:1500]}")


def dump_workout(garmin, workout_id):
    """Debug-hulpmiddel: probeert verschillende methodenamen om de volledige
    stapdefinitie van 1 workout op te halen (nodig om de totale afstand incl.
    warming-up/cooling-down te berekenen i.p.v. alleen de titel-tekst te
    parsen, die vaak alleen het hoofdblok noemt)."""
    import json as json_mod
    workout_id = int(workout_id)
    for method_name in ("get_workout_by_id", "get_workout", "download_workout"):
        method = getattr(garmin, method_name, None)
        print(f"  methode '{method_name}': {'bestaat' if method else 'bestaat niet'}")
        if method is None:
            continue
        try:
            result = method(workout_id)
        except Exception as e:
            print(f"    fout bij aanroepen: {e}")
            continue
        print(f"    type: {type(result).__name__}")
        print(f"    {json_mod.dumps(result, default=str)[:3000]}")


def main():
    owner = os.environ["GARMIN_OWNER"]
    email = os.environ["GARMIN_EMAIL"]
    password = os.environ["GARMIN_PASSWORD"]
    mfa_code = os.environ.get("GARMIN_MFA_CODE") or None
    schedule_date = os.environ.get("WORKOUT_SCHEDULE_DATE") or None  # YYYY-MM-DD, optioneel
    existing_workout_id = os.environ.get("WORKOUT_ID") or None  # als gezet: niet opnieuw aanmaken, alleen inplannen
    workout_type = os.environ.get("WORKOUT_TYPE") or "progressive_15k"
    unschedule_date = os.environ.get("UNSCHEDULE_DATE") or None  # YYYY-MM-DD: verwijdert alleen de kalenderinplanning die dag
    list_date = os.environ.get("LIST_DATE") or None  # YYYY-MM-DD: toont alleen wat er gepland staat, wijzigt niets
    dump_month = os.environ.get("DUMP_MONTH") or None  # YYYY-MM: print raw get_scheduled_workouts-respons, wijzigt niets
    dump_workout_id = os.environ.get("DUMP_WORKOUT") or None  # workout-ID: print volledige stapdefinitie, wijzigt niets

    garmin = login(owner, email, password, mfa_code)

    if dump_workout_id:
        dump_workout(garmin, dump_workout_id)
        return

    if dump_month:
        dump_raw_month(garmin, dump_month)
        return

    if list_date:
        list_scheduled_workouts_on_date(garmin, list_date)
        return

    if unschedule_date:
        unschedule_workout_on_date(garmin, unschedule_date)
        return

    if existing_workout_id:
        workout_id = existing_workout_id
    else:
        builder = WORKOUT_BUILDERS.get(workout_type)
        if builder is None:
            print(f"Onbekend WORKOUT_TYPE '{workout_type}', kies uit: {', '.join(WORKOUT_BUILDERS)}")
            sys.exit(1)
        workout = builder()
        result = garmin.upload_running_workout(workout)
        workout_id = result.get("workoutId") or result.get("workoutID") or result.get("id")
        print(f"Training aangemaakt in Garmin Connect (workoutId={workout_id}, type={workout_type}).")

    if schedule_date and workout_id:
        garmin.schedule_workout(workout_id, schedule_date)
        print(f"Ingepland op {schedule_date}.")


if __name__ == "__main__":
    main()
