import hashlib
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

import requests
from google import genai
from pydantic import BaseModel, Field

DATA_FILE = Path("data/events.json")
MODEL_ID = "gemini-4-hydrogen"

# Sökuppdrag för att täcka hela världen + stora festivaler
GLOBAL_MISSIONS = [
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
    {
        "id": "major_festivals",
        "label": "Stora globala festivaler",
        "query": (
            "Search for upcoming dates and ticket/official links for major international "
            "goth, synth, EBM, and industrial festivals worldwide (such as Wave-Gotik-Treffen, "
            "M'era Luna, Amphi Festival, Infest, Cold Waves, Mechanismus, Subkultfestivalen, "
            "Bodyfest, Dark Malta, Sinner's Day, Castle Party, Terminus)."
        ),
    },
]


class EventItem(BaseModel):
    date: str = Field(description="Start date in YYYY-MM-DD format")
    end_date: str | None = Field(default=None, description="End date YYYY-MM-DD for multi-day festivals, else null")
    name: str = Field(description="Official name of the festival, concert, or club night")
    event_type: Literal["klubb", "spelning", "festival"]
    genres: list[str] = Field(description="Lowercase genre tags, e.g. ['ebm', 'industrial', 'goth']")
    venue: str = Field(description="Name of the venue/club")
    address: str = Field(description="Street address and postal/city details")
    city: str
    country: str = Field(description="Country name in English or Swedish consistently, e.g. Sweden, Germany, USA")
    official_url: str = Field(description="Direct official website, event page, or Facebook/Instagram event URL")
    ticket_url: str | None = Field(default=None, description="Direct ticket purchase URL if available, else null")


class EventBatch(BaseModel):
    events: list[EventItem]


def is_valid_url_format(url: str | None) -> bool:
    return bool(url and re.match(r"^https?://[^\s/$.?#].[^\s]*$", url.strip(), re.IGNORECASE))


def check_url_alive(url: str | None) -> bool:
    if not is_valid_url_format(url):
        return False
    headers = {"User-Agent": "Mozilla/5.0 (compatible; DarkSceneCalendar/1.0)"}
    try:
        resp = requests.head(url, headers=headers, timeout=8, allow_redirects=True)
        # 401/403/405/429 betyder oftast att sidan finns men blockerar robotar
        if resp.status_code < 400 or resp.status_code in (401, 403, 405, 429):
            return True
        # Vissa servrar nekar HEAD men tillåter GET
        resp = requests.get(url, headers=headers, timeout=10, allow_redirects=True, stream=True)
        return resp.status_code < 400 or resp.status_code in (401, 403, 405, 429)
    except requests.RequestException:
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


def fetch_mission(client: genai.Client, mission: dict, today_str: str, horizon_str: str) -> list[EventItem]:
    prompt = (
        f"Today's date is {today_str}. {mission['query']}\n"
        f"Time window: between {today_str} and {horizon_str}.\n"
        "Rules:\n"
        "1. Only include real, confirmed upcoming events found via web search.\n"
        "2. Strictly match synth, synthpop, goth, darkwave, coldwave, minimal wave, "
        "post-punk, EBM, industrial, or aggrotech.\n"
        "3. Use 'klubb' for DJ/club nights, 'spelning' for concerts/gigs, and 'festival' for festivals.\n"
        "4. Include the exact street address where available, and real verified URLs (never invent URLs).\n"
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


def main():
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY saknas i environment variables!")

    client = genai.Client(api_key=api_key)
    now = datetime.now(timezone.utc)
    today_str = now.date().isoformat()
    horizon_str = (now.date() + timedelta(days=365)).isoformat()

    scan_mode = os.environ.get("SCAN_MODE", "daily").strip().lower()
    if scan_mode == "full_world":
        missions_to_run = GLOBAL_MISSIONS
    else:
        # Kör 2 roterande uppdrag per dygn för att spara sökningar & hålla listan fräsch
        day_index = now.timetuple().tm_yday
        idx1 = day_index % len(GLOBAL_MISSIONS)
        idx2 = (day_index + 3) % len(GLOBAL_MISSIONS)
        missions_to_run = [GLOBAL_MISSIONS[idx1], GLOBAL_MISSIONS[idx2]]

    events_by_id = load_existing()
    added_or_updated = 0

    for mission in missions_to_run:
        print(f"Söker: {mission['label']}...")
        try:
            found_events = fetch_mission(client, mission, today_str, horizon_str)
            print(f"  Hittade {len(found_events)} förslag.")
        except Exception as exc:
            print(f"  Fel vid sökning ({mission['id']}): {exc}")
            continue

        for item in found_events:
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", item.date):
                continue
            last_day = item.end_date if (item.end_date and re.match(r"^\d{4}-\d{2}-\d{2}$", item.end_date)) else item.date
            if last_day < today_str:
                continue

            if not check_url_alive(item.official_url):
                print(f"  Hoppar över '{item.name}' (ogiltig officiell länk: {item.official_url})")
                continue

            ticket_url = item.ticket_url.strip() if item.ticket_url else None
            if ticket_url and not check_url_alive(ticket_url):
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

        time.sleep(2)

    sorted_events = sorted(events_by_id.values(), key=lambda e: (e["date"], e["country"], e["name"]))
    output = {
        "updated_at": now.isoformat(),
        "events": sorted_events,
    }

    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    DATA_FILE.write_text(json.dumps(output, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Klart! Totalt {len(sorted_events)} kommande event sparade ({added_or_updated} bearbetade).")


if __name__ == "__main__":
    main()
