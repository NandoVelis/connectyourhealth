#!/usr/bin/env python3
"""Zet de geplande trainingen uit de app op de Garmin-kalender.

Bron is planned_trainings.workout (jsonb): een lijst met 0, 1 of 2 loopjes, elk
met "blokken". Een blok is {soort, km, keer, tempo, pauze}:
  soort  rustig | duur | marathon | drempel | interval | eigen | versnelling
  km     afstand per herhaling
  keer   aantal herhalingen (standaard 1)
  tempo  seconden per km (niet bij rustig en versnelling)
  pauze  rustige km tussen de herhalingen
null = nog geen stappen bekend (overslaan), [] = rustdag.

Elke stap eindigt op afstand, dus het horloge schakelt altijd zelf door.

planned_trainings.garmin onthoudt wat er is verstuurd: {workout, ids, oud, at,
fout}. Alleen dagen waarvan workout afwijkt worden (opnieuw) verstuurd, en er
wordt alleen ingelogd als er iets te doen is. Verwijderd worden uitsluitend
trainingen die dit script zelf heeft aangemaakt (ids/oud).

De repo is openbaar: geen inhoud van trainingen in de logs.
"""
import os
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

from create_garmin_workout import SUPABASE_URL, hr_step, login, pace_step, pace_to_speed, supabase_headers

DAGEN_VOORUIT = 7
MAX_STAPPEN = 50  # grens van Garmin per training
RUSTIG_HS = (90, 141)
MARGE = {"duur": 10}  # seconden per km rond het tempo, anders 4
NAMEN = {"rustig": "Rustig", "duur": "Duurtempo", "marathon": "Marathontempo", "drempel": "Drempel",
         "interval": "Interval", "eigen": "Tempo", "versnelling": "Versnelling"}
# (stepTypeId, stepTypeKey, displayOrder)
INLOPEN, UITLOPEN, LOPEN, HERSTEL = (1, "warmup", 1), (2, "cooldown", 2), (3, "interval", 3), (4, "recovery", 4)


def mmss(sec):
    return f"{int(sec) // 60}:{int(sec) % 60:02d}"


def getal(waarde, laag, hoog, naam):
    n = float(waarde)
    if not laag <= n <= hoog:
        raise ValueError(f"{naam} buiten bereik")
    return n


def maak_stap(nr, soort_stap, blok):
    meters = round(getal(blok["km"], 0.05, 60, "afstand") * 1000)
    soort = blok["soort"]
    naam = NAMEN[soort]
    if soort == "rustig":
        return hr_step(nr, *soort_stap, "distance", meters, *RUSTIG_HS, description=f"{naam}, hartslag tot {RUSTIG_HS[1]}")
    if soort == "versnelling":
        # Te kort voor een bruikbaar tempo-alarm: wel een afstand, geen doel.
        stap = hr_step(nr, *soort_stap, "distance", meters, *RUSTIG_HS, description="Vlot en ontspannen")
        stap.targetType = {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target", "displayOrder": 1}
        stap.targetValueOne = stap.targetValueTwo = None
        return stap
    tempo = round(getal(blok["tempo"], 150, 480, "tempo"))
    marge = MARGE.get(soort, 4)
    return pace_step(nr, *soort_stap, "distance", meters, divmod(tempo + marge, 60), divmod(tempo - marge, 60),
                     description=f"{naam} {mmss(tempo)}/km")


def maak_stappen(blokken):
    stappen = []
    laatste = len(blokken) - 1
    for i, blok in enumerate(blokken):
        rand = blok["soort"] == "rustig" and laatste > 0
        soort_stap = INLOPEN if rand and i == 0 else UITLOPEN if rand and i == laatste else LOPEN
        keer = int(getal(blok.get("keer") or 1, 1, 30, "aantal"))
        pauze = float(blok.get("pauze") or 0)
        for k in range(keer):
            stappen.append(maak_stap(len(stappen) + 1, soort_stap, blok))
            if pauze and k < keer - 1:
                stappen.append(maak_stap(len(stappen) + 1, HERSTEL, {"soort": "rustig", "km": pauze}))
    if not 1 <= len(stappen) <= MAX_STAPPEN:
        raise ValueError(f"{len(stappen)} stappen, toegestaan is 1 tot {MAX_STAPPEN}")
    return stappen


def totaal_km(blokken):
    km = 0
    for b in blokken:
        keer = int(b.get("keer") or 1)
        km += float(b["km"]) * keer + float(b.get("pauze") or 0) * (keer - 1)
    return round(km, 1)


def maak_training(loop, nummer=None):
    from garminconnect.workout import RunningWorkout, WorkoutSegment

    blokken = loop["blokken"]
    stappen = maak_stappen(blokken)
    km = f"{totaal_km(blokken):g}".replace(".", ",")
    kern = next((b for b in blokken if b["soort"] != "rustig"), None)
    naam = loop.get("naam") or (NAMEN[kern["soort"]].lower() if kern else "rustig")
    titel = f"{km} km {naam}" + (f" (loop {nummer})" if nummer else "")
    duur = sum(s.endConditionValue / (s.targetValueOne if s.targetType["workoutTargetTypeId"] == 5 else pace_to_speed(5, 0))
               for s in stappen)
    return RunningWorkout(
        workoutName=titel[:80],
        estimatedDurationInSecs=int(duur),
        description="Uit je trainingsagenda. Alle stappen gaan vanzelf over.",
        workoutSegments=[WorkoutSegment(segmentOrder=1, sportType={"sportTypeId": 1, "sportTypeKey": "running"},
                                        workoutSteps=stappen)],
    )


def haal_rijen(owner, van, tot):
    resp = requests.get(f"{SUPABASE_URL}/rest/v1/planned_trainings", headers=supabase_headers(), timeout=20, params={
        "owner": f"eq.{owner}", "and": f"(training_date.gte.{van},training_date.lte.{tot})",
        "select": "id,training_date,workout,garmin", "order": "training_date"})
    resp.raise_for_status()
    return resp.json()


def al_gelopen(owner, datum):
    resp = requests.get(f"{SUPABASE_URL}/rest/v1/training", headers=supabase_headers(), timeout=20, params={
        "owner": f"eq.{owner}", "training_date": f"eq.{datum}", "km": "gt.0", "activity_type": "eq.hardlopen", "select": "id", "limit": "1"})
    resp.raise_for_status()
    return bool(resp.json())


def bewaar(rij, garmin):
    rij["garmin"] = garmin
    resp = requests.patch(f"{SUPABASE_URL}/rest/v1/planned_trainings", headers=supabase_headers(), timeout=20,
                          params={"id": f"eq.{rij['id']}"}, json={"garmin": garmin})
    resp.raise_for_status()


def te_doen(rij):
    g = rij.get("garmin") or {}
    if g.get("oud"):
        return True
    if rij["workout"] is None:
        return False
    if not rij["workout"] and not g.get("ids"):
        return False  # rustdag die nooit op Garmin heeft gestaan
    return g.get("workout") != rij["workout"]


def ruim_op(client, ids):
    """Haalt eigen, vervangen trainingen weg. Geeft terug wat niet lukte."""
    over = []
    for item in ids:
        try:
            if item.get("plan"):
                client.unschedule_workout(item["plan"])
                item = {"id": item["id"]}
            client.delete_workout(item["id"])
        except Exception as e:
            if "404" not in str(e):
                over.append(item)
    return over


def nu():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def verwerk(client, rij):
    g = rij.get("garmin") or {}
    oud = list(g.get("oud") or [])
    if rij["workout"] is not None and g.get("workout") != rij["workout"]:
        loops = rij["workout"]
        trainingen = [maak_training(l, i + 1 if len(loops) > 1 else None) for i, l in enumerate(loops)]
        nieuw = []
        try:
            for t in trainingen:
                item = {"id": client.upload_running_workout(t)["workoutId"]}
                nieuw.append(item)
                antwoord = client.schedule_workout(item["id"], rij["training_date"])
                if isinstance(antwoord, dict) and antwoord.get("workoutScheduleId"):
                    item["plan"] = antwoord["workoutScheduleId"]
        except Exception:
            # Half gelukt: het nieuwe deel de volgende keer opruimen, het oude laten staan.
            bewaar(rij, {**g, "oud": oud + nieuw})
            raise
        oud += g.get("ids") or []
        # Eerst vastleggen, dan pas opruimen: zo raakt nooit een id kwijt.
        g = {"workout": loops, "ids": nieuw, "oud": oud, "at": nu()}
        bewaar(rij, g)
    if oud:
        over = ruim_op(client, oud)
        bewaar(rij, {**{k: v for k, v in g.items() if k not in ("oud", "fout")}, **({"oud": over} if over else {})})


def main():
    owner = os.environ["GARMIN_OWNER"]
    vandaag = datetime.now(ZoneInfo("Europe/Amsterdam")).date()
    rijen = [r for r in haal_rijen(owner, vandaag, vandaag + timedelta(days=DAGEN_VOORUIT)) if te_doen(r)]
    if any(r["training_date"] == vandaag.isoformat() for r in rijen) and al_gelopen(owner, vandaag):
        rijen = [r for r in rijen if r["training_date"] != vandaag.isoformat()]
    if not rijen:
        print("Garmin-kalender is al bij.")
        return

    mislukt = 0
    try:
        client = login(owner, os.environ["GARMIN_EMAIL"], os.environ["GARMIN_PASSWORD"], os.environ.get("GARMIN_MFA_CODE") or None)
    except (Exception, SystemExit) as e:
        for r in rijen:
            bewaar(r, {**(r.get("garmin") or {}), "fout": "inloggen", "at": nu()})
        print(f"Inloggen bij Garmin mislukt ({type(e).__name__}).")
        sys.exit(1)
    for r in rijen:
        try:
            verwerk(client, r)
            print(f"  {r['training_date']}: bijgewerkt.")
        except Exception as e:
            mislukt += 1
            print(f"  {r['training_date']}: mislukt ({type(e).__name__}).")
            bewaar(r, {**(r.get("garmin") or {}), "fout": "versturen", "at": nu()})
    if mislukt:
        sys.exit(1)


if __name__ == "__main__":
    main()
