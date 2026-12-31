"""Laat de app 's nachts al samenvatten en vergelijken, zodat de tab Luisteren
's ochtends klaarstaat. Het werk zelf doet /api/luister-advies (daar staat ook de
Gemini-sleutel); dit script bepaalt alleen wat er nog moet gebeuren.

De gratis versie van Gemini staat 20 vragen per dag toe (nieuw om 09:00, 's zomers
ook) en heeft een limiet per minuut. Een samenvatting kost er 1 of 2; de
foto-herkenning bij Eten gebruikt dezelfde 20, vandaar het lage maximum. Bij een volle
limiet wacht het script een keer; blijft hij vol, dan gaat de rest de volgende
nacht verder. Is de dienst overbelast (503), dan probeert het script het na 5 minuten
opnieuw, hooguit 3 keer per nacht. De repo is openbaar: geen titels of namen in de logs.

Env: SUPABASE_SERVICE_ROLE_KEY, MAXIMUM (hoeveel samenvattingen hooguit, standaard 8).
"""
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

SUPABASE_URL = "https://mhvduufxeqyxgkkvwimx.supabase.co"
API = "https://connectyourhealth.vercel.app/api/luister-advies"
WACHT = 65           # seconden: daarna is de limiet per minuut weer vrij
WACHT_DRUK = 5 * 60  # seconden: pauze als de AI-dienst overbelast is
TIJD = 45 * 60       # na 45 minuten geen nieuwe samenvatting meer beginnen


_drukte = [3]        # zoveel pauzes om drukte zijn er deze nacht nog


class LimietVol(Exception):
    pass


def sleutel():
    return os.environ["SUPABASE_SERVICE_ROLE_KEY"]


def lees(pad):
    resp = requests.get(f"{SUPABASE_URL}/rest/v1/{pad}", timeout=30,
                        headers={"apikey": sleutel(), "Authorization": f"Bearer {sleutel()}"})
    if resp.status_code >= 300:
        sys.exit(f"Supabase gaf {resp.status_code}")
    return resp.json()


def vraag(body):
    """True als het lukte. Een volle limiet krijgt na een minuut nog een kans."""
    poging = 1
    while True:
        try:
            # Geen doorverwijzing volgen: de sleutel gaat alleen naar de eigen app.
            status = requests.post(API, json=body, timeout=320, allow_redirects=False,
                                   headers={"Authorization": f"Bearer {sleutel()}"}).status_code
        except requests.RequestException as e:
            print(f"{list(body)[0]}: geen antwoord ({type(e).__name__})")
            return False
        if status == 200:
            return True
        if status == 401:
            sys.exit("De app accepteert de sleutel niet")
        if status == 429 and poging == 1:
            poging = 2
            time.sleep(WACHT)
            continue
        if status == 429:
            raise LimietVol
        if status == 503 and _drukte[0]:
            _drukte[0] -= 1
            time.sleep(WACHT_DRUK)
            continue
        print(f"{list(body)[0]}: status {status}")
        return False


def main():
    begin = time.monotonic()
    maximum = int(os.environ.get("MAXIMUM") or 8)
    shows = lees("podcast_shows?select=name,soort,active")
    niet = {s["name"] for s in shows if s["soort"] != "hardlopen" or not s["active"]}
    anders = {s["name"] for s in shows if s["soort"] != "hardlopen" and s["active"]}
    overzicht = (lees("podcast_overzicht?select=bronnen,overlap") or [{}])[0]
    gelukt = mislukt = 0
    try:
        # Eerst Sport en Talkshows: dat is maar een vraag voor alles samen.
        grens = (datetime.now(timezone.utc) - timedelta(days=14)).strftime("%Y-%m-%dT%H:%M:%SZ")
        recent = [r["id"] for r in lees("podcast_episodes?verwijderd_at=is.null&done_at=is.null"
                                        f"&published_at=gte.{grens}&select=id,show&limit=500") if r["show"] in anders]
        had = set((overzicht.get("overlap") or {}).get("bronnen") or [])
        if len(recent) > 1 and set(recent) - had:
            print("Vergelijken van Sport en Talkshows:", "gelukt" if vraag({"overlap": True}) else "mislukt")

        open_ = [r["id"] for r in lees("podcast_episodes?summary=is.null&done_at=is.null&verwijderd_at=is.null"
                                       "&transcript_source=not.is.null&select=id,show&order=published_at.desc&limit=500")
                 if r["show"] not in niet]
        achter_elkaar = 0
        for id_ in open_[:maximum]:
            if achter_elkaar == 3 or time.monotonic() - begin > TIJD:
                break
            if vraag({"id": id_}):
                gelukt, achter_elkaar = gelukt + 1, 0
            else:
                mislukt, achter_elkaar = mislukt + 1, achter_elkaar + 1
        print(f"{gelukt} samengevat, {mislukt} mislukt, {len(open_) - gelukt} blijven over")

        klaar = {r["id"] for r in lees("podcast_episodes?summary=not.is.null&verwijderd_at=is.null&select=id&order=created_at.desc&limit=60")}
        if len(klaar) > 1 and klaar - set(overzicht.get("bronnen") or []):
            print("Overzicht van Hardlopen:", "gelukt" if vraag({"overzicht": True}) else "mislukt")
    except LimietVol:
        print(f"Limiet van de AI-dienst is vol na {gelukt} samenvattingen; de rest volgt de volgende nacht")
    if mislukt and not gelukt:
        sys.exit("Geen enkele samenvatting lukte")


if __name__ == "__main__":
    main()
