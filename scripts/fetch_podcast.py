"""Haalt één podcastaflevering op uit een openbare RSS-feed en zet de tekst in
Supabase (tabel podcast_episodes), zodat er een samenvatting en luisteradvies
van gemaakt kan worden.

Bewust niet via Spotify: het ontwikkelaarsbeleid daar verbiedt het om inhoud
door AI te laten verwerken, en transcripties staan niet in de API.

Volgorde: transcriptie uit de feed (<podcast:transcript>); ontbreekt die, dan
wordt de audio op de runner zelf uitgeschreven met faster-whisper (gratis, geen
sleutel nodig). De repo is openbaar, dus de tekst zelf komt nooit in de logs.

Env: PODCAST_FEED, PODCAST_TITEL (deel van de titel; leeg = nieuwste),
SUPABASE_SERVICE_ROLE_KEY.
"""
import html
import json
import os
import re
import sys
import tempfile
import xml.etree.ElementTree as ET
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


def kies_aflevering(feed, zoek):
    items = ET.fromstring(feed).findall("./channel/item")
    if not zoek:
        return items[0] if items else None
    norm = lambda t: re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()
    return next((i for i in items if norm(zoek) in norm(i.findtext("title"))), None)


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
        for stuk in haal(audio_url, stream=True).iter_content(1 << 20):
            f.write(stuk)
        f.flush()
        model = BatchedInferencePipeline(WhisperModel("small", device="cpu", compute_type="int8"))
        segs, info = model.transcribe(f.name, batch_size=8)
        return bundel((s.start, s.text.strip()) for s in segs), f"audio, whisper small ({info.language})"


def main():
    feed_url, zoek = os.environ["PODCAST_FEED"].strip(), os.environ.get("PODCAST_TITEL", "").strip()
    sleutel = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    feed = haal(feed_url).content
    item = kies_aflevering(feed, zoek)
    if item is None:
        titels = [i.findtext("title") for i in ET.fromstring(feed).findall("./channel/item")[:5]]
        sys.exit(f"Geen aflevering gevonden met {zoek!r}. Nieuwste: {titels}")
    titel = item.findtext("title").strip()
    print(f"Gevonden: {titel}")

    audio = item.find("enclosure")
    audio_url = audio.get("url") if audio is not None else None
    tekst, bron = transcript_uit_feed(item)
    if not tekst and audio_url:
        print("Geen transcriptie in de feed, audio wordt uitgeschreven")
        tekst, bron = schrijf_uit(audio_url)
    if not tekst:
        sys.exit("Geen transcriptie en geen audio beschikbaar")

    duur = item.findtext(ITUNES + "duration")
    datum = item.findtext("pubDate")
    rij = {
        "feed_url": feed_url,
        "guid": (item.findtext("guid") or audio_url or titel).strip(),
        "show": (ET.fromstring(feed).findtext("./channel/title") or "").strip(),
        "title": titel,
        "published_at": parsedate_to_datetime(datum).isoformat() if datum else None,
        "duration_seconds": round(naar_seconden(duur)) if duur else None,
        "audio_url": audio_url,
        "description": schoon(item.findtext("description")),
        "transcript": tekst,
        "transcript_source": bron,
    }
    resp = requests.post(
        f"{SUPABASE_URL}/rest/v1/podcast_episodes?on_conflict=feed_url,guid",
        headers={"apikey": sleutel, "Authorization": f"Bearer {sleutel}",
                 "Prefer": "resolution=merge-duplicates,return=minimal"},
        json=rij, timeout=60)
    if resp.status_code >= 300:
        sys.exit(f"Opslaan mislukt ({resp.status_code}): {resp.text[:300]}")
    print(f"Opgeslagen: {len(tekst.split())} woorden, bron: {bron}")


if __name__ == "__main__":
    main()
