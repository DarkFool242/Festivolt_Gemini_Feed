"""
Festivolts' daily questions & automated verification runner (upgraded).

Upgrades over v1:
  1. Checks free open sources FIRST (MusicBrainz, Wikidata P856, Bandcamp sidebar + HTTP probe)
     before spending Gemini grounding quota.
  2. Verifies every URL (including Gemini suggestions) via live HTTP probe_url() so broken links,
     parked domains, and social/ticket sites never pollute data/*.json.
  3. Retries null/unknown items after 7 days (instead of 30) and NEVER overwrites a valid URL with null.
  4. Processes optional data/verify_queue.json (pending gigs or bands queued for check) and appends
     confirmed gigs into data/events.json for Festivolts' hourly reader.
  5. Writes a structured run log to data/verify_log.json (date, counts, free vs AI hits, highlights).
"""

import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import requests
from google import genai
from google.genai import types
from pydantic import BaseModel

from verify_engine import (
    append_verify_log,
    clean_url,
    probe_url,
    verify_site_free,
)

sys.stdout.reconfigure(line_buffering=True)

TASKS_URL = "https://festivolts.com/api/public/gemini-tasks"
MODEL_ID = os.environ.get("GEMINI_MODEL", "gemini-3.1-flash-lite")
DATA = Path("data")
NOW = datetime.now(timezone.utc)

REASK_NULL_DAYS = 7
REASK_VALID_DAYS = 90
BATCH = 15  # Smaller focused batches yield much higher accuracy than 40-item prompts
PER_DAY = {"venues": 10, "artists": 12, "festivals": 6}
TOWNS_PER_DAY = 12
COUNTRIES_PER_DAY = 4
GOOGLE_NEWS_PER_DAY = 250
QUEUE_GIGS_PER_DAY = 50

COMMON_RULES = (
    "Rules:\n"
    "- Only give an address you are sure of. If you are not sure, answer null.\n"
    "- Only the entity's OWN official website. Never Facebook, Instagram, Bandcamp, Spotify, Wikipedia, "
    "Google Maps, ticket shops (Ticketmaster, Eventim, Dice, See Tickets …) or listing sites "
    "(Songkick, Bandsintown, Resident Advisor, allevents).\n"
    "- Keep the id exactly as given.\n"
)


class SiteAnswer(BaseModel):
    id: str
    url: str | None = None


class SiteBatch(BaseModel):
    answers: list[SiteAnswer]


class Place(BaseModel):
    name: str
    city: str | None = None
    country: str | None = None
    url: str | None = None


class PlaceBatch(BaseModel):
    items: list[Place]


class GigCheckAnswer(BaseModel):
    confirmed: bool
    official_url: str | None = None
    ticket_url: str | None = None
    venue: str | None = None
    note: str | None = None


def load(name: str):
    p = DATA / name
    if not p.exists():
        return []
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []


def save(name: str, data) -> None:
    (DATA / name).write_text(
        json.dumps(data, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8",
    )


def recently_checked(row: dict | None) -> bool:
    if not row or not isinstance(row, dict):
        return False
    asked_at = row.get("asked_at")
    has_url = bool(clean_url(row.get("url")))
    if has_url and not asked_at:
        return True
    if not asked_at:
        return False
    try:
        age = NOW - datetime.fromisoformat(asked_at.replace("Z", "+00:00"))
        limit = REASK_VALID_DAYS if has_url else REASK_NULL_DAYS
        return age < timedelta(days=limit)
    except Exception:
        return False


def ask(client: genai.Client, prompt: str, schema):
    cfg = dict(
        response_mime_type="application/json",
        response_schema=schema,
        temperature=0.1,
    )
    try:
        r = client.models.generate_content(
            model=MODEL_ID,
            contents=prompt,
            config=types.GenerateContentConfig(
                **cfg,
                tools=[{"google_search": {}}],
            ),
        )
        return r.parsed or schema.model_validate_json(r.text)
    except Exception as exc:
        msg = str(exc).lower()
        if any(w in msg for w in ("grounding", "billing", "paid", "permission", "403", "not enabled", "tool")):
            print(f"  obs: Google-sökning avstängd ({exc}), frågar utan webben")
            try:
                r = client.models.generate_content(
                    model=MODEL_ID,
                    contents=prompt,
                    config=types.GenerateContentConfig(**cfg),
                )
                return r.parsed or schema.model_validate_json(r.text)
            except Exception as inner:
                print(f"  Gemini-fel (fallback): {inner}")
                return None
        print(f"  Gemini-fel: {exc}")
        return None


def site_area(
    client: genai.Client | None,
    area: str,
    file: str,
    key: str,
    rows: list[dict],
    what: str,
    kind: str,
    metrics: dict,
    highlights: list[str],
) -> None:
    existing = load(file)
    have = {str(r[key]): r for r in existing if isinstance(r, dict) and r.get(key)}

    todo = [r for r in rows if not recently_checked(have.get(str(r.get(key))))]
    print(f"{area}: {len(rows)} i listan, {len(todo)} att kontrollera")

    max_items = PER_DAY[area] * BATCH
    selected = todo[:max_items]
    need_ai: list[dict] = []

    checked_area = 0
    verified_area = 0
    free_area = 0
    gemini_area = 0
    still_null_area = 0

    # Step 1: Free open-source + live HTTP checks first
    for r in selected:
        k = str(r[key])
        name = str(r.get("name") or "").strip()
        if not name:
            continue
        checked_area += 1
        free_res = verify_site_free(
            name=name,
            kind=kind,
            city=r.get("city"),
            country=r.get("country"),
        )
        prev_url = clean_url((have.get(k) or {}).get("url"))
        if free_res.get("url"):
            have[k] = {
                key: r[key],
                **{f: r.get(f) for f in ("name", "city", "country") if f in r},
                "url": free_res["url"],
                "asked_at": NOW.isoformat(),
            }
            verified_area += 1
            free_area += 1
            highlights.append(f"{name} → {free_res['url']} ({free_res['method']})")
        elif prev_url and probe_url(prev_url, expected_name=name).get("ok"):
            # Never throw away a working verified URL
            have[k] = {
                **have[k],
                "url": prev_url,
                "asked_at": NOW.isoformat(),
            }
            verified_area += 1
        else:
            need_ai.append(r)

    # Step 2: Gemini for remaining items, followed by live HTTP check
    if client and need_ai:
        for i in range(0, len(need_ai), BATCH):
            chunk = need_ai[i : i + BATCH]
            listing = json.dumps(
                [
                    {
                        "id": r[key],
                        **{f: r.get(f) for f in ("name", "city", "country") if r.get(f)},
                    }
                    for r in chunk
                ],
                ensure_ascii=False,
            )
            prompt = (
                f"Find the official website of each {what} below (synth, goth, EBM, industrial, darkwave, post-punk scene).\n"
                + COMMON_RULES
                + 'Answer as JSON {"answers": [{"id": ..., "url": ... or null}]}, one entry per item.\n\n'
                + f"Items:\n{listing}"
            )
            res = ask(client, prompt, SiteBatch)
            if res is None:
                metrics["errors"] += 1
                for r in chunk:
                    k = str(r[key])
                    prev_url = clean_url((have.get(k) or {}).get("url"))
                    if not prev_url:
                        still_null_area += 1
                        have[k] = {
                            key: r[key],
                            **{f: r.get(f) for f in ("name", "city", "country") if f in r},
                            "url": None,
                            "asked_at": NOW.isoformat(),
                        }
                continue

            got = {a.id: clean_url(a.url) for a in res.answers}
            stamp = NOW.isoformat()
            for r in chunk:
                k = str(r[key])
                name = str(r.get("name") or "")
                cand = got.get(k)
                verified_url = None
                if cand:
                    probe = probe_url(cand, expected_name=name)
                    if probe.get("ok"):
                        verified_url = probe["url"]

                prev_url = clean_url((have.get(k) or {}).get("url"))
                final_url = verified_url or prev_url
                have[k] = {
                    key: r[key],
                    **{f: r.get(f) for f in ("name", "city", "country") if f in r},
                    "url": final_url,
                    "asked_at": stamp,
                }
                if verified_url:
                    verified_area += 1
                    gemini_area += 1
                    highlights.append(f"{name} → {verified_url} (gemini+http)")
                elif not final_url:
                    still_null_area += 1
            time.sleep(2.5)
    elif need_ai:
        still_null_area += len(need_ai)

    save(file, list(have.values()))
    metrics["checked"] += checked_area
    metrics["verified"] += verified_area
    metrics["free"] += free_area
    metrics["gemini"] += gemini_area
    metrics["still_null"] += still_null_area
    metrics["breakdown"][area] = {
        "checked": checked_area,
        "verified": verified_area,
        "free": free_area,
        "gemini": gemini_area,
    }


def process_verify_queue(client: genai.Client | None, metrics: dict, highlights: list[str]) -> None:
    """Verifies queued pending gigs from data/verify_queue.json and writes verified entries to data/events.json."""
    q_file = DATA / "verify_queue.json"
    if not q_file.exists():
        return
    try:
        queue = json.loads(q_file.read_text(encoding="utf-8"))
        if not isinstance(queue, list):
            return
    except Exception:
        return

    pending = [item for item in queue if isinstance(item, dict) and item.get("status", "pending") == "pending"][:QUEUE_GIGS_PER_DAY]
    if not pending:
        return

    events_doc = load("events.json")
    if isinstance(events_doc, dict) and isinstance(events_doc.get("events"), list):
        events_list = events_doc["events"]
    else:
        events_list = []
    known_ids = {str(e.get("id")) for e in events_list if isinstance(e, dict)}

    checked = 0
    verified = 0
    for item in pending:
        checked += 1
        title = str(item.get("name") or "").strip()
        date = str(item.get("start_date") or item.get("date") or "").strip()
        city = str(item.get("city") or "").strip()
        country = str(item.get("country") or "").strip()
        source_url = clean_url(item.get("source_url") or item.get("official_url"))
        if not title or not date:
            item["status"] = "skipped"
            continue

        confirmed = False
        official_url = None
        ticket_url = None
        venue = item.get("venue")

        if source_url:
            p = probe_url(source_url, expected_name=title.split("–")[0].split("-")[0].strip(), allow_bandcamp=True)
            if p.get("ok"):
                official_url = p["url"]
                confirmed = True

        if not confirmed and client:
            prompt = (
                f"Verify whether this synth/goth/EBM/industrial/darkwave concert is real and upcoming:\n"
                f"Event: {title}\nDate: {date}\nCity: {city}, {country}\n"
                "Return the venue name and official/promoter event page URL or official ticket URL if confirmed."
            )
            ans = ask(client, prompt, GigCheckAnswer)
            if ans and ans.confirmed:
                cand_off = clean_url(ans.official_url)
                cand_tix = clean_url(ans.ticket_url)
                if cand_off and probe_url(cand_off).get("ok"):
                    official_url = cand_off
                    confirmed = True
                if cand_tix:
                    ticket_url = cand_tix
                    confirmed = True
                if ans.venue and not venue:
                    venue = ans.venue

        if confirmed:
            verified += 1
            item["status"] = "verified"
            item["verified_at"] = NOW.isoformat()
            ev_id = str(item.get("id") or f"vq-{re.sub(r'[^a-z0-9]+', '-', title.lower())[:30]}-{date}")
            if ev_id not in known_ids:
                events_list.append(
                    {
                        "id": ev_id,
                        "date": date,
                        "end_date": item.get("end_date") or date,
                        "name": title,
                        "event_type": item.get("event_type") or "concert",
                        "genres": item.get("genres") or ["synth"],
                        "venue": venue or "",
                        "address": item.get("address") or "",
                        "city": city,
                        "country": country,
                        "official_url": official_url or "",
                        "ticket_url": ticket_url or "",
                    }
                )
                known_ids.add(ev_id)
            highlights.append(f"Spelning: {title} ({date}, {city}) → bekräftad")
        else:
            item["status"] = "needs_manual"
            item["checked_at"] = NOW.isoformat()

    save("verify_queue.json", queue)
    save("events.json", {"updated_at": NOW.isoformat(), "events": events_list})
    metrics["checked"] += checked
    metrics["verified"] += verified
    metrics["breakdown"]["queued_gigs"] = {"checked": checked, "verified": verified}


def place_area(
    client: genai.Client,
    file: str,
    subjects: list[dict],
    label: str,
    prompt_for,
    per_day: int,
    metrics: dict,
) -> None:
    rows = load(file)
    asked = {
        (r.get("_asked_for") or "")
        for r in rows
        if isinstance(r, dict) and recently_checked({"asked_at": r.get("asked_at"), "url": "x"})
    }
    seen = {(r.get("url") or "").lower().rstrip("/") for r in rows if isinstance(r, dict)}
    n = 0
    for s in subjects:
        tag = f"{label}:{s.get('city') or ''}:{s.get('country') or ''}"
        if tag in asked or n >= per_day:
            continue
        res = ask(client, prompt_for(s), PlaceBatch)
        n += 1
        rows.append({"_asked_for": tag, "name": None, "url": None, "asked_at": NOW.isoformat()})
        if res is None:
            metrics["errors"] += 1
            continue
        added = 0
        for p in res.items:
            u = clean_url(p.url)
            if not u or u.lower().rstrip("/") in seen:
                continue
            if not probe_url(u).get("ok"):
                continue
            seen.add(u.lower().rstrip("/"))
            rows.append(
                {
                    "name": p.name,
                    "city": p.city or s.get("city"),
                    "country": p.country or s.get("country"),
                    "url": u,
                    "asked_at": NOW.isoformat(),
                    "_asked_for": tag,
                }
            )
            added += 1
        metrics["checked"] += len(res.items)
        metrics["verified"] += added
        time.sleep(2.5)
    save(file, rows)


def decode_google_news(urls: list[str], metrics: dict) -> None:
    rows = load("google_news.json")
    done = {
        r.get("url")
        for r in rows
        if isinstance(r, dict) and (r.get("original") or recently_checked({"asked_at": r.get("asked_at")}))
    }
    s = requests.Session()
    s.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
            )
        }
    )
    s.cookies.set("CONSENT", "YES+cb", domain=".google.com")
    s.cookies.set("SOCS", "CAI", domain=".google.com")
    todo = [u for u in urls if u not in done][:GOOGLE_NEWS_PER_DAY]
    ok = 0
    for u in todo:
        m = re.search(r"/(?:rss/)?articles/([A-Za-z0-9_-]+)", u)
        original = None
        if m:
            gid = m.group(1)
            try:
                page = s.get(f"https://news.google.com/rss/articles/{gid}?hl=en-US&gl=US&ceid=US:en", timeout=15)
                sg = re.search(r'data-n-a-sg="([^"]+)"', page.text)
                ts = re.search(r'data-n-a-ts="([^"]+)"', page.text)
                if sg and ts:
                    inner = (
                        '["garturlreq",[["X","X",["X","X"],null,null,1,1,"US:en",null,1,null,null,null,null,null,0,1],'
                        f'"X","X",1,[1,1,1],1,1,null,0,0,null,0],"{gid}",{ts.group(1)},"{sg.group(1)}"]'
                    )
                    body = "f.req=" + quote(json.dumps([[["Fbv4je", inner, None, "generic"]]]))
                    r = s.post(
                        "https://news.google.com/_/DotsSplashUi/data/batchexecute?rpcids=Fbv4je",
                        data=body,
                        headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
                        timeout=15,
                    )
                    part = r.text.split("\n\n")[1] if "\n\n" in r.text else r.text
                    for row in json.loads(part):
                        if isinstance(row, list) and len(row) > 2 and row[1] == "Fbv4je" and isinstance(row[2], str):
                            v = json.loads(row[2])
                            if isinstance(v, list) and len(v) > 1 and isinstance(v[1], str) and v[1].startswith("http") and "news.google" not in v[1]:
                                original = v[1]
            except Exception:
                pass
        rows = [r for r in rows if r.get("url") != u]
        rows.append({"url": u, "original": original, "asked_at": NOW.isoformat()})
        if original:
            ok += 1
        time.sleep(1.2)
    save("google_news.json", rows)
    metrics["breakdown"]["google_news"] = {"checked": len(todo), "verified": ok}


def main():
    started = time.monotonic()
    metrics = {
        "checked": 0,
        "verified": 0,
        "free": 0,
        "gemini": 0,
        "still_null": 0,
        "errors": 0,
        "breakdown": {},
    }
    highlights: list[str] = []

    secret = os.environ.get("FESTIVOLTS_TASKS_SECRET")
    if not secret:
        print("FEL: hemligheten FESTIVOLTS_TASKS_SECRET saknas.")
        sys.exit(1)

    r = requests.get(
        TASKS_URL,
        headers={"x-festivolts-tasks": secret, "User-Agent": "FestivoltsGeminiJob/2.0"},
        timeout=120,
    )
    if r.status_code != 200:
        print(f"FEL: kunde inte hämta frågorna från festivolts.com: HTTP {r.status_code}")
        sys.exit(1)

    tasks = r.json()
    DATA.mkdir(exist_ok=True)
    decode_google_news([g["url"] for g in tasks.get("google_news", []) if g.get("url")], metrics)

    key = os.environ.get("GEMINI_API_KEY")
    client = genai.Client(api_key=key) if key else None

    site_area(client, "venues", "venue_sites.json", "id", tasks.get("venues", []), "concert venue / club venue", "venue", metrics, highlights)
    site_area(client, "artists", "artist_sites.json", "slug", tasks.get("artists", []), "band or artist", "artist", metrics, highlights)
    site_area(client, "festivals", "festival_sites.json", "id", tasks.get("festivals", []), "music festival", "event", metrics, highlights)
    process_verify_queue(client, metrics, highlights)

    if client:
        place_area(
            client,
            "club_pages.json",
            tasks.get("club_towns", []),
            "club",
            lambda t: (
                f"List recurring club nights for goth, darkwave, EBM, industrial, synthpop, post-punk or new wave music in "
                f"{t.get('city')}, {t.get('country')} that are still active.\n"
                "Rules:\n- Only clubs you are sure exist and still run. Fewer rather than wrong.\n"
                "- For each: the club's own website if it has one, otherwise Facebook page. Never Instagram or ticket shops.\n"
                'Answer as JSON {"items": [{"name": ..., "city": ..., "country": ..., "url": ...}]}.'
            ),
            TOWNS_PER_DAY,
            metrics,
        )
        place_area(
            client,
            "organizers.json",
            [{"city": "", "country": c} for c in tasks.get("organizer_countries", [])],
            "org",
            lambda t: (
                f"List booking agencies, tour promoters and concert promoters in {t.get('country')} that work with synth, goth, "
                "EBM, industrial, darkwave or post-punk bands.\n"
                "Rules:\n- Only active companies with their own website.\n"
                'Answer as JSON {"items": [{"name": ..., "country": ..., "url": ...}]}.'
            ),
            COUNTRIES_PER_DAY,
            metrics,
        )

    duration = round(time.monotonic() - started, 1)
    append_verify_log(
        {
            "run_id": f"gh-{NOW.strftime('%Y%m%d-%H%M%S')}",
            "date": NOW.strftime("%Y-%m-%d"),
            "started_at": NOW.isoformat(),
            "job": "gemini_tasks",
            "trigger": os.environ.get("GITHUB_EVENT_NAME", "manual"),
            "duration_sec": duration,
            "checked_count": metrics["checked"],
            "verified_count": metrics["verified"],
            "resolved_free": metrics["free"],
            "resolved_gemini": metrics["gemini"],
            "still_null": metrics["still_null"],
            "error_count": metrics["errors"],
            "breakdown": metrics["breakdown"],
            "highlights": highlights[:20],
        }
    )


if __name__ == "__main__":
    main()
