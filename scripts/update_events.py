import hashlib
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

sys.stdout.reconfigure(line_buffering=True)

DATA_FILE = Path("data/events.json")
SOURCES_FILE = Path("data/sources.txt")
MODEL_ID = "gemini-3.5-flash-lite"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9,sv;q=0.8",
}
MB_HEADERS = {
    "User-Agent": "FestivoltCalendar/1.0 (https://github.com)",
    "Accept": "application/json",
}

DEFAULT_SOURCES = [
    "single|https://klubbdod.se/events/",
    "single|https://blackplanet.se/",
    "single|https://monument031.com/",
    "single|https://slakthusen.se/slaktkyrkan/",
    "single|https://debaser.se/kalender",
    "single|https://pustervik.se/kalender/",
    "https://synth.nu/",
    "https://subkultfestivalen.se/",
    "single|https://www.urbanspree.com/program/concerts/",
    "single|https://www.magasin4.be/",
    "single|https://www.peek-a-boo-magazine.be/events",
    "single|https://dark-festivals.de/kalender/",
    "single|https://www.spontis.de/veranstaltungen/dunkeltanz/",
    "https://amodelofcontrol.com/events/",
    "https://infestuk.com/",
    "https://www.wave-gotik-treffen.de/english/",
    "https://amphi-festival.de/en/",
    "https://meraluna.de/",
    "https://darkmaltafestival.com/",
    "https://www.coldwaves.net/",
    "https://post-punk.com/feed/",
    "https://www.side-line.com/feed/",
    "https://www.synthpopfanatic.com/feed/",
]

PAID_MISSIONS = [
    {
        "id": "nordics_uk",
        "label": "Norden & Storbritannien/Irland",
        "query": (
            "Search for upcoming synth, synthpop, goth, post-punk, darkwave, EBM, "
            "and industrial concerts, club nights, and festivals in Sweden, Norway, "
            "Denmark, Finland, UK, and Ireland."
        ),
    },
    {
        "id": "dach_benelux",
        "label": "Tyskland, Österrike, Schweiz & Benelux",
        "query": (
            "Search for upcoming synth, goth, darkwave, EBM, industrial, and aggrotech "
            "concerts, club nights, and festivals in Germany, Austria, Switzerland, "
            "Netherlands, and Belgium."
        ),
    },
    {
        "id": "rest_of_europe",
        "label": "Övriga Europa",
        "query": (
            "Search for upcoming goth, darkwave, EBM, industrial, synthpop, and coldwave "
            "concerts, club nights, and festivals in France, Spain, Italy, Poland, "
            "Czechia, Greece, Portugal, and Eastern Europe."
        ),
    },
    {
        "id": "north_america",
        "label": "Nordamerika",
        "query": (
            "Search for upcoming goth, darkwave, EBM, industrial, synthpop, and post-punk "
            "concerts, club nights, and festivals in the USA, Canada, and Mexico."
        ),
    },
    {
        "id": "latam_apac",
        "label": "Sydamerika, Asien & Oceanien",
        "query": (
            "Search for upcoming goth, darkwave, EBM, industrial, and synthpop "
            "concerts, club nights, and festivals in Brazil, Argentina, Chile, "
            "Japan, South Korea, Australia, and New Zealand."
        ),
    },
]

TICKETMASTER_QUERIES: list[tuple[str, list[str], bool]] = [
    ("darkwave", ["darkwave"], False),
    ("ebm", ["ebm"], False),
    ("synthpop", ["synthpop"], False),
    ("coldwave", ["coldwave"], False),
    ("post-punk", ["post-punk"], False),
    ("goth", ["goth"], True),
    ("industrial", ["industrial"], True),
    ("VNV Nation", ["ebm", "futurepop", "synthpop"], False),
    ("She Past Away", ["darkwave", "post-punk"], False),
    ("Lebanon Hanover", ["darkwave", "coldwave", "post-punk"], False),
    ("Boy Harsher", ["darkwave", "ebm", "minimal wave"], False),
    ("Molchat Doma", ["post-punk", "darkwave", "synthpop"], False),
    ("Clan of Xymox", ["goth", "darkwave"], False),
    ("Gary Numan", ["synth", "industrial"], False),
    ("Combichrist", ["aggrotech", "industrial", "ebm"], False),
    ("Hocico", ["aggrotech", "ebm", "industrial"], False),
    ("KMFDM", ["industrial"], False),
    ("Aesthetic Perfection", ["ebm", "industrial", "aggrotech"], False),
    ("Twin Tribes", ["darkwave", "post-punk"], False),
    ("Apoptygma Berzerk", ["futurepop", "synthpop", "ebm"], False),
    ("Solar Fake", ["futurepop", "synthpop", "ebm"], False),
    ("Project Pitchfork", ["darkwave", "ebm", "industrial"], False),
    ("Nitzer Ebb", ["ebm", "industrial"], False),
    ("Suicide Commando", ["aggrotech", "ebm", "industrial"], False),
    ("Drab Majesty", ["darkwave", "post-punk"], False),
    ("The Sisters of Mercy", ["goth", "post-punk"], False),
    ("Die Krupps", ["ebm", "industrial"], False),
    ("Cold Cave", ["darkwave", "synthpop"], False),
    ("Ultra Sunn", ["ebm", "darkwave"], False),
    ("Rue Oberkampf", ["ebm", "darkwave", "synth"], False),
    ("Blutengel", ["goth", "darkwave", "synthpop"], False),
    ("De/Vision", ["synthpop"], False),
    ("Carpenter Brut", ["synthwave", "industrial"], False),
    ("Perturbator", ["synthwave", "industrial"], False),
    ("Peter Hook", ["post-punk"], False),
    ("The Mission", ["goth", "post-punk"], False),
    ("IAMX", ["darkwave", "synth", "industrial"], False),
    ("Eisbrecher", ["industrial"], False),
    ("Lord of the Lost", ["goth", "industrial"], False),
    ("Diary of Dreams", ["darkwave", "goth"], False),
    ("Deine Lakaien", ["darkwave", "goth"], False),
    ("She Wants Revenge", ["post-punk", "darkwave"], False),
    ("TRAITRS", ["post-punk", "darkwave"], False),
]

TM_EXCLUDED_SUBGENRES = {
    "country", "hip-hop/rap", "rap", "r&b", "jazz", "classical",
    "blues", "reggae", "folk", "latin", "bluegrass", "gospel",
}


class EventItem(BaseModel):
    date: str = Field(description="Start date in YYYY-MM-DD format")
    end_date: str | None = Field(default=None, description="End date YYYY-MM-DD for multi-day festivals, else null")
    name: str = Field(description="Official name of the festival, concert, or club night")
    event_type: Literal["klubb", "spelning", "festival"]
    genres: list[str] = Field(description="Lowercase genre tags, e.g. ['ebm', 'industrial', 'goth']")
    venue: str = Field(description="Name of the venue/club/festival ground")
    address: str = Field(description="Street address if known, otherwise 'Venue, City, Country'")
    city: str
    country: str = Field(description="Country name consistently, e.g. Sweden, Germany, UK, USA")
    official_url: str = Field(description="Official website or verified event page URL copied verbatim from data")
    ticket_url: str | None = Field(default=None, description="Separate ticket URL if explicitly in data, else null")


class EventBatch(BaseModel):
    events: list[EventItem]


def is_valid_url_format(url: str | None) -> bool:
    return bool(url and re.match(r"^https?://[^\s/$.?#].[^\s]*$", url.strip(), re.IGNORECASE))


def check_url_alive(url: str | None, cache: dict[str, bool]) -> bool:
    if not is_valid_url_format(url):
        return False
    clean = url.strip()
    if clean in cache:
        return cache[clean]
    try:
        resp = requests.head(clean, headers=HEADERS, timeout=(4, 5), allow_redirects=True)
        ok = resp.status_code < 400 or resp.status_code in (401, 403, 405, 429)
        if not ok:
            resp = requests.get(clean, headers=HEADERS, timeout=(4, 6), allow_redirects=True, stream=True)
            ok = resp.status_code < 400 or resp.status_code in (401, 403, 405, 429)
        cache[clean] = ok
        return ok
    except requests.RequestException:
        cache[clean] = False
        return False


def make_event_id(name: str, date_str: str, city: str) -> str:
    clean_name = re.sub(r"[^a-z0-9]", "", name.lower())[:40]
    clean_city = re.sub(r"[^a-z0-9]", "", city.lower())[:20]
    raw = f"{date_str}|{clean_name}|{clean_city}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def get_response_text(interaction) -> str:
    text = getattr(interaction, "output_text", None)
    if text:
        return text
    outputs = getattr(interaction, "outputs", None) or []
    if outputs and getattr(outputs[-1], "text", None):
        return outputs[-1].text
    raise ValueError("Tomt svar från Gemini API")


def is_paid_search_blocked_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    keywords = (
        "resource_exhausted",
        "429",
        "quota",
        "billing",
        "paid",
        "permission_denied",
        "403",
        "not enabled",
        "grounding",
    )
    return any(k in msg for k in keywords)


def load_existing() -> dict[str, dict]:
    if not DATA_FILE.exists():
        return {}
    try:
        data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        today = datetime.now(timezone.utc).date().isoformat()
        kept = {}
        for ev in data.get("events", []):
            last_day = ev.get("end_date") or ev.get("date", "")
            if last_day >= today and ev.get("id"):
                kept[ev["id"]] = ev
        return kept
    except Exception as exc:
        print(f"Varning vid läsning av befintlig fil: {exc}")
        return {}


def load_sources_list() -> list[dict]:
    if SOURCES_FILE.exists():
        raw_lines = SOURCES_FILE.read_text(encoding="utf-8").splitlines()
    else:
        raw_lines = DEFAULT_SOURCES

    parsed = []
    for raw in raw_lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        mode = "auto"
        url = line
        if "|" in line and line.split("|", 1)[0].strip().lower() in ("single", "rss", "ical", "html"):
            mode, url = line.split("|", 1)
            mode = mode.strip().lower()
            url = url.strip()
        if not is_valid_url_format(url):
            continue

        low = url.lower()
        if mode == "auto":
            if low.endswith(".ics") or "ical=1" in low or "format=ical" in low:
                kind = "ical"
            elif low.endswith(("/feed", "/feed/", ".rss", ".xml")) or "/rss" in low:
                kind = "rss"
            else:
                kind = "html"
        elif mode == "single":
            kind = "single_html"
        else:
            kind = mode

        parsed.append({"kind": kind, "url": url})
    return parsed


def upsert_event(
    events_by_id: dict[str, dict],
    *,
    date: str,
    end_date: str | None,
    name: str,
    event_type: str,
    genres: list[str],
    venue: str,
    address: str,
    city: str,
    country: str,
    official_url: str,
    ticket_url: str | None,
):
    ev_id = make_event_id(name, date, city)
    existing = events_by_id.get(ev_id, {})
    merged_genres = sorted({
        *(existing.get("genres") or []),
        *(g.strip().lower() for g in genres if g and g.strip()),
    }) or ["synth"]

    chosen_ticket = ticket_url or existing.get("ticket_url")
    chosen_official = official_url.strip()
    prev_official = existing.get("official_url", "")

    # Behåll en tidigare separat officiell länk om den nya råkar vara identisk med biljettlänken
    if prev_official and chosen_official == (chosen_ticket or "") and prev_official != (chosen_ticket or ""):
        chosen_official = prev_official

    events_by_id[ev_id] = {
        "id": ev_id,
        "date": date,
        "end_date": end_date if (end_date and end_date != date) else existing.get("end_date"),
        "name": name.strip(),
        "event_type": event_type,
        "genres": merged_genres,
        "venue": venue.strip() or existing.get("venue", ""),
        "address": address.strip() or existing.get("address", ""),
        "city": city.strip() or existing.get("city", ""),
        "country": country.strip() or existing.get("country", ""),
        "official_url": chosen_official,
        "ticket_url": chosen_ticket,
    }


def extract_tm_official_url(ev: dict, fallback_url: str) -> str:
    """Försök hitta artistens/festivalens officiella hemsida från Ticketmaster attractions."""
    attractions = (ev.get("_embedded") or {}).get("attractions") or []
    for attr in attractions:
        ext = attr.get("externalLinks") or {}
        for key in ("homepage", "facebook", "instagram"):
            links = ext.get(key) or []
            for entry in links:
                u = (entry.get("url") or "").strip()
                if is_valid_url_format(u):
                    return u
    return fallback_url


def fetch_mission_paid(client: genai.Client, mission: dict, today_str: str, horizon_str: str) -> list[EventItem]:
    prompt = (
        f"Today's date is {today_str}. {mission['query']}\n"
        f"Time window: between {today_str} and {horizon_str}.\n"
        "Rules:\n"
        "1. Only include real, confirmed upcoming events found via web search.\n"
        "2. Strictly match synth, synthpop, goth, darkwave, coldwave, minimal wave, "
        "post-punk, EBM, industrial, or aggrotech.\n"
        "3. Use 'klubb' for DJ/club nights, 'spelning' for concerts/gigs, and 'festival' for festivals.\n"
        "4. Include the exact street address if available (or 'Venue, City, Country'), and verified URLs.\n"
        "5. Return up to 20 high-confidence upcoming events."
    )

    interaction = client.interactions.create(
        model=MODEL_ID,
        input=prompt,
        tools=[{"type": "google_search"}, {"type": "url_context"}],
        response_format={
            "type": "text",
            "mime_type": "application/json",
            "schema": EventBatch.model_json_schema(),
        },
    )

    raw_json = get_response_text(interaction)
    batch = EventBatch.model_validate_json(raw_json)
    return batch.events


def fetch_ticketmaster_direct(
    events_by_id: dict[str, dict], today_str: str, horizon_str: str
) -> int:
    tm_key = os.environ.get("TICKETMASTER_API_KEY", "").strip()
    if not tm_key:
        print("\n[Ticketmaster] Ingen TICKETMASTER_API_KEY hittad, hoppar över.")
        return 0

    print(f"\n[Ticketmaster] Söker globalt via {len(TICKETMASTER_QUERIES)} genrer & band...")
    added = 0
    seen_tm_ids = set()

    for query, default_genres, strict_filter in TICKETMASTER_QUERIES:
        try:
            resp = requests.get(
                "https://app.ticketmaster.com/discovery/v2/events.json",
                params={
                    "apikey": tm_key,
                    "keyword": query,
                    "classificationName": "music",
                    "startDateTime": f"{today_str}T00:00:00Z",
                    "endDateTime": f"{horizon_str}T23:59:59Z",
                    "size": 50,
                    "sort": "date,asc",
                },
                timeout=(5, 10),
            )
            if resp.status_code == 429:
                time.sleep(2.0)
                continue
            if resp.status_code >= 400:
                print(f"  [Ticketmaster] '{query}' HTTP {resp.status_code}")
                continue

            raw_events = (resp.json().get("_embedded") or {}).get("events", [])
            for ev in raw_events:
                tm_id = ev.get("id")
                if not tm_id or tm_id in seen_tm_ids:
                    continue
                seen_tm_ids.add(tm_id)

                name = (ev.get("name") or "").strip()
                tm_url = (ev.get("url") or "").strip()
                dates = ev.get("dates") or {}
                start_date = ((dates.get("start") or {}).get("localDate") or "").strip()
                end_date = ((dates.get("end") or {}).get("localDate") or "").strip() or None

                if not name or not re.match(r"^\d{4}-\d{2}-\d{2}$", start_date):
                    continue
                if (end_date or start_date) < today_str:
                    continue
                if not is_valid_url_format(tm_url):
                    continue

                classifications = ev.get("classifications") or []
                tm_genres = set()
                bad_genre = False
                for c in classifications:
                    g_name = ((c.get("genre") or {}).get("name") or "").strip()
                    sg_name = ((c.get("subGenre") or {}).get("name") or "").strip()
                    for g in (g_name, sg_name):
                        gl = g.lower()
                        if gl in TM_EXCLUDED_SUBGENRES:
                            bad_genre = True
                        elif gl and gl not in ("undefined", "other", "music"):
                            tm_genres.add(gl)

                if bad_genre:
                    continue
                if strict_filter:
                    hay = f"{name} {' '.join(tm_genres)}".lower()
                    if query.lower() not in hay and not any(
                        s in hay for s in ("darkwave", "ebm", "synth", "post-punk", "gothic", "industrial")
                    ):
                        continue

                venues = (ev.get("_embedded") or {}).get("venues") or []
                v = venues[0] if venues else {}
                venue_name = (v.get("name") or "").strip()
                addr_line = ((v.get("address") or {}).get("line1") or "").strip()
                city = ((v.get("city") or {}).get("name") or "").strip()
                country = ((v.get("country") or {}).get("name") or "").strip()
                if country == "United States Of America":
                    country = "USA"
                elif country == "Great Britain":
                    country = "UK"

                if not city or not country:
                    continue

                address = ", ".join(filter(None, [addr_line, city, country])) or venue_name
                event_type = "festival" if "festival" in name.lower() else "spelning"
                genres = sorted(set(default_genres))
                official_url = extract_tm_official_url(ev, tm_url)

                upsert_event(
                    events_by_id,
                    date=start_date,
                    end_date=end_date,
                    name=name,
                    event_type=event_type,
                    genres=genres,
                    venue=venue_name or city,
                    address=address,
                    city=city,
                    country=country,
                    official_url=official_url,
                    ticket_url=tm_url,
                )
                added += 1

        except Exception as exc:
            print(f"  [Ticketmaster] Fel för '{query}': {exc}")

        time.sleep(0.28)

    print(f"  [Ticketmaster] Klart! Sparade {added} verifierade globala spelningar.")
    return added


def fetch_ical_source(url: str, today_str: str, url_cache: dict[str, bool]) -> str:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=(5, 12), allow_redirects=True)
        if resp.status_code >= 400:
            print(f"  [{url}] iCal HTTP {resp.status_code}")
            return ""
        url_cache[url] = True
        unfolded = re.sub(r"\r?\n[ \t]", "", resp.text)
        blocks = re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", unfolded, flags=re.DOTALL)
        lines = [f"ICAL_SOURCE: {url}"]
        kept = 0
        for block in blocks:
            def get_field(key: str) -> str:
                m = re.search(rf"^{key}(?:;[^:]*)?:(.*)$", block, flags=re.MULTILINE)
                return m.group(1).strip() if m else ""

            dt_raw = get_field("DTSTART")
            m_date = re.match(r"(\d{4})(\d{2})(\d{2})", dt_raw)
            if not m_date:
                continue
            date_iso = f"{m_date.group(1)}-{m_date.group(2)}-{m_date.group(3)}"
            if date_iso < today_str:
                continue

            summary = get_field("SUMMARY").replace("\\,", ",")
            location = get_field("LOCATION").replace("\\,", ",")
            ev_url = get_field("URL") or url
            desc = re.sub(r"\\n", " ", get_field("DESCRIPTION"))[:280]
            lines.append(f"- {date_iso} | {summary} | Place: {location} | URL: {ev_url} | {desc}")
            kept += 1
            if kept >= 45:
                break

        print(f"  [{url}] iCal OK ({kept} kommande event)")
        return "\n".join(lines) if kept else ""
    except Exception as exc:
        print(f"  [{url}] iCal-fel: {exc}")
        return ""


def fetch_html_source(url: str, url_cache: dict[str, bool], max_text_chars: int = 20000) -> str:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=(5, 12), allow_redirects=True)
        if resp.status_code >= 400:
            print(f"  [{url}] HTTP {resp.status_code}")
            return ""
        url_cache[url] = True
        soup = BeautifulSoup(resp.text[:600_000], "html.parser")

        json_ld_chunks = []
        for script in soup.find_all("script", type="application/ld+json"):
            content = (script.string or "").strip()
            if any(t in content for t in ("Event", "MusicEvent", "Festival", "startDate")):
                json_ld_chunks.append(content[:4000])

        event_links = []
        seen_links = set()
        for a in soup.find_all("a", href=True):
            href = urljoin(url, a["href"].strip())
            txt = a.get_text(" ", strip=True)
            if not txt or href in seen_links or not is_valid_url_format(href):
                continue
            low = (href + " " + txt).lower()
            if any(k in low for k in ("ticket", "biljett", "tickster", "billetto", "event", "festival", "2026", "2027")):
                seen_links.add(href)
                event_links.append(f"{txt[:55]} -> {href}")
                if len(event_links) >= 40:
                    break

        for tag in soup(["script", "style", "noscript", "svg"]):
            tag.decompose()
        visible_text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))[:max_text_chars]

        parts = [f"SOURCE_URL: {url}"]
        if json_ld_chunks:
            parts.append("JSON-LD: " + " | ".join(json_ld_chunks[:5]))
        if event_links:
            parts.append("LINKS: " + " | ".join(event_links))
        if visible_text:
            parts.append("TEXT: " + visible_text)
        print(f"  [{url}] OK ({len(visible_text)} tecken)")
        return "\n".join(parts)
    except Exception as exc:
        print(f"  [{url}] Fel: {exc}")
        return ""


def fetch_rss_with_articles(url: str, url_cache: dict[str, bool]) -> str:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=(5, 10), allow_redirects=True)
        if resp.status_code >= 400:
            print(f"  [{url}] RSS HTTP {resp.status_code}")
            return ""
        url_cache[url] = True
        root = ET.fromstring(resp.content)
        items = root.findall(".//item")[:20]

        lines = [f"RSS_SOURCE: {url}"]
        article_links_to_fetch = []
        for item in items:
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            raw_desc = item.findtext("description") or ""
            encoded = item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or ""
            desc = BeautifulSoup(encoded or raw_desc, "html.parser").get_text(" ", strip=True)
            low = f"{title} {desc}".lower()
            if any(kw in low for kw in ("tour", "festival", "dates", "lineup", "tickets", "concert", "2027")):
                lines.append(f"- {title} ({link}): {desc[:900]}")
                if link and is_valid_url_format(link) and len(article_links_to_fetch) < 4:
                    article_links_to_fetch.append((title, link))

        for title, art_url in article_links_to_fetch:
            art_text = fetch_html_source(art_url, url_cache, max_text_chars=3500)
            if art_text:
                lines.append(f"\nARTICLE ({title}):\n{art_text}")

        print(f"  [{url}] RSS OK ({len(article_links_to_fetch)} artiklar djup-lästa)")
        return "\n".join(lines) if len(lines) > 1 else ""
    except Exception as exc:
        print(f"  [{url}] RSS-fel: {exc}")
        return ""


def fetch_musicbrainz_context(today_str: str, horizon_str: str) -> str:
    query = (
        f'(tag:goth OR tag:ebm OR tag:industrial OR tag:darkwave OR tag:synthpop OR tag:"post-punk") '
        f"AND begin:[{today_str} TO {horizon_str}]"
    )
    try:
        resp = requests.get(
            "https://musicbrainz.org/ws/2/event/",
            params={"query": query, "limit": 80, "fmt": "json"},
            headers=MB_HEADERS,
            timeout=(5, 12),
        )
        if resp.status_code >= 400:
            print(f"  [MusicBrainz] HTTP {resp.status_code}")
            return ""
        events = resp.json().get("events", [])
        lines = ["MUSICBRAINZ EVENTS:"]
        for ev in events:
            ls = ev.get("life-span") or {}
            begin = ls.get("begin", "")
            end = ls.get("end", "")
            ev_id = ev.get("id", "")
            ev_type = ev.get("type", "")
            rels = ev.get("relations") or []
            place_info = []
            for rel in rels:
                if rel.get("place"):
                    p = rel["place"]
                    area_name = (p.get("area") or {}).get("name", "")
                    place_info.append(f"{p.get('name', '')}, {p.get('address', '')}, {area_name}")
            lines.append(
                f"- {ev.get('name')} | Type: {ev_type} | Date: {begin}..{end} | "
                f"Place: {'; '.join(place_info)} | URL: https://musicbrainz.org/event/{ev_id}"
            )
        print(f"  [MusicBrainz] OK ({len(events)} globala event)")
        return "\n".join(lines) if events else ""
    except Exception as exc:
        print(f"  [MusicBrainz] Fel: {exc}")
        return ""


def extract_events_with_gemini_free(
    client: genai.Client, label: str, raw_text: str, today_str: str, horizon_str: str
) -> list[EventItem]:
    if not raw_text.strip():
        return []

    prompt = (
        f"Today's date is {today_str}. Extract ALL confirmed upcoming events ({today_str} to {horizon_str}) "
        f"from '{label}' using ONLY the data below.\n"
        "Rules:\n"
        "1. STRICT genre filter: ONLY keep synth, synthpop, goth, darkwave, coldwave, minimal wave, "
        "post-punk, EBM, industrial, or aggrotech. Skip unrelated metal/rock/pop/quiz/jazz/comedy shows.\n"
        "2. NEVER invent or guess a URL. Set official_url to the organizer/event page URL from the data "
        "(or SOURCE_URL). Only set ticket_url if there is a separate ticket-buying link (Tickster, Billetto, Eventim, etc.); "
        "if both would be identical, set ticket_url to null.\n"
        "3. Use 'klubb' for DJ/club nights, 'spelning' for concerts/gigs, and 'festival' for festivals.\n"
        "4. If street address is missing, set address to 'Venue, City, Country'.\n"
        "5. Only include events with a clear future start date (YYYY-MM-DD). Extract up to 45 events if present.\n\n"
        f"DATA:\n{raw_text[:28000]}"
    )

    for attempt in range(2):
        try:
            response = client.models.generate_content(
                model=MODEL_ID,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=EventBatch,
                    thinking_config=types.ThinkingConfig(thinking_level="low"),
                ),
            )
            if getattr(response, "parsed", None):
                return response.parsed.events
            return EventBatch.model_validate_json(response.text).events
        except Exception as exc:
            if "429" in str(exc) and attempt == 0:
                print("  Rate limit (429), väntar 20s och försöker igen...")
                time.sleep(20)
                continue
            raise
    return []


def process_and_store(
    found_events: list[EventItem],
    events_by_id: dict[str, dict],
    today_str: str,
    url_cache: dict[str, bool],
    fallback_url: str | None = None,
) -> int:
    count = 0
    for item in found_events:
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", item.date):
            continue
        last_day = (
            item.end_date
            if (item.end_date and re.match(r"^\d{4}-\d{2}-\d{2}$", item.end_date))
            else item.date
        )
        if last_day < today_str:
            continue

        official_url = item.official_url.strip()
        if not check_url_alive(official_url, url_cache):
            if fallback_url and check_url_alive(fallback_url, url_cache):
                official_url = fallback_url
            else:
                print(f"  Hoppar över '{item.name}' (ogiltig länk: {item.official_url})")
                continue

        ticket_url = item.ticket_url.strip() if item.ticket_url else None
        if ticket_url and not check_url_alive(ticket_url, url_cache):
            ticket_url = None

        upsert_event(
            events_by_id,
            date=item.date,
            end_date=item.end_date,
            name=item.name,
            event_type=item.event_type,
            genres=item.genres,
            venue=item.venue,
            address=item.address,
            city=item.city,
            country=item.country,
            official_url=official_url,
            ticket_url=ticket_url,
        )
        count += 1
    return count


def main():
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY saknas i environment variables!")

    paid_client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=25_000,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )
    free_client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=90_000,
            retry_options=types.HttpRetryOptions(attempts=2, initial_delay=5.0, max_delay=15.0),
        ),
    )

    now = datetime.now(timezone.utc)
    today_str = now.date().isoformat()
    horizon_str = (now.date() + timedelta(days=365)).isoformat()
    scan_mode = os.environ.get("SCAN_MODE", "daily").strip().lower()

    events_by_id = load_existing()
    url_cache: dict[str, bool] = {}
    added_or_updated = 0
    paid_search_allowed = True

    print(f"[Start] Körläge: {scan_mode}")

    # 1. Ticketmaster globalt (gratis, snabbt)
    added_or_updated += fetch_ticketmaster_direct(events_by_id, today_str, horizon_str)

    # 2. Testa betald Google Search om Paid Tier är aktiverad
    print("\n[Läge] Testar betald Google Search...")
    missions_paid = (
        PAID_MISSIONS
        if scan_mode == "full_world"
        else [PAID_MISSIONS[now.timetuple().tm_yday % len(PAID_MISSIONS)]]
    )
    for mission in missions_paid:
        if not paid_search_allowed:
            break
        print(f"\nSöker (Paid): {mission['label']}...")
        try:
            found = fetch_mission_paid(paid_client, mission, today_str, horizon_str)
            print(f"  [Paid Google Search] Hittade {len(found)} förslag.")
            added_or_updated += process_and_store(found, events_by_id, today_str, url_cache)
        except Exception as exc:
            if is_paid_search_blocked_error(exc):
                paid_search_allowed = False
                print(
                    "  [Läge] Betald Google Search ej aktiverad (Free Tier). "
                    "Läser källor från data/sources.txt + MusicBrainz!"
                )
            else:
                print(f"  Fel vid Paid Search: {exc}")

    # 3. Gratisläge: läs källor från data/sources.txt + MusicBrainz
    if not paid_search_allowed:
        sources = load_sources_list()
        if scan_mode != "full_world" and len(sources) > 6:
            bucket = now.timetuple().tm_yday % 3
            sources = [s for idx, s in enumerate(sources) if idx % 3 == bucket]

        free_inputs: list[tuple[str, str, str | None]] = []
        grouped_html_chunks: list[str] = []

        print(f"\nHämtar {len(sources)} källor från {SOURCES_FILE}...")
        for src in sources:
            kind, url = src["kind"], src["url"]
            if kind == "single_html":
                txt = fetch_html_source(url, url_cache, max_text_chars=22000)
                if txt:
                    free_inputs.append((url, txt, url))
            elif kind == "ical":
                txt = fetch_ical_source(url, today_str, url_cache)
                if txt:
                    free_inputs.append((f"iCal {url}", txt, url))
            elif kind == "rss":
                txt = fetch_rss_with_articles(url, url_cache)
                if txt:
                    free_inputs.append((f"RSS {url}", txt, url))
            else:
                txt = fetch_html_source(url, url_cache, max_text_chars=5000)
                if txt:
                    grouped_html_chunks.append(txt)

        buf = ""
        part = 1
        for ch in grouped_html_chunks:
            if len(buf) + len(ch) > 20000 and buf:
                free_inputs.append((f"Festivaler & klubbsidor (del {part})", buf, None))
                buf = ch
                part += 1
            else:
                buf = f"{buf}\n\n---\n\n{ch}" if buf else ch
        if buf:
            free_inputs.append((f"Festivaler & klubbsidor (del {part})", buf, None))

        print("\nHämtar MusicBrainz...")
        mb_text = fetch_musicbrainz_context(today_str, horizon_str)
        if mb_text:
            free_inputs.append(("MusicBrainz Global", mb_text, None))

        for idx, (label, raw_text, fallback_url) in enumerate(free_inputs):
            print(f"\nAnalyserar '{label}' med Gemini Free Tier...")
            try:
                found = extract_events_with_gemini_free(free_client, label, raw_text, today_str, horizon_str)
                print(f"  Gemini plockade ut {len(found)} event.")
                added_or_updated += process_and_store(
                    found, events_by_id, today_str, url_cache, fallback_url=fallback_url
                )
            except Exception as exc:
                print(f"  Fel vid analys av '{label}': {exc}")

            if idx < len(free_inputs) - 1:
                time.sleep(5)

    sorted_events = sorted(events_by_id.values(), key=lambda e: (e["date"], e["country"], e["name"]))
    output = {
        "updated_at": now.isoformat(),
        "events": sorted_events,
    }

    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    DATA_FILE.write_text(json.dumps(output, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"\nKlart! Totalt {len(sorted_events)} kommande event sparade ({added_or_updated} bearbetade).")


if __name__ == "__main__":
    main()
