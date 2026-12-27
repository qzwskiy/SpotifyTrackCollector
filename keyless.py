# -*- coding: utf-8 -*-
"""
Получение метаданных и обложки БЕЗ ключей Spotify и без подписки.

Источники:
  * song.link (HTML-страница)  — определяет исполнителя, название, ISRC, длительность
                                  и миниатюру по ссылке Spotify;
  * oEmbed Spotify             — запасной способ узнать название трека;
  * Deezer API (публичный)     — трек, альбом, лейбл, UPC, жанры, BPM, исполнители;
  * iTunes Search/Lookup API   — обложка до 3000x3000, copyright, лейбл, превью.

Эти источники дают метаданные, обложку и ссылки на другие площадки (включая
полный звук там, где площадка его отдаёт). Превью из Deezer/iTunes — официальные
30 секунд. Поиск и скачивание полной записи живут в audio_source.py.
"""

from __future__ import annotations

import io
import json
import re
import time
from difflib import SequenceMatcher

import requests
from PIL import Image, ImageOps

COVER_SIZE = 3000
ITUNES_SEARCH_URL = "https://itunes.apple.com/search"
ITUNES_LOOKUP_URL = "https://itunes.apple.com/lookup"
DEEZER_API = "https://api.deezer.com"
SONGLINK_BASE = "https://song.link/"
SPOTIFY_OEMBED_URL = "https://open.spotify.com/oembed"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
RESAMPLE = getattr(Image, "Resampling", Image).LANCZOS

RELEASE_TYPES = {
    "album": "Альбом",
    "single": "Сингл",
    "ep": "EP",
    "compile": "Сборник",
    "compilation": "Сборник",
}


class UserError(Exception):
    """Понятная пользователю ошибка (без трассировки)."""


# --------------------------------------------------------------------------
# Текст и сравнение названий
# --------------------------------------------------------------------------


def norm_text(value, strip_brackets=False):
    text = (value or "").casefold().replace("’", "'").replace("`", "'")
    if strip_brackets:
        previous = None
        while previous != text:
            previous = text
            text = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", text)
    text = text.replace("&", " and ")
    text = re.sub(r"[^\w]+", " ", text, flags=re.UNICODE)
    return " ".join(text.split())


def norm_artist(value):
    text = norm_text(value, strip_brackets=True)
    text = re.sub(r"\b(feat|ft|featuring|with)\b", " ", text)
    text = re.sub(r"\band\b", " ", text)
    return " ".join(text.split())


def similarity(a, b):
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def base_title(value):
    """«Bohemian Rhapsody - Remastered 2011» -> «Bohemian Rhapsody»; убирает скобки и версию."""
    text = value or ""
    previous = None
    while previous != text:
        previous = text
        text = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", text)
    text = re.split(r"\s+[-\u2013\u2014]\s+", text)[0]
    return " ".join(text.split()).strip(" -\u2013\u2014")


def split_artists(value):
    """«Dua Lipa, DaBaby» -> ['Dua Lipa', 'DaBaby']."""
    if not value:
        return []
    parts = re.split(
        r"\s*(?:,|;|&)\s*|\s+\b(?:feat|ft|featuring|with)\.?\s+", value, flags=re.IGNORECASE
    )
    return [part.strip() for part in parts if part and part.strip()]


def artist_similarity(candidate, artist_names):
    cand = norm_artist(candidate)
    if not cand:
        return 0.0
    names = [name for name in artist_names if name]
    if not names:
        return 0.0
    joined = norm_artist(" ".join(names))
    scores = [similarity(cand, joined)]
    scores += [similarity(cand, norm_artist(name)) for name in names]
    # "Dua Lipa & DaBaby" vs "Dua Lipa": сравниваем и по отдельным словам кандидата
    for name in names:
        target = norm_artist(name)
        if target and target in cand.split(" "):
            scores.append(0.85)
    return max(scores)


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


def make_session():
    session = requests.Session()
    session.headers.update({
        "User-Agent": BROWSER_UA,
        "Accept-Language": "en-US,en;q=0.9,ru;q=0.8",
    })
    return session


def request_json(session, url, params=None, attempts=3, timeout=25):
    """GET JSON с повторами при сетевых сбоях, 429 и 5xx. None — если не вышло."""
    last_problem = "нет данных"
    for attempt in range(attempts):
        try:
            response = session.get(url, params=params, timeout=timeout)
        except requests.RequestException as exc:
            last_problem = str(exc)[:200]
            time.sleep(0.8 + attempt)
            continue
        if response.status_code == 429:
            try:
                wait = float(response.headers.get("Retry-After", "1"))
            except ValueError:
                wait = 1.0
            time.sleep(min(max(wait, 0.5), 8.0) + 0.3)
            last_problem = "HTTP 429"
            continue
        if response.status_code >= 500:
            last_problem = "HTTP %s" % response.status_code
            time.sleep(0.8 + attempt)
            continue
        if response.status_code != 200:
            return None
        try:
            payload = response.json()
        except ValueError:
            return None
        if isinstance(payload, dict) and payload.get("error"):
            return None
        return payload
    return None


# --------------------------------------------------------------------------
# song.link и oEmbed Spotify: что это за трек
# --------------------------------------------------------------------------


def songlink_lookup(session, spotify_url):
    """Возвращает {'entity': {...}, 'links': {platform: url}} или None."""
    try:
        response = session.get(SONGLINK_BASE + spotify_url, timeout=30)
    except requests.RequestException:
        return None
    if response.status_code != 200:
        return None
    match = re.search(
        r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
        response.text,
        re.S,
    )
    if not match:
        return None
    try:
        data = json.loads(match.group(1))
        page = data["props"]["pageProps"]["pageData"]
    except (ValueError, KeyError, TypeError):
        return None
    entity = page.get("entityData")
    if not isinstance(entity, dict) or not entity.get("title"):
        return None
    links = {}
    for section in page.get("sections") or []:
        for link in section.get("links") or []:
            platform, url = link.get("platform"), link.get("url")
            if platform and url:
                links.setdefault(platform, url)
    return {"entity": entity, "links": links}


def spotify_oembed(session, spotify_url):
    payload = request_json(session, SPOTIFY_OEMBED_URL, params={"url": spotify_url}, attempts=2)
    if isinstance(payload, dict) and payload.get("title"):
        return {"title": payload["title"], "thumbnail_url": payload.get("thumbnail_url")}
    return None


def _release_date_from_entity(entity):
    date = entity.get("releaseDate")
    if isinstance(date, dict) and date.get("year"):
        year, month, day = date.get("year"), date.get("month") or 1, date.get("day") or 1
        return "%04d-%02d-%02d" % (year, month, day)
    return None


# --------------------------------------------------------------------------
# Deezer (без ключей)
# --------------------------------------------------------------------------


def _search_queries(title, artist=None):
    """Варианты поисковых запросов к Deezer: с исполнителем, без, полное и короткое название."""
    title = (title or "").replace('"', " ").strip()
    base = base_title(title) or title
    queries = []
    artists = []
    if artist:
        if isinstance(artist, str):
            artists = [artist.replace('"', " ").strip()] + split_artists(artist)
        else:
            artists = [str(a).replace('"', " ").strip() for a in artist if a]
        artists = [a for i, a in enumerate(artists) if a and a not in artists[:i]]
    for name in artists[:2]:
        for variant in (title, base):
            if variant:
                queries.append('artist:"%s" track:"%s"' % (name, variant))
    if artists:
        queries.append("%s %s" % (artists[0], base or title))
    for variant in (title, base):
        if variant:
            queries.append('track:"%s"' % variant)
    unique = []
    for query in queries:
        if query not in unique:
            unique.append(query)
    return unique[:6]


def deezer_search_tracks(session, title, artist=None, limit=25):
    """Ищет треки в Deezer, объединяя результаты нескольких вариантов запроса."""
    items, seen = [], set()
    for query in _search_queries(title, artist):
        payload = request_json(session, DEEZER_API + "/search", params={"q": query, "limit": limit})
        for item in (payload or {}).get("data") or []:
            if not isinstance(item, dict) or not item.get("id") or item["id"] in seen:
                continue
            seen.add(item["id"])
            items.append(item)
        if len(items) >= 8:
            break
    return items


def deezer_search_albums(session, title, artist=None, limit=15):
    """Ищет альбомы в Deezer по названию и исполнителю (без скобок и версий)."""
    title = (title or "").replace('"', " ").strip()
    base = base_title(title) or title
    artists = []
    if artist:
        artists = [str(a).replace('"', " ").strip() for a in (split_artists(artist) if isinstance(artist, str) else artist)]
        artists = [a for i, a in enumerate(artists) if a and a not in artists[:i]]
    queries = []
    for name in artists[:2]:
        for variant in (base, title):
            queries.append('artist:"%s" album:"%s"' % (name, variant))
    if artists:
        queries.append("%s %s" % (artists[0], base))
    queries.append('album:"%s"' % base)
    items, seen = [], set()
    for query in [q for i, q in enumerate(queries) if q not in queries[:i]][:5]:
        payload = request_json(session, DEEZER_API + "/search/album", params={"q": query, "limit": limit})
        for item in (payload or {}).get("data") or []:
            if not isinstance(item, dict) or not item.get("id") or item["id"] in seen:
                continue
            seen.add(item["id"])
            items.append(item)
        if len(items) >= 8:
            break
    return items


def score_deezer_candidate(item, title, artist=None, album=None, isrc=None):
    """Кортеж оценки (больше — лучше) или None, если кандидат не подходит."""
    raw_title = item.get("title") or ""
    version = item.get("title_version") or ""
    full_title = raw_title
    if version and version.casefold() not in raw_title.casefold():
        full_title = "%s %s" % (raw_title, version)
    want_base = norm_text(base_title(title))
    got_base = norm_text(base_title(raw_title))
    want_full = norm_text(title, strip_brackets=True)
    got_full = norm_text(full_title, strip_brackets=True)
    title_sim = max(similarity(want_full, got_full), similarity(want_base, got_base))
    # Концертные и ремикс-версии не должны подменять студийный трек.
    want_norm = norm_text(title)
    if "live" in norm_text(full_title) and "live" not in want_norm:
        title_sim -= 0.25
    for marker in ("remix", "karaoke", "instrumental", "cover"):
        if marker in norm_text(full_title) and marker not in want_norm:
            title_sim -= 0.15
    if title_sim < 0.86:
        return None

    artist_name = (item.get("artist") or {}).get("name") or ""
    artists = [artist] if isinstance(artist, str) else [a for a in (artist or []) if a]
    if artists:
        artist_sim = artist_similarity(artist_name, artists)
        if artist_sim < 0.72:
            return None
    else:
        artist_sim = 0.0

    album_sim = 0.0
    if album:
        cand_album = (item.get("album") or {}).get("title") or ""
        album_sim = max(
            similarity(norm_text(album, strip_brackets=True), norm_text(cand_album, strip_brackets=True)),
            similarity(norm_text(base_title(album)), norm_text(base_title(cand_album))),
        )

    isrc_bonus = 1 if (isrc and item.get("isrc") and item.get("isrc").upper() == isrc.upper()) else 0
    try:
        rank = int(item.get("rank") or 0)
    except (TypeError, ValueError):
        rank = 0
    # Порядок: точное ISRC, совпадение названия, исполнителя, альбома, затем популярность.
    return (isrc_bonus, round(title_sim, 3), round(artist_sim, 3), round(album_sim, 3), rank)


def _full_deezer_title(track):
    raw = track.get("title") or ""
    version = track.get("title_version") or ""
    if version and version.casefold() not in raw.casefold():
        sep = "" if version.startswith(("(", "[")) else " "
        return (raw + sep + version).strip()
    return raw


# --------------------------------------------------------------------------
# iTunes (без ключей): поиск, обложка, copyright
# --------------------------------------------------------------------------


def score_itunes_result(result, title, artist_names, album_name=None):
    it_title_raw = result.get("trackName") or ""
    title_base = norm_text(base_title(title))
    it_title_base = norm_text(base_title(it_title_raw))
    if not title_base or not it_title_base:
        return None
    title_sim = max(
        similarity(title_base, it_title_base),
        similarity(norm_text(title, strip_brackets=True), norm_text(it_title_raw, strip_brackets=True)),
    )
    if title_sim < 0.88:
        return None
    if artist_names:
        artist_sim = artist_similarity(result.get("artistName") or "", artist_names)
        if artist_sim < 0.72:
            return None
    else:
        artist_sim = 0.0
    album_sim = similarity(
        norm_text(result.get("collectionName") or "", strip_brackets=True),
        norm_text(album_name or "", strip_brackets=True),
    ) if album_name else 0.0
    exact_title = 1.0 if norm_text(it_title_raw) == norm_text(title) else 0.0
    return (exact_title, round(title_sim, 3), round(artist_sim, 3), round(album_sim, 3))


def itunes_search(session, term, country="US", limit=15):
    payload = request_json(
        session, ITUNES_SEARCH_URL,
        params={"term": term, "entity": "song", "limit": limit, "country": country},
        attempts=2,
    )
    results = (payload or {}).get("results")
    return [item for item in results if isinstance(item, dict)] if isinstance(results, list) else []


def find_itunes_candidates(session, title, artist_names, album_name=None, market="US"):
    if not title:
        return []
    artist_query = " ".join(name for name in (artist_names or [])[:2] if name).strip()
    queries = []
    for query in ("%s %s" % (artist_query, title), "%s %s" % (title, artist_query)):
        query = query.strip()
        if query and query not in queries:
            queries.append(query)
    countries = []
    for country in ((market or "US").upper(), "US"):
        if country not in countries:
            countries.append(country)
    seen, scored = set(), []
    for country in countries:
        for query in queries:
            for result in itunes_search(session, query, country):
                key = result.get("trackId") or result.get("artworkUrl100")
                if not key or key in seen or not result.get("artworkUrl100"):
                    continue
                seen.add(key)
                score = score_itunes_result(result, title, artist_names, album_name)
                if score is not None:
                    scored.append((score, result))
            if scored:
                break
        if scored:
            break
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [result for _, result in scored]


def itunes_collection_info(session, collection_id, country="US"):
    if not collection_id:
        return None
    payload = request_json(
        session, ITUNES_LOOKUP_URL,
        params={"id": collection_id, "country": country or "US"}, attempts=2,
    )
    results = (payload or {}).get("results") or []
    for item in results:
        if isinstance(item, dict) and item.get("wrapperType") == "collection":
            return item
    return results[0] if results and isinstance(results[0], dict) else None


def hi_res_artwork_url(url, size=COVER_SIZE):
    """100x100bb.jpg -> 3000x3000bb.jpg (Apple отдаёт максимально доступный размер)."""
    if not url:
        return url
    new_url, count = re.subn(
        r"/\d+x\d+(?:bb|sr|bf|w)?\.(jpg|jpeg|png)(\?.*)?$",
        lambda m: "/%dx%dbb.%s%s" % (size, size, m.group(1), m.group(2) or ""),
        url,
        flags=re.IGNORECASE,
    )
    return new_url if count else url


def download_image(session, url, timeout=45):
    if not url:
        return None
    try:
        response = session.get(url, timeout=timeout)
        if response.status_code != 200 or not response.content:
            return None
        image = Image.open(io.BytesIO(response.content))
        image.load()
        return image
    except Exception:
        return None


def to_square_rgb(image, size=COVER_SIZE):
    if image.mode == "P" or image.mode in ("RGBA", "LA"):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.split()[-1])
        image = background
    elif image.mode != "RGB":
        image = image.convert("RGB")
    if image.size != (size, size):
        image = ImageOps.fit(image, (size, size), method=RESAMPLE, centering=(0.5, 0.5))
    return image


def prepare_cover(session, title, artist_names, album_name="", market="US", fallback_urls=None, log=None):
    """
    Обложка 3000x3000: сначала лучший результат iTunes (высокое разрешение),
    затем запасные URL (Deezer 1000px, миниатюра Spotify 640px и т.п.) — берётся
    вариант с наибольшим реальным разрешением.
    """
    best = None  # {"img", "source", "url"}
    for result in find_itunes_candidates(session, title, artist_names, album_name, market):
        url = hi_res_artwork_url(result.get("artworkUrl100") or "")
        image = download_image(session, url)
        if image is not None:
            best = {"img": image, "source": "iTunes", "url": url}
            break

    for source, url in fallback_urls or []:
        if not url:
            continue
        if best is not None and max(best["img"].size) >= COVER_SIZE:
            break
        image = download_image(session, url)
        if image is not None and (
            best is None or image.size[0] * image.size[1] > best["img"].size[0] * best["img"].size[1]
        ):
            best = {"img": image, "source": source, "url": url}

    if best is None:
        return None
    width, height = best["img"].size
    return {
        "image": to_square_rgb(best["img"], COVER_SIZE),
        "source": best["source"],
        "url": best["url"],
        "original_size": (width, height),
        "upscaled": min(width, height) < COVER_SIZE,
        "resampled": (width, height) != (COVER_SIZE, COVER_SIZE),
    }


def cover_note(cover):
    width, height = cover["original_size"]
    if (width, height) == (COVER_SIZE, COVER_SIZE):
        return "%s, оригинал %dx%d" % (cover["source"], width, height)
    if cover["upscaled"]:
        return "%s, оригинал %dx%d, увеличено до %dx%d" % (
            cover["source"], width, height, COVER_SIZE, COVER_SIZE)
    return "%s, оригинал %dx%d, приведено к %dx%d" % (
        cover["source"], width, height, COVER_SIZE, COVER_SIZE)
