import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup
from ddgs import DDGS
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

# Visar loggar direkt i realtid under Actions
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

SKIP_FETCH_DOMAINS = (
    "facebook.com",
    "instagram.com",
    "youtube.com",
    "youtu.be",
    "tiktok.com",
    "spotify.com",
    "twitter.com",
    "x.com",
    "reddit.com",
)


def build_missions(year_a: int, year_b: int) -> list[dict]:
    next_y = year_b
    return [
        {
            "id": "nordics_uk",
            "label": "Norden & Storbritannien/Irland",
            "paid_query": (
                "Search for upcoming synth, synthpop, goth, post-punk, darkwave, EBM, "
                "and industrial concerts, club nights, and festivals in Sweden, Norway, "
                "Denmark, Finland, UK, and Ireland."
            ),
            "free_queries": [
                f"synth goth concerts Sweden {next_y}",
                f"goth darkwave EBM festival UK {next_y}",
                f"Klubb DÖD OR Subkultfestivalen OR Bodyfest {next_y}",
            ],
        },
        {
            "id": "dach_benelux",
            "label": "Tyskland, Österrike, Schweiz & Benelux",
            "paid_query": (
                "Search for upcoming synth, goth, darkwave, EBM, industrial, and aggrotech "
                "concerts, club nights, and festivals in Germany, Austria, Switzerland, "
                "Netherlands, and Belgium."
            ),
            "free_queries": [
                f"Wave-Gotik-Treffen Amphi Mera Luna {next_y}",
                f"goth EBM industrial festival Germany {next_y}",
                f"darkwave EBM concert Belgium Netherlands {next_y}",
            ],
        },
        {
            "id": "rest_of_europe",
            "label": "Övriga Europa",
            "paid_query": (
                "Search for upcoming goth, darkwave, EBM, industrial, synthpop, and coldwave "
                "concerts, club nights, and festivals in France, Spain, Italy, Poland, "
                "Czechia, Greece, Portugal, and Eastern Europe."
            ),
            "free_queries": [
                f"goth darkwave festivals Europe {next_y}",
                f"Castle Party OR Dark Malta OR Prague Gothic {next_y}",
            ],
        },
        {
            "id": "north_america",
            "label": "Nordamerika",
            "paid_query": (
                "Search for upcoming goth, darkwave, EBM, industrial, synthpop, and post-punk "
                "concerts, club nights, and festivals in the USA, Canada, and Mexico."
            ),
            "free_queries": [
                f"Cold Waves OR Dark Force Fest OR Mechanismus {next_y}",
                f"goth darkwave industrial tour USA {next_y}",
            ],
        },
        {
            "id": "latam_apac",
            "label": "Sydamerika, Asien & Oceanien",
            "paid_query": (
                "Search for upcoming goth, darkwave, EBM, industrial, and synthpop "
                "concerts, club nights, and festivals in Brazil, Argentina, Chile, "
                "Japan, South Korea, Australia, and New Zealand."
            ),
            "free_queries": [
                f"goth darkwave EBM concert Brazil Argentina {next_y}",
                f"darkwave industrial goth concert Japan Australia {next_y}",
            ],
        },
        {
            "id": "major_festivals",
            "label": "Stora globala festivaler",
            "paid_query": (
                "Search for upcoming dates and ticket/official links for major international "
                "goth, synth, EBM, and industrial festivals worldwide (such as Wave-Gotik-Treffen, "
                "M'era Luna, Amphi Festival, Infest, Cold Waves, Mechanismus, Subkultfestivalen, "
                "Bodyfest, Dark Malta, Sinner's Day, Castle Party, Terminus)."
            ),
            "free_queries": [
                f"best darkwave goth festivals {next_y} dates",
                f"industrial EBM synthpop festivals {next_y} tickets",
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
    country: str = Field(description="Country name consistently, e.g. Sweden, Germany, USA")
    official_url: str = Field(description="Official website or verified event page URL")
    ticket_url: str | None = Field(default=None, description="Ticket purchase URL if available, else null")


class EventBatch(BaseModel):
    events: list[EventItem]


def is_valid_url_format(url: str | None) -> bool:
    return bool(url and re.match(r"^https?://[^\s/$.?#].[^\s]*$", url.strip(), re.IGNORECASE))


def is_skip_fetch_url(url: str) -> bool:
    host = urlparse(url).netloc.lower()
    return any(d in host for d in SKIP_FETCH_DOMAINS)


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
        f"Today's date is {today_str}. {mission['paid_query']}\n"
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


def search_single_backend(query: str, max_results: int = 6) -> list[dict]:
    """Kör en sökmotor i taget så att en felande motor inte slår ut resten."""
    for backend in ("bing", "brave", "startpage", "duckduckgo"):
        try:
            results = DDGS(timeout=10).text(query, max_results=max_results, backend=backend) or []
            if results:
                print(f"  [{backend}] '{query}' -> {len(results)} träffar")
                return results
        except Exception:
            continue
    print(f"  [alla motorer tomma] '{query}'")
    return []


def fetch_page_context(url: str) -> str:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=(4, 6), allow_redirects=True)
        if resp.status_code >= 400 or "text/html" not in resp.headers.get("content-type", ""):
            return ""
        soup = BeautifulSoup(resp.text[:250_000], "html.parser")

        json_ld_chunks = []
        for script in soup.find_all("script", type="application/ld+json"):
            content = (script.string or "").strip()
            if any(t in content for t in ("Event", "MusicEvent", "Festival", "startDate")):
                json_ld_chunks.append(content[:1800])

        for tag in soup(["script", "style", "noscript", "svg", "nav", "footer"]):
            tag.decompose()
        visible_text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))[:2200]

        parts = []
        if json_ld_chunks:
            parts.append("JSON-LD: " + " | ".join(json_ld_chunks[:2]))
        if visible_text:
            parts.append("TEXT: " + visible_text)
        return "\n".join(parts)
    except Exception:
        return ""


def fetch_mission_free(
    client: genai.Client,
    mission: dict,
    today_str: str,
    horizon_str: str,
    url_cache: dict[str, bool],
) -> list[EventItem]:
    raw_hits = []
    seen_urls = set()

    for q in mission["free_queries"]:
        results = search_single_backend(q, max_results=6)
        for r in results:
            href = r.get("href") or r.get("url")
            if href and href not in seen_urls and is_valid_url_format(href):
                seen_urls.add(href)
                raw_hits.append({
                    "title": r.get("title", ""),
                    "url": href,
                    "snippet": r.get("body", ""),
                })
        time.sleep(1.5)

    if not raw_hits:
        return []

    enriched_docs = []
    fetched_pages = 0
    for hit in raw_hits:
        page_info = ""
        if fetched_pages < 6 and not is_skip_fetch_url(hit["url"]):
            page_info = fetch_page_context(hit["url"])
            if page_info:
                url_cache[hit["url"]] = True
                fetched_pages += 1

        if page_info or hit["snippet"]:
            enriched_docs.append(
                f"URL: {hit['url']}\n"
                f"TITLE: {hit['title']}\n"
                f"SNIPPET: {hit['snippet']}\n"
                f"{page_info}"
            )
        if len(enriched_docs) >= 8:
            break

    print(f"  Läste {fetched_pages} webbsidor (totalt {len(enriched_docs)} underlag till AI)...")
    if not enriched_docs:
        return []

    context_blob = "\n\n---\n\n".join(enriched_docs)[:15000]

    prompt = (
        f"Today's date is {today_str}. Extract confirmed upcoming events ({today_str} to {horizon_str}) "
        f"for region '{mission['label']}' ONLY from the search results and page texts below.\n"
        "Rules:\n"
        "1. Match synth, synthpop, goth, darkwave, coldwave, minimal wave, post-punk, EBM, industrial, or aggrotech.\n"
        "2. Do NOT invent dates or URLs. Use the page URL or explicit ticket/official URLs found in the text.\n"
        "3. Use 'klubb' for DJ/club nights, 'spelning' for concerts/gigs, and 'festival' for festivals.\n"
        "4. If an exact street address is not written in the text, set address to 'Venue, City, Country'.\n"
        "5. Only include events with a clear future start date (YYYY-MM-DD).\n\n"
        f"DATA:\n{context_blob}"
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
    missions = build_missions(now.year, now.year + 1)

    scan_mode = os.environ.get("SCAN_MODE", "daily").strip().lower()
    if scan_mode == "full_world":
        missions_to_run = missions
    else:
        day_index = now.timetuple().tm_yday
        idx1 = day_index % len(missions)
        idx2 = (day_index + 3) % len(missions)
        missions_to_run = [missions[idx1], missions[idx2]]

    events_by_id = load_existing()
    url_cache: dict[str, bool] = {}
    added_or_updated = 0
    paid_search_allowed = True

    print(f"[Start] Körläge: {scan_mode} ({len(missions_to_run)} regioner)")
    print("[Läge] Testar betald Google Search först...")

    for i, mission in enumerate(missions_to_run):
        print(f"\n[{i + 1}/{len(missions_to_run)}] Söker: {mission['label']}...")
        found_events: list[EventItem] = []

        if paid_search_allowed:
            try:
                found_events = fetch_mission_paid(paid_client, mission, today_str, horizon_str)
                print(f"  [Paid Google Search] Hittade {len(found_events)} förslag.")
            except Exception as exc:
                if is_paid_search_blocked_error(exc):
                    paid_search_allowed = False
                    print(
                        "  [Läge] Betald Google Search ej aktiverad (Free Tier). "
                        "Växlar direkt till gratis webbsökning!"
                    )
                else:
                    print(f"  Fel vid Paid Search ({mission['id']}): {exc}")

        if not paid_search_allowed:
            try:
                found_events = fetch_mission_free(free_client, mission, today_str, horizon_str, url_cache)
                print(f"  [Gratis webbsök + Free Tier] Hittade {len(found_events)} förslag.")
            except Exception as exc:
                print(f"  Fel vid gratissökning ({mission['id']}): {exc}")
                time.sleep(13)
                continue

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
            added_or_updated += 1

        if not paid_search_allowed and i < len(missions_to_run) - 1:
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
