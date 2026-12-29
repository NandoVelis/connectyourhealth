#!/usr/bin/env python3
"""Haalt per run de tijd en hartslag per kilometer op uit Garmin Connect.

Voor de pagina Voortgang in de app (hartslag per km, marathontempo). De Personal API (sync_garmin.py) geeft
geen verloop binnen een run; de gewone Garmin-login van plan_naar_garmin.py wel.

Resultaat: training_kilometers.kms = [{"s": seconden, "hs": hartslag}, ...], een
regel per hele kilometer vanaf de start. Alleen runs die er nog niet in staan
worden opgehaald, en zonder nieuwe runs wordt er niet ingelogd.

De repo is openbaar: geen inhoud van trainingen in de logs.
"""
import os
import sys
import time
from datetime import date, timedelta

import requests

from create_garmin_workout import SUPABASE_URL, login, supabase_headers

DAGEN_TERUG = 182
PER_KEER = 40       # rest volgt bij de volgende keer, spaart de Garmin-login
MIN_KM = 5


def haal(tabel, params):
    resp = requests.get(f"{SUPABASE_URL}/rest/v1/{tabel}", headers=supabase_headers(), params=params, timeout=20)
    resp.raise_for_status()
    return resp.json()


def nieuwe_runs(owner):
    vanaf = (date.today() - timedelta(days=DAGEN_TERUG)).isoformat()
    runs = haal("training", {
        "owner": f"eq.{owner}", "activity_type": "eq.hardlopen", "training_date": f"gte.{vanaf}", "km": f"gte.{MIN_KM}",
        "select": "training_date,km,activity_name,id:raw->>activityId", "order": "training_date.desc"})
    klaar = {r["activity_id"] for r in haal("training_kilometers", {"owner": f"eq.{owner}", "select": "activity_id"})}
    return [r for r in runs if r["id"] and r["id"] not in klaar]


def per_kilometer(details, km_totaal, loopband=False):
    """Tijd en gemiddelde hartslag per hele km, uit de meetpunten van Garmin."""
    plek = {d["key"]: d["metricsIndex"] for d in details.get("metricDescriptors") or []}
    afstand, hartslag = plek["sumDistance"], plek["directHeartRate"]
    tijd = plek["sumDuration"] if "sumDuration" in plek else plek["sumElapsedDuration"]
    punten = []
    for m in details.get("activityDetailMetrics") or []:
        x = m["metrics"]
        if x[afstand] is None or x[tijd] is None:
            continue
        if punten and (x[afstand] < punten[-1][0] or x[tijd] < punten[-1][1]):
            continue
        punten.append((float(x[afstand]), float(x[tijd]), x[hartslag]))
    # Loopband: de afstand is achteraf aangepast, de meetpunten niet. Dan meeschalen.
    if loopband and punten and punten[-1][0] > 0 and 0.6 <= km_totaal * 1000 / punten[-1][0] <= 1.6:
        schaal = km_totaal * 1000 / punten[-1][0]
        punten = [(m * schaal, t, hs) for m, t, hs in punten]
        punten[-1] = (km_totaal * 1000, *punten[-1][1:])  # geen afronding vlak voor de laatste km
    # Eenheden bewaken: de meters moeten bij de afstand van de run passen.
    if len(punten) < 10 or abs(punten[-1][0] / 1000 - km_totaal) > max(0.3, km_totaal * 0.05):
        raise ValueError("meetpunten passen niet bij de run")

    kms, grens, begin, som, gewicht = [], 1000.0, 0.0, 0.0, 0.0
    vorige = (0.0, 0.0, punten[0][2])
    for p in punten:
        # Een stap kan een kilometergrens passeren: dan verdelen over beide km's.
        while p[0] >= grens and p[0] > vorige[0]:
            t = vorige[1] + (p[1] - vorige[1]) * (grens - vorige[0]) / (p[0] - vorige[0])
            if p[2]:
                som += p[2] * (t - vorige[1])
                gewicht += t - vorige[1]
            kms.append({"s": round(t - begin, 1), "hs": round(som / gewicht, 1) if gewicht else None})
            vorige, begin, som, gewicht, grens = (grens, t, p[2]), t, 0.0, 0.0, grens + 1000
        if p[2]:
            som += p[2] * (p[1] - vorige[1])
            gewicht += p[1] - vorige[1]
        vorige = p
    return kms


def main():
    owner = os.environ["GARMIN_OWNER"]
    runs = nieuwe_runs(owner)
    if not runs:
        print("Kilometers zijn al bij.")
        return
    client = login(owner, os.environ["GARMIN_EMAIL"], os.environ["GARMIN_PASSWORD"], os.environ.get("GARMIN_MFA_CODE") or None)
    gelukt = mislukt = 0
    for r in runs[:PER_KEER]:
        try:
            loopband = "loopband" in (r["activity_name"] or "").lower()
            details = client.get_activity_details(r["id"], maxchart=4000, maxpoly=0)
            try:
                kms = per_kilometer(details, float(r["km"]), loopband)
            except (ValueError, KeyError):
                kms = []  # onbruikbaar en dat blijft zo: niet elke keer opnieuw inloggen en proberen
            resp = requests.post(f"{SUPABASE_URL}/rest/v1/training_kilometers", timeout=20,
                                 headers={**supabase_headers(), "Prefer": "resolution=merge-duplicates"},
                                 json={"owner": owner, "activity_id": r["id"], "training_date": r["training_date"], "kms": kms, "loopband": loopband})
            resp.raise_for_status()
            gelukt += 1
        except Exception as e:
            mislukt += 1
            print(f"  Run overgeslagen ({type(e).__name__}).")
        time.sleep(1)
    print(f"{gelukt} runs opgehaald, {mislukt} overgeslagen, {max(0, len(runs) - PER_KEER)} voor de volgende keer.")
    if mislukt and not gelukt:
        sys.exit(1)


if __name__ == "__main__":
    main()
