from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

try:
    from charset_normalizer import from_bytes as _cn_from_bytes
except Exception:
    _cn_from_bytes = None

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".wmv", ".m4v", ".flv"}

# label -> (code ISO 639-2/B Matroska, titre affiché dans le lecteur, suffixe fichier)
LANGUAGE_OPTIONS: dict[str, tuple[str, str, str]] = {
    "Français": ("fre", "Français", "_fr"),
    "Anglais": ("eng", "English", "_en"),
    "Espagnol": ("spa", "Español", "_es"),
    "Allemand": ("ger", "Deutsch", "_de"),
    "Italien": ("ita", "Italiano", "_it"),
    "Portugais": ("por", "Português", "_pt"),
    "Russe": ("rus", "Русский", "_ru"),
    "Finnois": ("fin", "Suomi", "_fi"),
    "Japonais": ("jpn", "日本語", "_ja"),
    "Autre (sans langue)": ("und", "Sous-titres", "_sous-titres"),
}

ENCODING_OPTIONS: dict[str, str | None] = {
    "Auto (recommandé)": None,
    "UTF-8": "utf-8-sig",
    "Windows-1252 (cp1252)": "cp1252",
    "ISO-8859-15 (Latin-9)": "iso-8859-15",
    "UTF-16": "utf-16",
    "Mac Roman": "mac_roman",
}

# label -> (fps_srt, fps_video) ; facteur appliqué = fps_srt / fps_video
FPS_PRESETS: dict[str, tuple[float, float]] = {
    "25 → 23,976 fps (PAL → NTSC)": (25.0, 24000.0 / 1001.0),
    "23,976 → 25 fps (NTSC → PAL)": (24000.0 / 1001.0, 25.0),
    "25 → 24 fps": (25.0, 24.0),
    "24 → 25 fps": (24.0, 25.0),
    "24 → 23,976 fps": (24.0, 24000.0 / 1001.0),
    "23,976 → 24 fps": (24000.0 / 1001.0, 24.0),
    "29,97 → 23,976 fps": (30000.0 / 1001.0, 24000.0 / 1001.0),
    "23,976 → 29,97 fps": (24000.0 / 1001.0, 30000.0 / 1001.0),
    "29,97 → 25 fps": (30000.0 / 1001.0, 25.0),
    "25 → 29,97 fps": (25.0, 30000.0 / 1001.0),
    "30 → 25 fps": (30.0, 25.0),
    "25 → 30 fps": (25.0, 30.0),
}

_LANG_TOKENS: dict[str, str] = {
    "fr": "Français",
    "fre": "Français",
    "fra": "Français",
    "french": "Français",
    "francais": "Français",
    "français": "Français",
    "vf": "Français",
    "vff": "Français",
    "vfq": "Français",
    "vostfr": "Français",
    "en": "Anglais",
    "eng": "Anglais",
    "english": "Anglais",
    "es": "Espagnol",
    "spa": "Espagnol",
    "spanish": "Espagnol",
    "de": "Allemand",
    "ger": "Allemand",
    "deu": "Allemand",
    "german": "Allemand",
    "it": "Italien",
    "ita": "Italien",
    "italian": "Italien",
    "pt": "Portugais",
    "por": "Portugais",
    "portuguese": "Portugais",
    "pt-br": "Portugais",
    "pt-pt": "Portugais",
    "ru": "Russe",
    "rus": "Russe",
    "russian": "Russe",
    "fi": "Finnois",
    "fin": "Finnois",
    "finnish": "Finnois",
    "jp": "Japonais",
    "ja": "Japonais",
    "jpn": "Japonais",
    "japanese": "Japonais",
}

_FORCED_TOKENS = {
    "forced",
    "force",
    "forcé",
    "forcée",
    "forces",
    "forcés",
    "signs",
}

_SDH_TOKENS = {
    "sdh",
    "hi",
    "cc",
    "malentendants",
    "sourds",
    "sme",
}

_DEFAULT_HINT_TOKENS = {"default", "def", "full", "complete", "complet"}

_GENERIC_SUB_TOKENS = {
    "normal",
    "sub",
    "subs",
    "subtitle",
    "subtitles",
    "srt",
    "st",
    "track",
    "vost",
    "vo",
    "utf8",
    "songs",
    "hearing",
    "impaired",
}

_EPISODE_RE = re.compile(
    r"(?<![a-z0-9])(?:s(\d{1,2})[ ._-]?e(\d{1,3})|(\d{1,2})x(\d{2,3}))(?![a-z0-9])",
    re.IGNORECASE,
)

_TIMECODE_LINE_RE = re.compile(
    r"^(\s*\d{1,3}:\d{2}:\d{2})([,.])(\d{3}\s*-->\s*\d{1,3}:\d{2}:\d{2})([,.])(\d{3}.*)$"
)
_TIMECODE_FULL_RE = re.compile(
    r"^\s*(\d{1,3}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{1,3}):(\d{2}):(\d{2})[,.](\d{3})(.*)$"
)
_USER_TC_RE = re.compile(r"^(?:(\d{1,3}):)?(?:(\d{1,2}):)?(\d{1,2})(?:[.,](\d{1,3}))?$")
_FRENCH_ACCENT_RE = re.compile(r"[àâäæçéèêëîïôœùûüÿÀÂÄÆÇÉÈÊËÎÏÔŒÙÛÜŸ«»’…€°]")
_TAG_STRIP_RE = re.compile(r"<[^>]+>|\{\\[^}]*\}")
_SUB_STREAM_RE = re.compile(
    r"Stream #0:\d+(?:\[[^\]]*\])?(?:\([^)]*\))?:\s*Subtitle:\s*([a-zA-Z0-9_]+)(.*)"
)
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")
_OUT_TIME_RE = re.compile(r"^out_time=(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")

_MOJIBAKE_MARKERS = (
    "Ã©",
    "Ã¨",
    "Ãª",
    "Ã\xa0",
    "Ã§",
    "Ã´",
    "Ã®",
    "Ã¹",
    "Ã¢",
    "Ã«",
    "Ã¯",
    "Ã¼",
    "â€™",
    "â€œ",
    "â€\x9d",
    "â€¦",
    "â€“",
    "â€”",
    "Å“",
    "Å’",
    "Â«",
    "Â»",
)

# Registre global thread-safe des processus FFmpeg actifs (arrêt propre Linux & Windows)
_ACTIVE_PROCS_LOCK = threading.Lock()
_ACTIVE_PROCS: set[subprocess.Popen] = set()


class CancelledError(Exception):
    pass


@dataclass
class SrtReport:
    path: Path
    is_valid: bool
    detected_encoding: str
    had_bom: bool
    cue_count: int
    fixed_timecodes: int
    normalized_newlines: bool
    mojibake_detected: bool
    mojibake_fixed: bool
    preview_line: str
    preview_has_accents: bool
    clean_text: str
    summary: str
    error: str = ""


@dataclass
class SrtCue:
    start_ms: int
    end_ms: int
    tail: str
    lines: list[str]


@dataclass
class SyncParams:
    scale: float
    offset_ms: int
    summary: str


@dataclass
class SyncPreviewItem:
    cue_index: int
    orig_start_ms: int
    orig_end_ms: int
    new_start_ms: int
    new_end_ms: int
    status: str  # "ok" | "clamped" | "dropped"
    text_snippet: str


@dataclass
class SyncResult:
    clean_text: str
    total_cues: int
    output_cues: int
    negative_start_count: int
    fully_negative_count: int
    dropped_count: int
    clamped_count: int
    preview_head: list[SyncPreviewItem]
    preview_tail: list[SyncPreviewItem]


@dataclass
class SubtitleTrackSpec:
    srt_report: SrtReport
    lang_label: str
    is_default: bool = False
    is_forced: bool = False
    is_sdh: bool = False
    track_title: str | None = None
    text_override: str | None = None


@dataclass
class VideoProbe:
    duration_sec: float | None
    subtitle_codecs: list[str]
    subtitle_forced: list[bool] = field(default_factory=list)


@dataclass
class MuxResult:
    output_path: Path
    track_count: int
    track_index: int
    language_label: str
    is_default: bool
    converted_existing_subs: int


@dataclass
class BatchTrack:
    srt_path: Path
    lang_label: str
    is_default: bool
    is_forced: bool
    is_sdh: bool
    track_title: str
    match_kind: str  # "exact" | "suffixe" | "épisode"
    report: SrtReport


@dataclass
class BatchItem:
    video_path: Path
    output_path: Path
    tracks: list[BatchTrack]
    already_exists: bool
    match_warnings: list[str] = field(default_factory=list)

    @property
    def valid_tracks(self) -> list[BatchTrack]:
        return [t for t in self.tracks if t.report.is_valid]

    @property
    def has_valid_tracks(self) -> bool:
        return bool(self.valid_tracks)


@dataclass
class BatchScanResult:
    root_dir: Path
    items: list[BatchItem]
    orphan_videos: list[Path]
    orphan_srts: list[Path]
    ambiguous_notes: list[str]
    skipped_generated_videos: int


@dataclass
class BatchOutcome:
    succeeded: list[tuple[Path, Path, int]]
    skipped: list[tuple[Path, str]]
    failed: list[tuple[Path, str]]
    cancelled: bool


def app_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def find_ffmpeg() -> str | None:
    exe_name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    candidates = [app_base_dir() / exe_name]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / exe_name)
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    found = shutil.which("ffmpeg")
    if found:
        return found
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        if not folder:
            continue
        p = Path(folder) / exe_name
        if p.is_file():
            return str(p)
    return None


def find_media_player() -> tuple[str, str] | None:
    """Retourne (nom_affiché, chemin_exécutable) pour VLC ou mpv si disponible."""
    vlc_path = shutil.which("vlc")
    if not vlc_path and sys.platform == "win32":
        for cand in (
            Path(r"C:\Program Files\VideoLAN\VLC\vlc.exe"),
            Path(r"C:\Program Files (x86)\VideoLAN\VLC\vlc.exe"),
        ):
            if cand.is_file():
                vlc_path = str(cand)
                break
    if vlc_path:
        return ("VLC", vlc_path)

    mpv_path = shutil.which("mpv")
    if not mpv_path and sys.platform == "win32":
        for cand in (
            Path(r"C:\Program Files\mpv\mpv.exe"),
            Path.home() / "AppData" / "Local" / "Programs" / "mpv" / "mpv.exe",
        ):
            if cand.is_file():
                mpv_path = str(cand)
                break
    if mpv_path:
        return ("mpv", mpv_path)

    return None


def terminate_active_ffmpeg(timeout_sec: float = 1.5) -> None:
    """Arrête proprement tout processus FFmpeg actuellement lancé par ce logiciel."""
    with _ACTIVE_PROCS_LOCK:
        procs = list(_ACTIVE_PROCS)
    for proc in procs:
        try:
            if proc.poll() is None:
                proc.terminate()
        except Exception:
            pass
    for proc in procs:
        try:
            if proc.poll() is None:
                proc.wait(timeout=timeout_sec)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass
        except Exception:
            pass


def _subprocess_kwargs() -> dict:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    kwargs: dict = {
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return kwargs


def _count_mojibake(text: str) -> int:
    return sum(text.count(m) for m in _MOJIBAKE_MARKERS)


def _try_repair_mojibake(text: str) -> str | None:
    before = _count_mojibake(text)
    if before < 2:
        return None
    for intermediate in ("cp1252", "latin-1"):
        try:
            repaired = text.encode(intermediate).decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
        if _count_mojibake(repaired) < before:
            return repaired
    return None


def _decode_bytes_auto(raw: bytes) -> tuple[str, str, bool]:
    # 1. BOM (vérifier UTF-32 avant UTF-16)
    for bom, codec, label in (
        (b"\xff\xfe\x00\x00", "utf-32-le", "UTF-32 LE"),
        (b"\x00\x00\xfe\xff", "utf-32-be", "UTF-32 BE"),
        (b"\xef\xbb\xbf", "utf-8-sig", "UTF-8 (BOM)"),
        (b"\xff\xfe", "utf-16-le", "UTF-16 LE"),
        (b"\xfe\xff", "utf-16-be", "UTF-16 BE"),
    ):
        if raw.startswith(bom):
            return raw.decode(codec), label, True

    # 2. UTF-8 strict
    if b"\x00" not in raw:
        try:
            return raw.decode("utf-8"), "UTF-8", False
        except UnicodeDecodeError:
            pass

    # 3. charset-normalizer (Windows-1252, ISO-8859-15, Mac Roman, etc.)
    has_win_c1 = any(0x80 <= b <= 0x9F for b in raw)
    if _cn_from_bytes is not None:
        try:
            best = _cn_from_bytes(raw).best()
            if best is not None and best.encoding:
                enc = best.encoding.lower().replace("_", "-")
                if enc in ("latin-1", "iso-8859-1", "iso8859-1") and has_win_c1:
                    enc = "cp1252"
                label_map = {
                    "cp1252": "Windows-1252",
                    "windows-1252": "Windows-1252",
                    "iso-8859-15": "ISO-8859-15",
                    "iso8859-15": "ISO-8859-15",
                    "iso-8859-1": "ISO-8859-1",
                    "latin-1": "ISO-8859-1",
                    "mac-roman": "Mac Roman",
                    "macroman": "Mac Roman",
                }
                return raw.decode(enc), label_map.get(enc, enc.upper()), False
        except (LookupError, UnicodeDecodeError):
            pass

    # 4. Replis courants pour le français
    for codec, label in (
        ("cp1252", "Windows-1252"),
        ("iso-8859-15", "ISO-8859-15"),
        ("mac_roman", "Mac Roman"),
        ("latin-1", "ISO-8859-1"),
    ):
        try:
            return raw.decode(codec), label, False
        except UnicodeDecodeError:
            continue

    return raw.decode("utf-8", errors="replace"), "UTF-8 (incomplet)", False


def inspect_srt(
    srt_path: Path,
    forced_encoding_label: str = "Auto (recommandé)",
    fix_mojibake: bool = False,
) -> SrtReport:
    if not srt_path.is_file():
        return SrtReport(
            path=srt_path,
            is_valid=False,
            detected_encoding="Inconnu",
            had_bom=False,
            cue_count=0,
            fixed_timecodes=0,
            normalized_newlines=False,
            mojibake_detected=False,
            mojibake_fixed=False,
            preview_line="",
            preview_has_accents=False,
            clean_text="",
            summary="",
            error="Le fichier .srt est introuvable.",
        )

    raw = srt_path.read_bytes()
    if not raw:
        return SrtReport(
            path=srt_path,
            is_valid=False,
            detected_encoding="Vide",
            had_bom=False,
            cue_count=0,
            fixed_timecodes=0,
            normalized_newlines=False,
            mojibake_detected=False,
            mojibake_fixed=False,
            preview_line="",
            preview_has_accents=False,
            clean_text="",
            summary="",
            error="Le fichier sous-titre est vide.",
        )

    forced_codec = ENCODING_OPTIONS.get(forced_encoding_label)
    if forced_codec is not None:
        had_bom = raw.startswith((b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff"))
        try:
            text = raw.decode(forced_codec)
            enc_label = forced_encoding_label
        except UnicodeDecodeError as exc:
            return SrtReport(
                path=srt_path,
                is_valid=False,
                detected_encoding=forced_encoding_label,
                had_bom=had_bom,
                cue_count=0,
                fixed_timecodes=0,
                normalized_newlines=False,
                mojibake_detected=False,
                mojibake_fixed=False,
                preview_line="",
                preview_has_accents=False,
                clean_text="",
                summary="",
                error=f"Impossible de lire ce fichier en {forced_encoding_label} : {exc}",
            )
    else:
        text, enc_label, had_bom = _decode_bytes_auto(raw)

    text = text.lstrip("\ufeff")

    # Détection (et réparation optionnelle) de double encodage type Ã© / Ã  / â€™
    repaired_candidate = _try_repair_mojibake(text)
    mojibake_detected = repaired_candidate is not None
    mojibake_fixed = False
    if mojibake_detected and fix_mojibake and repaired_candidate is not None:
        text = repaired_candidate
        mojibake_fixed = True

    normalized_newlines = "\r" in text
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    head = text.lstrip()[:120]
    if head.startswith("WEBVTT"):
        return SrtReport(
            path=srt_path,
            is_valid=False,
            detected_encoding=enc_label,
            had_bom=had_bom,
            cue_count=0,
            fixed_timecodes=0,
            normalized_newlines=normalized_newlines,
            mojibake_detected=mojibake_detected,
            mojibake_fixed=mojibake_fixed,
            preview_line="",
            preview_has_accents=False,
            clean_text="",
            summary="",
            error="Ce fichier est au format WebVTT (.vtt) renommé en .srt.",
        )
    if re.match(r"^\s*(?:<!doctype\s+html|<html\b)", head, re.IGNORECASE):
        return SrtReport(
            path=srt_path,
            is_valid=False,
            detected_encoding=enc_label,
            had_bom=had_bom,
            cue_count=0,
            fixed_timecodes=0,
            normalized_newlines=normalized_newlines,
            mojibake_detected=mojibake_detected,
            mojibake_fixed=mojibake_fixed,
            preview_line="",
            preview_has_accents=False,
            clean_text="",
            summary="",
            error="Ce fichier contient du code HTML (page web téléchargée par erreur ?).",
        )

    cleaned_lines: list[str] = []
    cue_count = 0
    fixed_timecodes = 0
    first_dialogue = ""
    first_accented = ""

    for line in text.split("\n"):
        m = _TIMECODE_LINE_RE.match(line)
        if m:
            cue_count += 1
            if m.group(2) == "." or m.group(4) == ".":
                fixed_timecodes += 1
            cleaned_lines.append(f"{m.group(1)},{m.group(3)},{m.group(5)}")
            continue

        cleaned_lines.append(line)
        stripped = _TAG_STRIP_RE.sub("", line).strip()
        if stripped and not stripped.isdigit():
            if not first_dialogue:
                first_dialogue = stripped
            if not first_accented and _FRENCH_ACCENT_RE.search(stripped):
                first_accented = stripped

    if cue_count == 0:
        return SrtReport(
            path=srt_path,
            is_valid=False,
            detected_encoding=enc_label,
            had_bom=had_bom,
            cue_count=0,
            fixed_timecodes=0,
            normalized_newlines=normalized_newlines,
            mojibake_detected=mojibake_detected,
            mojibake_fixed=mojibake_fixed,
            preview_line="",
            preview_has_accents=False,
            clean_text="",
            summary="",
            error="Aucun timecode SRT (-->) détecté. Vérifiez que le fichier est bien un .srt.",
        )

    clean_text = "\n".join(cleaned_lines)
    if not clean_text.endswith("\n"):
        clean_text += "\n"

    preview_raw = first_accented or first_dialogue
    preview_has_accents = bool(first_accented)
    if len(preview_raw) > 78:
        preview_raw = preview_raw[:75] + "…"

    notes: list[str] = []
    is_pure_utf8 = enc_label == "UTF-8" and not had_bom
    if is_pure_utf8:
        enc_summary = "UTF-8 (conforme)"
    else:
        enc_summary = f"{enc_label} → converti en UTF-8 sans BOM"
    if mojibake_fixed:
        notes.append("double encodage corrigé")
    elif mojibake_detected:
        notes.append("double encodage détecté")
    if fixed_timecodes:
        notes.append(f"{fixed_timecodes} timecode(s) corrigé(s)")

    summary = f"{enc_summary} · {cue_count} sous-titres"
    if notes:
        summary += " · " + ", ".join(notes)

    return SrtReport(
        path=srt_path,
        is_valid=True,
        detected_encoding=enc_label,
        had_bom=had_bom,
        cue_count=cue_count,
        fixed_timecodes=fixed_timecodes,
        normalized_newlines=normalized_newlines,
        mojibake_detected=mojibake_detected,
        mojibake_fixed=mojibake_fixed,
        preview_line=preview_raw,
        preview_has_accents=preview_has_accents,
        clean_text=clean_text,
        summary=summary,
    )


# ---------------------------------------------------------------------------
# Outils de synchronisation SRT (réécriture directe des timecodes en Python)
# ---------------------------------------------------------------------------


def _tc_parts_to_ms(h: str, m: str, s: str, ms: str) -> int:
    return (int(h) * 3600 + int(m) * 60 + int(s)) * 1000 + int(ms)


def format_ms(ms: int) -> str:
    sign = "-" if ms < 0 else ""
    total = abs(int(round(ms)))
    hours, rem = divmod(total, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1_000)
    return f"{sign}{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def parse_timecode_ms(raw: str) -> int | None:
    """Parse HH:MM:SS,mmm / MM:SS,mmm / SS,mmm vers des millisecondes (>= 0)."""
    cleaned = raw.strip()
    if not cleaned:
        return None
    m = _USER_TC_RE.match(cleaned)
    if not m:
        return None
    g1, g2, g3, frac = m.group(1), m.group(2), m.group(3), m.group(4)
    if g1 is not None and g2 is not None:
        hours, minutes, seconds = int(g1), int(g2), int(g3)
        if minutes >= 60 or seconds >= 60:
            return None
    elif g1 is not None and g2 is None:
        hours, minutes, seconds = 0, int(g1), int(g3)
        if seconds >= 60:
            return None
    else:
        hours, minutes, seconds = 0, 0, int(g3)

    millis = int(frac.ljust(3, "0")[:3]) if frac else 0
    return (hours * 3600 + minutes * 60 + seconds) * 1000 + millis


def parse_srt_cues(clean_text: str) -> list[SrtCue]:
    """Découpe un texte SRT nettoyé en répliques structurées."""
    lines = clean_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    cues: list[SrtCue] = []
    idx = 0
    total = len(lines)

    while idx < total:
        line = lines[idx]
        m = _TIMECODE_FULL_RE.match(line)
        if not m:
            idx += 1
            continue

        start_ms = _tc_parts_to_ms(m.group(1), m.group(2), m.group(3), m.group(4))
        end_ms = _tc_parts_to_ms(m.group(5), m.group(6), m.group(7), m.group(8))
        tail = m.group(9) or ""
        idx += 1

        text_lines: list[str] = []
        while idx < total:
            cur = lines[idx]
            if not cur.strip():
                idx += 1
                break
            # Garde-fou : si un fichier omet la ligne vide avant la réplique suivante
            if _TIMECODE_FULL_RE.match(cur):
                break
            if (
                cur.strip().isdigit()
                and idx + 1 < total
                and _TIMECODE_FULL_RE.match(lines[idx + 1])
            ):
                idx += 1
                break
            text_lines.append(cur)
            idx += 1

        cues.append(
            SrtCue(start_ms=start_ms, end_ms=end_ms, tail=tail, lines=text_lines)
        )

    return cues


def compute_two_point_params(
    orig1_ms: int, real1_ms: int, orig2_ms: int, real2_ms: int
) -> SyncParams:
    if orig2_ms <= orig1_ms:
        raise ValueError(
            "Le timecode d'origine du point 2 doit être strictement supérieur au point 1."
        )
    if real2_ms <= real1_ms:
        raise ValueError(
            "Le timecode réel du point 2 doit être strictement supérieur au point 1."
        )
    scale = (real2_ms - real1_ms) / (orig2_ms - orig1_ms)
    offset_ms = int(round(real1_ms - scale * orig1_ms))
    summary = f"2 points : facteur ×{scale:.6f} · décalage initial {offset_ms:+d} ms"
    return SyncParams(scale=scale, offset_ms=offset_ms, summary=summary)


def cue_snippet(cue: SrtCue, max_len: int = 34) -> str:
    joined = " / ".join(
        _TAG_STRIP_RE.sub("", ln).strip() for ln in cue.lines if ln.strip()
    )
    if len(joined) > max_len:
        return joined[: max_len - 1] + "…"
    return joined


def apply_sync_to_cues(
    cues: list[SrtCue],
    scale: float,
    offset_ms: int,
    negative_mode: str = "clamp",  # "clamp" | "drop"
) -> SyncResult:
    if not cues:
        return SyncResult(
            clean_text="",
            total_cues=0,
            output_cues=0,
            negative_start_count=0,
            fully_negative_count=0,
            dropped_count=0,
            clamped_count=0,
            preview_head=[],
            preview_tail=[],
        )

    all_preview: list[SyncPreviewItem] = []
    out_blocks: list[str] = []
    neg_start_count = 0
    fully_neg_count = 0
    dropped_count = 0
    clamped_count = 0
    out_num = 1

    for i, cue in enumerate(cues, start=1):
        raw_start = int(round(cue.start_ms * scale + offset_ms))
        raw_end = int(round(cue.end_ms * scale + offset_ms))
        if raw_end < raw_start:
            raw_end = raw_start

        if raw_start < 0:
            neg_start_count += 1
        if raw_end <= 0:
            fully_neg_count += 1

        status = "ok"
        new_start = raw_start
        new_end = raw_end

        if negative_mode == "drop" and raw_end <= 0:
            status = "dropped"
            dropped_count += 1
        else:
            if raw_start < 0:
                new_start = 0
                status = "clamped"
                clamped_count += 1
            if new_end < new_start:
                new_end = new_start
            if new_end < 0:
                new_end = 0

            tc_line = f"{format_ms(new_start)} --> {format_ms(new_end)}{cue.tail}"
            block_lines = [str(out_num), tc_line] + cue.lines
            out_blocks.append("\n".join(block_lines))
            out_num += 1

        all_preview.append(
            SyncPreviewItem(
                cue_index=i,
                orig_start_ms=cue.start_ms,
                orig_end_ms=cue.end_ms,
                new_start_ms=new_start,
                new_end_ms=new_end,
                status=status,
                text_snippet=cue_snippet(cue),
            )
        )

    clean_text = ("\n\n".join(out_blocks) + "\n") if out_blocks else ""
    if len(all_preview) <= 6:
        head = list(all_preview)
        tail: list[SyncPreviewItem] = []
    else:
        head = all_preview[:3]
        tail = all_preview[-3:]

    return SyncResult(
        clean_text=clean_text,
        total_cues=len(cues),
        output_cues=len(out_blocks),
        negative_start_count=neg_start_count,
        fully_negative_count=fully_neg_count,
        dropped_count=dropped_count,
        clamped_count=clamped_count,
        preview_head=head,
        preview_tail=tail,
    )


def save_synced_srt_file(
    orig_srt_path: Path, clean_text: str, create_bak: bool = False
) -> Path:
    """Enregistre <nom>.synced.srt sans jamais écraser le fichier original."""
    if create_bak:
        bak_path = orig_srt_path.with_name(f"{orig_srt_path.name}.bak")
        if not bak_path.exists():
            shutil.copy2(orig_srt_path, bak_path)

    dest = orig_srt_path.with_name(f"{orig_srt_path.stem}.synced.srt")
    if dest.resolve() == orig_srt_path.resolve():
        dest = orig_srt_path.with_name(f"{orig_srt_path.stem}_synced.srt")

    tmp_fd, tmp_name = tempfile.mkstemp(
        prefix=".mangovo_srt_", suffix=".tmp", dir=str(dest.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(clean_text)
        os.replace(tmp_path, dest)
        return dest
    except BaseException:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def write_temp_srt(clean_text: str, prefix: str = "mangovo_preview_") -> Path:
    """Écrit un SRT temporaire UTF-8 sans BOM (ex. test VLC / mpv)."""
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=prefix, suffix=".srt")
    tmp_path = Path(tmp_name)
    with os.fdopen(tmp_fd, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(clean_text)
    return tmp_path


# ---------------------------------------------------------------------------
# Détection de langues, appariement simple et multi-pistes (mode Dossier)
# ---------------------------------------------------------------------------


def _tokenize_stem_part(text: str) -> list[str]:
    raw_tokens = [t.lower() for t in re.split(r"[._\-\s]+", text.strip()) if t]
    tokens: list[str] = []
    i = 0
    while i < len(raw_tokens):
        if i + 1 < len(raw_tokens):
            pair = f"{raw_tokens[i]}-{raw_tokens[i + 1]}"
            if pair in _LANG_TOKENS:
                tokens.append(pair)
                i += 2
                continue
        tokens.append(raw_tokens[i])
        i += 1
    return tokens


def _parse_subtitle_meta_tokens(
    remainder: str, allow_unknown: bool = False
) -> tuple[str | None, bool, bool, bool] | None:
    """Analyse les suffixes d'un .srt après le nom vidéo.

    Retourne (lang_label_or_None, is_forced, is_sdh, has_default_hint) ou None
    si des jetons inconnus indiquent probablement un autre film.
    """
    if not remainder:
        return (None, False, False, False)

    tokens = _tokenize_stem_part(remainder)
    lang_label: str | None = None
    is_forced = False
    is_sdh = False
    has_default_hint = False
    has_recognized = False

    for tok in tokens:
        if tok in _LANG_TOKENS:
            if lang_label is None:
                lang_label = _LANG_TOKENS[tok]
            has_recognized = True
        elif tok in _FORCED_TOKENS:
            is_forced = True
            has_recognized = True
        elif tok in _SDH_TOKENS:
            is_sdh = True
            has_recognized = True
        elif tok in _DEFAULT_HINT_TOKENS:
            has_default_hint = True
            has_recognized = True
        elif tok in _GENERIC_SUB_TOKENS:
            has_recognized = True
        elif tok.isdigit() and has_recognized:
            continue
        elif not allow_unknown:
            return None

    return (lang_label, is_forced, is_sdh, has_default_hint)


def _extract_episode_key(stem: str) -> tuple[int, int] | None:
    m = _EPISODE_RE.search(stem)
    if not m:
        return None
    if m.group(1) is not None and m.group(2) is not None:
        return (int(m.group(1)), int(m.group(2)))
    if m.group(3) is not None and m.group(4) is not None:
        return (int(m.group(3)), int(m.group(4)))
    return None


def _build_track_title(lang_label: str, is_forced: bool, is_sdh: bool) -> str:
    _, base_title, _ = LANGUAGE_OPTIONS.get(
        lang_label, ("und", "Sous-titres", "_sous-titres")
    )
    tags: list[str] = []
    if is_forced:
        tags.append("Forcé")
    if is_sdh:
        tags.append("SDH")
    if tags:
        return f"{base_title} ({', '.join(tags)})"
    return base_title


def find_matching_srt(video_path: Path) -> Path | None:
    parent = video_path.parent
    if not parent.is_dir():
        return None
    vstem = video_path.stem.lower()
    fr_priority = {
        f"{vstem}.fr",
        f"{vstem}.fre",
        f"{vstem}.fra",
        f"{vstem}.french",
        f"{vstem}_fr",
        f"{vstem}-fr",
        f"{vstem}.vostfr",
    }

    tier1: list[Path] = []
    tier2: list[Path] = []
    tier3: list[Path] = []
    try:
        for entry in parent.iterdir():
            if not entry.is_file() or entry.suffix.lower() != ".srt":
                continue
            s_stem = entry.stem.lower()
            if s_stem in fr_priority:
                tier1.append(entry)
            elif s_stem == vstem:
                tier2.append(entry)
            elif s_stem.startswith(
                (f"{vstem}.", f"{vstem}_", f"{vstem}-", f"{vstem} ")
            ):
                tier3.append(entry)
    except OSError:
        return None

    for bucket in (tier1, tier2, tier3):
        if bucket:
            return sorted(bucket, key=lambda p: (len(p.name), p.name.lower()))[0]
    return None


def guess_language_from_srt(srt_path: Path) -> str | None:
    tokens = _tokenize_stem_part(srt_path.stem)
    for tok in reversed(tokens[-4:]):
        if tok in _LANG_TOKENS:
            return _LANG_TOKENS[tok]
    return None


def sanitize_subfolder_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*]+', "_", name.strip()).strip(" .")
    return cleaned or "mkv_generes"


def sanitize_suffix(suffix: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*]+', "_", suffix.strip())
    return cleaned or "_sous-titres"


def build_batch_output_path(
    video_path: Path,
    output_mode: str,  # "subfolder" | "suffix"
    output_subfolder: str = "mkv_generes",
    output_suffix: str = "_sous-titres",
) -> Path:
    if output_mode == "suffix":
        suf = sanitize_suffix(output_suffix)
        out = video_path.with_name(f"{video_path.stem}{suf}.mkv")
    else:
        sub = sanitize_subfolder_name(output_subfolder)
        out = video_path.parent / sub / f"{video_path.stem}.mkv"

    if out.resolve() == video_path.resolve():
        out = video_path.with_name(f"{video_path.stem}_sous-titres.mkv")
    return out


def _choose_default_and_sort_tracks(
    tracks: list[BatchTrack], preferred_lang: str
) -> list[BatchTrack]:
    if not tracks:
        return tracks

    def _default_rank(t: BatchTrack) -> tuple:
        valid_score = 0 if t.report.is_valid else 1
        lang_score = 0 if t.lang_label == preferred_lang else 1
        # Priorité : piste complète non-SDH, puis forcée, puis SDH
        if not t.is_forced and not t.is_sdh:
            kind_score = 0
        elif t.is_forced and not t.is_sdh:
            kind_score = 1
        elif not t.is_forced and t.is_sdh:
            kind_score = 2
        else:
            kind_score = 3
        match_score = {"exact": 0, "suffixe": 1, "épisode": 2}.get(t.match_kind, 3)
        return (
            valid_score,
            lang_score,
            kind_score,
            match_score,
            t.srt_path.name.lower(),
        )

    ordered = sorted(tracks, key=_default_rank)
    for t in ordered:
        t.is_default = False
    for t in ordered:
        if t.report.is_valid:
            t.is_default = True
            break
    return ordered


def scan_folder_for_batch(
    root_dir: Path,
    recursive: bool = True,
    output_mode: str = "subfolder",
    output_subfolder: str = "mkv_generes",
    output_suffix: str = "_sous-titres",
    preferred_lang: str = "Français",
    forced_encoding_label: str = "Auto (recommandé)",
) -> BatchScanResult:
    """Scanne un dossier et associe automatiquement vidéos et pistes SRT multiples."""
    sub_name = sanitize_subfolder_name(output_subfolder)
    sub_name_low = sub_name.lower()
    suf_clean = sanitize_suffix(output_suffix)
    suf_low = suf_clean.lower()

    dirs_to_videos: dict[Path, list[Path]] = {}
    dirs_to_srts: dict[Path, list[Path]] = {}
    skipped_generated = 0

    def _walk(current: Path) -> None:
        try:
            entries = sorted(current.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        subdirs: list[Path] = []
        for entry in entries:
            if entry.is_dir():
                if recursive and entry.name.lower() != sub_name_low:
                    subdirs.append(entry)
                continue
            if not entry.is_file():
                continue
            ext = entry.suffix.lower()
            if ext in VIDEO_EXTENSIONS:
                # Évite de retraiter un MKV déjà produit par le mode suffixe
                if (
                    output_mode == "suffix"
                    and ext == ".mkv"
                    and suf_low
                    and entry.stem.lower().endswith(suf_low)
                ):
                    skipped_generated += 1
                    continue
                # Ignore un éventuel fichier temporaire résiduel
                if ".mangovo_tmp_" in entry.name:
                    continue
                dirs_to_videos.setdefault(current, []).append(entry)
            elif ext == ".srt":
                dirs_to_srts.setdefault(current, []).append(entry)
        for sd in subdirs:
            _walk(sd)

    _walk(root_dir)

    all_items: list[BatchItem] = []
    orphan_videos: list[Path] = []
    orphan_srts: list[Path] = []
    ambiguous_notes: list[str] = []

    all_dirs = sorted(
        set(dirs_to_videos.keys()) | set(dirs_to_srts.keys()),
        key=lambda p: str(p).lower(),
    )

    for cur_dir in all_dirs:
        videos = dirs_to_videos.get(cur_dir, [])
        srts = dirs_to_srts.get(cur_dir, [])
        if not videos:
            orphan_srts.extend(srts)
            continue
        if not srts:
            orphan_videos.extend(videos)
            continue

        assigned_srts: set[Path] = set()
        tracks_by_video: dict[Path, list[BatchTrack]] = {v: [] for v in videos}
        warnings_by_video: dict[Path, list[str]] = {v: [] for v in videos}

        # Étape 1 : correspondance exacte ou par suffixe (vidéos triées par nom le plus long)
        videos_by_len = sorted(videos, key=lambda p: (-len(p.stem), p.name.lower()))
        for video in videos_by_len:
            vstem = video.stem.lower()
            for srt in srts:
                if srt in assigned_srts:
                    continue
                s_stem = srt.stem.lower()
                match_kind: str | None = None
                remainder = ""
                if s_stem == vstem:
                    match_kind = "exact"
                    remainder = ""
                elif len(s_stem) > len(vstem) and s_stem.startswith(vstem):
                    sep = s_stem[len(vstem)]
                    if sep in (".", "_", "-", " "):
                        match_kind = "suffixe"
                        remainder = srt.stem[len(video.stem) + 1 :]
                if match_kind is None:
                    continue

                meta = _parse_subtitle_meta_tokens(remainder, allow_unknown=False)
                if meta is None:
                    continue

                lang_det, is_forced, is_sdh, _ = meta
                lang_label = lang_det or preferred_lang
                report = inspect_srt(srt, forced_encoding_label=forced_encoding_label)
                title = _build_track_title(lang_label, is_forced, is_sdh)
                tracks_by_video[video].append(
                    BatchTrack(
                        srt_path=srt,
                        lang_label=lang_label,
                        is_default=False,
                        is_forced=is_forced,
                        is_sdh=is_sdh,
                        track_title=title,
                        match_kind=match_kind,
                        report=report,
                    )
                )
                assigned_srts.add(srt)

        # Étape 2 : secours par numéro d'épisode (S01E02 / 1x02) sans aucune ambiguïté
        videos_by_ep: dict[tuple[int, int], list[Path]] = {}
        for v in videos:
            ek = _extract_episode_key(v.stem)
            if ek is not None:
                videos_by_ep.setdefault(ek, []).append(v)

        for srt in srts:
            if srt in assigned_srts:
                continue
            ek = _extract_episode_key(srt.stem)
            if ek is None or ek not in videos_by_ep:
                continue
            ep_videos = videos_by_ep[ek]
            if len(ep_videos) != 1:
                ep_tag = f"S{ek[0]:02d}E{ek[1]:02d}"
                ambiguous_notes.append(
                    f"Ambiguïté {ep_tag} dans {cur_dir.name} : {srt.name} "
                    f"({len(ep_videos)} vidéos candidates)."
                )
                continue

            target_video = ep_videos[0]
            m_ep = _EPISODE_RE.search(srt.stem)
            tail_str = srt.stem[m_ep.end() :] if m_ep else srt.stem
            meta = _parse_subtitle_meta_tokens(tail_str, allow_unknown=True)
            lang_det, is_forced, is_sdh, _ = meta or (None, False, False, False)
            if lang_det is None:
                lang_det = guess_language_from_srt(srt)
            lang_label = lang_det or preferred_lang
            report = inspect_srt(srt, forced_encoding_label=forced_encoding_label)
            title = _build_track_title(lang_label, is_forced, is_sdh)
            tracks_by_video[target_video].append(
                BatchTrack(
                    srt_path=srt,
                    lang_label=lang_label,
                    is_default=False,
                    is_forced=is_forced,
                    is_sdh=is_sdh,
                    track_title=title,
                    match_kind="épisode",
                    report=report,
                )
            )
            assigned_srts.add(srt)

        for srt in srts:
            if srt not in assigned_srts:
                orphan_srts.append(srt)

        for video in sorted(videos, key=lambda p: p.name.lower()):
            vtracks = _choose_default_and_sort_tracks(
                tracks_by_video[video], preferred_lang
            )
            if not vtracks:
                orphan_videos.append(video)
                continue

            seen_sigs: set[tuple[str, bool, bool]] = set()
            for tr in vtracks:
                sig = (tr.lang_label, tr.is_forced, tr.is_sdh)
                if sig in seen_sigs:
                    warnings_by_video[video].append(
                        f"Piste en doublon détectée ({tr.track_title}) : {tr.srt_path.name}"
                    )
                else:
                    seen_sigs.add(sig)

            out_path = build_batch_output_path(
                video,
                output_mode=output_mode,
                output_subfolder=sub_name,
                output_suffix=suf_clean,
            )
            already_exists = out_path.is_file() and out_path.stat().st_size > 0
            all_items.append(
                BatchItem(
                    video_path=video,
                    output_path=out_path,
                    tracks=vtracks,
                    already_exists=already_exists,
                    match_warnings=warnings_by_video[video],
                )
            )

    return BatchScanResult(
        root_dir=root_dir,
        items=all_items,
        orphan_videos=orphan_videos,
        orphan_srts=orphan_srts,
        ambiguous_notes=ambiguous_notes,
        skipped_generated_videos=skipped_generated,
    )


# ---------------------------------------------------------------------------
# Assemblage MKV sécurisé (multi-pistes, fichier temporaire + os.replace)
# ---------------------------------------------------------------------------


def build_output_path(
    video_path: Path, lang_label: str, extra_suffix: str = ""
) -> Path:
    _, _, suffix = LANGUAGE_OPTIONS.get(
        lang_label, ("und", "Sous-titres", "_sous-titres")
    )
    src_resolved = video_path.resolve()
    candidates = [
        video_path.with_name(f"{video_path.stem}{suffix}{extra_suffix}.mkv"),
        video_path.with_name(f"{video_path.stem}_sous-titres{extra_suffix}.mkv"),
    ]
    for cand in candidates:
        if cand.resolve() != src_resolved and not cand.exists():
            return cand
    counter = 2
    while True:
        cand = video_path.with_name(
            f"{video_path.stem}{suffix}{extra_suffix}_{counter}.mkv"
        )
        if cand.resolve() != src_resolved and not cand.exists():
            return cand
        counter += 1


def _hms_to_seconds(h: str, m: str, s: str) -> float:
    return int(h) * 3600 + int(m) * 60 + float(s)


def inspect_video(video_path: Path, ffmpeg_path: str) -> VideoProbe:
    cmd = [ffmpeg_path, "-hide_banner", "-i", str(video_path)]
    proc = subprocess.run(cmd, **_subprocess_kwargs())
    output = (proc.stderr or "") + "\n" + (proc.stdout or "")

    duration_sec: float | None = None
    m_dur = _DURATION_RE.search(output)
    if m_dur:
        duration_sec = _hms_to_seconds(m_dur.group(1), m_dur.group(2), m_dur.group(3))

    subtitle_codecs: list[str] = []
    subtitle_forced: list[bool] = []
    for m in _SUB_STREAM_RE.finditer(output):
        subtitle_codecs.append(m.group(1).lower())
        rest = (m.group(2) or "").lower()
        subtitle_forced.append("(forced)" in rest)

    return VideoProbe(
        duration_sec=duration_sec,
        subtitle_codecs=subtitle_codecs,
        subtitle_forced=subtitle_forced,
    )


def mux_video_and_tracks(
    video_path: Path,
    tracks: list[SubtitleTrackSpec],
    progress_cb: Callable[[float, str], None],
    cancel_event: threading.Event,
    output_path: Path | None = None,
    extra_suffix: str = "",
) -> MuxResult:
    ffmpeg_path = find_ffmpeg()
    if not ffmpeg_path:
        raise RuntimeError(
            "ffmpeg.exe (ou ffmpeg) est introuvable à côté du logiciel ou dans le PATH."
        )
    if not tracks:
        raise RuntimeError("Aucune piste de sous-titre à intégrer.")
    for t in tracks:
        if not t.srt_report.is_valid:
            raise RuntimeError(
                t.srt_report.error
                or f"Le fichier .srt « {t.srt_report.path.name} » n'est pas valide."
            )

    progress_cb(0.05, "Analyse de la vidéo source…")
    probe = inspect_video(video_path, ffmpeg_path)
    if cancel_event.is_set():
        raise CancelledError()

    if output_path is None:
        ref_lang = next(
            (t.lang_label for t in tracks if t.is_default), tracks[0].lang_label
        )
        final_output = build_output_path(
            video_path, ref_lang, extra_suffix=extra_suffix
        )
    else:
        final_output = output_path

    if final_output.resolve() == video_path.resolve():
        raise RuntimeError(
            "Sécurité anti-écrasement : la sortie ne peut pas remplacer le fichier source."
        )

    final_output.parent.mkdir(parents=True, exist_ok=True)
    tmp_output = final_output.with_name(
        f".{final_output.stem}.mangovo_tmp_{os.getpid()}_{threading.get_ident()}.mkv"
    )

    existing_sub_count = len(probe.subtitle_codecs)
    converted_existing = 0
    tmp_srts: list[Path] = []
    proc: subprocess.Popen | None = None

    try:
        for t in tracks:
            content = (
                t.text_override
                if t.text_override is not None
                else t.srt_report.clean_text
            )
            tmp_fd, tmp_name = tempfile.mkstemp(prefix="mangovo_", suffix=".srt")
            tmp_p = Path(tmp_name)
            with os.fdopen(tmp_fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(content)
            tmp_srts.append(tmp_p)

        cmd: list[str] = [
            ffmpeg_path,
            "-y",
            "-hide_banner",
            "-nostats",
            "-progress",
            "pipe:1",
            "-i",
            str(video_path),
        ]
        for tmp_p in tmp_srts:
            cmd.extend(["-sub_charenc", "UTF-8", "-i", str(tmp_p)])

        cmd.extend(
            [
                "-map",
                "0:v",
                "-map",
                "0:a?",
                "-map",
                "0:s?",
                "-map",
                "0:t?",
                "-map_chapters",
                "0",
                "-map_metadata",
                "0",
            ]
        )
        for i in range(len(tracks)):
            cmd.extend(["-map", f"{i + 1}:0"])

        cmd.extend(["-c", "copy"])

        # Convertit d'éventuels sous-titres mov_text (MP4), non supportés bruts en MKV
        for idx, codec in enumerate(probe.subtitle_codecs):
            if codec == "mov_text":
                cmd.extend([f"-c:s:{idx}", "srt"])
                converted_existing += 1

        # Retire uniquement "default" des pistes existantes en préservant leur éventuel drapeau "forced"
        any_new_default = any(t.is_default for t in tracks)
        if any_new_default:
            for idx in range(existing_sub_count):
                keep_forced = (
                    idx < len(probe.subtitle_forced) and probe.subtitle_forced[idx]
                )
                cmd.extend([f"-disposition:s:{idx}", "forced" if keep_forced else "0"])

        for i, t in enumerate(tracks):
            out_idx = existing_sub_count + i
            iso_lang, _, _ = LANGUAGE_OPTIONS.get(
                t.lang_label, ("und", "Sous-titres", "_sous-titres")
            )
            title = t.track_title or _build_track_title(
                t.lang_label, t.is_forced, t.is_sdh
            )
            flags: list[str] = []
            if t.is_default:
                flags.append("default")
            if t.is_forced:
                flags.append("forced")
            disposition = "+".join(flags) if flags else "0"

            cmd.extend(
                [
                    f"-c:s:{out_idx}",
                    "srt",
                    f"-metadata:s:s:{out_idx}",
                    f"language={iso_lang}",
                    f"-metadata:s:s:{out_idx}",
                    f"title={title}",
                    f"-disposition:s:{out_idx}",
                    disposition,
                ]
            )

        cmd.append(str(tmp_output))

        progress_cb(0.10, "Assemblage du fichier MKV (copie sans réencodage)…")
        proc = subprocess.Popen(cmd, **_subprocess_kwargs())
        with _ACTIVE_PROCS_LOCK:
            _ACTIVE_PROCS.add(proc)

        stderr_chunks: list[str] = []

        def _drain_stderr() -> None:
            if proc is None or proc.stderr is None:
                return
            for line in proc.stderr:
                stderr_chunks.append(line)

        err_thread = threading.Thread(target=_drain_stderr, daemon=True)
        err_thread.start()

        cancelled = False
        if proc.stdout is not None:
            for raw_line in proc.stdout:
                if cancel_event.is_set():
                    cancelled = True
                    proc.terminate()
                    break
                line = raw_line.strip()
                m_time = _OUT_TIME_RE.match(line)
                if m_time and probe.duration_sec and probe.duration_sec > 0:
                    cur = _hms_to_seconds(
                        m_time.group(1), m_time.group(2), m_time.group(3)
                    )
                    frac = 0.10 + 0.88 * min(max(cur / probe.duration_sec, 0.0), 1.0)
                    progress_cb(frac, f"Assemblage en cours… {int(frac * 100)} %")
                elif line == "progress=end":
                    progress_cb(0.99, "Finalisation du fichier MKV…")

        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        err_thread.join(timeout=3)

        if cancelled or cancel_event.is_set():
            raise CancelledError()

        if (
            proc.returncode != 0
            or not tmp_output.is_file()
            or tmp_output.stat().st_size == 0
        ):
            details = "".join(stderr_chunks[-20:]).strip()
            raise RuntimeError(f"FFmpeg a échoué (code {proc.returncode}).\n{details}")

        # Validation réussie : renommage atomique vers le fichier final
        os.replace(tmp_output, final_output)

        ref_track = next((t for t in tracks if t.is_default), tracks[0])
        ref_pos = tracks.index(ref_track)
        return MuxResult(
            output_path=final_output,
            track_count=len(tracks),
            track_index=existing_sub_count + ref_pos + 1,
            language_label=ref_track.lang_label,
            is_default=ref_track.is_default,
            converted_existing_subs=converted_existing,
        )
    except BaseException:
        if tmp_output.exists():
            try:
                tmp_output.unlink()
            except OSError:
                pass
        raise
    finally:
        if proc is not None:
            with _ACTIVE_PROCS_LOCK:
                _ACTIVE_PROCS.discard(proc)
        for tmp_p in tmp_srts:
            if tmp_p.exists():
                try:
                    tmp_p.unlink()
                except OSError:
                    pass


def mux_video_and_srt(
    video_path: Path,
    srt_report: SrtReport,
    lang_label: str,
    set_default: bool,
    progress_cb: Callable[[float, str], None],
    cancel_event: threading.Event,
    text_override: str | None = None,
    output_path: Path | None = None,
    extra_suffix: str = "",
) -> MuxResult:
    """Compatibilité directe pour une seule piste de sous-titre."""
    return mux_video_and_tracks(
        video_path=video_path,
        tracks=[
            SubtitleTrackSpec(
                srt_report=srt_report,
                lang_label=lang_label,
                is_default=set_default,
                is_forced=False,
                is_sdh=False,
                text_override=text_override,
            )
        ],
        progress_cb=progress_cb,
        cancel_event=cancel_event,
        output_path=output_path,
        extra_suffix=extra_suffix,
    )
