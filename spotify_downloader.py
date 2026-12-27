#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Spotify Track Collector 3.0 — полный трек по ссылке Spotify, без ключей Spotify.
================================================================================

Для ссылки на трек Spotify создаёт папку "Исполнитель - Название", в которой:

  * <папка>.wav   — полный трек в WAV (PCM 16 бит), скачанный по умолчанию;
  * cover.jpg     — обложка 3000x3000;
  * metadata.txt  — все метаданные релиза в читаемом виде;
  * metadata.json — те же данные + сырые ответы использованных сервисов.

Откуда берётся звук (по умолчанию):
  yt-dlp ищет запись на YouTube / YouTube Music и SoundCloud (а также идёт по
  прямым ссылкам song.link на поддерживаемые площадки). Кандидат принимается,
  только если совпали название, исполнитель и длительность релиза — поэтому
  30-секундные превью, обрезанные ролики, live, remix и karaoke отбрасываются.
  Найденный поток ffmpeg конвертирует в WAV PCM 16 бит.

Альтернативы: --audio FILE (взять свой файл), --preview (официальный превью
30 секунд), --no-audio (только метаданные и обложка).

Метаданные и обложка берутся из публичных источников без ключей: song.link +
oEmbed Spotify (что это за трек), Deezer API (метаданные релиза), iTunes
Search/Lookup API (обложка высокого разрешения, copyright).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

try:
    import requests  # noqa: F401  (проверка зависимостей при старте)
except ImportError as _exc:  # pragma: no cover
    sys.stderr.write(
        "Не установлены зависимости (%s).\n"
        "Выполните: python -m pip install -r requirements.txt\n" % _exc
    )
    raise SystemExit(2)

from audio_source import (
    FullTrackDownloader,
    _is_pcm_wav,
    attach_audio,
    attach_preview,
    duration_matches,
    find_ffmpeg,
    format_seconds,
    wav_info,
    ytdlp_available,
)
from catalog import Catalog
from keyless import (
    COVER_SIZE,
    RELEASE_TYPES,
    UserError,
    cover_note,
    make_session,
)

SCRIPT_DIR = Path(__file__).resolve().parent
MAX_NAME_LEN = 120
VERSION = "3.0"


def _configure_stdout():
    """Чтобы консоль Windows не падала на символах вне кодировки."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass


def load_dotenv(path):
    """Мини-замена python-dotenv: читает KEY=VALUE из .env рядом со скриптом."""
    path = Path(path)
    if not path.is_file():
        return
    try:
        content = path.read_text(encoding="utf-8-sig")
    except OSError:
        return
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


# --------------------------------------------------------------------------
# Разбор ссылки и имён файлов
# --------------------------------------------------------------------------

_SPOTIFY_URL_RE = re.compile(
    r"(?:https?://)?(?:open|play)\.spotify\.com/"
    r"(?:intl-[a-zA-Z]{2,5}(?:-[a-zA-Z]{2,4})?/)?"
    r"(?:embed/)?(track|album|playlist)/([A-Za-z0-9]{22})",
    re.IGNORECASE,
)
_SPOTIFY_URI_RE = re.compile(r"spotify:(track|album|playlist):([A-Za-z0-9]{22})", re.IGNORECASE)

PLAYLIST_HELP = (
    "Плейлисты без ключей Spotify не поддерживаются: song.link и oEmbed не отдают "
    "список треков плейлиста, а Spotify Web API требует Premium-подписку у владельца приложения.\n"
    "Обрабатывайте треки по одному (ссылки на треки) или укажите ссылку на альбом."
)


def parse_spotify_link(text):
    """Возвращает (kind, id) из ссылки open.spotify.com/... или spotify:track:..."""
    text = (text or "").strip()
    match = _SPOTIFY_URL_RE.search(text) or _SPOTIFY_URI_RE.search(text)
    if not match:
        raise UserError(
            "Не удалось распознать ссылку Spotify.\n"
            "Пример: https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT\n"
            "Поддерживаются ссылки на трек и альбом."
        )
    return match.group(1).lower(), match.group(2)


def looks_like_spotify(text):
    return bool(_SPOTIFY_URL_RE.search(text or "") or _SPOTIFY_URI_RE.search(text or ""))


_ILLEGAL_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *("COM%d" % i for i in range(1, 10)),
    *("LPT%d" % i for i in range(1, 10)),
}


def sanitize_filename(name, max_len=MAX_NAME_LEN):
    """Делает безопасное имя папки/файла для Windows, macOS и Linux."""
    cleaned = _ILLEGAL_CHARS_RE.sub("_", str(name))
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        cleaned = "track"
    if cleaned.split(".")[0].upper() in _WINDOWS_RESERVED:
        cleaned = "_" + cleaned
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" .")
    return cleaned or "track"


# --------------------------------------------------------------------------
# Текстовая карточка метаданных
# --------------------------------------------------------------------------


def format_duration(ms):
    if ms is None:
        return "—"
    total_seconds = int(round(float(ms) / 1000.0))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return "%d:%02d:%02d" % (hours, minutes, seconds)
    return "%d:%02d" % (minutes, seconds)


def _fmt_int(value):
    if value is None:
        return "—"
    try:
        return "{:,}".format(int(value)).replace(",", " ")
    except (TypeError, ValueError):
        return str(value)


def _release_type(value):
    if not value:
        return "—"
    return RELEASE_TYPES.get(str(value).lower(), str(value))


def purchase_links(title, artist_names, isrc=None, itunes_url=None):
    """Ссылки, где трек можно легально купить/скачать без DRM или послушать."""
    query = urllib.parse.quote_plus(("%s %s" % (" ".join(artist_names), title)).strip())
    links = [
        ("Apple Music / iTunes Store", itunes_url or ("https://music.apple.com/us/search?term=" + query)),
        ("Bandcamp", "https://bandcamp.com/search?q=" + query),
        ("Qobuz", "https://www.qobuz.com/us-en/search?q=" + query),
        ("7digital", "https://uk.7digital.com/search?q=" + query),
        ("Beatport", "https://www.beatport.com/search?q=" + query),
        ("Deezer", "https://www.deezer.com/search/" + urllib.parse.quote(("%s %s" % (" ".join(artist_names), title)).strip())),
    ]
    if isrc:
        links.append(("Поиск по ISRC (ISRC Search)", "https://isrcsearch.ifpi.org/#!/search?isrcCode=" + urllib.parse.quote(isrc)))
    return links


def render_metadata_text(
    bundle, cover_info, audio_info, folder_name, links,
    audio_error=None, audio_skipped=False, preview_requested=False,
):
    track = bundle["track"]
    album = bundle.get("album") or {}
    artists = bundle.get("artists") or []
    contributors = bundle.get("contributors") or []
    sources = bundle.get("sources") or {}
    spotify = bundle.get("spotify") or {}

    title = track.get("title") or "—"
    artist_names = track.get("artists") or []
    album_name = album.get("title") or track.get("album_title") or "—"
    release_date = album.get("release_date") or track.get("release_date")
    total_tracks = album.get("total_tracks") or track.get("total_tracks")
    track_url = track.get("spotify_url") or spotify.get("url")
    album_spotify_url = ("https://open.spotify.com/album/%s" % spotify["album_id"]) if spotify.get("album_id") else None

    width = 25
    out = []

    def section(name):
        out.append("")
        out.append(name)
        out.append("-" * 66)

    def kv(label, value, indent=0):
        pad = " " * indent
        label_text = label + ":"
        shown = value if value not in (None, "") else "—"
        if len(label_text) + 1 < width - indent:
            out.append("%s%s %s" % (pad, ("%-" + str(width - indent) + "s") % label_text, shown))
        else:
            out.append("%s%s %s" % (pad, label_text, shown))

    out.append("=" * 66)
    out.append(" МЕТАДАННЫЕ ТРЕКА")
    out.append("=" * 66)
    out.append("Папка: %s" % folder_name)
    resolver = sources.get("resolver")
    if isinstance(resolver, (list, tuple)):
        resolver = ", ".join(str(part) for part in resolver)
    parts = []
    for part in (resolver, sources.get("metadata")):
        if part and part not in parts:
            parts.append(part)
    parts.append("iTunes (обложка/copyright)")
    out.append("Источники: %s" % " + ".join(parts))
    out.append("Ключи Spotify и подписка не использовались.")

    # --- ТРЕК -------------------------------------------------------------
    section("ТРЕК")
    kv("Название", title)
    kv("Исполнители", ", ".join(artist_names) or "—")
    kv("Альбом", album_name)
    kv("Тип релиза", _release_type(album.get("type")))
    kv("Дата релиза", release_date)
    kv("Лейбл", album.get("label"))
    track_number = track.get("track_number")
    disc_number = track.get("disc_number") or 1
    if track_number:
        position = str(track_number)
        if total_tracks:
            position += " из %s" % total_tracks
        if disc_number > 1:
            position += " (диск %s)" % disc_number
    else:
        position = None
    kv("Номер трека", position)
    duration_ms = track.get("duration_ms")
    kv(
        "Длительность",
        "%s (%s мс)" % (format_duration(duration_ms), int(duration_ms)) if duration_ms else None,
    )
    explicit = track.get("explicit")
    kv("Explicit", ("Да" if explicit else "Нет") if explicit is not None else None)
    kv("ISRC", track.get("isrc"))
    kv("UPC релиза", album.get("upc"))
    kv("BPM", ("%.1f" % track["bpm"]) if isinstance(track.get("bpm"), (int, float)) and track.get("bpm") else None)
    kv("ReplayGain", ("%.2f дБ" % track["gain"]) if isinstance(track.get("gain"), (int, float)) and track.get("gain") else None)
    rank = track.get("rank")
    kv("Популярность Deezer", "%s / 1 000 000" % _fmt_int(rank) if rank is not None else None)
    kv("Версия", track.get("version"))
    kv("ID трека Deezer", track.get("deezer_id"))
    kv("Ссылка Deezer", track.get("deezer_url"))
    kv("Ссылка Spotify", track_url)
    kv("Ссылка iTunes", bundle.get("itunes_url"))
    preview_url = track.get("preview_url")
    kv("Превью (30 сек)", preview_url or "нет")

    # --- АЛЬБОМ -----------------------------------------------------------
    section("АЛЬБОМ / РЕЛИЗ")
    kv("Название", album_name)
    kv("Исполнитель", album.get("artist") or ", ".join(artist_names) or "—")
    kv("Тип релиза", _release_type(album.get("type")))
    kv("Дата релиза", release_date)
    kv("Треков в релизе", total_tracks)
    album_duration = album.get("duration_ms")
    kv("Длительность", format_duration(album_duration) if album_duration else None)
    kv("Лейбл", album.get("label"))
    kv("UPC", album.get("upc"))
    kv("Жанры", ", ".join(album.get("genres") or []) or None)
    kv("Поклонников (Deezer)", _fmt_int(album.get("fans")) if album.get("fans") is not None else None)
    kv("ID альбома Deezer", album.get("deezer_id"))
    kv("Ссылка Deezer", album.get("deezer_url"))
    kv("Ссылка Spotify", album_spotify_url)
    kv("ID альбома iTunes", album.get("itunes_collection_id"))
    copyright_text = album.get("copyright")
    if copyright_text:
        out.append("%s" % (("%-" + str(width) + "s") % "Права (copyright):"))
        out.append("    %s" % copyright_text)
    if album.get("contributors"):
        out.append("%s" % (("%-" + str(width) + "s") % "Участники релиза:"))
        for person in album["contributors"]:
            role = (" — %s" % person["role"]) if person.get("role") else ""
            out.append("    %s%s" % (person.get("name") or "—", role))

    # --- ИСПОЛНИТЕЛИ ------------------------------------------------------
    section("ИСПОЛНИТЕЛИ")
    if not artists:
        out.append("  нет данных")
    for artist in artists:
        out.append("  %s" % (artist.get("name") or "—"))
        kv("ID Deezer", artist.get("deezer_id"), indent=4)
        kv("Ссылка Deezer", artist.get("deezer_url"), indent=4)
        kv("Ссылка Spotify", artist.get("spotify_url"), indent=4)
        kv("Поклонников", _fmt_int(artist.get("fans")) if artist.get("fans") is not None else "—", indent=4)
        kv("Альбомов", artist.get("albums") if artist.get("albums") is not None else "—", indent=4)
        kv("Фото", artist.get("picture_url"), indent=4)

    # --- УЧАСТНИКИ ЗАПИСИ --------------------------------------------------
    if contributors:
        section("УЧАСТНИКИ ЗАПИСИ")
        for person in contributors:
            role = (" — %s" % person["role"]) if person.get("role") else ""
            out.append("  %s%s" % (person.get("name") or "—", role))

    # --- ИСТОЧНИКИ --------------------------------------------------------
    section("ИСТОЧНИКИ ДАННЫХ")
    kv("Определение трека", sources.get("resolver") or "—")
    kv("Метаданные релиза", sources.get("metadata") or "—")
    kv("Обложка и copyright", "iTunes Search/Lookup API (дополняет Deezer)")
    kv("Ключи Spotify", "не требуются")

    # --- ФАЙЛЫ ------------------------------------------------------------
    section("ФАЙЛЫ")
    if audio_info:
        kv("Аудио", audio_info.get("file") or "—")
    elif audio_error:
        kv("Аудио", "не добавлено (полный трек не скачан)")
    elif audio_skipped:
        kv("Аудио", "не добавлено (--no-audio)")
    else:
        kv("Аудио", "не добавлено (см. раздел ниже)")
    if cover_info:
        kv("Обложка", "cover.jpg %dx%d (%s)" % (COVER_SIZE, COVER_SIZE, cover_info["note"]))
    else:
        kv("Обложка", "не найдена")
    kv("Метаданные", "metadata.txt (этот файл), metadata.json (полные данные API)")
    if audio_info:
        channels = audio_info.get("channels")
        channels_text = {1: "моно", 2: "стерео"}.get(channels, "%s кан." % channels)
        out.append(
            "    WAV, PCM %s бит, %s Гц, %s, %s, %.1f МБ"
            % (
                audio_info.get("sample_width_bits", 16),
                audio_info.get("sample_rate"),
                channels_text,
                format_duration(audio_info.get("duration_sec", 0) * 1000),
                audio_info.get("size_bytes", 0) / (1024.0 * 1024.0),
            )
        )
        kind = audio_info.get("kind")
        if kind == "preview":
            type_text = "официальный превью 30 сек"
        elif audio_info.get("platform"):
            type_text = "полный трек, источник — %s" % audio_info["platform"]
        else:
            type_text = "полный трек из вашего файла"
        kv("Тип аудио", type_text)
        kv("Источник аудио", audio_info.get("source"))
        if audio_info.get("source_url"):
            kv("Ссылка на источник", audio_info["source_url"])
        if audio_info.get("source_uploader"):
            kv("Канал / загрузчик", audio_info["source_uploader"])
        if audio_info.get("original_format"):
            kv("Оригинал", audio_info["original_format"])
        if audio_info.get("match_score") is not None:
            kv("Оценка совпадения", "%.2f" % audio_info["match_score"])
        if audio_info.get("duration_diff_sec") is not None:
            kv("Отклонение длительности", "%+.2f с" % audio_info["duration_diff_sec"])
        if audio_info.get("origin"):
            kv("Как найден", audio_info["origin"])
        kv("Обработка", audio_info.get("mode"))
    else:
        section("АУДИО НЕ ДОБАВЛЕНО")
        if audio_error and preview_requested:
            out.append("  Превью не добавлено:")
            for line in str(audio_error).splitlines():
                out.append("    %s" % line)
            out.append("")
            out.append("  Что можно сделать:")
            out.append("    1. Повторить запуск позже — сервис превью мог быть временно недоступен.")
            out.append("    2. Указать свой аудиофайл (WAV, FLAC, MP3, M4A, OGG...):")
            out.append('         python spotify_downloader.py "%s" --audio "путь\\к\\файлу"' % (track_url or "ССЫЛКА"))
            out.append("    3. Попробовать скачать полный трек (запуск без --preview):")
            out.append('         python spotify_downloader.py "%s"' % (track_url or "ССЫЛКА"))
        elif audio_error:
            out.append("  Полный трек скачать не удалось:")
            for line in str(audio_error).splitlines():
                out.append("    %s" % line)
            out.append("")
            out.append("  Что можно сделать:")
            out.append("    1. Повторить запуск позже — источник мог быть временно недоступен.")
            out.append("    2. Указать свой аудиофайл (WAV, FLAC, MP3, M4A, OGG...):")
            out.append('         python spotify_downloader.py "%s" --audio "путь\\к\\файлу"' % (track_url or "ССЫЛКА"))
            out.append("    3. Сохранить официальный 30-секундный превью:")
            out.append('         python spotify_downloader.py "%s" --preview' % (track_url or "ССЫЛКА"))
        elif audio_skipped:
            out.append("  Аудио не запрашивалось (--no-audio): в папке только метаданные и обложка.")
            out.append("  Чтобы скачать полный трек в WAV, запустите без --no-audio:")
            out.append('         python spotify_downloader.py "%s"' % (track_url or "ССЫЛКА"))
        else:
            out.append("  Аудио не добавлено.")
        out.append("")
        out.append("  Где ещё можно купить или послушать трек:")
        for store, url in links:
            out.append("    - %s: %s" % (store, url))

    out.append("")
    return "\n".join(out)


def build_metadata_json(bundle, cover_info, audio_info, folder_name, links, market, audio_error=None):
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": "song.link + oEmbed Spotify + Deezer API + iTunes Search API (без ключей Spotify)",
        "market": market,
        "folder": folder_name,
        "sources": bundle.get("sources"),
        "spotify": bundle.get("spotify"),
        "track": bundle.get("track"),
        "album": bundle.get("album"),
        "artists": bundle.get("artists") or [],
        "contributors": bundle.get("contributors") or [],
        "audio_features": bundle.get("audio_features"),
        "itunes_url": bundle.get("itunes_url"),
        "cover": cover_info,
        "audio": audio_info or {"file": None, "status": "не добавлен"},
        "audio_error": audio_error,
        "purchase_links": [{"store": store, "url": url} for store, url in links],
        "raw": bundle.get("raw") or {},
    }


# --------------------------------------------------------------------------
# Основной сценарий обработки трека
# --------------------------------------------------------------------------


def process_track(
    catalog,
    bundle,
    out_root,
    market="US",
    audio_path=None,
    preview=False,
    ffmpeg=None,
    skip_cover=False,
    log=print,
    downloader=None,
    no_audio=False,
):
    track = bundle["track"]
    title = track.get("title") or "Без названия"
    artist_names = [name for name in (track.get("artists") or []) if name] or ["Неизвестный исполнитель"]
    folder_name = sanitize_filename("%s - %s" % (", ".join(artist_names), title))
    track_dir = Path(out_root) / folder_name
    track_dir.mkdir(parents=True, exist_ok=True)
    log("Папка: %s" % track_dir)

    # --- обложка ----------------------------------------------------------
    cover_info = None
    if skip_cover:
        log("Обложка пропущена (--no-cover).")
    else:
        log("Подбираю обложку 3000x3000 (iTunes -> Deezer -> Spotify)...")
        try:
            cover = catalog.cover_for_bundle(bundle, log=log)
        except Exception as exc:  # обложка не должна срывать весь процесс
            cover = None
            log("  Предупреждение: не удалось подготовить обложку (%s)." % exc)
        if cover is not None:
            note = cover_note(cover)
            cover_path = track_dir / "cover.jpg"
            cover["image"].save(cover_path, "JPEG", quality=92, optimize=True, progressive=True)
            cover_info = {
                "file": cover_path.name,
                "source": cover["source"],
                "source_url": cover["url"],
                "original_width": cover["original_size"][0],
                "original_height": cover["original_size"][1],
                "width": COVER_SIZE,
                "height": COVER_SIZE,
                "upscaled": cover["upscaled"],
                "note": note,
            }
            log("  cover.jpg сохранена (%s)" % note)
        else:
            log("  Обложка не найдена — cover.jpg не создан.")

    # --- аудио ------------------------------------------------------------
    full_audio = track_dir / ("%s.wav" % folder_name)
    preview_audio = track_dir / ("%s (preview 30s).wav" % folder_name)
    expected_sec = None
    if track.get("duration_ms"):
        try:
            expected_sec = float(track["duration_ms"]) / 1000.0
        except (TypeError, ValueError):
            expected_sec = None
    audio_info = None
    audio_error = None
    audio_skipped = False

    if audio_path is not None:
        log("Готовлю аудио из вашего файла: %s" % audio_path)
        audio_info = attach_audio(audio_path, full_audio, ffmpeg=ffmpeg)
        audio_info["file"] = full_audio.name
        audio_info["kind"] = "full"
        log(
            "  %s готов: WAV, %s Гц, %s бит, %.1f МБ"
            % (
                full_audio.name,
                audio_info["sample_rate"],
                audio_info["sample_width_bits"],
                audio_info["size_bytes"] / (1024.0 * 1024.0),
            )
        )
    elif preview:
        preview_url = track.get("preview_url")
        if preview_url:
            log("Скачиваю официальный 30-секундный превью (источник: %s)..." % (track.get("preview_source") or "Deezer/iTunes"))
            try:
                audio_info = attach_preview(catalog.session, preview_url, preview_audio, ffmpeg=ffmpeg)
                audio_info["file"] = preview_audio.name
                log("  %s готов: WAV-превью, %.1f сек, %.1f МБ" % (
                    preview_audio.name, audio_info["duration_sec"], audio_info["size_bytes"] / (1024.0 * 1024.0)))
            except UserError as exc:
                audio_error = str(exc)
                log("  Превью не добавлено: %s" % exc)
        else:
            audio_error = "Официальный превью для этого трека недоступен."
            log("  Официальный превью для этого трека недоступен — аудио не добавлено.")
    elif no_audio:
        audio_skipped = True
        log("Аудио пропущено (--no-audio).")
    else:
        if full_audio.is_file() and _is_pcm_wav(full_audio):
            try:
                existing_info = wav_info(full_audio)
            except Exception:
                existing_info = None
            if existing_info and duration_matches(existing_info.get("duration_sec"), expected_sec):
                existing_info.update({
                    "file": full_audio.name,
                    "kind": "full",
                    "source": "файл уже был в папке",
                    "mode": "Существующий WAV (PCM), оставлен без изменений",
                    "size_bytes": full_audio.stat().st_size,
                })
                audio_info = existing_info
                log("  Найден ранее скачанный WAV (%s) — оставляю как есть." % format_seconds(existing_info["duration_sec"]))
            else:
                # Обрезанный или чужой WAV в папке трека не отдаём как полный трек — заменяем.
                found_text = format_seconds(existing_info.get("duration_sec")) if existing_info else "файл не читается"
                try:
                    full_audio.unlink()
                except OSError as exc:
                    audio_error = "Не удалось заменить старый WAV %s: %s" % (full_audio.name, exc)
                    log("  " + audio_error)
                else:
                    log("  Прежний WAV не совпал по длительности (%s вместо %s) — скачиваю заново."
                        % (found_text, format_seconds(expected_sec)))
        if audio_info is None and audio_error is None:
            if not ffmpeg:
                audio_error = (
                    "Для преобразования в WAV нужен ffmpeg, но он не найден.\n"
                    "Установите его командой: python -m pip install imageio-ffmpeg"
                )
                log("  " + audio_error.splitlines()[0])
            else:
                log("Скачиваю полный трек и сохраняю в WAV (источники: YouTube, SoundCloud)...")
                active_downloader = downloader if downloader is not None else FullTrackDownloader(log=log)
                try:
                    audio_info = active_downloader.download(bundle, full_audio, ffmpeg=ffmpeg)
                    audio_info["file"] = full_audio.name
                    log(
                        "  %s готов: WAV, %s Гц, %s бит, %s, %.1f МБ (источник: %s)"
                        % (
                            full_audio.name,
                            audio_info["sample_rate"],
                            audio_info["sample_width_bits"],
                            format_seconds(audio_info.get("duration_sec")),
                            audio_info["size_bytes"] / (1024.0 * 1024.0),
                            audio_info.get("platform") or audio_info.get("source"),
                        )
                    )
                except UserError as exc:
                    audio_error = str(exc)
                    log("  Полный трек не скачан:")
                    for line in audio_error.splitlines():
                        log("    %s" % line)

    # --- метаданные -------------------------------------------------------
    links = purchase_links(title, artist_names, isrc=track.get("isrc"), itunes_url=bundle.get("itunes_url"))
    metadata_text = render_metadata_text(
        bundle, cover_info, audio_info, folder_name, links,
        audio_error=audio_error, audio_skipped=audio_skipped, preview_requested=preview,
    )
    (track_dir / "metadata.txt").write_text(metadata_text, encoding="utf-8")
    metadata_json = build_metadata_json(
        bundle, cover_info, audio_info, folder_name, links, market, audio_error=audio_error,
    )
    (track_dir / "metadata.json").write_text(
        json.dumps(metadata_json, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    log("  metadata.txt и metadata.json сохранены.")

    # --- итог -------------------------------------------------------------
    track_url = track.get("spotify_url") or "ССЫЛКА"
    log("")
    log("Готово: %s" % track_dir)
    if audio_info:
        log("  - %s" % audio_info["file"])
    elif audio_skipped:
        log("  - аудио пропущено (--no-audio)")
    else:
        log("  - аудио НЕ скачано (см. metadata.txt)")
    if cover_info:
        log("  - cover.jpg")
    elif skip_cover:
        log("  - cover.jpg (пропущена, --no-cover)")
    else:
        log("  - cover.jpg (не найдена)")
    log("  - metadata.txt, metadata.json")
    if audio_info is None and not audio_skipped:
        log("")
        if preview:
            log("Превью не скачано%s" % (":" if audio_error else "."))
            if audio_error:
                for line in audio_error.splitlines():
                    log("  %s" % line)
            log("")
            log("Повторите запуск позже, добавьте свой файл или попробуйте полный трек:")
            log('  python spotify_downloader.py "%s" --audio "путь\\к\\файлу.flac"' % track_url)
            log('  python spotify_downloader.py "%s"' % track_url)
        else:
            log("Полный трек не скачан%s" % (":" if audio_error else "."))
            if audio_error:
                for line in audio_error.splitlines():
                    log("  %s" % line)
            log("")
            log("Повторите запуск позже или добавьте звук вручную:")
            log('  python spotify_downloader.py "%s" --audio "путь\\к\\файлу.flac"' % track_url)
            log('  python spotify_downloader.py "%s" --preview' % track_url)

    return {
        "folder": str(track_dir),
        "folder_name": folder_name,
        "bundle": bundle,
        "cover": cover_info,
        "audio": audio_info,
        "audio_error": audio_error,
        "audio_skipped": audio_skipped,
    }


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def build_parser():
    parser = argparse.ArgumentParser(
        prog="spotify_downloader.py",
        description=(
            "По ссылке на трек Spotify создаёт папку «Исполнитель - Название»: полный трек в WAV (PCM 16 бит), "
            "обложка cover.jpg 3000x3000, metadata.txt и metadata.json. Звук по умолчанию скачивается через "
            "yt-dlp (YouTube, SoundCloud) с проверкой названия, исполнителя и длительности. "
            "Ключи Spotify и подписка НЕ нужны."
        ),
        epilog=(
            "Примеры:\n"
            '  python spotify_downloader.py "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT"\n'
            '  python spotify_downloader.py "https://open.spotify.com/track/..." --out "D:\\Music\\Spotify"\n'
            '  python spotify_downloader.py "https://open.spotify.com/track/..." --audio "D:\\music\\track.flac"\n'
            '  python spotify_downloader.py "https://open.spotify.com/track/..." --preview\n'
            '  python spotify_downloader.py "https://open.spotify.com/track/..." --no-audio\n'
            '  python spotify_downloader.py --search "Rick Astley - Never Gonna Give You Up"\n'
            '  python spotify_downloader.py "https://open.spotify.com/album/..." --out "D:\\Music\\Spotify"\n'
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("link", nargs="?", help="ссылка на трек или альбом Spotify (или строка «Исполнитель - Название»)")
    parser.add_argument(
        "--search", metavar="QUERY",
        help='найти трек без ссылки Spotify: "Исполнитель - Название"',
    )
    parser.add_argument("--artist", metavar="NAME", help="исполнитель вручную (если ссылка не определилась или неверна)")
    parser.add_argument("--title", metavar="NAME", help="название вручную (если ссылка не определилась или неверна)")
    audio_group = parser.add_mutually_exclusive_group()
    audio_group.add_argument(
        "--audio", metavar="FILE",
        help="взять звук из своего файла (WAV/FLAC/MP3/M4A/OGG...) вместо скачивания и сохранить как WAV",
    )
    audio_group.add_argument(
        "--preview", action="store_true",
        help="вместо полного трека скачать официальный 30-секундный превью (Deezer/iTunes) в WAV",
    )
    audio_group.add_argument(
        "--no-audio", action="store_true",
        help="не скачивать звук: только metadata.txt/json и обложка",
    )
    parser.add_argument(
        "--cookies", metavar="FILE",
        help="cookies.txt для yt-dlp (нужен, если YouTube требует «Sign in to confirm you're not a bot»)",
    )
    parser.add_argument(
        "--out", metavar="DIR", default="downloads",
        help="куда сохранять папки с треками (по умолчанию: ./downloads)",
    )
    parser.add_argument(
        "--market", default=None,
        help="код страны для iTunes/Deezer, например US, RU, GB, DE (по умолчанию US или SPOTIFY_MARKET из .env)",
    )
    parser.add_argument("--no-cover", action="store_true", help="не искать и не сохранять обложку")
    parser.add_argument("--version", action="version", version="Spotify Track Collector %s (без ключей Spotify)" % VERSION)
    return parser


def main(argv=None):
    _configure_stdout()
    load_dotenv(SCRIPT_DIR / ".env")
    args = build_parser().parse_args(argv)

    link = (args.link or "").strip().strip('"').strip("'")
    search = (args.search or "").strip()
    if link and search:
        print("Ошибка: укажите что-то одно — ссылку Spotify или --search.")
        return 2
    if not link and not search:
        try:
            entered = input("Вставьте ссылку на трек Spotify или строку «Исполнитель - Название»: ")
        except (EOFError, KeyboardInterrupt):
            print()
            return 130
        entered = (entered or "").strip().strip('"').strip("'")
        if not entered:
            print("Ошибка: ничего не указано.")
            return 2
        if looks_like_spotify(entered):
            link = entered
        else:
            search = entered

    kind, spotify_id = None, None
    if link:
        try:
            kind, spotify_id = parse_spotify_link(link)
        except UserError as exc:
            print("Ошибка: %s" % exc)
            return 2
        if kind == "playlist":
            print("Ошибка: %s" % PLAYLIST_HELP)
            return 2

    single_track = (kind == "track") or (kind is None and bool(search))
    audio_path = None
    if args.audio:
        audio_arg = args.audio.strip().strip('"').strip("'")
        audio_path = Path(audio_arg).expanduser()
        if not audio_arg or not audio_path.is_file():
            print("Ошибка: аудиофайл не найден: %s" % audio_path)
            return 2
    if (audio_path is not None or args.preview) and not single_track:
        print("Ошибка: --audio и --preview поддерживаются только для одного трека (ссылка на трек или --search).")
        return 2

    wants_full = audio_path is None and not args.preview and not args.no_audio

    ffmpeg = find_ffmpeg()
    if audio_path is not None and audio_path.suffix.lower() != ".wav" and not ffmpeg:
        print(
            "Ошибка: для конвертации в WAV нужен ffmpeg, но он не найден.\n"
            "Установите его командой: python -m pip install imageio-ffmpeg"
        )
        return 2
    if (args.preview or wants_full) and not ffmpeg:
        print(
            "Ошибка: для сохранения звука в WAV нужен ffmpeg, но он не найден.\n"
            "Установите его командой: python -m pip install imageio-ffmpeg"
        )
        return 2
    cookies_path = None
    if args.cookies:
        cookies_path = Path(args.cookies.strip().strip('"').strip("'")).expanduser()
        if not cookies_path.is_file():
            print("Ошибка: файл cookies не найден: %s" % cookies_path)
            return 2
    if wants_full and not ytdlp_available():
        print(
            "Ошибка: не установлен yt-dlp — без него полный трек не скачать.\n"
            "Выполните: python -m pip install -r requirements.txt (или запустите run.bat).\n"
            "Либо укажите свой файл (--audio), превью (--preview) или --no-audio."
        )
        return 2
    downloader = FullTrackDownloader(log=print, cookies=cookies_path) if wants_full else None

    market = (args.market or os.environ.get("SPOTIFY_MARKET") or "US").strip().upper() or "US"
    out_root = Path(args.out).expanduser().resolve()
    session = make_session()
    catalog = Catalog(session, market=market, log=print)

    try:
        if search:
            print("\nИщу трек: %s" % search)
            bundle = catalog.resolve_search(search, artist_hint=args.artist, title_hint=args.title)
            result = process_track(
                catalog, bundle, out_root, market,
                audio_path=audio_path, preview=args.preview, ffmpeg=ffmpeg, skip_cover=args.no_cover,
                downloader=downloader, no_audio=args.no_audio,
            )
            return 0 if (result["audio"] is not None or args.no_audio) else 1

        if kind == "track":
            print("\nОпределяю трек по ссылке Spotify (без ключей и подписки)...")
            bundle = catalog.resolve_spotify_track(spotify_id, title_hint=args.title, artist_hint=args.artist)
            result = process_track(
                catalog, bundle, out_root, market,
                audio_path=audio_path, preview=args.preview, ffmpeg=ffmpeg, skip_cover=args.no_cover,
                downloader=downloader, no_audio=args.no_audio,
            )
            return 0 if (result["audio"] is not None or args.no_audio) else 1

        # kind == "album"
        print("\nПолучаю список треков альбома (song.link + Deezer, без ключей Spotify)...")
        track_ids = list(dict.fromkeys(catalog.resolve_spotify_album(spotify_id)))
        if not track_ids:
            print("Ошибка: в альбоме не нашлось треков.")
            return 1
        print("Треков к обработке: %d" % len(track_ids))
        print("Результаты: %s" % out_root)
        done = 0
        failed = 0
        for index, deezer_track_id in enumerate(track_ids, 1):
            print("\n[%d/%d]" % (index, len(track_ids)))
            try:
                bundle = catalog.bundle_from_deezer(deezer_track_id)
                result = process_track(
                    catalog, bundle, out_root, market,
                    ffmpeg=ffmpeg, skip_cover=args.no_cover,
                    downloader=downloader, no_audio=args.no_audio,
                )
                if result["audio"] is not None or args.no_audio:
                    done += 1
                else:
                    failed += 1
                    print("  Аудио не скачано: %s" % (result["audio_error"] or "полный трек не найден"))
            except UserError as exc:
                failed += 1
                print("  Ошибка для трека Deezer %s: %s" % (deezer_track_id, exc))
        print("\nИтого: успешно %d, с ошибками %d. Папка результатов: %s" % (done, failed, out_root))
        return 0 if failed == 0 else 1
    except UserError as exc:
        print("\nОшибка: %s" % exc)
        return 1
    except OSError as exc:
        print("\nОшибка файловой системы: %s" % exc)
        return 1
    except KeyboardInterrupt:
        print("\nПрервано пользователем.")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
