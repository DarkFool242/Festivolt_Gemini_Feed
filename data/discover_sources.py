import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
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
DISCOVERED_FILE = DATA_DIR / "discovered_sources.json"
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
    "User-Agent": "FestivoltSourceDiscoverer/1.0 (https://github.com)",
    "Accept": "application/json",
}

SKIP_DOMAINS = (
    "facebook.com", "fb.com", "instagram.com", "youtube.com", "youtu.be",
    "tiktok.com", "spotify.com", "twitter.com", "x.com", "reddit.com",
    "wikipedia.org", "wikidata.org", "discogs.com", "musicbrainz.org",
    "last.fm", "allmusic.com", "setlist.fm", "songkick.com", "bandsintown.com",
    "residentadvisor.net", "ra.co", "ticketmaster.", "eventim.", "dice.fm",
)

MB_GENRE_TAGS = [
    "ebm", "darkwave", "futurepop", "industrial", "gothic rock",
    "synthpop", "post-punk", "coldwave", "minimal wave", "aggrotech",
]

# Källor att spindla efter nya band, turnésidor & DJ-klubbar i gratisläget
SPIDER_PAGES = [
    {"kind": "festival_lineup", "url": "https://amphi-festival.de/en/"},
    {"kind": "festival_lineup", "url": "https://meraluna.de/"},
    {"kind": "festival_lineup", "url": "https://www.wave-gotik-treffen.de/english/"},
    {"kind": "festival_lineup", "url": "https://darkforcefest.com/"},
    {"kind": "festival_lineup", "url": "https://subkultfestivalen.se/"},
    {"kind": "club_directory", "url": "https://nocturna.events/events"},
    {"kind": "club_directory", "url": "https://loveofgothic.com/events/"},
    {"kind": "club_directory", "url": "https://www.gothcalendar.co.uk/"},
    {"kind": "club_directory", "url": "https://www.gothboy.de/"},
    {"kind": "club_directory", "url": "https://www.spontis.de/veranstaltungen/dunkeltanz/"},
    {"kind": "club_directory", "url": "https://www.socalgoth.com/"},
    {"kind": "club_directory", "url": "https://www.twenty-four-hours.info/"},
]

COUNTRY_ROTATION = [
    "Germany, Austria, Switzerland",
    "Sweden, Norway, Denmark, Finland",
    "United Kingdom, Ireland, France, Belgium, Netherlands",
    "USA, Canada, Mexico",
    "Poland, Czechia, Spain, Italy, Greece",
    "Brazil, Argentina, Chile, Japan, Australia",
]


class DiscoveredTip(BaseModel):
    source_type: Literal["klubb", "band", "festival", "arrangör"]
    name: str
    genres: list[str]
    city: str = ""
    country: str = ""
    url: str = Field(description="Official homepage or club page URL")
    tour_url: str | None = Field(default=None, description="Direct tour/dates/events URL if known")
    reason: str = Field(description="Short note why it fits, e.g. 'DJ-klubb (EBM/Goth)' or 'Liknar Covenant'")


class TipBatch(BaseModel):
    tips: list[DiscoveredTip]


def is_valid_url_format(url: str | None) -> bool:
    return bool(url and re.match(r"^https?://[^\s/$.?#].[^\s]*$", url.strip(), re.IGNORECASE))


def is_skip_domain(url: str) -> bool:
    low = url.lower()
    host = urlparse(low).netloc
    return any(d in host or d in low for d in SKIP_DOMAINS)


def normalize_url_key(url: str) -> str:
    u = url.strip().rstrip("/").lower()
    u = re.sub(r"^https?://(www\.)?", "", u)
    return u


def normalize_name_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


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
            resp = requests.get(clean, headers=HEADERS, timeout=(4, 5), allow_redirects=True, stream=True)
            ok = resp.status_code < 400 or resp.status_code in (401, 403, 405, 429)
        cache[clean] = ok
        return ok
    except requests.RequestException:
        cache[clean] = False
        return False


def find_tour_subpage(homepage_url: str) -> str | None:
    """Kollar om ett bands hemsida har en /tour, /live, /dates eller /shows-länk."""
    try:
        resp = requests.get(homepage_url, headers=HEADERS, timeout=(4, 6), allow_redirects=True)
        if resp.status_code >= 400 or "text/html" not in resp.headers.get("content-type", ""):
            return None
        soup = BeautifulSoup(resp.text[:250_000], "html.parser")
        for a in soup.find_all("a", href=True):
            href = urljoin(homepage_url, a["href"].strip())
            txt = a.get_text(" ", strip=True).lower()
            hlow = href.lower()
            if not is_valid_url_format(href) or is_skip_domain(href):
                continue
            if any(w in txt for w in ("tour", "live", "dates", "shows", "concerts", "gigs", "events")) or any(
                p in hlow for p in ("/tour", "/live", "/dates", "/shows", "/concerts", "/events")
            ):
                return href
    except Exception:
        pass
    return None


def load_known_inventory() -> tuple[set[str], set[str], list[str], dict[str, dict]]:
    """Samlar in alla kända URL:er, namn och band från hela data/-mappen så vi aldrig lägger in dubbletter."""
    known_urls: set[str] = set()
    known_names: set[str] = set()
    seed_artists: list[str] = []

    if SOURCES_FILE.exists():
        for line in SOURCES_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            url = line.split("|", 1)[-1].strip()
            if is_valid_url_format(url):
                known_urls.add(normalize_url_key(url))

    for path in sorted(DATA_DIR.glob("*.json")):
        if path.name in ("events.json", "discovered_sources.json"):
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        items = payload if isinstance(payload, list) else [
            x for v in payload.values() if isinstance(v, list) for x in v if isinstance(x, dict)
        ]
        is_artist = "artist" in path.name.lower()
        for item in items:
            if not isinstance(item, dict):
                continue
            name = (item.get("name") or item.get("artist") or item.get("band") or "").strip()
            if name:
                known_names.add(normalize_name_key(name))
                if is_artist and len(name) >= 3:
                    seed_artists.append(name)
            for key in ("url", "website", "official_url", "tour_url", "link"):
                u = item.get(key)
                if isinstance(u, str) and is_valid_url_format(u):
                    known_urls.add(normalize_url_key(u))

    existing_discovered: dict[str, dict] = {}
    if DISCOVERED_FILE.exists():
        try:
            d = json.loads(DISCOVERED_FILE.read_text(encoding="utf-8"))
            for s in d.get("sources", []):
                if s.get("id") and s.get("url"):
                    existing_discovered[s["id"]] = s
                    known_urls.add(normalize_url_key(s["url"]))
                    if s.get("name"):
                        known_names.add(normalize_name_key(s["name"]))
        except Exception:
            pass

    return known_urls, known_names, sorted(set(seed_artists)), existing_discovered


def make_tip_id(source_type: str, name: str, url: str) -> str:
    raw = f"{source_type}|{normalize_name_key(name)}|{normalize_url_key(url)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def is_paid_blocked(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(k in msg for k in ("resource_exhausted", "429", "quota", "billing", "paid", "403", "grounding"))


def discover_via_paid_search(
    client: genai.Client, seed_artists: list[str], day_index: int
) -> list[tuple[DiscoveredTip, str]]:
    """Om Paid Tier är aktiv: använd Google Search för att hitta nya klubbar (inkl DJ) och band som liknar dina."""
    results: list[tuple[DiscoveredTip, str]] = []
    region = COUNTRY_ROTATION[day_index % len(COUNTRY_ROTATION)]

    sample_bands = ["Covenant", "VNV Nation", "She Past Away", "Lebanon Hanover"]
    if seed_artists:
        start = (day_index * 4) % len(seed_artists)
        sample_bands = (seed_artists[start:] + seed_artists[:start])[:4]

    prompts = [
        (
            "Google Search (DJ-klubbar)",
            f"Search the web for active underground goth, darkwave, EBM, synthpop, and industrial "
            f"nightclubs and recurring club nights in: {region}. "
            "IMPORTANT: Clubs do NOT need to host live bands — pure DJ clubs and dance nights are "
            "great as long as they play the right genres. Return up to 15 clubs with their official "
            "website (prefer own website over Facebook when available).",
        ),
        (
            f"Google Search (Band som liknar {', '.join(sample_bands)})",
            f"Search the web for 15 active touring bands similar to {', '.join(sample_bands)} "
            "(within EBM, darkwave, futurepop, synthpop, goth, post-punk, industrial). "
            "Only include bands with an active official website or Bandcamp/tour page URL.",
        ),
    ]

    for origin, prompt in prompts:
        interaction = client.interactions.create(
            model=MODEL_ID,
            input=prompt,
            tools=[{"type": "google_search"}, {"type": "url_context"}],
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": TipBatch.model_json_schema(),
            },
        )
        text = getattr(interaction, "output_text", None) or interaction.outputs[-1].text
        batch = TipBatch.model_validate_json(text)
        for tip in batch.tips:
            results.append((tip, origin))
    return results


def discover_via_spidering_free(
    client: genai.Client, day_index: int
) -> list[tuple[DiscoveredTip, str]]:
    """Gratis: spindlar festivaler och klubbsamlingar för att hitta nya band & DJ-klubbar."""
    results: list[tuple[DiscoveredTip, str]] = []
    start = (day_index * 3) % len(SPIDER_PAGES)
    pages = (SPIDER_PAGES[start:] + SPIDER_PAGES[:start])[:3]

    for page in pages:
        url = page["url"]
        print(f"  Spindlar {url}...")
        try:
            resp = requests.get(url, headers=HEADERS, timeout=(5, 10), allow_redirects=True)
            if resp.status_code >= 400:
                continue
            soup = BeautifulSoup(resp.text[:450_000], "html.parser")
            links = []
            seen = set()
            for a in soup.find_all("a", href=True):
                href = urljoin(url, a["href"].strip())
                txt = a.get_text(" ", strip=True)
                if not txt or href in seen or not is_valid_url_format(href) or is_skip_domain(href):
                    continue
                if urlparse(href).netloc == urlparse(url).netloc:
                    continue
                seen.add(href)
                links.append(f"{txt[:50]} -> {href}")
                if len(links) >= 50:
                    break

            for tag in soup(["script", "style", "noscript", "svg"]):
                tag.decompose()
            text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))[:10000]

            if page["kind"] == "festival_lineup":
                task = (
                    "Extract bands/artists from this festival lineup ONLY if an external official "
                    "band website or Bandcamp URL appears in EXTERNAL LINKS (never invent URLs)."
                )
            else:
                task = (
                    "Extract underground clubs, recurring DJ nights, and organizers listed here "
                    "that play synth, synthpop, goth, darkwave, EBM, industrial, or post-punk. "
                    "Pure DJ clubs without live bands ARE welcome! Copy external club URLs verbatim from LINKS."
                )

            prompt = (
                f"{task}\n"
                "Rules: Only return items with a verified non-social-media URL from EXTERNAL LINKS below.\n\n"
                f"EXTERNAL LINKS:\n" + "\n".join(links) + f"\n\nPAGE TEXT:\n{text}"
            )

            response = client.models.generate_content(
                model=MODEL_ID,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=TipBatch,
                    thinking_config=types.ThinkingConfig(thinking_level="low"),
                ),
            )
            batch = response.parsed or TipBatch.model_validate_json(response.text)
            for tip in batch.tips:
                results.append((tip, f"Spindlad från {urlparse(url).netloc}"))
        except Exception as exc:
            print(f"  Varning vid spindling ({url}): {exc}")
        time.sleep(5)

    return results


def fetch_mb_artist_homepage(mbid: str) -> str | None:
    try:
        resp = requests.get(
            f"https://musicbrainz.org/ws/2/artist/{mbid}",
            params={"inc": "url-rels", "fmt": "json"},
            headers=MB_HEADERS,
            timeout=(5, 10),
        )
        if resp.status_code >= 400:
            return None
        rels = resp.json().get("relations") or []
        bandcamp = None
        for rel in rels:
            rtype = (rel.get("type") or "").lower()
            res = ((rel.get("url") or {}).get("resource") or "").strip()
            if not is_valid_url_format(res) or is_skip_domain(res):
                continue
            if rtype == "official homepage":
                return res
            if "bandcamp" in res.lower() and not bandcamp:
                bandcamp = res
        return bandcamp
    except Exception:
        return None


def discover_via_musicbrainz_and_lastfm(
    seed_artists: list[str],
    known_urls: set[str],
    known_names: set[str],
    day_index: int,
) -> list[tuple[DiscoveredTip, str]]:
    """Gratis: hittar liknande band via Last.fm (om nyckel finns) + genrer & klubbar via MusicBrainz."""
    results: list[tuple[DiscoveredTip, str]] = []

    # 1. Last.fm artist.getSimilar (om LASTFM_API_KEY finns i Secrets)
    lfm_key = os.environ.get("LASTFM_API_KEY", "").strip()
    if lfm_key:
        seeds = ["Covenant", "VNV Nation", "She Past Away", "Lebanon Hanover"]
        if seed_artists:
            s_idx = (day_index * 3) % len(seed_artists)
            seeds = (seed_artists[s_idx:] + seed_artists[:s_idx])[:3]
        print(f"  [Last.fm] Söker band som liknar: {', '.join(seeds)}...")
        for band in seeds:
            try:
                r = requests.get(
                    "https://ws.audioscrobbler.com/2.0/",
                    params={
                        "method": "artist.getsimilar",
                        "artist": band,
                        "api_key": lfm_key,
                        "format": "json",
                        "limit": 12,
                    },
                    timeout=(5, 10),
                )
                for sim in (r.json().get("similarartists") or {}).get("artist", []):
                    sname = (sim.get("name") or "").strip()
                    mbid = (sim.get("mbid") or "").strip()
                    if not sname or normalize_name_key(sname) in known_names or not mbid:
                        continue
                    homepage = fetch_mb_artist_homepage(mbid)
                    time.sleep(1.1)
                    if homepage and normalize_url_key(homepage) not in known_urls:
                        results.append((
                            DiscoveredTip(
                                source_type="band",
                                name=sname,
                                genres=["synth", "ebm", "darkwave"],
                                url=homepage,
                                reason=f"Liknar {band} (Last.fm)",
                            ),
                            f"Last.fm (liknar {band})",
                        ))
            except Exception:
                pass

    # 2. MusicBrainz band-upptäckt via genrer
    tag = MB_GENRE_TAGS[day_index % len(MB_GENRE_TAGS)]
    tag2 = MB_GENRE_TAGS[(day_index + 3) % len(MB_GENRE_TAGS)]
    for t in (tag, tag2):
        print(f"  [MusicBrainz] Letar nya band inom taggen '{t}'...")
        try:
            resp = requests.get(
                "https://musicbrainz.org/ws/2/artist/",
                params={"query": f'tag:"{t}"', "limit": 20, "fmt": "json"},
                headers=MB_HEADERS,
                timeout=(5, 10),
            )
            if resp.status_code >= 400:
                continue
            checked = 0
            for art in resp.json().get("artists", []):
                if checked >= 8:
                    break
                name = (art.get("name") or "").strip()
                mbid = (art.get("id") or "").strip()
                if not name or not mbid or normalize_name_key(name) in known_names:
                    continue
                if (art.get("life-span") or {}).get("ended"):
                    continue
                checked += 1
                homepage = fetch_mb_artist_homepage(mbid)
                time.sleep(1.1)
                if homepage and normalize_url_key(homepage) not in known_urls:
                    area = (art.get("area") or {}).get("name", "")
                    results.append((
                        DiscoveredTip(
                            source_type="band",
                            name=name,
                            genres=[t],
                            country=area,
                            url=homepage,
                            reason=f"Aktivt band inom {t}",
                        ),
                        f"MusicBrainz ({t})",
                    ))
        except Exception as exc:
            print(f"  [MusicBrainz] Fel för '{t}': {exc}")

    # 3. MusicBrainz klubbar/lokaler taggade med goth/ebm/industrial/synth
    print("  [MusicBrainz] Letar klubbar & spelställen inom scenen...")
    try:
        resp = requests.get(
            "https://musicbrainz.org/ws/2/place/",
            params={"query": "tag:goth OR tag:ebm OR tag:industrial OR tag:darkwave OR tag:synth", "limit": 20, "fmt": "json"},
            headers=MB_HEADERS,
            timeout=(5, 10),
        )
        if resp.status_code < 400:
            checked_p = 0
            for pl in resp.json().get("places", []):
                if checked_p >= 8:
                    break
                pname = (pl.get("name") or "").strip()
                mbid = (pl.get("id") or "").strip()
                if not pname or not mbid or normalize_name_key(pname) in known_names:
                    continue
                if (pl.get("life-span") or {}).get("ended"):
                    continue
                checked_p += 1
                p_resp = requests.get(
                    f"https://musicbrainz.org/ws/2/place/{mbid}",
                    params={"inc": "url-rels", "fmt": "json"},
                    headers=MB_HEADERS,
                    timeout=(5, 10),
                )
                time.sleep(1.1)
                if p_resp.status_code >= 400:
                    continue
                homepage = None
                for rel in p_resp.json().get("relations") or []:
                    res = ((rel.get("url") or {}).get("resource") or "").strip()
                    if (rel.get("type") or "").lower() == "official homepage" and is_valid_url_format(res) and not is_skip_domain(res):
                        homepage = res
                        break
                if homepage and normalize_url_key(homepage) not in known_urls:
                    area = (pl.get("area") or {}).get("name", "")
                    results.append((
                        DiscoveredTip(
                            source_type="klubb",
                            name=pname,
                            genres=["goth", "ebm", "industrial"],
                            city=area,
                            url=homepage,
                            reason="Scen/klubb taggad inom goth/ebm/industrial",
                        ),
                        "MusicBrainz Places",
                    ))
    except Exception as exc:
        print(f"  [MusicBrainz Places] Fel: {exc}")

    return results


def main():
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY saknas!")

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
    day_index = now.timetuple().tm_yday

    known_urls, known_names, seed_artists, discovered_by_id = load_known_inventory()
    url_cache: dict[str, bool] = {}

    # Bakåtkompatibilitet om gamla poster saknar added_at
    for item in discovered_by_id.values():
        if not item.get("added_at"):
            item["added_at"] = now_iso

    candidates: list[tuple[DiscoveredTip, str]] = []
    paid_allowed = True

    print("[Start] Söker efter nya DJ-klubbar, band som liknar dina & turnésidor...")
    try:
        candidates.extend(discover_via_paid_search(paid_client, seed_artists, day_index))
        print(f"  [Paid Google Search] Hittade {len(candidates)} förslag.")
    except Exception as exc:
        if is_paid_blocked(exc):
            paid_allowed = False
            print("  [Läge] Free Tier aktiv — kör festival-/kalender-spindling + MusicBrainz!")
        else:
            print(f"  Fel vid Paid Search: {exc}")

    if not paid_allowed:
        candidates.extend(discover_via_spidering_free(free_client, day_index))
        candidates.extend(discover_via_musicbrainz_and_lastfm(seed_artists, known_urls, known_names, day_index))

    new_count = 0
    for tip, origin in candidates:
        clean_url = tip.url.strip()
        if not is_valid_url_format(clean_url) or is_skip_domain(clean_url):
            continue
        if normalize_url_key(clean_url) in known_urls:
            continue
        if normalize_name_key(tip.name) in known_names:
            continue
        if not check_url_alive(clean_url, url_cache):
            continue

        tour_url = tip.tour_url.strip() if tip.tour_url and is_valid_url_format(tip.tour_url) else None
        if not tour_url and tip.source_type == "band":
            tour_url = find_tour_subpage(clean_url)

        tip_id = make_tip_id(tip.source_type, tip.name, clean_url)
        if tip_id in discovered_by_id:
            continue

        discovered_by_id[tip_id] = {
            "id": tip_id,
            "added_at": now_iso,
            "source_type": tip.source_type,
            "name": tip.name.strip(),
            "genres": sorted({g.strip().lower() for g in tip.genres if g.strip()}) or ["synth"],
            "city": tip.city.strip(),
            "country": tip.country.strip(),
            "url": clean_url,
            "tour_url": tour_url,
            "discovered_from": origin,
            "notes": tip.reason.strip(),
        }
        known_urls.add(normalize_url_key(clean_url))
        known_names.add(normalize_name_key(tip.name))
        new_count += 1

    sorted_sources = sorted(
        discovered_by_id.values(),
        key=lambda s: (s.get("added_at", ""), s.get("name", "")),
        reverse=True,
    )

    DISCOVERED_FILE.parent.mkdir(parents=True, exist_ok=True)
    DISCOVERED_FILE.write_text(
        json.dumps({"updated_at": now_iso, "sources": sorted_sources}, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(f"\nKlart! Lade till {new_count} helt nya klubb-/bandtips (totalt {len(sorted_sources)} sparade).")


if __name__ == "__main__":
    main()
