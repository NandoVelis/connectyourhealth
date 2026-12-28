#!/usr/bin/env python3
"""Zet de geplande trainingen uit de app op de Garmin-kalender.

Bron is planned_trainings.workout (jsonb): een lijst met 0, 1 of 2 loopjes, elk
met "blokken". Een blok is {soort, km, keer, tempo, pauze}:
  soort  rustig | duur | marathon | drempel | interval | eigen | versnelling
  km     afstand per herhaling
  keer   aantal herhalingen (standaard 1)
  tempo  seconden per km (niet bij rustig en versnelling)
  pauze  rustige km tussen de herhalingen
  hs     bovengrens hartslag bij rustig (standaard 141; 124 = Z1)
null = nog geen stappen bekend (overslaan), [] = rustdag.

Elke stap eindigt op afstand, dus het horloge schakelt altijd zelf door.

planned_trainings.garmin onthoudt wat er is verstuurd: {workout, ids, oud, at,
fout}. Alleen dagen waarvan workout afwijkt worden (opnieuw) verstuurd, en er
wordt alleen ingelogd als er iets te doen is. Verwijderd worden uitsluitend
trainingen die dit script zelf heeft aangemaakt (ids/oud).

Herstel: elke avond (voor morgen) en ochtend (voor vandaag) wordt Garmins hersteltijd
gelezen. Is die op de dag zelf om 12:30 nog RUST_VANAF uur of meer, dan wordt het
rust; zakt hij voor die tijd, dan komt de training terug. planned_trainings.herstel
bewaart {uren, at, origineel}. {eigen: true} = zelf aangepast in de app, dan blijft
het script eraf. Wedstrijden (WEDSTRIJD) blijven altijd staan.

De repo is openbaar: geen inhoud van trainingen in de logs.
"""
import os
import sys
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

from create_garmin_workout import SUPABASE_URL, hr_step, login, pace_step, pace_to_speed, supabase_headers

DAGEN_VOORUIT = 7
MAX_STAPPEN = 50  # grens van Garmin per training
RUSTIG_HS = (90, 141)
RUST_VANAF = 48  # uren hersteltijd die er bij de start van de training nog over zijn
LOOPTIJD = time(12, 30)
WEDSTRIJD = ("Halve van Haren", "Marathon Groningen")
ZONE = ZoneInfo("Europe/Amsterdam")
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
        tot = round(getal(blok.get("hs") or RUSTIG_HS[1], 110, 170, "hartslag"))
        return hr_step(nr, *soort_stap, "distance", meters, RUSTIG_HS[0], tot, description=f"{naam}, hartslag tot {tot}")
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
        "select": "id,training_date,description,estimated_distance_km,workout,garmin,herstel", "order": "training_date"})
    resp.raise_for_status()
    return resp.json()


def al_gelopen(owner, datum):
    resp = requests.get(f"{SUPABASE_URL}/rest/v1/training", headers=supabase_headers(), timeout=20, params={
        "owner": f"eq.{owner}", "training_date": f"eq.{datum}", "km": "gt.0", "activity_type": "eq.hardlopen", "select": "id", "limit": "1"})
    resp.raise_for_status()
    return bool(resp.json())


def wijzig(rij, velden):
    rij.update(velden)
    resp = requests.patch(f"{SUPABASE_URL}/rest/v1/planned_trainings", headers=supabase_headers(), timeout=20,
                          params={"id": f"eq.{rij['id']}"}, json=velden)
    resp.raise_for_status()


def bewaar(rij, garmin):
    wijzig(rij, {"garmin": garmin})


def uren_over(metingen, moment):
    """Garmins hersteltijd die op dat moment nog over is, in uren. None = onbekend."""
    metingen = [m for m in metingen or [] if m.get("timestamp") and (m.get("recoveryTime") is not None or m.get("recoveryTimeChangePhrase"))]
    if not metingen:
        return None
    m = max(metingen, key=lambda x: x["timestamp"])
    if m.get("recoveryTimeChangePhrase") == "REACHED_ZERO":
        return 0  # Garmin laat dan de oude waarde staan
    gemeten = datetime.fromisoformat(m["timestamp"].split(".")[0].rstrip("Z")).replace(tzinfo=timezone.utc)
    return max(0, round(m["recoveryTime"] / 60 - (moment - gemeten).total_seconds() / 3600))


def pas_herstel_toe(rij, uren):
    herstel = rij.get("herstel") or {}
    if herstel.get("eigen") or rij["workout"] is None or uren is None:
        return
    origineel = herstel.get("origineel")
    nieuw = {"uren": uren, "at": nu()}
    if uren >= RUST_VANAF and rij["workout"] and not any(l.get("naam") in WEDSTRIJD for l in rij["workout"]):
        nieuw["origineel"] = {k: rij[k] for k in ("workout", "description", "estimated_distance_km")}
        wijzig(rij, {"workout": [], "description": "Rustdag", "estimated_distance_km": 0, "herstel": nieuw})
        print(f"  {rij['training_date']}: rust door hersteltijd.")
    elif uren < RUST_VANAF and origineel and not rij["workout"]:
        wijzig(rij, {**origineel, "herstel": nieuw})
        print(f"  {rij['training_date']}: training terug, hersteltijd is gezakt.")
    else:
        wijzig(rij, {"herstel": {**nieuw, **({"origineel": origineel} if origineel else {})}})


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
    klok = datetime.now(ZONE)
    vandaag = klok.date()
    alle = haal_rijen(owner, vandaag, vandaag + timedelta(days=DAGEN_VOORUIT))
    gelopen = al_gelopen(owner, vandaag)
    # Voor de start van vandaag telt vandaag, daarna morgen.
    dag = vandaag if klok.time() < LOOPTIJD and not gelopen else vandaag + timedelta(days=1)
    doel = next((r for r in alle if r["training_date"] == dag.isoformat() and r["workout"] is not None
                 and not (r.get("herstel") or {}).get("eigen")), None)

    def open_rijen():
        return [r for r in alle if te_doen(r) and not (gelopen and r["training_date"] == vandaag.isoformat())]

    if not doel and not open_rijen():
        print("Garmin-kalender is al bij.")
        return
    try:
        client = login(owner, os.environ["GARMIN_EMAIL"], os.environ["GARMIN_PASSWORD"], os.environ.get("GARMIN_MFA_CODE") or None)
    except (Exception, SystemExit) as e:
        for r in open_rijen():
            bewaar(r, {**(r.get("garmin") or {}), "fout": "inloggen", "at": nu()})
        print(f"Inloggen bij Garmin mislukt ({type(e).__name__}).")
        sys.exit(1)

    if doel:
        # Zonder hersteltijd blijft het plan staan; versturen gaat altijd door.
        try:
            metingen = client.get_training_readiness(vandaag.isoformat()) or client.get_training_readiness((vandaag - timedelta(days=1)).isoformat())
            uren = uren_over(metingen, datetime.combine(dag, LOOPTIJD, ZONE).astimezone(timezone.utc))
            print("Hersteltijd van Garmin gelezen." if uren is not None else "Garmin geeft geen hersteltijd.")
            pas_herstel_toe(doel, uren)
        except Exception as e:
            print(f"Hersteltijd niet verwerkt ({type(e).__name__}).")

    mislukt = 0
    for r in open_rijen():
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
