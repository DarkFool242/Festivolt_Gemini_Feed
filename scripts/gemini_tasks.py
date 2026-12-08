"""
Festivolts' daily questions for Gemini (owner 2026-12-08).

1. Fetches the questions from https://festivolts.com/api/public/gemini-tasks (header x-festivolts-tasks =
   secret FESTIVOLTS_TASKS_SECRET).
2. Asks Gemini, a small batch per area per day, and saves the answers in data/:
     venue_sites.json     venues without a website           [{id, name, city, country, url, asked_at}]
     artist_sites.json    bands without a verified website   [{slug, name, country, url, asked_at}]
     festival_sites.json  festivals without a website        [{id, name, city, country, url, asked_at}]
     club_pages.json      scene clubs per town               [{name, city, country, url, asked_at}]
     organizers.json      booking agencies / promoters       [{name, country, url, asked_at}]
3. Decodes Google News links (no AI) into data/google_news.json [{url, original}] – Google refuses Festivolts'
   own server, but answers GitHub's.

Every address is only a lead: Festivolts reads each page and keeps it only when it passes its own checks.
An answer "unknown" is kept with url null so the same thing is not asked again for 30 days.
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

sys.stdout.reconfigure(line_buffering=True)

TASKS_URL = "https://festivolts.com/api/public/gemini-tasks"
MODEL_ID = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
DATA = Path("data")
NOW = datetime.now(timezone.utc)
REASK_DAYS = 30

# Per day: how many items per area (kept small so the free Gemini quota lasts).
BATCH = 40
PER_DAY = {"venues": 3, "artists": 3, "festivals": 2}  # batches per day
TOWNS_PER_DAY = 6
COUNTRIES_PER_DAY = 2
GOOGLE_NEWS_PER_DAY = 120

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


def load(name: str) -> list:
    p = DATA / name
    if not p.exists():
        return []
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, list) else []
    except Exception:
        return []


def save(name: str, rows: list) -> None:
    (DATA / name).write_text(json.dumps(rows, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def recent(asked_at: str | None) -> bool:
    if not asked_at:
        return False
    try:
        return NOW - datetime.fromisoformat(asked_at.replace("Z", "+00:00")) < timedelta(days=REASK_DAYS)
    except Exception:
        return False


def clean_url(u) -> str | None:
    if not isinstance(u, str):
        return None
    u = u.strip()
    if not re.match(r"^https?://[^\s/]+\.[^\s/]+", u, re.I):
        return None
    return u


def ask(client: genai.Client, prompt: str, schema):
    """Gemini with Google Search when the key allows it, otherwise from its own knowledge."""
    for attempt in range(3):
        try:
            try:
                inter = client.interactions.create(
                    model=MODEL_ID, input=prompt, tools=[{"type": "google_search"}],
                    response_format={"type": "text", "mime_type": "application/json", "schema": schema.model_json_schema()},
                )
                text = getattr(inter, "output_text", None) or (inter.outputs[-1].text if getattr(inter, "outputs", None) else "")
                return schema.model_validate_json(text)
            except Exception as exc:  # search not allowed on this key → plain answer
                msg = str(exc).lower()
                if not any(k in msg for k in ("grounding", "billing", "paid", "permission", "403", "not enabled", "tool")):
                    raise
            resp = client.models.generate_content(
                model=MODEL_ID, contents=prompt,
                config=types.GenerateContentConfig(response_mime_type="application/json", response_schema=schema,
                                                   thinking_config=types.ThinkingConfig(thinking_level="low")),
            )
            return resp.parsed if getattr(resp, "parsed", None) else schema.model_validate_json(resp.text)
        except Exception as exc:
            if "429" in str(exc) and attempt < 2:
                print("  Gemini: för många anrop, väntar 30 s")
                time.sleep(30)
                continue
            print(f"  Gemini-fel: {exc}")
            return None
    return None


def site_area(client, area: str, file: str, key: str, rows: list, what: str):
    have = {str(r.get(key)): r for r in load(file) if isinstance(r, dict) and r.get(key)}
    # An answer with an address stays (also the owner's own first file, which has no asked_at); "unknown" is asked
    # again after 30 days.
    def done(k: str) -> bool:
        h = have.get(k)
        return bool(h) and (bool(clean_url(h.get("url"))) or recent(h.get("asked_at")))
    todo = [r for r in rows if not done(str(r.get(key)))]
    print(f"{area}: {len(rows)} i listan, {len(todo)} att fråga om")
    batches = 0
    for i in range(0, len(todo), BATCH):
        if batches >= PER_DAY[area]:
            break
        chunk = todo[i:i + BATCH]
        listing = json.dumps([{"id": r[key], **{k: r.get(k) for k in ("name", "city", "country") if r.get(k)}} for r in chunk], ensure_ascii=False)
        prompt = (f"Find the official website of each {what} below (synth, goth, EBM, industrial, darkwave, post-punk scene).\n"
                  + COMMON_RULES + "Answer as JSON {\"answers\": [{\"id\": ..., \"url\": ... or null}]}, one entry per item.\n\n"
                  + f"Items:\n{listing}")
        res = ask(client, prompt, SiteBatch)
        batches += 1
        if res is None:
            continue
        got = {a.id: clean_url(a.url) for a in res.answers}
        stamp = NOW.isoformat()
        for r in chunk:
            k = str(r[key])
            have[k] = {key: r[key], **{f: r.get(f) for f in ("name", "city", "country") if f in r}, "url": got.get(k), "asked_at": stamp}
        print(f"  omgång {batches}: {sum(1 for r in chunk if got.get(str(r[key])))} av {len(chunk)} med adress")
        time.sleep(4)
    save(file, list(have.values()))


def place_area(client, file: str, subjects: list[dict], label: str, prompt_for, per_day: int):
    rows = load(file)
    asked = {(r.get("_asked_for") or "") for r in rows if isinstance(r, dict) and recent(r.get("asked_at"))}
    seen = {(r.get("url") or "").lower().rstrip("/") for r in rows if isinstance(r, dict)}
    n = 0
    for s in subjects:
        tag = f"{label}:{s.get('city') or ''}:{s.get('country') or ''}"
        if tag in asked:
            continue
        if n >= per_day:
            break
        res = ask(client, prompt_for(s), PlaceBatch)
        n += 1
        rows.append({"_asked_for": tag, "name": None, "url": None, "asked_at": NOW.isoformat()})  # marks the question
        if res is None:
            continue
        added = 0
        for p in res.items:
            u = clean_url(p.url)
            if not u or u.lower().rstrip("/") in seen:
                continue
            seen.add(u.lower().rstrip("/"))
            rows.append({"name": p.name, "city": p.city or s.get("city"), "country": p.country or s.get("country"), "url": u, "asked_at": NOW.isoformat(), "_asked_for": tag})
            added += 1
        print(f"  {tag}: {added} nya")
        time.sleep(4)
    save(file, rows)


def decode_google_news(urls: list[str]) -> None:
    """Google News article id → publisher address (the same two requests as Festivolts' own decoder)."""
    rows = load("google_news.json")
    done = {r.get("url") for r in rows if isinstance(r, dict) and (r.get("original") or recent(r.get("asked_at")))}
    s = requests.Session()
    s.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"})
    s.cookies.set("CONSENT", "YES+cb", domain=".google.com")
    s.cookies.set("SOCS", "CAI", domain=".google.com")
    ok = 0
    todo = [u for u in urls if u not in done][:GOOGLE_NEWS_PER_DAY]
    print(f"Google News: {len(todo)} länkar att avkoda")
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
                    inner = ('["garturlreq",[["X","X",["X","X"],null,null,1,1,"US:en",null,1,null,null,null,null,null,0,1],'
                             f'"X","X",1,[1,1,1],1,1,null,0,0,null,0],"{gid}",{ts.group(1)},"{sg.group(1)}"]')
                    body = "f.req=" + quote(json.dumps([[["Fbv4je", inner, None, "generic"]]]))
                    r = s.post("https://news.google.com/_/DotsSplashUi/data/batchexecute?rpcids=Fbv4je", data=body,
                               headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"}, timeout=15)
                    part = r.text.split("\n\n")[1] if "\n\n" in r.text else r.text
                    for row in json.loads(part):
                        if isinstance(row, list) and len(row) > 2 and row[1] == "Fbv4je" and isinstance(row[2], str):
                            v = json.loads(row[2])
                            if isinstance(v, list) and len(v) > 1 and isinstance(v[1], str) and v[1].startswith("http") and "news.google" not in v[1]:
                                original = v[1]
            except Exception as exc:
                print(f"  {u[:60]}…: {exc}")
        rows = [r for r in rows if r.get("url") != u]
        rows.append({"url": u, "original": original, "asked_at": NOW.isoformat()})
        ok += 1 if original else 0
        time.sleep(1.5)
    print(f"  avkodade {ok} av {len(todo)}")
    save("google_news.json", rows)


def main():
    secret = os.environ.get("FESTIVOLTS_TASKS_SECRET")
    if not secret:
        # Fails the run (red) so a missing secret is seen in GitHub, instead of a green run that did nothing.
        print("FEL: hemligheten FESTIVOLTS_TASKS_SECRET saknas i jobbet. Lägg in den under Settings → Secrets and "
              "variables → Actions → fliken Secrets → 'New repository secret' (inte under Variables eller Environments).")
        sys.exit(1)
    r = requests.get(TASKS_URL, headers={"x-festivolts-tasks": secret, "User-Agent": "FestivoltsGeminiJob/1.0"}, timeout=120)
    if r.status_code != 200:
        print(f"FEL: kunde inte hämta frågorna från festivolts.com: HTTP {r.status_code}. "
              "404 = Lovable är inte publicerat med den nya koden, eller hemligheten skiljer sig från GEMINI_TASKS_SECRET i Lovable.")
        sys.exit(1)
    tasks = r.json()
    DATA.mkdir(exist_ok=True)

    decode_google_news([g["url"] for g in tasks.get("google_news", []) if g.get("url")])

    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        print("GEMINI_API_KEY saknas – hoppar över Gemini-frågorna")
        return
    client = genai.Client(api_key=key)
    site_area(client, "venues", "venue_sites.json", "id", tasks.get("venues", []), "concert venue / club venue")
    site_area(client, "artists", "artist_sites.json", "slug", tasks.get("artists", []), "band or artist")
    site_area(client, "festivals", "festival_sites.json", "id", tasks.get("festivals", []), "music festival")

    place_area(client, "club_pages.json", tasks.get("club_towns", []), "club", lambda t: (
        f"List recurring club nights for goth, darkwave, EBM, industrial, synthpop, post-punk or new wave music in "
        f"{t.get('city')}, {t.get('country')} that are still active.\n"
        "Rules:\n- Only clubs you are sure exist and still run. Fewer rather than wrong.\n"
        "- For each: the club's own website if it has one, otherwise the club's own Facebook page. Never Instagram, "
        "ticket shops or listing sites (Resident Advisor, Songkick, allevents).\n"
        'Answer as JSON {"items": [{"name": ..., "city": ..., "country": ..., "url": ...}]}.'), TOWNS_PER_DAY)

    place_area(client, "organizers.json", [{"city": "", "country": c} for c in tasks.get("organizer_countries", [])], "org", lambda t: (
        f"List booking agencies, tour promoters and concert promoters in {t.get('country')} that work with synth, goth, "
        "EBM, industrial, darkwave or post-punk bands (example of the kind: Persona Grata Agency).\n"
        "Rules:\n- Only companies you are sure exist and are active.\n"
        "- Their own website, preferably the page listing upcoming shows or tours. Never Facebook, Instagram, ticket "
        "shops or listing sites.\n"
        'Answer as JSON {"items": [{"name": ..., "country": ..., "url": ...}]}.'), COUNTRIES_PER_DAY)


if __name__ == "__main__":
    main()
