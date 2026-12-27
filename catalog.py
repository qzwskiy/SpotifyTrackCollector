# -*- coding: utf-8 -*-
"""
Каталог без ключей: превращает ссылку Spotify (или поисковый запрос) в
единую карточку трека (bundle) из данных song.link + Deezer + iTunes.
"""

from __future__ import annotations

import re
import urllib.parse

from keyless import (
    DEEZER_API,
    UserError,
    _full_deezer_title,
    _release_date_from_entity,
    artist_similarity,
    base_title,
    deezer_search_albums,
    deezer_search_tracks,
    split_artists,
    find_itunes_candidates,
    itunes_collection_info,
    make_session,
    norm_text,
    prepare_cover,
    request_json,
    score_deezer_candidate,
    similarity,
    songlink_lookup,
    spotify_oembed,
)


def _clean(value):
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


class Catalog:
    """Провайдеры без ключей: song.link, oEmbed Spotify, Deezer, iTunes."""

    def __init__(self, session=None, market="US", log=print):
        self.session = session or make_session()
        self.market = (market or "US").upper()
        self.log = log
        self._cache = {}

    # -- низкоуровневые запросы ---------------------------------------------

    def _dz(self, path, params=None):
        key = ("dz", path, tuple(sorted((params or {}).items())))
        if key not in self._cache:
            payload = request_json(self.session, DEEZER_API + path, params=params)
            self._cache[key] = payload if isinstance(payload, dict) and "error" not in payload else None
        return self._cache[key]

    def _songlink(self, spotify_url):
        key = ("songlink", spotify_url)
        if key not in self._cache:
            self._cache[key] = songlink_lookup(self.session, spotify_url)
        return self._cache[key]

    def _oembed(self, spotify_url):
        key = ("oembed", spotify_url)
        if key not in self._cache:
            self._cache[key] = spotify_oembed(self.session, spotify_url)
        return self._cache[key]

    # -- обложка ------------------------------------------------------------

    def cover_for_bundle(self, bundle, log=None):
        track, album = bundle["track"], bundle["album"]
        artist_names = list(track.get("artists") or [])
        fallbacks = []
        if album.get("cover_url"):
            fallbacks.append(("Deezer", album["cover_url"]))
        spotify = bundle.get("spotify") or {}
        if spotify.get("thumbnail_url"):
            fallbacks.append(("Spotify (song.link)", spotify["thumbnail_url"]))
        if spotify.get("oembed_thumbnail"):
            fallbacks.append(("Spotify (oEmbed)", spotify["oembed_thumbnail"]))
        return prepare_cover(
            self.session,
            track.get("title") or "",
            artist_names,
            album.get("title") or "",
            self.market,
            fallback_urls=fallbacks,
            log=log,
        )

    # -- Deezer -> bundle ---------------------------------------------------

    def bundle_from_deezer(self, deezer_track_id, spotify=None, song=None, hints=None):
        """Полная карточка трека по ID Deezer (+ обогащение из iTunes)."""
        hints = hints or {}
        track_raw = self._dz("/track/%s" % deezer_track_id)
        if not track_raw:
            raise UserError("Deezer не отдал данные трека %s (возможно, он удалён или недоступен)." % deezer_track_id)
        album_simple = track_raw.get("album") or {}
        album_raw = self._dz("/album/%s" % album_simple.get("id")) if album_simple.get("id") else None
        if not album_raw or not album_raw.get("title"):
            # У некоторых релизов Deezer отдаёт пустую карточку альбома — берём, что есть.
            album_raw = album_raw or {}
            if album_simple.get("title"):
                album_raw.setdefault("title", album_simple.get("title"))
                album_raw.setdefault("cover_xl", album_simple.get("cover_xl"))
                album_raw.setdefault("link", album_simple.get("link"))
        artist_simple = track_raw.get("artist") or {}
        artist_raw = self._dz("/artist/%s" % artist_simple.get("id")) if artist_simple.get("id") else None
        if not artist_raw or not artist_raw.get("name"):
            artist_raw = {"id": artist_simple.get("id"), "name": artist_simple.get("name")}

        title = _full_deezer_title(track_raw) or hints.get("title") or "Без названия"
        main_artist = artist_simple.get("name") or artist_raw.get("name") or hints.get("artist") or "Неизвестный исполнитель"
        contributors = [
            {"name": c.get("name"), "role": c.get("role")}
            for c in (track_raw.get("contributors") or []) if isinstance(c, dict) and c.get("name")
        ]
        artist_names = [main_artist]
        for contributor in contributors:
            role = (contributor.get("role") or "").casefold()
            name = contributor.get("name")
            if name and ("feat" in role or role in ("with", "co-artist")) and name not in artist_names:
                artist_names.append(name)

        album_contributors = [
            {"name": c.get("name"), "role": c.get("role")}
            for c in (album_raw.get("contributors") or []) if isinstance(c, dict) and c.get("name")
        ]
        genres = [
            g.get("name") for g in ((album_raw.get("genres") or {}).get("data") or [])
            if isinstance(g, dict) and g.get("name")
        ]
        preview_url = _clean(track_raw.get("preview"))
        spotify = dict(spotify or {})
        if song and song.get("entity") and not spotify.get("resolved_by"):
            spotify["resolved_by"] = ["song.link"]
        resolved_by = spotify.get("resolved_by") or "Deezer"
        if isinstance(resolved_by, (list, tuple)):
            resolved_by = ", ".join(str(part) for part in resolved_by)
        release_date = (
            _clean(album_raw.get("release_date"))
            or _clean(track_raw.get("release_date"))
            or hints.get("release_date")
        )
        album_title = _clean(album_raw.get("title")) or _clean(album_simple.get("title")) or hints.get("album_title") or "—"
        bpm = track_raw.get("bpm") or None
        gain = track_raw.get("gain") or None

        bundle = {
            "spotify": spotify,
            "sources": {"metadata": "Deezer", "resolver": resolved_by},
            "track": {
                "title": title,
                "artists": artist_names,
                "album_title": album_title,
                "duration_ms": (track_raw.get("duration") or 0) * 1000 or hints.get("duration_ms"),
                "track_number": track_raw.get("track_position"),
                "disc_number": track_raw.get("disk_number") or 1,
                "total_tracks": album_raw.get("nb_tracks"),
                "explicit": bool(track_raw.get("explicit_lyrics")),
                "isrc": _clean(track_raw.get("isrc")) or hints.get("isrc"),
                "bpm": bpm,
                "gain": gain,
                "rank": track_raw.get("rank"),
                "release_date": release_date,
                "preview_url": preview_url,
                "deezer_id": track_raw.get("id"),
                "deezer_url": _clean(track_raw.get("link")),
                "spotify_url": spotify.get("url"),
                "version": _clean(track_raw.get("title_version")),
                "source": "Deezer",
            },
            "album": {
                "title": album_title,
                "artist": main_artist,
                "release_date": release_date,
                "type": _clean(album_raw.get("record_type")),
                "label": _clean(album_raw.get("label")),
                "upc": _clean(album_raw.get("upc")),
                "genres": genres,
                "total_tracks": album_raw.get("nb_tracks"),
                "duration_ms": (album_raw.get("duration") or 0) * 1000 or None,
                "fans": album_raw.get("fans"),
                "contributors": album_contributors,
                "deezer_id": album_raw.get("id") or _clean(album_simple.get("id")),
                "deezer_url": _clean(album_raw.get("link")) or _clean(album_simple.get("link")),
                "cover_url": _clean(album_raw.get("cover_xl")) or _clean(album_simple.get("cover_xl")),
                "copyright": None,
                "itunes_collection_id": None,
            },
            "artists": [{
                "name": main_artist,
                "deezer_id": artist_raw.get("id") or artist_simple.get("id"),
                "deezer_url": _clean(artist_raw.get("link")) or _clean(artist_simple.get("link")),
                "picture_url": _clean(artist_raw.get("picture_xl")) or _clean(artist_simple.get("picture_xl")),
                "fans": artist_raw.get("nb_fan"),
                "albums": artist_raw.get("nb_album"),
            }] + [{"name": name} for name in artist_names[1:]],
            "contributors": contributors,
            "audio_features": {"bpm": bpm, "gain": gain, "rank": track_raw.get("rank")},
            "raw": {
                "songlink": (song or {}).get("entity"),
                "songlink_links": (song or {}).get("links") or {},
                "deezer_track": track_raw,
                "deezer_album": album_raw,
                "deezer_artist": artist_raw,
                "itunes_track": None,
                "itunes_collection": None,
            },
            "itunes_url": None,
        }
        self._enrich_with_itunes(bundle)
        return bundle

    # -- iTunes: обогащение и запасной источник ------------------------------

    def _find_itunes(self, title, artist_names, album_title):
        candidates = find_itunes_candidates(
            self.session, title, artist_names, album_title, self.market
        )
        return candidates[0] if candidates else None

    def _deezer_by_isrc(self, isrc, title, artist_names, album_title):
        """Точный поиск записи в Deezer по ISRC из song.link (если он есть)."""
        if not isrc:
            return None
        track = self._dz("/track/isrc:" + urllib.parse.quote(isrc))
        if not track or not track.get("id"):
            return None
        if track.get("isrc") and track["isrc"].upper() != isrc.upper():
            return None
        if score_deezer_candidate(track, title, artist_names or None, album_title, isrc) is None:
            return None
        return track

    def _pick_deezer(self, title, artist_names, album_title, isrc):
        scored = []
        for item in deezer_search_tracks(self.session, title, artist_names or None):
            score = score_deezer_candidate(item, title, artist_names or None, album_title, isrc)
            if score is not None:
                scored.append((score, item))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return scored[0][1] if scored else None

    def _enrich_with_itunes(self, bundle):
        track, album = bundle["track"], bundle["album"]
        result = self._find_itunes(track["title"], track["artists"], album.get("title"))
        if not result:
            return
        collection = itunes_collection_info(self.session, result.get("collectionId"), self.market)
        bundle["raw"]["itunes_track"] = result
        bundle["raw"]["itunes_collection"] = collection
        bundle["itunes_url"] = _clean(result.get("trackViewUrl"))
        album["itunes_collection_id"] = result.get("collectionId")
        if collection:
            if collection.get("copyright"):
                album["copyright"] = collection["copyright"]
            if not album.get("label") and collection.get("recordLabel"):
                album["label"] = collection["recordLabel"]
            if not album.get("genres") and collection.get("primaryGenreName"):
                album["genres"] = [collection["primaryGenreName"]]
            if not album.get("total_tracks") and collection.get("trackCount"):
                album["total_tracks"] = collection["trackCount"]
        if not album.get("genres") and result.get("primaryGenreName"):
            album["genres"] = [result["primaryGenreName"]]
        if not track.get("preview_url") and result.get("previewUrl"):
            track["preview_url"] = result["previewUrl"]
            track["preview_source"] = "iTunes"
        elif track.get("preview_url"):
            track["preview_source"] = "Deezer"
        if not track.get("isrc") and result.get("isrc"):
            track["isrc"] = result.get("isrc")
        if collection and not track.get("total_tracks"):
            track["total_tracks"] = collection.get("trackCount")

    def bundle_from_itunes(self, result, spotify=None, song=None):
        """Запасной путь: Deezer не нашёл трек (другой регион) — строим карточку из iTunes."""
        collection = itunes_collection_info(self.session, result.get("collectionId"), self.market)
        spotify = dict(spotify or {})
        if song and song.get("entity") and not spotify.get("resolved_by"):
            spotify["resolved_by"] = ["song.link"]
        resolved_by = spotify.get("resolved_by") or "iTunes"
        if isinstance(resolved_by, (list, tuple)):
            resolved_by = ", ".join(str(part) for part in resolved_by)
        artist_name = _clean(result.get("artistName")) or (spotify.get("artist_hint")) or "Неизвестный исполнитель"
        title = _clean(result.get("trackName")) or "Без названия"
        album_title = _clean(result.get("collectionName")) or "—"
        release_date = (result.get("releaseDate") or "")[:10] or None
        track_count = (collection or {}).get("trackCount") or result.get("trackCount")
        genres = [g for g in [result.get("primaryGenreName")] if g]
        track = {
            "title": title,
            "artists": [artist_name],
            "album_title": album_title,
            "duration_ms": result.get("trackTimeMillis"),
            "track_number": result.get("trackNumber"),
            "disc_number": result.get("discNumber") or 1,
            "total_tracks": track_count,
            "explicit": result.get("trackExplicitness") == "explicit",
            "isrc": _clean(result.get("isrc")),
            "bpm": None,
            "gain": None,
            "rank": None,
            "release_date": release_date,
            "preview_url": _clean(result.get("previewUrl")),
            "deezer_id": None,
            "deezer_url": None,
            "spotify_url": spotify.get("url"),
            "version": None,
            "source": "iTunes",
            "preview_source": "iTunes" if result.get("previewUrl") else None,
        }
        album = {
            "title": album_title,
            "artist": artist_name,
            "release_date": release_date,
            "type": "single" if track_count == 1 else "album",
            "label": _clean(result.get("recordLabel")) or _clean((collection or {}).get("recordLabel")),
            "upc": None,
            "genres": genres,
            "total_tracks": track_count,
            "duration_ms": None,
            "fans": None,
            "contributors": [],
            "deezer_id": None,
            "deezer_url": None,
            "cover_url": None,
            "copyright": _clean((collection or {}).get("copyright")),
            "itunes_collection_id": result.get("collectionId"),
        }
        return {
            "spotify": spotify,
            "sources": {"metadata": "iTunes", "resolver": resolved_by},
            "track": track,
            "album": album,
            "artists": [{
                "name": artist_name,
                "itunes_artist_id": result.get("artistId"),
                "itunes_url": _clean(result.get("artistViewUrl")),
                "deezer_id": None,
                "deezer_url": None,
                "picture_url": None,
                "fans": None,
                "albums": None,
            }],
            "contributors": [],
            "audio_features": None,
            "raw": {
                "songlink": (song or {}).get("entity"),
                "songlink_links": (song or {}).get("links") or {},
                "deezer_track": None,
                "deezer_album": None,
                "deezer_artist": None,
                "itunes_track": result,
                "itunes_collection": collection,
            },
            "itunes_url": _clean(result.get("trackViewUrl")),
        }

    # -- Spotify-ссылка -> bundle -------------------------------------------

    def resolve_spotify_track(self, spotify_id, title_hint=None, artist_hint=None):
        """Определяет трек по ID Spotify без ключей: song.link -> oEmbed -> Deezer/iTunes."""
        spotify_url = "https://open.spotify.com/track/%s" % spotify_id
        spotify = {
            "type": "track", "id": spotify_id, "url": spotify_url,
            "resolved_by": [], "thumbnail_url": None, "oembed_thumbnail": None,
        }
        song = self._songlink(spotify_url)
        entity = (song or {}).get("entity")
        title = artist = isrc = album_title = None
        duration_ms, release_date, thumbnail = None, None, None
        if entity and entity.get("type") in ("song", "track"):
            title = _clean(entity.get("title"))
            artist = _clean(entity.get("artistName"))
            isrc = _clean(entity.get("isrc"))
            duration_ms = entity.get("duration")
            album_title = _clean(entity.get("albumTitle"))
            release_date = _release_date_from_entity(entity)
            thumbnail = _clean(entity.get("thumbnailUrl"))
            spotify["resolved_by"].append("song.link")
            spotify["album_id"] = entity.get("albumId")
            spotify["artist_ids"] = entity.get("artistIds") or []
        if title_hint:
            title = title_hint
        if artist_hint:
            artist = artist_hint
        if not title:
            oembed = self._oembed(spotify_url)
            if oembed:
                title = _clean(oembed.get("title"))
                spotify["oembed_thumbnail"] = _clean(oembed.get("thumbnail_url"))
                spotify["resolved_by"].append("oEmbed Spotify")
        spotify["thumbnail_url"] = thumbnail
        if title:
            spotify["title"] = title
        if artist:
            spotify["artist_hint"] = artist
        if not title:
            raise UserError(
                "Не удалось определить трек по ссылке %s.\n"
                "song.link и oEmbed Spotify не ответили. Укажите название и исполнителя вручную:\n"
                '  python spotify_downloader.py "%s" --artist "Исполнитель" --title "Название"' % (spotify_url, spotify_url)
            )
        if not artist:
            self.log("  Исполнитель по ссылке не определён — ищу только по названию «%s»." % title)
        hints = {
            "title": title, "artist": artist, "isrc": isrc, "duration_ms": duration_ms,
            "release_date": release_date, "album_title": album_title, "artist_hint": artist,
        }
        artist_names = split_artists(artist) if artist else []

        # 1) точное совпадение по ISRC в Deezer (если song.link его отдал)
        item, picked_by = self._deezer_by_isrc(isrc, title, artist_names, album_title), "по ISRC"
        # 2) поиск по названию и исполнителю (Deezer)
        if item is None:
            item, picked_by = self._pick_deezer(title, artist_names, album_title, isrc), "поиск"
        if item is not None:
            self.log("  Найдено в Deezer (%s): %s — %s" % (picked_by, item["artist"]["name"], _full_deezer_title(item)))
            return self.bundle_from_deezer(item["id"], spotify=spotify, song=song, hints=hints)
        # 3) запасной вариант — iTunes
        itunes = self._find_itunes(title, artist_names, album_title)
        if itunes:
            self.log("  Найдено в iTunes: %s — %s" % (itunes.get("artistName"), itunes.get("trackName")))
            return self.bundle_from_itunes(itunes, spotify=spotify, song=song)
        if artist:
            raise UserError(
                "Не удалось найти «%s — %s» ни в Deezer, ни в iTunes.\n"
                "Проверьте название/исполнителя или укажите их вручную (--artist, --title)." % (artist, title)
            )
        # Исполнитель неизвестен (song.link не ответил), поиск дал только чужие/неподходящие треки
        itunes = self._find_itunes(title, [], None)
        if itunes:
            self.log(
                "  Внимание: выбран лучший результат поиска iTunes: %s — %s. "
                "Если это не тот трек, укажите --artist." % (itunes.get("artistName"), itunes.get("trackName"))
            )
            return self.bundle_from_itunes(itunes, spotify=spotify, song=song)
        raise UserError(
            "Не удалось определить исполнителя по ссылке, а поиск только по названию «%s» ничего не дал.\n"
            "Укажите исполнителя вручную: --artist \"Исполнитель\"" % title
        )

    def resolve_search(self, query, artist_hint=None, title_hint=None):
        """Трек из строки «Исполнитель - Название» (или --artist/--title)."""
        query = (query or "").strip()
        artist, title = _clean(artist_hint), _clean(title_hint)
        if query:
            parts = re.split(r"\s+[-–—]\s+", query, maxsplit=1)
            if len(parts) == 2:
                artist = artist or _clean(parts[0])
                title = title or _clean(parts[1])
            else:
                title = title or _clean(query)
        if not title:
            raise UserError('Укажите запрос в виде "Исполнитель - Название" (--search "..." или --artist/--title).')
        hints = {"title": title, "artist": artist, "artist_hint": artist}
        artist_names = split_artists(artist) if artist else []
        item = self._pick_deezer(title, artist_names, None, None)
        spotify = {"type": "search", "id": None, "url": None, "resolved_by": ["поиск"], "artist_hint": artist}
        if item is not None:
            self.log("  Найдено в Deezer: %s — %s" % (item["artist"]["name"], _full_deezer_title(item)))
            return self.bundle_from_deezer(item["id"], spotify=spotify, hints=hints)
        itunes = self._find_itunes(title, artist_names, None)
        if itunes:
            self.log("  Найдено в iTunes: %s — %s" % (itunes.get("artistName"), itunes.get("trackName")))
            return self.bundle_from_itunes(itunes, spotify=spotify)
        raise UserError("Ничего не найдено по запросу «%s»." % (("%s - %s" % (artist, title)) if artist else title))

    # -- альбом -------------------------------------------------------------

    def resolve_spotify_album(self, album_id):
        """Список ID треков Deezer для альбома Spotify (через song.link + поиск альбома в Deezer)."""
        spotify_url = "https://open.spotify.com/album/%s" % album_id
        song = self._songlink(spotify_url)
        entity = (song or {}).get("entity")
        if not entity or entity.get("type") != "album" or not entity.get("title"):
            raise UserError(
                "Не удалось определить альбом по ссылке %s (song.link не ответил).\n"
                "Откройте ссылку и укажите треки по одному." % spotify_url
            )
        title, artist = entity["title"], entity.get("artistName") or ""
        self.log("  Альбом: %s — %s" % (artist or "?", title))
        items = deezer_search_albums(self.session, title, artist or None)
        want_full = norm_text(title)
        want_base = norm_text(base_title(title))
        best, best_score = None, None
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            cand_title = item.get("title") or ""
            t_sim = max(
                similarity(want_full, norm_text(cand_title)),
                similarity(want_base, norm_text(base_title(cand_title))),
            )
            a_sim = artist_similarity(
                (item.get("artist") or {}).get("name") or "", split_artists(artist)
            ) if artist else 0.0
            if t_sim < 0.82 or (artist and a_sim < 0.7):
                continue
            exact = 1 if norm_text(cand_title) == want_full else 0
            score = (exact, round(t_sim, 3), round(a_sim, 3), item.get("nb_tracks") or 0)
            if best_score is None or score > best_score:
                best, best_score = item, score
        if not best:
            raise UserError(
                "Альбом «%s — %s» не найден в Deezer, а без ключей Spotify список треков альбома недоступен.\n"
                "Обработайте треки по одному (ссылки на треки) или укажите название иначе." % (artist or "?", title)
            )
        album = self._dz("/album/%s" % best["id"])
        tracks = ((album or {}).get("tracks") or {}).get("data") or []
        if not tracks:
            listing = self._dz("/album/%s/tracks" % best["id"], {"limit": 300})
            tracks = (listing or {}).get("data") or []
        ids = [t.get("id") for t in tracks if isinstance(t, dict) and t.get("id")]
        if not ids:
            raise UserError("В альбоме «%s» не нашлось треков в Deezer." % title)
        self.log("  В Deezer найден альбом «%s» (%d трек(ов))." % (best.get("title"), len(ids)))
        return ids
