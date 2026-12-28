import concurrent.futures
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
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

sys.stdout.reconfigure(line_buffering=True)

DATA_DIR = Path("data")
DATA_FILE = DATA_DIR / "events.json"
SOURCES_FILE = DATA_DIR / "sources.txt"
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

SKIP_DOMAINS = (
    "facebook.com", "fb.com", "instagram.com", "youtube.com", "youtu.be",
    "tiktok.com", "spotify.com", "twitter.com", "x.com", "reddit.com",
    "wikipedia.org", "google.com/maps", "maps.app.goo.gl",
    "songkick.com", "bandsintown.com", "residentadvisor.net", "ra.co",
    "allevents.in", "shazam.com", "evensi.com", "stayhappening.com",
    "happeningnext.com", "seatgeek.com", "stubhub.com", "viagogo.com",
    "jambase.com", "allgigs.co.uk",
)

SCENE_PREFILTER_KEYWORDS = (
    "synth", "synthpop", "synthwave", "darksynth", "goth", "gothic",
    "darkwave", "coldwave", "minimal wave", "ebm", "industrial",
    "aggrotech", "futurepop", "post-punk", "postpunk", "deathrock",
    "new beat", "electro-industrial", "neofolk",
)

DEFAULT_SOURCES = [
    "https://klubbdod.se/events/",
    "https://blackplanet.se/",
    "https://monument031.com/",
    "https://slakthusen.se/slaktkyrkan/",
    "single|https://debaser.se/kalender",
    "single|https://pustervik.se/kalender/",
    "https://synth.nu/",
    "https://subkultfestivalen.se/",
    "single|https://nocturna.events/events",
    "single|https://loveofgothic.com/events/",
    "single|https://www.gothcalendar.co.uk/",
    "single|https://www.gothboy.de/",
    "single|https://dark-festivals.de/kalender/",
    "https://amodelofcontrol.com/events/",
    "https://www.wave-gotik-treffen.de/english/",
    "https://amphi-festival.de/en/",
    "https://meraluna.de/",
    "https://post-punk.com/feed/",
    "https://www.side-line.com/feed/",
]

PAID_MISSIONS = [
    {
        "id": "nordics_uk",
        "label": "Norden & Storbritannien/Irland",
        "query": (
            "Search for upcoming synth, synthpop, goth, post-punk, darkwave, EBM, "
            "and industrial concerts, DJ club nights, and festivals in Sweden, Norway, "
            "Denmark, Finland, UK, and Ireland."
        ),
    },
    {
        "id": "dach_benelux",
        "label": "Tyskland, Österrike, Schweiz & Benelux",
        "query": (
            "Search for upcoming synth, goth, darkwave, EBM, industrial, and aggrotech "
            "concerts, DJ club nights, and festivals in Germany, Austria, Switzerland, "
            "Netherlands, and Belgium."
        ),
    },
    {
        "id": "rest_of_europe",
        "label": "Övriga Europa",
        "query": (
            "Search for upcoming goth, darkwave, EBM, industrial, synthpop, and coldwave "
            "concerts, DJ club nights, and festivals in France, Spain, Italy, Poland, "
            "Czechia, Greece, Portugal, and Eastern Europe."
        ),
    },
    {
        "id": "north_america",
        "label": "Nordamerika",
        "query": (
            "Search for upcoming goth, darkwave, EBM, industrial, synthpop, and post-punk "
            "concerts, DJ club nights, and festivals in the USA, Canada, and Mexico."
        ),
    },
    {
        "id": "latam_apac",
        "label": "Sydamerika, Asien & Oceanien",
        "query": (
            "Search for upcoming goth, darkwave, EBM, industrial, and synthpop "
            "concerts, DJ club nights, and festivals in Brazil, Argentina, Chile, "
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
    "pop", "comedy", "theatre", "theater", "sports", "metalcore",
    "death metal", "thrash metal", "hard rock", "classic rock", "indie pop",
    "indie rock", "alt rock", "alternative rock", "math rock", "emo",
    "pop punk", "post-hardcore", "nu metal", "progressive metal",
    "americana", "singer-songwriter", "christian", "world", "children's music",
}

TM_GENRE_KEYWORDS = {"darkwave", "ebm", "synthpop", "coldwave", "post-punk", "goth", "industrial"}

TM_JUNK_TITLE_RE = re.compile(
    r"\b(parking|vip\s+(upgrade|package|club|lounge|access|experience)|fast\s+lane|"
    r"lounge\s+access|club\s+access|coat\s+check|meal\s+package|dining\s+package|"
    r"tribute|candlelight|orchestra|symphony|soundcheck\s+experience|early\s+entry)\b",
    re.IGNORECASE,
)

NON_CALENDAR_OFFICIAL_DOMAINS = (
    "facebook.com", "fb.com", "fb.me", "instagram.com", "twitter.com", "x.com",
    "ticketmaster.", "ticketweb.", "universe.com", "eventim.", "seetickets.",
    "bandsintown.com", "songkick.com", "side-line.com", "youtube.com", "youtu.be",
    "tiktok.com", "spotify.com", "discogs.com", "wikipedia.org",
    "allevents.in", "shazam.com", "evensi.com", "stayhappening.com",
    "happeningnext.com", "seatgeek.com", "stubhub.com", "viagogo.com",
    "jambase.com", "allgigs.co.uk",
)


def is_readable_official_url(url: str | None) -> bool:
    if not is_valid_url_format(url):
        return False
    low = (url or "").strip().lower()
    host = urlparse(low).netloc.replace("www.", "")
    return not any(d in host or d in low for d in NON_CALENDAR_OFFICIAL_DOMAINS)


class EventItem(BaseModel):
    date: str = Field(description="Start date in YYYY-MM-DD format")
    end_date: str | None = Field(default=None, description="End date YYYY-MM-DD for multi-day festivals, else null")
    name: str = Field(description="Official name of the festival, concert, or DJ club night")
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


def is_skip_domain(url: str) -> bool:
    low = url.lower()
    host = urlparse(low).netloc
    return any(d in host or d in low for d in SKIP_DOMAINS)


def normalize_url_key(url: str) -> str:
    return url.strip().rstrip("/").lower().replace("http://", "https://")


def check_url_alive(url: str | None, cache: dict[str, bool]) -> bool:
    if not is_valid_url_format(url):
        return False
    clean = url.strip()
    if clean in cache:
        return cache[clean]
    try:
        resp = requests.head(clean, headers=HEADERS, timeout=(3, 4), allow_redirects=True)
        ok = resp.status_code < 400 or resp.status_code in (401, 403, 405, 429)
        if not ok:
            resp = requests.get(clean, headers=HEADERS, timeout=(3, 5), allow_redirects=True, stream=True)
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
        "resource_exhausted", "429", "quota", "billing", "paid",
        "permission_denied", "403", "not enabled", "grounding",
    )
    return any(k in msg for k in keywords)


def load_existing(fallback_now_iso: str) -> dict[str, dict]:
    if not DATA_FILE.exists():
        return {}
    try:
        data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        today = datetime.now(timezone.utc).date().isoformat()
        kept = {}
        for ev in data.get("events", []):
            last_day = ev.get("end_date") or ev.get("date", "")
            if last_day >= today and ev.get("id"):
                if not is_readable_official_url(ev.get("official_url")):
                    continue
                if TM_JUNK_TITLE_RE.search(str(ev.get("name") or "")):
                    continue
                if not ev.get("added_at"):
                    ev["added_at"] = fallback_now_iso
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


def load_extra_json_data(seen_url_keys: set[str]) -> tuple[list[dict], list[str]]:
    extra_sources: list[dict] = []
    artist_names: list[str] = []
    seen_artists = {q[0].lower() for q in TICKETMASTER_QUERIES}

    if not DATA_DIR.exists():
        return extra_sources, artist_names

    json_files = sorted(p for p in DATA_DIR.glob("*.json") if p.name != "events.json")
    for path in json_files:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"[Extra JSON] Kunde inte läsa {path.name}: {exc}")
            continue

        fname = path.name.lower()
        is_venue_mixed = "venue" in fname
        is_artist_file = "artist" in fname
        is_club_file = "club" in fname
        is_festival_file = "festival" in fname
        is_discovered_file = "discovered" in fname

        items: list[dict] = []
        if isinstance(payload, list):
            items = [x for x in payload if isinstance(x, dict)]
        elif isinstance(payload, dict):
            for val in payload.values():
                if isinstance(val, list):
                    items.extend(x for x in val if isinstance(x, dict))

        added_from_file = 0
        for item in items:
            name = (item.get("name") or item.get("artist") or item.get("band") or item.get("title") or "").strip()
            stype = (item.get("source_type") or "").strip().lower()

            if (is_artist_file or stype == "band") and len(name) >= 3 and name.lower() not in seen_artists:
                seen_artists.add(name.lower())
                artist_names.append(name)

            raw_url = None
            for key in ("tour_url", "url", "website", "official_url", "rss", "feed", "feed_url", "link"):
                val = item.get(key)
                if isinstance(val, str) and val.strip():
                    raw_url = val.strip()
                    break

            if not raw_url or raw_url.lower() in ("unknown", "none", "null"):
                continue
            if not is_valid_url_format(raw_url) or is_skip_domain(raw_url):
                continue

            ukey = normalize_url_key(raw_url)
            if ukey in seen_url_keys:
                continue
            seen_url_keys.add(ukey)

            city = (item.get("city") or "").strip()
            country = (item.get("country") or "").strip()
            if not city and isinstance(item.get("_asked_for"), str) and ":" in item["_asked_for"]:
                parts = item["_asked_for"].split(":")
                if len(parts) >= 3:
                    city = parts[1].strip()
                    country = parts[2].strip()

            hint_type = (
                "festival" if (is_festival_file or stype == "festival")
                else ("klubb" if (is_club_file or stype == "klubb") else "")
            )
            extra_sources.append({
                "source_file": path.name,
                "url": raw_url,
                "name": name,
                "city": city,
                "country": country,
                "hint_type": hint_type,
                "requires_scene_prefilter": is_venue_mixed and not is_discovered_file,
            })
            added_from_file += 1

        print(f"[Extra JSON] {path.name}: {added_from_file} användbara webbadresser")

    return extra_sources, artist_names


def upsert_event(
    events_by_id: dict[str, dict],
    *,
    added_at: str,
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

    if prev_official and chosen_official == (chosen_ticket or "") and prev_official != (chosen_ticket or ""):
        chosen_official = prev_official

    events_by_id[ev_id] = {
        "id": ev_id,
        "added_at": existing.get("added_at") or added_at,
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
    attractions = (ev.get("_embedded") or {}).get("attractions") or []
    for attr in attractions:
        ext = attr.get("externalLinks") or {}
        for entry in ext.get("homepage") or []:
            u = (entry.get("url") or "").strip()
            if is_readable_official_url(u):
                return u
    venues = (ev.get("_embedded") or {}).get("venues") or []
    for v in venues:
        u = (v.get("url") or "").strip()
        if is_readable_official_url(u):
            return u
    return fallback_url if is_readable_official_url(fallback_url) else ""


def fetch_mission_paid(client: genai.Client, mission: dict, today_str: str, horizon_str: str) -> list[EventItem]:
    prompt = (
        f"Today's date is {today_str}. {mission['query']}\n"
        f"Time window: between {today_str} and {horizon_str}.\n"
        "Rules:\n"
        "1. Only include real, confirmed upcoming events found via web search.\n"
        "2. Strictly match synth, synthpop, goth, darkwave, coldwave, minimal wave, "
        "post-punk, EBM, industrial, or aggrotech. Exclude mainstream pop, indie pop/rock, alt-rock, math rock, classic rock, tribute bands, and parking/VIP add-ons.\n"
        "3. Use 'klubb' for DJ/club nights (even without live bands!), 'spelning' for gigs, 'festival' for festivals.\n"
        "4. Include the exact street address if available (or 'Venue, City, Country'), and prefer the club's, venue's, festival's, or band's own website as official_url (NEVER Facebook, Instagram, Ticketmaster, Ticketweb, Bandsintown, Songkick, AllEvents.in, Shazam, Evensi, or news articles).\n"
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
    events_by_id: dict[str, dict],
    today_str: str,
    horizon_str: str,
    extra_artists: list[str],
    day_index: int,
    scan_mode: str,
    now_iso: str,
) -> int:
    tm_key = os.environ.get("TICKETMASTER_API_KEY", "").strip()
    if not tm_key:
        print("\n[Ticketmaster] Ingen TICKETMASTER_API_KEY hittad, hoppar över.")
        return 0

    queries: list[tuple[str, list[str], bool]] = list(TICKETMASTER_QUERIES)
    if extra_artists:
        batch_size = 45 if scan_mode == "full_world" else 25
        start = (day_index * batch_size) % len(extra_artists)
        rotated = (extra_artists[start:] + extra_artists[:start])[:batch_size]
        for art in rotated:
            queries.append((art, ["synth", "goth"], False))

    print(f"\n[Ticketmaster] Söker globalt via {len(queries)} genrer & band...")
    added = 0
    seen_tm_ids = set()

    for query, default_genres, strict_filter in queries:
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
                if TM_JUNK_TITLE_RE.search(name):
                    continue
                if (end_date or start_date) < today_str:
                    continue
                if not is_valid_url_format(tm_url):
                    continue

                # For artist-name queries, require the artist to actually match an attraction or event title
                # (Ticketmaster keyword search otherwise returns unrelated mainstream acts).
                if query.lower() not in TM_GENRE_KEYWORDS:
                    attr_names = [
                        (a.get("name") or "").strip()
                        for a in ((ev.get("_embedded") or {}).get("attractions") or [])
                    ]
                    q_pat = re.compile(rf"(?<!\w){re.escape(query)}(?!\w)", re.IGNORECASE)
                    if not q_pat.search(name) and not any(q_pat.search(an) for an in attr_names):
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
                official_url = extract_tm_official_url(ev, tm_url)
                if not official_url:
                    continue

                upsert_event(
                    events_by_id,
                    added_at=now_iso,
                    date=start_date,
                    end_date=end_date,
                    name=name,
                    event_type=event_type,
                    genres=sorted(set(default_genres)),
                    venue=venue_name or city,
                    address=address,
                    city=city,
                    country=country,
                    official_url=official_url,
                    ticket_url=tm_url,
                )
                added += 1

        except Exception:
            pass

        time.sleep(0.25)

    print(f"  [Ticketmaster] Klart! Sparade/uppdaterade {added} globala spelningar.")
    return added


def fetch_ical_source(url: str, today_str: str, url_cache: dict[str, bool]) -> str:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=(5, 12), allow_redirects=True)
        if resp.status_code >= 400:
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
    except Exception:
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


def fetch_extra_site_worker(item: dict, scene_match_terms: tuple[str, ...]) -> tuple[str, str]:
    url = item["url"]
    try:
        resp = requests.get(url, headers=HEADERS, timeout=(4, 7), allow_redirects=True)
        if resp.status_code >= 400:
            return url, ""

        ctype = resp.headers.get("content-type", "").lower()
        body = resp.text[:400_000]

        if "xml" in ctype or body.lstrip().startswith(("<?xml", "<rss", "<feed")):
            try:
                root = ET.fromstring(resp.content)
                rss_items = root.findall(".//item")[:15] or root.findall(".//{http://www.w3.org/2005/Atom}entry")[:15]
                lines = [f"RSS_SOURCE: {url}"]
                for ri in rss_items:
                    t = (ri.findtext("title") or ri.findtext("{http://www.w3.org/2005/Atom}title") or "").strip()
                    l_el = ri.find("link")
                    l_txt = (l_el.text or l_el.attrib.get("href", "") if l_el is not None else "").strip()
                    d = BeautifulSoup(ri.findtext("description") or "", "html.parser").get_text(" ", strip=True)[:350]
                    if t:
                        lines.append(f"- {t} ({l_txt}): {d}")
                if len(lines) > 1:
                    return url, "\n".join(lines)[:4000]
            except Exception:
                pass

        if "html" not in ctype and "<html" not in body[:300].lower():
            return url, ""

        soup = BeautifulSoup(body, "html.parser")
        json_ld_chunks = []
        for script in soup.find_all("script", type="application/ld+json"):
            c = (script.string or "").strip()
            if any(t in c for t in ("Event", "MusicEvent", "Festival", "startDate")):
                json_ld_chunks.append(c[:1800])

        links = []
        for a in soup.find_all("a", href=True):
            href = urljoin(url, a["href"].strip())
            txt = a.get_text(" ", strip=True)
            low = (href + " " + txt).lower()
            if txt and is_valid_url_format(href) and any(
                k in low for k in ("ticket", "biljett", "event", "tour", "concert", "live", "dj", "club", "klubb", "party", "2026", "2027")
            ):
                links.append(f"{txt[:45]} -> {href}")
                if len(links) >= 12:
                    break

        for tag in soup(["script", "style", "noscript", "svg"]):
            tag.decompose()
        visible = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))[:4200]
        if len(visible) < 120 and not json_ld_chunks:
            return url, ""

        haystack = (visible + " " + " ".join(json_ld_chunks)).lower()

        if not any(m in haystack for m in ("2026", "2027", "2028", "ticket", "event", "tour", "concert", "klubb", "club", "dj", "party", "festival", "startdate")):
            return url, ""

        if item["requires_scene_prefilter"]:
            if not any(term in haystack for term in scene_match_terms):
                return url, ""

        hint = " | ".join(filter(None, [
            f"NAME_HINT: {item['name']}" if item["name"] else "",
            f"CITY_HINT: {item['city']}" if item["city"] else "",
            f"COUNTRY_HINT: {item['country']}" if item["country"] else "",
            f"TYPE_HINT: {item['hint_type']}" if item["hint_type"] else "",
        ]))

        parts = [f"SOURCE_URL: {url}"]
        if hint:
            parts.append(hint)
        if json_ld_chunks:
            parts.append("JSON-LD: " + " | ".join(json_ld_chunks[:2]))
        if links:
            parts.append("LINKS: " + " | ".join(links))
        parts.append("TEXT: " + visible[:3400])
        return url, "\n".join(parts)
    except Exception:
        return url, ""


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
    except Exception:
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
        "post-punk, EBM, industrial, or aggrotech. Skip unrelated indie pop/rock, alt-rock, math rock, metal, pop, jazz, or comedy shows.\n"
        "2. Club nights with ONLY DJs (no live bands) ARE welcome as long as they play the genres above!\n"
        "3. NEVER invent or guess a URL and NEVER use aggregators (allevents.in, shazam.com, songkick, bandsintown, evensi). Set official_url to the venue/organizer/festival/band page URL from the data "
        "(or SOURCE_URL). Only set ticket_url if there is a separate ticket-buying link; "
        "if both would be identical, set ticket_url to null.\n"
        "4. Use 'klubb' for DJ/club nights, 'spelning' for concerts/gigs, and 'festival' for festivals.\n"
        "5. Use CITY_HINT / COUNTRY_HINT / NAME_HINT if city/country/venue is omitted in the text.\n"
        "6. If street address is missing, set address to 'Venue, City, Country'.\n"
        "7. Only include events with a clear future start date (YYYY-MM-DD). Extract up to 45 events.\n\n"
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
    now_iso: str,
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
        if not is_readable_official_url(official_url) or not check_url_alive(official_url, url_cache):
            if fallback_url and is_readable_official_url(fallback_url) and check_url_alive(fallback_url, url_cache):
                official_url = fallback_url
            else:
                continue

        ticket_url = item.ticket_url.strip() if item.ticket_url else None
        if ticket_url and not check_url_alive(ticket_url, url_cache):
            ticket_url = None

        upsert_event(
            events_by_id,
            added_at=now_iso,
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
        http_options=types.HttpOptions(timeout=25_000, retry_options=types.HttpRetryOptions(attempts=1)),
    )
    free_client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=90_000,
            retry_options=types.HttpRetryOptions(attempts=2, initial_delay=5.0, max_delay=15.0),
        ),
    )

    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    today_str = now.date().isoformat()
    horizon_str = (now.date() + timedelta(days=365)).isoformat()
    day_index = now.timetuple().tm_yday
    scan_mode = os.environ.get("SCAN_MODE", "daily").strip().lower()

    events_by_id = load_existing(now_iso)
    url_cache: dict[str, bool] = {}
    added_or_updated = 0
    paid_search_allowed = True

    print(f"[Start] Körläge: {scan_mode}")

    sources = load_sources_list()
    seen_url_keys = {normalize_url_key(s["url"]) for s in sources}
    extra_json_sources, extra_artists = load_extra_json_data(seen_url_keys)

    added_or_updated += fetch_ticketmaster_direct(
        events_by_id, today_str, horizon_str, extra_artists, day_index, scan_mode, now_iso
    )

    print("\n[Läge] Testar betald Google Search...")
    missions_paid = (
        PAID_MISSIONS if scan_mode == "full_world" else [PAID_MISSIONS[day_index % len(PAID_MISSIONS)]]
    )
    for mission in missions_paid:
        if not paid_search_allowed:
            break
        print(f"\nSöker (Paid): {mission['label']}...")
        try:
            found = fetch_mission_paid(paid_client, mission, today_str, horizon_str)
            print(f"  [Paid Google Search] Hittade {len(found)} förslag.")
            added_or_updated += process_and_store(found, events_by_id, today_str, now_iso, url_cache)
        except Exception as exc:
            if is_paid_search_blocked_error(exc):
                paid_search_allowed = False
                print(
                    "  [Läge] Betald Google Search ej aktiverad (Free Tier). "
                    "Läser sources.txt + extra JSON-filer + MusicBrainz!"
                )
            else:
                print(f"  Fel vid Paid Search: {exc}")

    if not paid_search_allowed:
        if scan_mode != "full_world" and len(sources) > 6:
            bucket = day_index % 3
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
                txt = fetch_html_source(url, url_cache, max_text_chars=4500)
                if txt:
                    grouped_html_chunks.append(txt)

        if extra_json_sources:
            max_extra = 300 if scan_mode == "full_world" else 90
            start = (day_index * max_extra) % len(extra_json_sources)
            extra_slice = (extra_json_sources[start:] + extra_json_sources[:start])[:max_extra]

            known_bands = {q[0].lower() for q in TICKETMASTER_QUERIES if len(q[0]) >= 5}
            known_bands.update(a.lower() for a in extra_artists[:200] if len(a) >= 5)
            scene_match_terms = tuple(sorted(set(SCENE_PREFILTER_KEYWORDS) | known_bands))

            print(f"\n[Extra JSON] Hämtar {len(extra_slice)} adresser parallellt (14 trådar)...")
            matched_extra = 0
            with concurrent.futures.ThreadPoolExecutor(max_workers=14) as executor:
                futures = [
                    executor.submit(fetch_extra_site_worker, item, scene_match_terms)
                    for item in extra_slice
                ]
                for fut in concurrent.futures.as_completed(futures):
                    u, txt = fut.result()
                    if txt:
                        url_cache[u] = True
                        grouped_html_chunks.append(txt)
                        matched_extra += 1
            print(f"[Extra JSON] Klart! {matched_extra} sidor passerade datum-/genrefiltret och skickas till AI.")

        buf = ""
        part = 1
        max_total_batches = 26 if scan_mode == "full_world" else 14
        for ch in grouped_html_chunks:
            if len(buf) + len(ch) > 21000 and buf:
                free_inputs.append((f"Samlade källor (del {part})", buf, None))
                buf = ch
                part += 1
            else:
                buf = f"{buf}\n\n---\n\n{ch}" if buf else ch
        if buf:
            free_inputs.append((f"Samlade källor (del {part})", buf, None))

        print("\nHämtar MusicBrainz...")
        mb_text = fetch_musicbrainz_context(today_str, horizon_str)
        if mb_text:
            free_inputs.append(("MusicBrainz Global", mb_text, None))

        if len(free_inputs) > max_total_batches:
            print(f"\n[Info] Begränsar till {max_total_batches} av {len(free_inputs)} AI-batcher denna runda.")
            free_inputs = free_inputs[:max_total_batches]

        consecutive_errors = 0
        for idx, (label, raw_text, fallback_url) in enumerate(free_inputs):
            print(f"\n[{idx + 1}/{len(free_inputs)}] Analyserar '{label}' med Gemini...")
            try:
                found = extract_events_with_gemini_free(free_client, label, raw_text, today_str, horizon_str)
                print(f"  Gemini plockade ut {len(found)} event.")
                added_or_updated += process_and_store(
                    found, events_by_id, today_str, now_iso, url_cache, fallback_url=fallback_url
                )
                consecutive_errors = 0
            except Exception as exc:
                print(f"  Fel vid analys av '{label}': {exc}")
                consecutive_errors += 1
                if consecutive_errors >= 2 and "429" in str(exc):
                    print("  Avbryter AI-anropen för nu (kvotgräns nådd) och sparar allt som redan hämtats!")
                    break

            if idx < len(free_inputs) - 1:
                time.sleep(4)

    sorted_events = sorted(events_by_id.values(), key=lambda e: (e["date"], e["country"], e["name"]))
    output = {
        "updated_at": now_iso,
        "events": sorted_events,
    }

    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    DATA_FILE.write_text(json.dumps(output, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"\nKlart! Totalt {len(sorted_events)} kommande event sparade ({added_or_updated} bearbetade).")


if __name__ == "__main__":
    main()
