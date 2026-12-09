"""
Shared free-first verification engine & persistent run log for DarkFool242/Festivolt_Gemini_Feed.

Order of checks before spending Gemini grounding calls:
  1. MusicBrainz search + URL relations + scene tags (1 req / 1.1s, free)
  2. Wikidata search + P856 official website / P136 genres (free)
  3. Bandcamp page check -> extracts artist official website link + scene tags (free)
  4. Live HTTP verification (probe_url) -> confirms HTTP 200, non-parked domain, and title/page signal
  5. Targeted Gemini verification (small batches) -> only for remaining unknowns, then HTTP-checked again

Also processes optional data/verify_queue.json (pending gigs/artists from Morning Report)
and appends structured run metrics to data/verify_log.json + GITHUB_STEP_SUMMARY.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

DATA_DIR = Path("data")
VERIFY_LOG_FILE = DATA_DIR / "verify_log.json"
MAX_LOG_ENTRIES = 120

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (compatible; FestivoltVerifier/2.0; +https://festivolts.com)"
    ),
    "Accept-Language": "en-US,en;q=0.9,sv;q=0.8",
}

MB_HEADERS = {
    "User-Agent": "FestivoltVerifier/2.0 (https://festivolts.com)",
    "Accept": "application/json",
}

BLOCKED_SITE_DOMAINS = (
    "facebook.com",
    "fb.com",
    "instagram.com",
    "tiktok.com",
    "youtube.com",
    "youtu.be",
    "spotify.com",
    "music.apple.com",
    "soundcloud.com",
    "twitter.com",
    "x.com",
    "reddit.com",
    "wikipedia.org",
    "wikidata.org",
    "musicbrainz.org",
    "discogs.com",
    "allmusic.com",
    "last.fm",
    "setlist.fm",
    "songkick.com",
    "bandsintown.com",
    "residentadvisor.net",
    "ra.co",
    "allevents.in",
    "eventbrite.",
    "ticketmaster.",
    "eventim.",
    "dice.fm",
    "seetickets.",
    "axs.com",
    "stubhub.",
    "viagogo.",
    "google.com",
    "goo.gl",
)

PARKED_MARKERS = (
    "domain is for sale",
    "buy this domain",
    "this domain may be for sale",
    "sedo domain parking",
    "hugedomains",
    "dan.com",
    "afternic",
    "godaddy",
    "parked free",
    "account suspended",
    "website expired",
    "coming soon page",
)

SCENE_KEYWORDS = (
    "synth",
    "synthpop",
    "synth-pop",
    "synthwave",
    "darksynth",
    "goth",
    "gothic",
    "darkwave",
    "dark wave",
    "coldwave",
    "cold wave",
    "minimal wave",
    "minimal synth",
    "ebm",
    "electronic body music",
    "industrial",
    "aggrotech",
    "futurepop",
    "post-punk",
    "postpunk",
    "deathrock",
    "ethereal wave",
    "neofolk",
    "electro-industrial",
    "new wave",
    "witch house",
)

_last_mb_call = 0.0


def _mb_wait() -> None:
    global _last_mb_call
    elapsed = time.monotonic() - _last_mb_call
    if elapsed < 1.15:
        time.sleep(1.15 - elapsed)
    _last_mb_call = time.monotonic()


def clean_url(url: Any) -> str | None:
    if not isinstance(url, str):
        return None
    u = url.strip()
    if u.lower() in ("", "null", "none", "unknown", "n/a", "-"):
        return None
    if not re.match(r"^https?://[^\s/]+\.[^\s/]+", u, re.I):
        return None
    return u


def is_official_candidate(url: str | None, allow_bandcamp: bool = False) -> bool:
    u = clean_url(url)
    if not u:
        return False
    host = (urlparse(u).hostname or "").lower()
    if not host or "." not in host:
        return False
    if not allow_bandcamp and (host == "bandcamp.com" or host.endswith(".bandcamp.com")):
        return False
    return not any(b in host for b in BLOCKED_SITE_DOMAINS)


def _norm_tokens(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(t) >= 2]


def _names_match(expected: str, haystack: str) -> bool:
    exp_tokens = _norm_tokens(expected)
    if not exp_tokens:
        return False
    low = (haystack or "").lower()
    joined = "".join(exp_tokens)
    if joined in re.sub(r"[^a-z0-9]", "", low):
        return True
    hits = sum(1 for tok in exp_tokens if tok in low)
    return hits >= max(1, (len(exp_tokens) + 1) // 2)


def probe_url(
    url: str,
    expected_name: str | None = None,
    allow_bandcamp: bool = False,
    timeout: int = 10,
) -> dict[str, Any]:
    """Verifies that a URL resolves cleanly, is not parked/blocked, and mentions the entity."""
    if not is_official_candidate(url, allow_bandcamp=allow_bandcamp):
        return {"ok": False, "url": None, "reason": "blocked_or_invalid_domain"}
    try:
        resp = requests.get(
            url,
            headers=HTTP_HEADERS,
            timeout=timeout,
            allow_redirects=True,
        )
        final_url = clean_url(resp.url) or url
        if not is_official_candidate(final_url, allow_bandcamp=allow_bandcamp):
            return {"ok": False, "url": None, "reason": "redirected_to_blocked_domain"}
        if resp.status_code >= 400:
            return {"ok": False, "url": None, "status": resp.status_code, "reason": f"http_{resp.status_code}"}

        html = resp.text[:150_000]
        soup = BeautifulSoup(html, "html.parser")
        title = (soup.title.string or "").strip() if soup.title and soup.title.string else ""
        meta_desc = ""
        meta = soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
        if meta and meta.get("content"):
            meta_desc = str(meta["content"])
        body_text = soup.get_text(" ", strip=True)[:4000]
        combined = f"{title} {meta_desc} {body_text[:1500]}".lower()

        if any(m in combined for m in PARKED_MARKERS):
            return {"ok": False, "url": None, "reason": "parked_domain"}

        name_ok = True
        if expected_name:
            name_ok = _names_match(expected_name, f"{final_url} {title} {meta_desc} {body_text[:1800]}")

        scene_hits = [kw for kw in SCENE_KEYWORDS if kw in combined][:5]
        return {
            "ok": bool(name_ok),
            "url": final_url,
            "status": resp.status_code,
            "title": title[:140],
            "scene_hits": scene_hits,
            "reason": "ok" if name_ok else "name_mismatch",
        }
    except Exception as exc:
        return {"ok": False, "url": None, "reason": f"fetch_error:{type(exc).__name__}"}


def lookup_musicbrainz(name: str, kind: str = "artist", country: str | None = None) -> dict[str, Any]:
    """Queries MusicBrainz search + entity URL relations cleanly."""
    entity = "place" if kind == "venue" else "event" if kind == "event" else "artist"
    endpoint = "artist" if entity == "artist" else "place" if entity == "place" else "event"
    try:
        _mb_wait()
        q = quote_plus(name)
        r = requests.get(
            f"https://musicbrainz.org/ws/2/{endpoint}?query={q}&fmt=json&limit=5",
            headers=MB_HEADERS,
            timeout=12,
        )
        if r.status_code != 200:
            return {}
        data = r.json()
        rows = data.get(f"{endpoint}s") or []
        if not rows:
            return {}

        best = None
        for row in rows:
            rname = row.get("name") or ""
            score = int(row.get("score") or 0)
            if score < 70:
                continue
            if _names_match(name, rname):
                best = row
                break
        if best is None:
            best = rows[0] if int(rows[0].get("score") or 0) >= 85 else None
        if not best or not best.get("id"):
            return {}

        mbid = best["id"]
        _mb_wait()
        detail = requests.get(
            f"https://musicbrainz.org/ws/2/{endpoint}/{mbid}?inc=url-rels+tags+genres&fmt=json",
            headers=MB_HEADERS,
            timeout=12,
        )
        if detail.status_code != 200:
            return {"mbid": mbid, "name": best.get("name")}
        d = detail.json()
        official_urls: list[str] = []
        bandcamp_urls: list[str] = []
        wikidata_qid: str | None = None
        for rel in d.get("relations") or []:
            rtype = (rel.get("type") or "").lower()
            target = clean_url((rel.get("url") or {}).get("resource"))
            if not target:
                continue
            if rtype == "official homepage" and is_official_candidate(target):
                official_urls.append(target)
            elif "bandcamp" in target.lower():
                bandcamp_urls.append(target)
            elif "wikidata.org/wiki/" in target:
                wikidata_qid = target.rstrip("/").split("/")[-1]
        tags = [t.get("name", "").lower() for t in (d.get("genres") or []) + (d.get("tags") or []) if t.get("name")]
        scene_tags = [t for t in tags if any(k in t for k in SCENE_KEYWORDS)]
        return {
            "mbid": mbid,
            "name": d.get("name") or best.get("name"),
            "official_urls": official_urls,
            "bandcamp_urls": bandcamp_urls,
            "wikidata_qid": wikidata_qid,
            "tags": tags[:12],
            "scene_tags": scene_tags[:8],
        }
    except Exception:
        return {}


def lookup_wikidata(name: str, qid: str | None = None) -> dict[str, Any]:
    """Looks up official website (P856) from Wikidata."""
    try:
        entity_id = qid
        if not entity_id:
            s = requests.get(
                "https://www.wikidata.org/w/api.php",
                params={
                    "action": "wbsearchentities",
                    "search": name,
                    "language": "en",
                    "format": "json",
                    "limit": 4,
                },
                headers=HTTP_HEADERS,
                timeout=10,
            )
            if s.status_code != 200:
                return {}
            hits = s.json().get("search") or []
            for h in hits:
                desc = (h.get("description") or "").lower()
                if any(w in desc for w in ("band", "music", "singer", "duo", "dj", "festival", "venue", "club")):
                    entity_id = h.get("id")
                    break
            if not entity_id and hits:
                entity_id = hits[0].get("id")
        if not entity_id:
            return {}

        g = requests.get(
            "https://www.wikidata.org/w/api.php",
            params={
                "action": "wbgetentities",
                "ids": entity_id,
                "props": "claims",
                "format": "json",
            },
            headers=HTTP_HEADERS,
            timeout=10,
        )
        if g.status_code != 200:
            return {}
        ent = (g.json().get("entities") or {}).get(entity_id) or {}
        claims = ent.get("claims") or {}
        official_urls: list[str] = []
        for c in claims.get("P856") or []:
            val = ((c.get("mainsnak") or {}).get("datavalue") or {}).get("value")
            u = clean_url(val)
            if u and is_official_candidate(u):
                official_urls.append(u)
        return {"qid": entity_id, "official_urls": official_urls}
    except Exception:
        return {}


def inspect_bandcamp_for_official_site(bc_url: str, name: str) -> dict[str, Any]:
    """Fetches a Bandcamp profile to check scene tags and whether it links to an official custom site."""
    try:
        r = requests.get(bc_url, headers=HTTP_HEADERS, timeout=10, allow_redirects=True)
        if r.status_code >= 400:
            return {}
        soup = BeautifulSoup(r.text[:150_000], "html.parser")
        title = (soup.title.string or "").strip() if soup.title and soup.title.string else ""
        if not _names_match(name, f"{title} {r.url}"):
            return {}
        official_candidate: str | None = None
        for a in soup.select("#band-navbar a, .band-navbar a, ol#band-navbar a, p#band-name-location a"):
            href = clean_url(a.get("href"))
            if href and is_official_candidate(href, allow_bandcamp=False):
                official_candidate = href
                break
        tags = [el.get_text(" ", strip=True).lower() for el in soup.select("a.tag")[:15]]
        scene_tags = [t for t in tags if any(k in t for k in SCENE_KEYWORDS)]
        return {
            "bandcamp_url": clean_url(r.url) or bc_url,
            "official_candidate": official_candidate,
            "tags": tags,
            "scene_tags": scene_tags,
        }
    except Exception:
        return {}


def verify_site_free(
    name: str,
    kind: str = "artist",
    city: str | None = None,
    country: str | None = None,
) -> dict[str, Any]:
    """
    Attempts to verify an official website and scene support using only free open sources
    (MusicBrainz -> Wikidata -> Bandcamp sidebar) + live HTTP check.
    """
    mb = lookup_musicbrainz(name, kind=kind, country=country)
    for candidate in mb.get("official_urls") or []:
        probe = probe_url(candidate, expected_name=name)
        if probe.get("ok"):
            return {
                "url": probe["url"],
                "method": "musicbrainz_free",
                "scene_tags": mb.get("scene_tags") or probe.get("scene_hits") or [],
                "bandcamp_url": (mb.get("bandcamp_urls") or [None])[0],
                "title": probe.get("title"),
            }

    wd = lookup_wikidata(name, qid=mb.get("wikidata_qid"))
    for candidate in wd.get("official_urls") or []:
        probe = probe_url(candidate, expected_name=name)
        if probe.get("ok"):
            return {
                "url": probe["url"],
                "method": "wikidata_free",
                "scene_tags": mb.get("scene_tags") or probe.get("scene_hits") or [],
                "bandcamp_url": (mb.get("bandcamp_urls") or [None])[0],
                "title": probe.get("title"),
            }

    # Check MusicBrainz Bandcamp link or slug fallback to extract linked official homepage + scene tags
    bc_candidates = list(mb.get("bandcamp_urls") or [])
    if kind == "artist" and not bc_candidates:
        slug = re.sub(r"[^a-z0-9]", "", name.lower())
        if len(slug) >= 3:
            bc_candidates.append(f"https://{slug}.bandcamp.com")

    for bc in bc_candidates[:2]:
        bc_info = inspect_bandcamp_for_official_site(bc, name)
        if bc_info.get("official_candidate"):
            probe = probe_url(bc_info["official_candidate"], expected_name=name)
            if probe.get("ok"):
                return {
                    "url": probe["url"],
                    "method": "bandcamp_link_free",
                    "scene_tags": bc_info.get("scene_tags") or mb.get("scene_tags") or [],
                    "bandcamp_url": bc_info.get("bandcamp_url"),
                    "title": probe.get("title"),
                }

    return {
        "url": None,
        "method": "none",
        "scene_tags": mb.get("scene_tags") or [],
        "bandcamp_url": (mb.get("bandcamp_urls") or [None])[0],
        "mbid": mb.get("mbid"),
    }


def append_verify_log(entry: dict[str, Any]) -> None:
    """Persists a concise run entry in data/verify_log.json and writes a GitHub Step Summary."""
    DATA_DIR.mkdir(exist_ok=True)
    existing: list[dict[str, Any]] = []
    if VERIFY_LOG_FILE.exists():
        try:
            loaded = json.loads(VERIFY_LOG_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                existing = loaded
        except Exception:
            existing = []

    updated = [entry, *existing][:MAX_LOG_ENTRIES]
    VERIFY_LOG_FILE.write_text(
        json.dumps(updated, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8",
    )

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        try:
            lines = [
                f"## Festivolts Verifiering — {entry.get('date', '')}",
                "",
                f"- **Jobb:** {entry.get('job', 'gemini_tasks')} ({entry.get('trigger', 'schedule')})",
                f"- **Kontrollerade:** {entry.get('checked_count', 0)}",
                f"- **Verifierade / hittade:** {entry.get('verified_count', 0)} "
                f"(gratis: {entry.get('resolved_free', 0)}, AI + HTTP-kontroll: {entry.get('resolved_gemini', 0)})",
                f"- **Kvar utan träff:** {entry.get('still_null', 0)} · **Fel:** {entry.get('error_count', 0)} · "
                f"**Tid:** {entry.get('duration_sec', 0)} s",
                "",
            ]
            highlights = entry.get("highlights") or []
            if highlights:
                lines.append("### Exempel på träffar")
                for h in highlights[:12]:
                    lines.append(f"- {h}")
            with open(summary_path, "a", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
        except Exception:
            pass

