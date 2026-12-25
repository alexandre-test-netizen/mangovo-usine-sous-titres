from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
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

_LANG_TOKENS: dict[str, str] = {
    "fr": "Français",
    "fre": "Français",
    "fra": "Français",
    "french": "Français",
    "francais": "Français",
    "vf": "Français",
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
    "pt-br": "Portugais",
    "ru": "Russe",
    "rus": "Russe",
    "fi": "Finnois",
    "fin": "Finnois",
    "finnish": "Finnois",
    "jp": "Japonais",
    "ja": "Japonais",
    "jpn": "Japonais",
}

_TIMECODE_LINE_RE = re.compile(
    r"^(\s*\d{1,2}:\d{2}:\d{2})([,.])(\d{3}\s*-->\s*\d{1,2}:\d{2}:\d{2})([,.])(\d{3}.*)$"
)
_FRENCH_ACCENT_RE = re.compile(r"[àâäæçéèêëîïôœùûüÿÀÂÄÆÇÉÈÊËÎÏÔŒÙÛÜŸ«»’…€°]")
_TAG_STRIP_RE = re.compile(r"<[^>]+>|\{\\[^}]*\}")
_SUB_STREAM_RE = re.compile(
    r"Stream #0:\d+(?:\[[^\]]*\])?(?:\([^)]*\))?:\s*Subtitle:\s*([a-zA-Z0-9_]+)"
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
class VideoProbe:
    duration_sec: float | None
    subtitle_codecs: list[str]


@dataclass
class MuxResult:
    output_path: Path
    track_index: int
    language_label: str
    is_default: bool
    converted_existing_subs: int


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
    # Fallback dans le PATH système
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        if not folder:
            continue
        p = Path(folder) / exe_name
        if p.is_file():
            return str(p)
    return None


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
            elif s_stem.startswith((f"{vstem}.", f"{vstem}_", f"{vstem}-")):
                tier3.append(entry)
    except OSError:
        return None

    for bucket in (tier1, tier2, tier3):
        if bucket:
            return sorted(bucket, key=lambda p: (len(p.name), p.name.lower()))[0]
    return None


def guess_language_from_srt(srt_path: Path) -> str | None:
    tokens = [t.lower() for t in re.split(r"[._\-\s]+", srt_path.stem) if t]
    for tok in reversed(tokens[-3:]):
        if tok in _LANG_TOKENS:
            return _LANG_TOKENS[tok]
    return None


def build_output_path(video_path: Path, lang_label: str) -> Path:
    _, _, suffix = LANGUAGE_OPTIONS.get(
        lang_label, ("und", "Sous-titres", "_sous-titres")
    )
    src_resolved = video_path.resolve()
    candidates = [
        video_path.with_name(f"{video_path.stem}{suffix}.mkv"),
        video_path.with_name(f"{video_path.stem}_sous-titres.mkv"),
    ]
    for cand in candidates:
        if cand.resolve() != src_resolved and not cand.exists():
            return cand
    counter = 2
    while True:
        cand = video_path.with_name(f"{video_path.stem}{suffix}_{counter}.mkv")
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

    subtitle_codecs = [m.group(1).lower() for m in _SUB_STREAM_RE.finditer(output)]
    return VideoProbe(duration_sec=duration_sec, subtitle_codecs=subtitle_codecs)


def mux_video_and_srt(
    video_path: Path,
    srt_report: SrtReport,
    lang_label: str,
    set_default: bool,
    progress_cb: Callable[[float, str], None],
    cancel_event: threading.Event,
) -> MuxResult:
    ffmpeg_path = find_ffmpeg()
    if not ffmpeg_path:
        raise RuntimeError(
            "ffmpeg.exe (ou ffmpeg) est introuvable à côté du logiciel ou dans le PATH."
        )
    if not srt_report.is_valid:
        raise RuntimeError(srt_report.error or "Le fichier .srt n'est pas valide.")

    iso_lang, track_title, _ = LANGUAGE_OPTIONS.get(
        lang_label, ("und", "Sous-titres", "_sous-titres")
    )

    progress_cb(0.05, "Analyse de la vidéo source…")
    probe = inspect_video(video_path, ffmpeg_path)
    if cancel_event.is_set():
        raise CancelledError()

    output_path = build_output_path(video_path, lang_label)
    new_sub_idx = len(probe.subtitle_codecs)
    converted_existing = 0

    tmp_fd, tmp_name = tempfile.mkstemp(prefix="mangovo_", suffix=".srt")
    tmp_srt = Path(tmp_name)
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(srt_report.clean_text)

        cmd: list[str] = [
            ffmpeg_path,
            "-y",
            "-hide_banner",
            "-nostats",
            "-progress",
            "pipe:1",
            "-i",
            str(video_path),
            "-sub_charenc",
            "UTF-8",
            "-i",
            str(tmp_srt),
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
            "-map",
            "1:0",
            "-c",
            "copy",
        ]

        # Convertit d'éventuels sous-titres mov_text (MP4), non supportés en copie brute dans MKV
        for idx, codec in enumerate(probe.subtitle_codecs):
            if codec == "mov_text":
                cmd.extend([f"-c:s:{idx}", "srt"])
                converted_existing += 1

        # Cible uniquement la nouvelle piste pour ne pas casser d'éventuels ASS/PGS existants
        cmd.extend(
            [
                f"-c:s:{new_sub_idx}",
                "srt",
                f"-metadata:s:s:{new_sub_idx}",
                f"language={iso_lang}",
                f"-metadata:s:s:{new_sub_idx}",
                f"title={track_title}",
            ]
        )

        if set_default:
            for idx in range(new_sub_idx):
                cmd.extend([f"-disposition:s:{idx}", "0"])
            cmd.extend([f"-disposition:s:{new_sub_idx}", "default"])
        else:
            cmd.extend([f"-disposition:s:{new_sub_idx}", "0"])

        cmd.append(str(output_path))

        progress_cb(0.10, "Assemblage du fichier MKV (copie sans réencodage)…")
        proc = subprocess.Popen(cmd, **_subprocess_kwargs())
        stderr_chunks: list[str] = []

        def _drain_stderr() -> None:
            if proc.stderr is None:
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
            if output_path.exists():
                try:
                    output_path.unlink()
                except OSError:
                    pass
            raise CancelledError()

        if proc.returncode != 0 or not output_path.exists():
            if output_path.exists() and output_path.stat().st_size == 0:
                try:
                    output_path.unlink()
                except OSError:
                    pass
            details = "".join(stderr_chunks[-20:]).strip()
            raise RuntimeError(f"FFmpeg a échoué (code {proc.returncode}).\n{details}")

        return MuxResult(
            output_path=output_path,
            track_index=new_sub_idx + 1,
            language_label=lang_label,
            is_default=set_default,
            converted_existing_subs=converted_existing,
        )
    finally:
        if tmp_srt.exists():
            try:
                tmp_srt.unlink()
            except OSError:
                pass
