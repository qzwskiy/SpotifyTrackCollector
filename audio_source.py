# -*- coding: utf-8 -*-
"""
Полный звук трека: поиск источника, скачивание через yt-dlp и сохранение в WAV.

Источники полного аудио — площадки, которые отдаёт yt-dlp без ключей и аккаунтов:
YouTube / YouTube Music, SoundCloud, а также прямые ссылки song.link на
поддерживаемые площадки (Bandcamp, Audius, Vimeo, Dailymotion, OK.ru, VK).

Кандидат принимается только если:
  * длительность записи совпадает с длительностью релиза из метаданных
    (отсекает 30-секундные превью, обрезанные ролики и длинные миксы);
  * название совпадает с названием трека;
  * в названии или на канале есть исполнитель;
  * в названии нет чужих версий (live, remix, karaoke, cover, sped up...).

Итоговый файл — WAV PCM 16 бит; исходный поток конвертируется ffmpeg.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import wave
from pathlib import Path

import requests

from keyless import UserError, artist_similarity, base_title, norm_artist, norm_text, similarity

# --------------------------------------------------------------------------
# WAV: ffmpeg, проверка, конвертация
# --------------------------------------------------------------------------


def find_ffmpeg():
    """ffmpeg из PATH или встроенный в pip-пакет imageio-ffmpeg."""
    executable = shutil.which("ffmpeg")
    if executable:
        return executable
    try:
        import imageio_ffmpeg  # зависимость из requirements.txt

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def _is_pcm_wav(path):
    try:
        with wave.open(str(path), "rb") as reader:
            return (
                reader.getnchannels() >= 1
                and reader.getsampwidth() in (1, 2, 3, 4)
                and reader.getnframes() > 0
            )
    except Exception:
        return False


def _is_pcm16_wav(path):
    try:
        with wave.open(str(path), "rb") as reader:
            return (
                reader.getnchannels() >= 1
                and reader.getsampwidth() == 2
                and reader.getnframes() > 0
            )
    except Exception:
        return False


def wav_info(path):
    with wave.open(str(path), "rb") as reader:
        channels = reader.getnchannels()
        sample_width = reader.getsampwidth()
        sample_rate = reader.getframerate()
        frames = reader.getnframes()
    return {
        "channels": channels,
        "sample_width_bits": sample_width * 8,
        "sample_rate": sample_rate,
        "frames": frames,
        "duration_sec": round(frames / float(sample_rate), 3) if sample_rate else 0.0,
    }


def attach_audio(source, destination, ffmpeg=None):
    """
    Сохраняет аудио как WAV (PCM 16 бит):
      * WAV PCM 16 бит копируется как есть (или остаётся на месте, если это тот же файл);
      * всё остальное (FLAC, MP3, M4A, OGG, WebM, 24/32-бит WAV и т.п.) конвертируется ffmpeg.
    """
    source = Path(source)
    destination = Path(destination)
    if not source.is_file():
        raise UserError("Аудиофайл не найден: %s" % source)

    same_file = source.resolve() == destination.resolve()
    source_is_wav16 = source.suffix.lower() == ".wav" and _is_pcm16_wav(source)

    if same_file and source_is_wav16:
        mode_note = "WAV (PCM 16 бит) уже лежит в папке трека, оставлен без изменений"
    elif source_is_wav16:
        try:
            destination.unlink()
        except FileNotFoundError:
            pass
        shutil.copyfile(source, destination)
        mode_note = "WAV (PCM 16 бит) скопирован без перекодирования"
    else:
        if not ffmpeg:
            raise UserError(
                "Для конвертации в WAV нужен ffmpeg, но он не найден.\n"
                "Установите его командой: python -m pip install imageio-ffmpeg"
            )
        temp_output = destination.with_name(destination.name + ".part.wav")
        try:
            temp_output.unlink()
        except FileNotFoundError:
            pass
        command = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(source),
            "-vn", "-map", "0:a:0",
            "-c:a", "pcm_s16le",
            "-f", "wav",
            str(temp_output),
        ]
        try:
            process = subprocess.run(
                command, capture_output=True, text=True, encoding="utf-8", errors="replace"
            )
        except OSError as exc:
            raise UserError("Не удалось запустить ffmpeg: %s" % exc) from exc
        if process.returncode != 0 or not temp_output.exists():
            try:
                temp_output.unlink()
            except FileNotFoundError:
                pass
            lines = [line for line in (process.stderr or "").strip().splitlines() if line.strip()]
            detail = lines[-1] if lines else "неизвестная ошибка"
            raise UserError("ffmpeg не смог конвертировать файл в WAV: %s" % detail)
        os.replace(str(temp_output), str(destination))
        source_format = source.suffix.lstrip(".").upper() or "исходного формата"
        mode_note = "Конвертировано из %s в WAV (PCM 16 бит) через ffmpeg" % source_format

    info = wav_info(destination)
    info.update({
        "source": str(source),
        "mode": mode_note,
        "size_bytes": destination.stat().st_size,
    })
    return info


def attach_preview(session, url, destination, ffmpeg=None):
    """Скачивает официальный 30-секундный превью (Deezer/iTunes) и сохраняет его как WAV."""
    try:
        response = session.get(url, timeout=60)
    except requests.RequestException as exc:
        raise UserError("Не удалось скачать превью: %s" % exc) from exc
    if response.status_code != 200 or not response.content:
        raise UserError("Сервис не отдал превью (HTTP %s)." % response.status_code)
    lower = url.lower()
    suffix = ".m4a" if ("m4a" in lower or "mzstatic" in lower or "apple" in lower) else ".mp3"
    with tempfile.TemporaryDirectory(prefix="preview_") as temp_dir:
        temp_file = Path(temp_dir) / ("preview" + suffix)
        temp_file.write_bytes(response.content)
        info = attach_audio(temp_file, destination, ffmpeg=ffmpeg)
    info["source"] = "Официальный 30-секундный превью (%s)" % url
    info["mode"] = "Официальный превью (%s) сконвертирован в WAV (PCM 16 бит) через ffmpeg" % suffix.lstrip(".").upper()
    info["kind"] = "preview"
    info["preview_url"] = url
    return info


# --------------------------------------------------------------------------
# Длительность: допуск и форматирование
# --------------------------------------------------------------------------


def duration_tolerance(expected_sec):
    """Допустимое расхождение длительности кандидата с релизом, секунды."""
    if not expected_sec or expected_sec <= 0:
        return None
    if expected_sec < 60:
        return max(3.0, expected_sec * 0.08)
    return max(6.0, expected_sec * 0.03)


def duration_matches(actual_sec, expected_sec):
    """
    True, если запись той же длительности, что и трек.
    Без ожидаемой длительности принимается только запись не короче 45 секунд:
    30-секундный превью и обрезки так не пройдут.
    """
    if actual_sec is None or actual_sec <= 0:
        return False
    tolerance = duration_tolerance(expected_sec)
    if tolerance is None:
        return actual_sec >= 45.0
    return abs(actual_sec - expected_sec) <= tolerance


def format_seconds(seconds):
    if seconds is None:
        return "—"
    total = int(round(float(seconds)))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return "%d:%02d:%02d" % (hours, minutes, secs)
    return "%d:%02d" % (minutes, secs)


def _to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _short_error(exc, limit=240):
    lines = [line.strip() for line in str(exc).splitlines() if line.strip()]
    text = lines[-1] if lines else exc.__class__.__name__
    if text.startswith("ERROR: "):
        text = text[len("ERROR: "):]
    return text[:limit]


def _remove_quietly(path):
    try:
        Path(path).unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


# --------------------------------------------------------------------------
# Оценка кандидатов: название, исполнитель, длительность, версия
# --------------------------------------------------------------------------

# Метки чужих версий: если их нет в названии трека, кандидат отбрасывается.
_UNWANTED_MARKERS = (
    "live", "remix", "rmx", "bootleg", "mashup", "megamix", "medley",
    "karaoke", "cover", "instrumental", "acapella", "acappella",
    "nightcore", "slowed", "reverb", "sped up", "speed up", "bass boosted", "8d",
    "loop", "reaction", "tutorial", "lesson", "demo", "teaser", "preview", "snippet",
    "making of", "interview", "parody", "orchestral", "lullaby", "ringtone",
    "1 hour", "10 hours", "full album",
)
_MARKER_RE = {
    marker: re.compile(r"(?<!\w)" + re.escape(marker) + r"(?!\w)", re.UNICODE)
    for marker in _UNWANTED_MARKERS
}

_BRACKETS_RE = re.compile(r"[\(\[\{][^\)\]\}]*[\)\]\}]")
_NOISE_RE = re.compile(
    r"(?<!\w)(?:"
    r"official\s+(?:music\s+)?(?:video|audio|visualizer|lyric\s+video|live\s+video)"
    r"|official\s+lyric\s+video|lyric\s+video|lyrics?|audio|visualizer"
    r"|hd|hq|4k|1080p|remaster(?:ed)?(?:\s+\d{4})?|m/v|mv|video\s+clip|клип"
    r")(?!\w)",
    re.IGNORECASE | re.UNICODE,
)


def _strip_brackets(text):
    previous = None
    text = text or ""
    while previous != text:
        previous = text
        text = _BRACKETS_RE.sub(" ", text)
    return " ".join(text.split())


def title_variants(title):
    """Варианты названия ролика: целиком, без скобок, без служебных слов, по частям «A - B»."""
    raw = " ".join((title or "").split())
    if not raw:
        return []
    stripped = _strip_brackets(raw)
    variants = []

    def add(value):
        value = " ".join((value or "").split()).strip(" -–—|")
        if value and value not in variants:
            variants.append(value)

    add(raw)
    add(stripped)
    add(_NOISE_RE.sub(" ", raw))
    add(_NOISE_RE.sub(" ", stripped))
    parts = [part for part in re.split(r"\s+[-–—|]\s+", stripped) if part.strip()]
    if len(parts) > 1:
        for part in parts:
            add(part)
            add(_NOISE_RE.sub(" ", part))
    return variants


def title_similarity(candidate_title, expected_title):
    """Максимальное сходство названия кандидата с названием трека (0..1)."""
    wants = []
    for value in (expected_title, base_title(expected_title)):
        normalized = norm_text(value)
        if normalized and normalized not in wants:
            wants.append(normalized)
    best = 0.0
    for variant in title_variants(candidate_title):
        raws = []
        for value in (variant, base_title(variant)):
            normalized = norm_text(value)
            if normalized and normalized not in raws:
                raws.append(normalized)
        for want in wants:
            for got in raws:
                best = max(best, similarity(want, got))
    return best


def artist_mentioned(artists, candidate_title, uploader):
    """True, если исполнитель трека есть в названии ролика или на канале."""
    names = [name for name in (artists or []) if name]
    if not names:
        return True
    haystack = norm_text("%s %s" % (candidate_title or "", uploader or ""))
    tokens = set(haystack.split())
    for name in names:
        target = norm_artist(name)
        if not target:
            continue
        target_tokens = target.split()
        if target_tokens and all(token in tokens for token in target_tokens):
            return True
        if similarity(target, norm_text(uploader)) >= 0.75:
            return True
    return False


def score_candidate(candidate_title, uploader, duration_sec, expected_title, artists, expected_duration_sec):
    """
    Оценка кандидата или None, если он не подходит.
    Кортеж (качество совпадения, -отклонение длительности): больше — лучше.
    """
    if not expected_title or not candidate_title:
        return None
    cand_norm = norm_text(candidate_title)
    want_norm = norm_text(expected_title)
    for marker, pattern in _MARKER_RE.items():
        if pattern.search(cand_norm) and not pattern.search(want_norm):
            return None
    if not duration_matches(duration_sec, expected_duration_sec):
        return None
    similarity_value = title_similarity(candidate_title, expected_title)
    if similarity_value < 0.82:
        return None
    if not artist_mentioned(artists, candidate_title, uploader):
        return None

    quality = similarity_value
    uploader_norm = norm_text(uploader)
    if uploader_norm.endswith("topic"):
        quality += 0.15  # автоканалы лейблов: официальная студийная запись
    if "official audio" in cand_norm:
        quality += 0.08
    elif any(marker in cand_norm for marker in ("official video", "music video", "official music video")):
        quality -= 0.04  # клип может отличаться от альбомной версии
    if artists:
        quality += 0.10 * min(1.0, artist_similarity(uploader, artists))

    if duration_sec is not None and expected_duration_sec:
        diff = abs(float(duration_sec) - float(expected_duration_sec))
    else:
        diff = 0.0
    return (round(quality, 3), round(-diff, 2))


# --------------------------------------------------------------------------
# Загрузчик полного трека
# --------------------------------------------------------------------------

# Площадки из ссылок song.link, которые yt-dlp умеет отдавать целиком.
DIRECT_PLATFORMS = {
    "youtube": "YouTube",
    "youtubeMusic": "YouTube Music",
    "soundcloud": "SoundCloud",
    "bandcamp": "Bandcamp",
    "dailymotion": "Dailymotion",
    "vimeo": "Vimeo",
    "okru": "OK.ru",
    "vk": "VK",
}

SEARCH_PLATFORMS = (
    ("YouTube", "ytsearch"),
    ("SoundCloud", "scsearch"),
)


def ytdlp_available():
    try:
        import yt_dlp  # noqa: F401
    except ImportError:
        return False
    return True


class _YtdlpLogger:
    """Гасит собственный вывод yt-dlp: ошибки попыток мы показываем сами, одной строкой."""

    def debug(self, message):
        pass

    def warning(self, message):
        pass

    def error(self, message):
        pass


_YTDLP_LOGGER = _YtdlpLogger()


def _entry_url(entry):
    video_id = entry.get("id")
    if entry.get("ie_key") == "Youtube" and video_id:
        return "https://www.youtube.com/watch?v=%s" % video_id
    for key in ("webpage_url", "url"):
        value = entry.get(key)
        if isinstance(value, str) and value.startswith("http"):
            return value
    return None


class FullTrackDownloader:
    """
    Ищет полную запись трека и сохраняет её как WAV.

    Порядок кандидатов:
      1. прямые ссылки song.link на площадки, которые поддерживает yt-dlp;
      2. результаты поиска YouTube (лучшие по оценке);
      3. результаты поиска SoundCloud.
    Неудачный кандидат (не скачался, не та длительность, сбой конвертации)
    отбрасывается, и загрузчик пробует следующий — всего не больше max_attempts.
    """

    def __init__(self, log=print, cookies=None, search_limit=8, max_attempts=6, timeout=25, ytdlp=None):
        self.log = log
        self.cookies = str(Path(cookies).expanduser()) if cookies else None
        self.search_limit = search_limit
        self.max_attempts = max_attempts
        self.timeout = timeout
        self._ytdlp_module = ytdlp

    # -- yt-dlp -------------------------------------------------------------

    def _ytdlp(self):
        if self._ytdlp_module is None:
            try:
                import yt_dlp
            except ImportError as exc:
                raise UserError(
                    "Не установлен yt-dlp — без него полный трек не скачать.\n"
                    "Выполните: python -m pip install -r requirements.txt"
                ) from exc
            self._ytdlp_module = yt_dlp
        return self._ytdlp_module

    def _base_opts(self, **extra):
        opts = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "noprogress": True,
            "overwrites": True,
            "retries": 3,
            "socket_timeout": self.timeout,
            "logger": _YTDLP_LOGGER,
        }
        if self.cookies:
            opts["cookiefile"] = self.cookies
        opts.update(extra)
        return opts

    def _search(self, prefix, query, limit):
        module = self._ytdlp()
        opts = self._base_opts(skip_download=True, extract_flat="in_playlist")
        with module.YoutubeDL(opts) as ydl:
            info = ydl.extract_info("%s%d:%s" % (prefix, limit, query), download=False)
        entries = (info or {}).get("entries") or []
        return [entry for entry in entries if isinstance(entry, dict)]

    def _download_audio(self, url, workdir):
        module = self._ytdlp()
        opts = self._base_opts(format="bestaudio/best", outtmpl=os.path.join(workdir, "source.%(ext)s"))
        ydl = module.YoutubeDL(opts)
        with ydl:
            info = ydl.extract_info(url, download=True)
        if not isinstance(info, dict) or info.get("_type") == "playlist":
            raise UserError("источник не отдал отдельную запись")
        source_path = None
        for downloaded in info.get("requested_downloads") or []:
            candidate = downloaded.get("filepath") or downloaded.get("filename")
            if candidate and os.path.isfile(candidate):
                source_path = candidate
                break
        if source_path is None:
            for candidate in sorted(Path(workdir).glob("source.*")):
                if candidate.is_file() and not candidate.name.endswith(".part"):
                    source_path = str(candidate)
                    break
        if source_path is None:
            raise UserError("yt-dlp не сохранил файл записи")
        return {
            "path": source_path,
            "title": info.get("title") or "",
            "uploader": info.get("uploader") or info.get("channel") or "",
            "duration": info.get("duration"),
            "webpage_url": info.get("webpage_url") or url,
            "ext": info.get("ext") or Path(source_path).suffix.lstrip("."),
            "acodec": info.get("acodec"),
            "abr": info.get("abr"),
        }

    # -- кандидаты ----------------------------------------------------------

    def candidates(self, bundle):
        track = bundle.get("track") or {}
        title = (track.get("title") or "").strip()
        artists = [name for name in (track.get("artists") or []) if name]
        expected_sec = _to_float(track.get("duration_ms"))
        if expected_sec is not None:
            expected_sec /= 1000.0

        candidates, seen = [], set()

        links = (bundle.get("raw") or {}).get("songlink_links") or {}
        if isinstance(links, dict):
            for key, label in DIRECT_PLATFORMS.items():
                url = links.get(key)
                if isinstance(url, str) and url.startswith("http") and url not in seen:
                    seen.add(url)
                    candidates.append({
                        "platform": label, "url": url, "title": title, "uploader": "",
                        "duration": None, "origin": "прямая ссылка song.link",
                        "score": None,
                    })

        if not title:
            return candidates[:self.max_attempts]

        query = ("%s - %s" % (artists[0], title)) if artists else title
        for platform, prefix in SEARCH_PLATFORMS:
            try:
                entries = self._search(prefix, query, self.search_limit)
            except Exception as exc:  # ошибка поиска на одной площадке не должна срывать остальные
                self.log("  Поиск в %s не удался: %s" % (platform, _short_error(exc)))
                continue
            scored = []
            for entry in entries:
                url = _entry_url(entry)
                if not url or url in seen:
                    continue
                cand_title = entry.get("title") or ""
                uploader = entry.get("uploader") or entry.get("channel") or ""
                duration = _to_float(entry.get("duration"))
                score = score_candidate(cand_title, uploader, duration, title, artists, expected_sec)
                if score is None:
                    continue
                score = score + (int(_to_float(entry.get("view_count")) or 0),)  # просмотры — тайбрейкер
                seen.add(url)
                scored.append((score, {
                    "platform": platform, "url": url, "title": cand_title, "uploader": uploader,
                    "duration": duration, "origin": "поиск: %s" % platform, "score": score,
                }))
            scored.sort(key=lambda pair: pair[0], reverse=True)
            candidates.extend(item for _, item in scored)
        return candidates[:self.max_attempts]

    # -- скачивание ---------------------------------------------------------

    def download(self, bundle, destination, ffmpeg=None):
        """Скачивает полный трек в destination (WAV PCM 16 бит) и возвращает описание аудио."""
        destination = Path(destination)
        if not ffmpeg:
            raise UserError(
                "Для преобразования в WAV нужен ffmpeg, но он не найден.\n"
                "Установите его командой: python -m pip install imageio-ffmpeg"
            )
        track = bundle.get("track") or {}
        title = (track.get("title") or "").strip()
        artists = [name for name in (track.get("artists") or []) if name]
        expected_sec = _to_float(track.get("duration_ms"))
        if expected_sec is not None:
            expected_sec /= 1000.0

        candidates = self.candidates(bundle)
        if not candidates:
            raise UserError(
                "Полный трек не найден: ни прямая ссылка, ни поиск в YouTube и SoundCloud "
                "не дали записи с подходящим названием, исполнителем и длительностью."
            )

        failures = []
        for index, candidate in enumerate(candidates, 1):
            label = "%s: %s" % (candidate["platform"], candidate["title"])
            meta = "длительность %s" % format_seconds(candidate.get("duration"))
            self.log("  [%d/%d] %s — %s (%s)" % (index, len(candidates), label, candidate["origin"], meta))
            try:
                with tempfile.TemporaryDirectory(prefix="spotify_full_") as workdir:
                    raw = self._download_audio(candidate["url"], workdir)
                    raw_sec = _to_float(raw.get("duration"))
                    if raw_sec is not None and not duration_matches(raw_sec, expected_sec):
                        raise UserError(
                            "запись длится %s вместо %s"
                            % (format_seconds(raw_sec), format_seconds(expected_sec))
                        )
                    wav = attach_audio(raw["path"], destination, ffmpeg=ffmpeg)
            except Exception as exc:  # yt-dlp бросает свои типы ошибок; фиксируем и пробуем следующего
                failures.append("%s — %s" % (label, _short_error(exc)))
                self.log("    Не подошло: %s" % _short_error(exc))
                continue
            actual_sec = _to_float(wav.get("duration_sec"))
            if not duration_matches(actual_sec, expected_sec):
                _remove_quietly(destination)
                message = "после конвертации %s вместо %s" % (
                    format_seconds(actual_sec), format_seconds(expected_sec))
                failures.append("%s — %s" % (label, message))
                self.log("    Не подошло: %s" % message)
                continue

            original_parts = []
            ext = (raw.get("ext") or "").upper()
            if ext:
                original_parts.append(ext)
            codec = raw.get("acodec") or ""
            if codec and not codec.startswith("pcm_"):
                original_parts.append(codec)
            abr = _to_float(raw.get("abr"))
            if abr:
                original_parts.append("%.0f кбит/с" % abr)
            if "без перекодирования" in (wav.get("mode") or ""):
                mode_note = "Скачано через yt-dlp (%s) и сохранено как WAV (PCM 16 бит) без перекодирования" % candidate["platform"]
            else:
                mode_note = (
                    "Скачано через yt-dlp (%s) и сконвертировано в WAV (PCM 16 бит) через ffmpeg"
                    % candidate["platform"]
                )
            info = dict(wav)
            info.update({
                "kind": "full",
                "file": destination.name,
                "size_bytes": destination.stat().st_size,
                "source": "%s: %s" % (candidate["platform"], raw.get("title") or candidate["title"]),
                "source_url": raw.get("webpage_url") or candidate["url"],
                "source_title": raw.get("title") or candidate["title"],
                "source_uploader": raw.get("uploader") or candidate.get("uploader") or None,
                "original_format": " / ".join(original_parts) or None,
                "platform": candidate["platform"],
                "origin": candidate["origin"],
                "match_score": candidate["score"][0] if candidate.get("score") else None,
                "expected_duration_sec": expected_sec,
                "duration_diff_sec": (
                    round(actual_sec - expected_sec, 3) if actual_sec is not None and expected_sec else None
                ),
                "mode": mode_note,
            })
            return info

        message = (
            "Не удалось скачать полный трек. Проверенные источники:\n  - "
            + "\n  - ".join(failures[-self.max_attempts:])
        )
        lower_failures = " ".join(failures).lower()
        if "403" in lower_failures or "not a bot" in lower_failures or "sign in" in lower_failures:
            message += (
                "\nYouTube отклонил загрузку (403 / требуется вход). Экспортируйте cookies браузера "
                "в файл и повторите с флагом --cookies cookies.txt."
            )
        raise UserError(message)
