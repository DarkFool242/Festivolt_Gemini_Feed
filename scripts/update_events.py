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

import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

sys.stdout.reconfigure(line_buffering=True)

DATA_FILE = Path("data/events.json")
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

# Direkta källor för gratisläget (blockerar inte GitHub Actions)
FREE_SOURCE_BATCHES = [
    {
        "id": "nordic_uk_calendars",
        "label": "Klubbar & festivaler (Norden & UK)",
        "sources": [
            {"type": "html", "url": "https://klubbdod.se/events/"},
            {"type": "html", "url": "https://subkultfestivalen.se/"},
            {"type": "html", "url": "https://bodyfest.se/"},
            {"type": "html", "url": "https://amodelofcontrol.com/events/"},
            {"type": "html", "url": "https://infestuk.com/"},
        ],
    },
    {
        "id": "europe_us_festivals",
        "label": "Internationella festivaler",
        "sources": [
            {"type": "html", "url": "https://www.wave-gotik-treffen.de/english/"},
            {"type": "html", "url": "https://amphi-festival.de/en/"},
            {"type": "html", "url": "https://meraluna.de/"},
            {"type": "html", "url": "https://darkmaltafestival.com/"},
            {"type": "html", "url": "https://www.coldwaves.net/"},
        ],
    },
    {
        "id": "global_scene_rss",
        "label": "Globala turnéer & nyheter (RSS)",
        "sources": [
            {"type": "rss", "url": "https://www.side-line.com/feed/"},
            {"type": "rss", "url": "https://www.regenmag.com/feed/"},
            {"type": "rss", "url": "https://www.synthpopfanatic.com/feed/"},
        ],
    },
]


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
    official_url: str = Field(description="Official website or verified event page URL")
    ticket_url: str | None = Field(default=None, description="Ticket purchase URL if available, else null")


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
        "5. Return up to 15 high-confidence upcoming events."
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


def fetch_html_source(url: str, url_cache: dict[str, bool]) -> str:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=(5, 10), allow_redirects=True)
        if resp.status_code >= 400:
            print(f"  [{url}] HTTP {resp.status_code}")
            return ""
        url_cache[url] = True
        soup = BeautifulSoup(resp.text[:350_000], "html.parser")

        json_ld_chunks = []
        for script in soup.find_all("script", type="application/ld+json"):
            content = (script.string or "").strip()
            if any(t in content for t in ("Event", "MusicEvent", "Festival", "startDate")):
                json_ld_chunks.append(content[:2500])

        # Spara utvalda biljett-/eventlänkar från sidan innan vi strippar taggar
        ticket_hints = []
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            txt = a.get_text(" ", strip=True)
            if any(k in (href + " " + txt).lower() for k in ("ticket", "biljett", "tickster", "billetto", "eventim")):
                ticket_hints.append(f"{txt[:40]} -> {href}")
                if len(ticket_hints) >= 8:
                    break

        for tag in soup(["script", "style", "noscript", "svg"]):
            tag.decompose()
        visible_text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))[:3500]

        parts = [f"SOURCE_URL: {url}"]
        if json_ld_chunks:
            parts.append("JSON-LD: " + " | ".join(json_ld_chunks[:3]))
        if ticket_hints:
            parts.append("LINKS: " + " | ".join(ticket_hints))
        if visible_text:
            parts.append("TEXT: " + visible_text)
        print(f"  [{url}] OK ({len(visible_text)} tecken)")
        return "\n".join(parts)
    except Exception as exc:
        print(f"  [{url}] Fel: {exc}")
        return ""


def fetch_rss_source(url: str, url_cache: dict[str, bool]) -> str:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=(5, 10), allow_redirects=True)
        if resp.status_code >= 400:
            print(f"  [{url}] RSS HTTP {resp.status_code}")
            return ""
        url_cache[url] = True
        root = ET.fromstring(resp.content)
        items = root.findall(".//item")[:15]
        lines = [f"RSS_SOURCE: {url}"]
        for item in items:
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            desc = BeautifulSoup(item.findtext("description") or "", "html.parser").get_text(" ", strip=True)
            if any(
                kw in f"{title} {desc}".lower()
                for kw in ("tour", "festival", "concert", "live", "dates", "tickets", "lineup", "2026", "2027")
            ):
                lines.append(f"- {title} ({link}): {desc[:350]}")
        print(f"  [{url}] RSS OK ({len(lines) - 1} relevanta inlägg)")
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
            params={"query": query, "limit": 35, "fmt": "json"},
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


def fetch_ticketmaster_context(today_str: str, horizon_str: str) -> str:
    tm_key = os.environ.get("TICKETMASTER_API_KEY", "").strip()
    if not tm_key:
        return ""
    all_lines = ["TICKETMASTER EVENTS:"]
    seen = set()
    for kw in ("ebm", "darkwave", "synthpop", "goth", "industrial", "post-punk"):
        try:
            resp = requests.get(
                "https://app.ticketmaster.com/discovery/v2/events.json",
                params={
                    "apikey": tm_key,
                    "keyword": kw,
                    "classificationName": "music",
                    "startDateTime": f"{today_str}T00:00:00Z",
                    "endDateTime": f"{horizon_str}T23:59:59Z",
                    "size": 15,
                },
                timeout=(5, 10),
            )
            if resp.status_code >= 400:
                continue
            for ev in (resp.json().get("_embedded") or {}).get("events", []):
                eid = ev.get("id")
                if not eid or eid in seen:
                    continue
                seen.add(eid)
                name = ev.get("name", "")
                date = ((ev.get("dates") or {}).get("start") or {}).get("localDate", "")
                tm_url = ev.get("url", "")
                venues = (ev.get("_embedded") or {}).get("venues", [])
                v = venues[0] if venues else {}
                v_name = v.get("name", "")
                addr = (v.get("address") or {}).get("line1", "")
                city = (v.get("city") or {}).get("name", "")
                country = (v.get("country") or {}).get("name", "")
                all_lines.append(
                    f"- [{kw}] {name} | Date: {date} | Venue: {v_name} | "
                    f"Address: {addr}, {city}, {country} | TicketURL: {tm_url}"
                )
            time.sleep(0.3)
        except Exception:
            continue
    print(f"  [Ticketmaster] OK ({len(seen)} träffar)")
    return "\n".join(all_lines) if len(all_lines) > 1 else ""


def extract_events_with_gemini_free(
    client: genai.Client, label: str, raw_text: str, today_str: str, horizon_str: str
) -> list[EventItem]:
    if not raw_text.strip():
        return []

    prompt = (
        f"Today's date is {today_str}. Extract confirmed upcoming events ({today_str} to {horizon_str}) "
        f"for batch '{label}' ONLY from the data below.\n"
        "Rules:\n"
        "1. Match synth, synthpop, goth, darkwave, coldwave, minimal wave, post-punk, EBM, industrial, or aggrotech.\n"
        "2. Do NOT invent dates or URLs. Use the explicit event/ticket URL or SOURCE_URL from the data.\n"
        "3. Use 'klubb' for DJ/club nights, 'spelning' for concerts/gigs, and 'festival' for festivals.\n"
        "4. If street address is missing, set address to 'Venue, City, Country'.\n"
        "5. Only include events with a clear future start date (YYYY-MM-DD).\n\n"
        f"DATA:\n{raw_text[:20000]}"
    )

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


def process_and_store(
    found_events: list[EventItem],
    events_by_id: dict[str, dict],
    today_str: str,
    url_cache: dict[str, bool],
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

        if not check_url_alive(item.official_url, url_cache):
            print(f"  Hoppar över '{item.name}' (ogiltig länk: {item.official_url})")
            continue

        ticket_url = item.ticket_url.strip() if item.ticket_url else None
        if ticket_url and not check_url_alive(ticket_url, url_cache):
            ticket_url = None

        ev_id = make_event_id(item.name, item.date, item.city)
        clean_genres = sorted({g.strip().lower() for g in item.genres if g.strip()})

        existing = events_by_id.get(ev_id, {})
        events_by_id[ev_id] = {
            "id": ev_id,
            "date": item.date,
            "end_date": item.end_date if item.end_date and item.end_date != item.date else None,
            "name": item.name.strip(),
            "event_type": item.event_type,
            "genres": clean_genres or ["synth"],
            "venue": item.venue.strip(),
            "address": item.address.strip(),
            "city": item.city.strip(),
            "country": item.country.strip(),
            "official_url": item.official_url.strip(),
            "ticket_url": ticket_url or existing.get("ticket_url"),
        }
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
    print("[Läge] Testar betald Google Search först...")

    # 1. Testa betald Google Search om Paid Tier är aktiverad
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
                    "Hämtar istället direkt från klubbkalendrar, festivaler, RSS & MusicBrainz!"
                )
            else:
                print(f"  Fel vid Paid Search: {exc}")

    # 2. Gratisläge: direkta källor + öppna event-API:er -> Gemini Free Tier sorterar & strukturerar
    if not paid_search_allowed:
        batches = (
            FREE_SOURCE_BATCHES
            if scan_mode == "full_world"
            else [FREE_SOURCE_BATCHES[now.timetuple().tm_yday % len(FREE_SOURCE_BATCHES)]]
        )
        free_inputs: list[tuple[str, str]] = []

        for batch in batches:
            print(f"\nHämtar källa: {batch['label']}...")
            chunks = []
            for src in batch["sources"]:
                txt = (
                    fetch_rss_source(src["url"], url_cache)
                    if src["type"] == "rss"
                    else fetch_html_source(src["url"], url_cache)
                )
                if txt:
                    chunks.append(txt)
            if chunks:
                free_inputs.append((batch["label"], "\n\n---\n\n".join(chunks)))

        print("\nHämtar öppna event-databaser...")
        mb_text = fetch_musicbrainz_context(today_str, horizon_str)
        if mb_text:
            free_inputs.append(("MusicBrainz Global", mb_text))

        tm_text = fetch_ticketmaster_context(today_str, horizon_str)
        if tm_text:
            free_inputs.append(("Ticketmaster Global", tm_text))

        for idx, (label, raw_text) in enumerate(free_inputs):
            print(f"\nAnalyserar '{label}' med Gemini Free Tier...")
            try:
                found = extract_events_with_gemini_free(free_client, label, raw_text, today_str, horizon_str)
                print(f"  Gemini plockade ut {len(found)} event.")
                added_or_updated += process_and_store(found, events_by_id, today_str, url_cache)
            except Exception as exc:
                print(f"  Fel vid analys av '{label}': {exc}")

            if idx < len(free_inputs) - 1:
                time.sleep(13)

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
