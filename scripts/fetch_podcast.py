"""Haalt nieuwe podcastafleveringen op uit openbare RSS-feeds en zet de tekst in
Supabase (tabel podcast_episodes). In de tab Luisteren maakt de app daar een
samenvatting en luisteradvies van.

Bewust niet via Spotify: het ontwikkelaarsbeleid daar verbiedt het om inhoud
door AI te laten verwerken, en transcripties zijn er niet op te vragen.

  python3 fetch_podcast.py zoek       nieuwe afleveringen van podcast_shows
                                      (active) klaarzetten; geeft de id's door
  python3 fetch_podcast.py tekst ID   tekst van één aflevering ophalen

Tekst komt uit de feed (<podcast:transcript>); ontbreekt die, dan wordt de audio
op de runner uitgeschreven met faster-whisper (gratis, geen sleutel nodig).
De repo is openbaar: titels, namen en teksten horen daarom niet in de logs.

Env: SUPABASE_SERVICE_ROLE_KEY, DAGEN (hoe ver terug, standaard 3), MAXIMUM (15).
"""
import html
import json
import os
import re
import sys
import tempfile
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import requests

SUPABASE_URL = "https://mhvduufxeqyxgkkvwimx.supabase.co"
ITUNES = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; podcast-reader/1.0)"}
VOORKEUR = ["vtt", "srt", "subrip", "json", "html", "plain"]


def haal(url, **kw):
    if not url.startswith("https://"):
        raise ValueError("Alleen https-adressen zijn toegestaan")
    resp = requests.get(url, headers=HEADERS, timeout=60, **kw)
    resp.raise_for_status()
    return resp


def klok(seconden):
    s = int(seconden)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def naar_seconden(tekst):
    """'1:25:10', '85:10' of '5110' -> seconden."""
    totaal = 0.0
    for deel in str(tekst).strip().replace(",", ".").split(":"):
        totaal = totaal * 60 + float(deel)
    return totaal


def schoon(tekst):
    tekst = re.sub(r"<(script|style)\b.*?</\1>", " ", tekst or "", flags=re.S | re.I)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", tekst))).strip()


def bundel(segmenten, blok=60):
    """[(start, tekst)] -> regels '[0:01:00] ...' van ongeveer een minuut."""
    regels, begin, delen = [], None, []
    for start, tekst in segmenten:
        if begin is None:
            begin = start
        elif start - begin >= blok:
            regels.append(f"[{klok(begin)}] {' '.join(delen)}")
            begin, delen = start, []
        if tekst and (not delen or delen[-1] != tekst):
            delen.append(tekst)
    if delen:
        regels.append(f"[{klok(begin)}] {' '.join(delen)}")
    return "\n".join(regels)


def lees_transcript(tekst, soort):
    if "json" in soort:
        segs = json.loads(tekst).get("segments", [])
        return bundel((float(s.get("startTime", 0)),
                       " ".join(filter(None, [f"{s['speaker']}:" if s.get("speaker") else "", schoon(s.get("body"))])))
                      for s in segs)
    if any(k in soort for k in ("vtt", "srt", "subrip")):
        segs = []
        for blok in re.split(r"\r?\n\s*\r?\n", tekst):
            m = re.search(r"([\d:.,]+)\s*-->[^\n]*\n(.*)", blok, re.S)
            if m:
                inhoud = re.sub(r"<v\s+([^>]+)>", r"\1: ", m.group(2))
                segs.append((naar_seconden(m.group(1)), schoon(inhoud)))
        return bundel(segs)
    return schoon(tekst)


def norm(t):
    t = unicodedata.normalize("NFKD", t or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", t).strip()


def db(methode, pad, **kw):
    sleutel = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    resp = requests.request(methode, f"{SUPABASE_URL}/rest/v1/{pad}", timeout=60, headers={
        "apikey": sleutel, "Authorization": f"Bearer {sleutel}", "Prefer": kw.pop("prefer", "return=representation")}, **kw)
    if resp.status_code >= 300:
        sys.exit(f"Supabase gaf {resp.status_code}: {resp.text[:300]}")
    return resp.json() if resp.text else []


def zoek_feed(naam, maker):
    """Feed opzoeken in de openbare podcastgids van Apple. Alleen een exacte naam
    telt; bij meerdere gelijke namen moet de maker ook kloppen."""
    resultaten = requests.get("https://itunes.apple.com/search", headers=HEADERS, timeout=30, params={
        "media": "podcast", "country": "NL", "limit": 25, "term": naam}).json().get("results", [])
    kern = lambda t: norm(re.sub(r"\b(the|de|podcast)\b", " ", t, flags=re.I))
    raak = [x for x in resultaten if x.get("feedUrl") and kern(x.get("collectionName", "")) == kern(naam)]
    if len(raak) > 1:
        woorden = set(norm(maker).split()) - {"and", "en", "network", "studio"}
        raak = [x for x in raak if woorden & set(norm(x.get("artistName")).split())]
    return raak[0]["feedUrl"].replace("http://", "https://", 1) if len(raak) == 1 else None


def rij_van(feed_url, show, item):
    audio, duur = item.find("enclosure"), item.findtext(ITUNES + "duration")
    audio_url = audio.get("url") if audio is not None else None
    titel = (item.findtext("title") or "").strip()
    try:
        seconden = round(naar_seconden(duur)) if duur else None
    except ValueError:
        seconden = None
    return {
        "feed_url": feed_url,
        "guid": (item.findtext("guid") or audio_url or titel).strip(),
        "show": show,
        "title": titel,
        "published_at": parsedate_to_datetime(item.findtext("pubDate")).isoformat(),
        "duration_seconds": seconden,
        "audio_url": audio_url,
        "description": schoon(item.findtext("description")),
    }


def zoek():
    dagen, maximum = int(os.environ.get("DAGEN") or 3), int(os.environ.get("MAXIMUM") or 15)
    grens = datetime.now(timezone.utc) - timedelta(days=dagen)
    shows, mislukt = db("GET", "podcast_shows?active=is.true&order=id"), []
    for show in shows:
        try:
            feed_url = show["feed_url"]
            if not feed_url:
                feed_url = zoek_feed(show["name"], show["maker"])
                if not feed_url:
                    mislukt.append(show["id"])
                    continue
                db("PATCH", f"podcast_shows?id=eq.{show['id']}", json={"feed_url": feed_url})
            rijen, kanaal = [], ET.fromstring(haal(feed_url).content)
            beeld = kanaal.find(f"./channel/{ITUNES}image")
            hoes = (beeld.get("href") if beeld is not None else None) or kanaal.findtext("./channel/image/url")
            if hoes and hoes.startswith("http") and hoes.replace("http://", "https://", 1) != show.get("image_url"):
                db("PATCH", f"podcast_shows?id=eq.{show['id']}", json={"image_url": hoes.replace("http://", "https://", 1)})
            for item in kanaal.findall("./channel/item"):
                datum = item.findtext("pubDate")
                if datum and parsedate_to_datetime(datum).astimezone(timezone.utc) >= grens:
                    rijen.append(rij_van(feed_url, show["name"], item))
            if rijen:
                db("POST", "podcast_episodes?on_conflict=feed_url,guid", json=rijen,
                   prefer="resolution=ignore-duplicates,return=minimal")
        except Exception as e:
            print(f"Podcast {show['id']} overgeslagen: {type(e).__name__}")
            mislukt.append(show["id"])
    # Ook wat eerder misging krijgt zo een nieuwe kans, tot een week terug.
    week = (datetime.now(timezone.utc) - timedelta(days=max(dagen, 7))).strftime("%Y-%m-%dT%H:%M:%SZ")
    open_ = db("GET", "podcast_episodes?transcript_source=is.null&summary=is.null&done_at=is.null&verwijderd_at=is.null&feed_url=neq.youtube"
                      f"&published_at=gte.{week}&select=id,show&order=published_at.desc&limit=300")
    # Sport en talkshows worden alleen op beschrijving vergeleken: die audio uitschrijven kost te veel rekentijd.
    overig = {s["name"] for s in db("GET", "podcast_shows?or=(soort.neq.hardlopen,active.is.false)&select=name")}
    ids = [r["id"] for r in open_ if r["show"] not in overig][:maximum]
    print(f"{len(shows)} podcasts bekeken, {len(ids)} afleveringen te doen, zonder feed of mislukt: {mislukt}")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"ids={json.dumps(ids)}\n")


def zoek_een(show_id, nummer):
    """Zet een oudere aflevering klaar: het nummer uit de titel, bij een gevolgde podcast."""
    show = db("GET", f"podcast_shows?id=eq.{int(show_id)}")[0]
    los = re.compile(rf"(?<!\d){int(nummer)}(?!\d)")
    met_hekje = re.compile(rf"#\s?{int(nummer)}(?!\d)")
    items = [i for i in ET.fromstring(haal(show["feed_url"]).content).findall("./channel/item") if i.findtext("pubDate")]
    gevonden = [i for i in items if met_hekje.search(i.findtext("title") or "")] or [i for i in items if los.search(i.findtext("title") or "")]
    if len(gevonden) != 1:
        sys.exit(f"{len(gevonden)} afleveringen met dit nummer gevonden, verwacht 1")
    rij = rij_van(show["feed_url"], show["name"], gevonden[0])
    db("POST", "podcast_episodes?on_conflict=feed_url,guid", json=[rij], prefer="resolution=ignore-duplicates,return=minimal")
    opgeslagen = db("GET", "podcast_episodes", params={"feed_url": f"eq.{rij['feed_url']}", "guid": f"eq.{rij['guid']}",
                                                       "select": "id,transcript_source"})[0]
    db("PATCH", f"podcast_episodes?id=eq.{int(opgeslagen['id'])}", json={"verwijderd_at": None})  # bewust opgevraagd: weer tonen
    ids = [] if opgeslagen["transcript_source"] else [opgeslagen["id"]]
    print(f"Aflevering gevonden (id {opgeslagen['id']}), {'tekst wordt opgehaald' if ids else 'tekst was er al'}")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"ids={json.dumps(ids)}\n")


def transcript_uit_feed(item):
    tags = [e for e in item.iter() if e.tag.endswith("}transcript") and e.get("url")]
    rang = lambda e: next((n for n, k in enumerate(VOORKEUR) if k in (e.get("type") or "")), 99)
    for tag in sorted(tags, key=rang):
        try:
            tekst = lees_transcript(haal(tag.get("url")).content.decode("utf-8", "replace"), tag.get("type") or "")
        except Exception as e:
            print(f"Transcriptie uit feed niet leesbaar ({tag.get('type')}): {type(e).__name__}")
            continue
        if len(tekst) > 1000:
            return tekst, f"feed ({tag.get('type')})"
    return None, None


def schrijf_uit(audio_url):
    from faster_whisper import BatchedInferencePipeline, WhisperModel
    with tempfile.NamedTemporaryFile(suffix=".mp3") as f:
        for stuk in haal(audio_url.replace("http://", "https://", 1), stream=True).iter_content(1 << 20):
            f.write(stuk)
        f.flush()
        model = BatchedInferencePipeline(WhisperModel("small", device="cpu", compute_type="int8"))
        segs, info = model.transcribe(f.name, batch_size=8)
        return bundel((s.start, s.text.strip()) for s in segs), f"audio, whisper small ({info.language})"


def tekst(id_):
    rij = db("GET", f"podcast_episodes?id=eq.{int(id_)}&select=feed_url,guid,audio_url")[0]
    inhoud = bron = None
    for item in ET.fromstring(haal(rij["feed_url"]).content).findall("./channel/item"):
        if (item.findtext("guid") or "").strip() == rij["guid"]:
            inhoud, bron = transcript_uit_feed(item)
            break
    if not inhoud and rij["audio_url"]:
        print("Geen transcriptie in de feed, audio wordt uitgeschreven")
        inhoud, bron = schrijf_uit(rij["audio_url"])
    if not inhoud:
        sys.exit("Geen transcriptie en geen audio beschikbaar")
    db("PATCH", f"podcast_episodes?id=eq.{int(id_)}", json={"transcript": inhoud, "transcript_source": bron}, prefer="return=minimal")
    print(f"Opgeslagen: {len(inhoud.split())} woorden, bron: {bron}")


if __name__ == "__main__":
    if sys.argv[1:] == ["zoek"]:
        if os.environ.get("NUMMER"):
            zoek_een(os.environ.get("PODCAST") or 0, os.environ["NUMMER"])
        else:
            zoek()
    elif len(sys.argv) == 3 and sys.argv[1] == "tekst":
        tekst(sys.argv[2])
    else:
        sys.exit(__doc__)
