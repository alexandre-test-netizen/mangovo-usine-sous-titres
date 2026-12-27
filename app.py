from __future__ import annotations

import datetime
import gc
import json
import multiprocessing
import os
import queue
import subprocess
import sys
import tempfile
import threading
import tkinter as tk
import traceback
from pathlib import Path
from tkinter import filedialog, messagebox
from urllib.parse import unquote, urlparse

import customtkinter as ctk

try:
    from PIL import Image, ImageEnhance, ImageOps, ImageTk

    _PIL_AVAILABLE = True
except Exception:
    Image = None
    ImageEnhance = None
    ImageOps = None
    ImageTk = None
    _PIL_AVAILABLE = False

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD

    _DND_IMPORTED = True
except Exception:
    DND_FILES = None
    TkinterDnD = None
    _DND_IMPORTED = False

from mux_engine import (
    ENCODING_OPTIONS,
    FPS_PRESETS,
    LANGUAGE_OPTIONS,
    VIDEO_EXTENSIONS,
    BatchItem,
    BatchOutcome,
    BatchScanResult,
    CancelledError,
    MuxResult,
    SrtCue,
    SrtReport,
    SubtitleTrackSpec,
    SyncResult,
    app_base_dir,
    apply_sync_to_cues,
    build_batch_output_path,
    compute_two_point_params,
    cue_snippet,
    find_ffmpeg,
    find_matching_srt,
    find_media_player,
    format_ms,
    guess_language_from_srt,
    inspect_srt,
    mux_video_and_srt,
    mux_video_and_tracks,
    parse_srt_cues,
    parse_timecode_ms,
    sanitize_subfolder_name,
    sanitize_suffix,
    save_synced_srt_file,
    scan_folder_for_batch,
    terminate_active_ffmpeg,
    write_temp_srt,
)

if sys.platform == "win32":
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "MangOVO.UsineASousTitre"
        )
    except Exception:
        pass

APP_TITLE = "MangOVO - L'usine à Sous Titre"
BG_CANDIDATES = (
    "background.png",
    "background.jpg",
    "background.jpeg",
    "background.webp",
)

TAB_SINGLE = "Fichier unique"
TAB_BATCH = "Dossier (lot)"
TAB_SYNC = "Synchro"

NEG_MODE_CLAMP = "Caler à 00:00:00,000"
NEG_MODE_DROP = "Supprimer entièrement négatives"

SYNC_SAVE_MKV_ONLY = "MKV uniquement (temporaire)"
SYNC_SAVE_SRT = "MKV + nom.synced.srt"
SYNC_SAVE_SRT_BAK = "MKV + nom.synced.srt (+ .bak)"

BATCH_OUT_SUBFOLDER = "Sous-dossier dédié"
BATCH_OUT_SUFFIX = "Suffixe sur le nom"

SETTINGS_FILE = "settings.json"


class _DummyStream:
    def write(self, _data: str) -> int:
        return 0

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False


if sys.stdout is None:
    sys.stdout = _DummyStream()  # type: ignore[assignment]
if sys.stderr is None:
    sys.stderr = _DummyStream()  # type: ignore[assignment]


def _settings_path() -> Path:
    return app_base_dir() / SETTINGS_FILE


def _load_settings() -> dict:
    try:
        p = _settings_path()
        if p.is_file():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _save_settings(data: dict) -> None:
    tmp_path: Path | None = None
    try:
        dest = _settings_path()
        dest.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        tmp_fd, tmp_name = tempfile.mkstemp(
            prefix=".settings_", suffix=".tmp", dir=str(dest.parent)
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(tmp_fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def log_error(context: str, details: str) -> None:
    try:
        log_path = app_base_dir() / "erreur.log"
        stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] {context}\n{details.rstrip()}\n{'-' * 60}\n")
    except Exception:
        pass


def _install_global_error_hooks() -> None:
    def _sys_hook(exc_type, exc_val, exc_tb) -> None:
        log_error(
            "Erreur fatale",
            "".join(traceback.format_exception(exc_type, exc_val, exc_tb)),
        )

    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        tb = "".join(
            traceback.format_exception(
                args.exc_type, args.exc_value, args.exc_traceback
            )
        )
        log_error(f"Erreur thread ({args.thread.name if args.thread else '?'})", tb)

    sys.excepthook = _sys_hook
    threading.excepthook = _thread_hook


def _find_asset_file(*filenames: str) -> Path | None:
    search_dirs: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        search_dirs.append(Path(meipass))
    if getattr(sys, "frozen", False):
        search_dirs.append(Path(sys.executable).resolve().parent)
    search_dirs.append(Path(__file__).resolve().parent)

    for filename in filenames:
        for base in search_dirs:
            cand = base / filename
            if cand.is_file():
                return cand
    return None


def _short_name(path: Path, max_len: int = 48) -> str:
    name = path.name
    if len(name) > max_len:
        half = (max_len - 1) // 2
        return name[:half] + "…" + name[-(max_len - half - 1) :]
    return name


def _format_offset_human(offset_ms: int) -> str:
    return f"{offset_ms / 1000.0:+.3f}".replace(".", ",") + " s"


def _report_led(report: SrtReport) -> tuple[str, str]:
    """Retourne (symbole, couleur) représentant l'état qualité/encodage d'un .srt."""
    if not report.is_valid:
        return ("●", "#ec7063")
    if report.mojibake_detected and not report.mojibake_fixed:
        return ("●", "#f5b041")
    if report.detected_encoding == "UTF-8" and not report.had_bom:
        return ("●", "#58d68d")
    return ("●", "#7fb3f5")


if _DND_IMPORTED and TkinterDnD is not None:

    class _AppBase(ctk.CTk, TkinterDnD.DnDWrapper):
        pass

else:

    class _AppBase(ctk.CTk):
        pass


class MangOvoSubtitleFactoryApp(_AppBase):
    def __init__(self) -> None:
        super().__init__()
        self._apply_window_icon()
        if sys.platform == "win32":
            self.after(250, self._apply_window_icon)

        self._dnd_enabled = False
        if _DND_IMPORTED and TkinterDnD is not None:
            try:
                self.TkdndVersion = TkinterDnD._require(self)
                self._dnd_enabled = True
            except Exception:
                log_error("Initialisation glisser-déposer", traceback.format_exc())
                self._dnd_enabled = False

        ctk.set_appearance_mode("Dark")
        ctk.set_default_color_theme("blue")

        self.title(APP_TITLE)
        self.geometry("940x730")
        self.minsize(820, 660)
        self.configure(fg_color="#12151c")

        self._settings = _load_settings()
        saved_dir = self._settings.get("last_dir")
        self.last_dir: Path | None = (
            Path(saved_dir) if isinstance(saved_dir, str) and saved_dir else None
        )

        # Valeurs persistantes du mode de sortie lot (sous-dossier vs suffixe)
        self._batch_subfolder_value = sanitize_subfolder_name(
            str(self._settings.get("batch_output_subfolder", "mkv_generes"))
        )
        self._batch_suffix_value = sanitize_suffix(
            str(self._settings.get("batch_output_suffix", "_sous-titres"))
        )
        saved_bmode = self._settings.get("batch_output_mode", BATCH_OUT_SUBFOLDER)
        if saved_bmode not in (BATCH_OUT_SUBFOLDER, BATCH_OUT_SUFFIX):
            saved_bmode = BATCH_OUT_SUBFOLDER
        self._active_batch_mode = str(saved_bmode)

        # État commun (Fichier unique + Synchro)
        self.video_path: Path | None = None
        self.srt_path: Path | None = None
        self.srt_report: SrtReport | None = None
        self.sync_cues: list[SrtCue] = []
        self.sync_last_result: SyncResult | None = None
        self.sync_last_params: tuple[float, int] | None = None

        # État mode Dossier (lot)
        self.batch_folder: Path | None = None
        self.batch_scan: BatchScanResult | None = None
        self._batch_check_vars: list[tuple[BatchItem, tk.BooleanVar]] = []
        self._is_scanning_batch = False

        # Runtime & fermeture propre
        self.last_output: Path | None = None
        self.msg_queue: queue.Queue = queue.Queue()
        self.cancel_event = threading.Event()
        self.is_running = False
        self._closing = False
        self._worker_thread: threading.Thread | None = None
        self._preview_tmp_files: list[Path] = []
        self._player_info = find_media_player()

        # Arrière-plan
        self._raw_bg_image = None
        self._bg_photo = None
        self._bg_item: int | None = None
        self._bg_resize_job: str | None = None
        self._last_bg_size: tuple[int, int] = (0, 0)
        self._load_background_image()

        self._build_ui()
        self._register_drop_zone()
        self.after(100, self._poll_queue)
        self.protocol("WM_DELETE_WINDOW", self._on_quit_click)

    # -----------------------------------------------------------------------
    # Utilitaires fenêtre, icône, réglages, fond
    # -----------------------------------------------------------------------

    def report_callback_exception(self, exc, val, tb) -> None:
        details = "".join(traceback.format_exception(exc, val, tb))
        log_error("Erreur interface Tkinter", details)
        messagebox.showerror(
            "Erreur inattendue", f"{val}\n\nDétail enregistré dans erreur.log."
        )

    def _get_initial_dir(self) -> Path | None:
        if self.last_dir is not None and self.last_dir.is_dir():
            return self.last_dir
        return None

    def _save_last_dir(self, folder: Path) -> None:
        try:
            resolved = folder.resolve()
            if not resolved.is_dir():
                return
            self.last_dir = resolved
            self._settings["last_dir"] = str(resolved)
            _save_settings(self._settings)
        except Exception:
            pass

    def _commit_active_batch_target(self) -> None:
        """Sauvegarde la valeur saisie dans le champ cible actif (sous-dossier ou suffixe)."""
        raw = self.batch_target_var.get()
        if self._active_batch_mode == BATCH_OUT_SUBFOLDER:
            cleaned = sanitize_subfolder_name(raw)
            self._batch_subfolder_value = cleaned
        else:
            cleaned = sanitize_suffix(raw)
            self._batch_suffix_value = cleaned
        if raw != cleaned:
            self.batch_target_var.set(cleaned)

    def _save_preferences(self) -> None:
        try:
            self._commit_active_batch_target()
            self._settings.update(
                {
                    "lang": self.lang_var.get(),
                    "encoding": self.enc_var.get(),
                    "set_default": bool(self.default_var.get()),
                    "batch_recursive": bool(self.batch_recursive_var.get()),
                    "batch_skip_existing": bool(self.batch_skip_existing_var.get()),
                    "batch_output_mode": self.batch_out_mode_var.get(),
                    "batch_output_subfolder": self._batch_subfolder_value,
                    "batch_output_suffix": self._batch_suffix_value,
                    "batch_default_lang": self.batch_lang_var.get(),
                    "sync_negative_mode": self.sync_neg_var.get(),
                    "sync_save_mode": self.sync_save_var.get(),
                }
            )
            _save_settings(self._settings)
        except Exception:
            pass

    def _apply_window_icon(self) -> None:
        if sys.platform == "win32":
            ico = _find_asset_file("icon.ico")
            if ico is not None:
                try:
                    self.iconbitmap(str(ico))
                except Exception:
                    pass
        else:
            png = _find_asset_file("icon.png")
            if png is not None:
                try:
                    self._icon_photo = tk.PhotoImage(file=str(png))
                    self.iconphoto(True, self._icon_photo)
                except Exception:
                    pass

    def _load_background_image(self) -> None:
        if not _PIL_AVAILABLE or Image is None or ImageEnhance is None:
            return
        bg_path = _find_asset_file(*BG_CANDIDATES)
        if bg_path is None:
            return
        try:
            img = Image.open(bg_path).convert("RGB")
            self._raw_bg_image = ImageEnhance.Brightness(img).enhance(0.82)
        except Exception:
            log_error("Chargement image de fond", traceback.format_exc())
            self._raw_bg_image = None

    def _on_bg_resize(self, _event) -> None:
        if self._raw_bg_image is None:
            return
        if self._bg_resize_job is not None:
            try:
                self.after_cancel(self._bg_resize_job)
            except Exception:
                pass
        self._bg_resize_job = self.after(30, self._render_background)

    def _render_background(self) -> None:
        self._bg_resize_job = None
        if (
            self._raw_bg_image is None
            or ImageOps is None
            or ImageTk is None
            or Image is None
        ):
            return
        w = self._bg_canvas.winfo_width()
        h = self._bg_canvas.winfo_height()
        if w < 20 or h < 20 or (w, h) == self._last_bg_size:
            return
        self._last_bg_size = (w, h)
        try:
            fitted = ImageOps.fit(
                self._raw_bg_image, (w, h), method=Image.Resampling.LANCZOS
            )
            self._bg_photo = ImageTk.PhotoImage(fitted)
            if self._bg_item is None:
                self._bg_item = self._bg_canvas.create_image(
                    0, 0, anchor="nw", image=self._bg_photo
                )
            else:
                self._bg_canvas.itemconfigure(self._bg_item, image=self._bg_photo)
        except Exception:
            log_error("Rendu image de fond", traceback.format_exc())

    # -----------------------------------------------------------------------
    # Construction de l'interface (3 onglets compacts + barre d'état commune)
    # -----------------------------------------------------------------------

    def _build_ui(self) -> None:
        self._bg_canvas = tk.Canvas(self, highlightthickness=0, bd=0, bg="#12151c")
        self._bg_canvas.place(x=0, y=0, relwidth=1, relheight=1)
        self._bg_canvas.bind("<Configure>", self._on_bg_resize)
        tk.Misc.lower(self._bg_canvas)

        self._default_card_border = "#3d465b"
        self.card = ctk.CTkFrame(
            self,
            fg_color="#161922",
            border_width=2,
            border_color=self._default_card_border,
            corner_radius=0,
        )
        self.card.pack(expand=True, fill="both", padx=36, pady=24)

        inner = ctk.CTkFrame(self.card, fg_color="transparent")
        inner.pack(fill="both", expand=True, padx=22, pady=16)

        # En-tête compact
        ctk.CTkLabel(
            inner,
            text=APP_TITLE,
            font=ctk.CTkFont(size=22, weight="bold"),
            text_color="#eef2fa",
        ).pack(anchor="w")

        hint_sub = (
            "Assemblage MKV sans réencodage — glissez-déposez vidéo, .srt ou dossier dans la fenêtre"
            if self._dnd_enabled
            else "Assemblage MKV sans réencodage (UTF-8, traitement par lot et synchronisation)"
        )
        ctk.CTkLabel(
            inner,
            text=hint_sub,
            font=ctk.CTkFont(size=12),
            text_color="#9aa5bc",
        ).pack(anchor="w", pady=(1, 8))

        # Onglets compacts
        self.tabview = ctk.CTkTabview(
            inner,
            fg_color="#191d28",
            segmented_button_fg_color="#10131a",
            segmented_button_selected_color="#2a5fa0",
            segmented_button_selected_hover_color="#234f86",
            segmented_button_unselected_color="#1f2430",
            segmented_button_unselected_hover_color="#2a3142",
            corner_radius=8,
            command=self._on_tab_changed,
        )
        self.tabview.pack(fill="both", expand=True, pady=(0, 10))

        self.tab_single = self.tabview.add(TAB_SINGLE)
        self.tab_batch = self.tabview.add(TAB_BATCH)
        self.tab_sync = self.tabview.add(TAB_SYNC)

        self._build_single_tab(self.tab_single)
        self._build_batch_tab(self.tab_batch)
        self._build_sync_tab(self.tab_sync)

        # Barre inférieure commune : progression, statut, Ouvrir, Quitter
        footer = ctk.CTkFrame(inner, fg_color="transparent")
        footer.pack(fill="x")

        self.progress = ctk.CTkProgressBar(footer, height=11)
        self.progress.set(0.0)
        self.progress.pack(fill="x", pady=(0, 5))

        bottom_row = ctk.CTkFrame(footer, fg_color="transparent")
        bottom_row.pack(fill="x")

        self.status_label = ctk.CTkLabel(
            bottom_row,
            text="Prêt.",
            anchor="w",
            wraplength=560,
            justify="left",
            text_color="#c6cfdf",
        )
        self.status_label.pack(side="left", fill="x", expand=True, padx=(0, 10))

        self.open_btn = ctk.CTkButton(
            bottom_row,
            text="Ouvrir le dossier",
            width=136,
            height=34,
            state="disabled",
            fg_color="transparent",
            border_width=1,
            border_color="#4b566e",
            text_color="#dbe2f0",
            command=self._open_output_folder,
        )
        self.open_btn.pack(side="left", padx=(0, 8))

        self.quit_btn = ctk.CTkButton(
            bottom_row,
            text="Quitter",
            width=96,
            height=34,
            fg_color=("#B84040", "#8F3030"),
            hover_color=("#963232", "#702424"),
            text_color="white",
            command=self._on_quit_click,
        )
        self.quit_btn.pack(side="left")

    def _on_tab_changed(self) -> None:
        if self.tabview.get() == TAB_SYNC:
            self._refresh_sync_track_note()
            self._update_sync_preview()

    # ---------------- Onglet 1 : Fichier unique ----------------

    def _build_single_tab(self, parent: ctk.CTkFrame) -> None:
        video_box = ctk.CTkFrame(parent, fg_color="#1f2430", corner_radius=8)
        video_box.pack(fill="x", padx=8, pady=(8, 10))

        self.video_btn = ctk.CTkButton(
            video_box,
            text="1. Sélectionner la vidéo…",
            width=215,
            height=38,
            command=self._choose_video,
        )
        self.video_btn.pack(side="left", padx=12, pady=10)

        self.video_label = ctk.CTkLabel(
            video_box,
            text="Aucune vidéo sélectionnée",
            anchor="w",
            text_color="#9aa5bc",
        )
        self.video_label.pack(side="left", fill="x", expand=True, padx=(4, 12))

        srt_box = ctk.CTkFrame(parent, fg_color="#1f2430", corner_radius=8)
        srt_box.pack(fill="x", padx=8, pady=(0, 10))

        srt_top = ctk.CTkFrame(srt_box, fg_color="transparent")
        srt_top.pack(fill="x", padx=12, pady=(10, 4))

        self.srt_btn = ctk.CTkButton(
            srt_top,
            text="2. Sélectionner le .srt…",
            width=215,
            height=38,
            command=self._choose_srt,
        )
        self.srt_btn.pack(side="left")

        self.srt_label = ctk.CTkLabel(
            srt_top,
            text="Aucun fichier sous-titre sélectionné",
            anchor="w",
            text_color="#9aa5bc",
        )
        self.srt_label.pack(side="left", fill="x", expand=True, padx=(14, 4))

        self.enc_status_label = ctk.CTkLabel(
            srt_box,
            text="Encodage et accents vérifiés automatiquement avant l'assemblage.",
            anchor="w",
            wraplength=760,
            justify="left",
            font=ctk.CTkFont(size=12),
            text_color="#8d99b2",
        )
        self.enc_status_label.pack(fill="x", padx=12, pady=(0, 2))

        self.preview_label = ctk.CTkLabel(
            srt_box,
            text="",
            anchor="w",
            wraplength=760,
            justify="left",
            font=ctk.CTkFont(size=12, slant="italic"),
            text_color="#d5dceb",
        )
        self.preview_label.pack(fill="x", padx=12, pady=(0, 8))

        self.mojibake_var = ctk.BooleanVar(value=False)
        self.mojibake_chk = ctk.CTkCheckBox(
            srt_box,
            text="Corriger le double encodage détecté (ex. Ã© → é)",
            variable=self.mojibake_var,
            command=self._recheck_srt,
        )

        opts = ctk.CTkFrame(parent, fg_color="#1f2430", corner_radius=8)
        opts.pack(fill="x", padx=8, pady=(0, 14))
        opts.grid_columnconfigure((0, 1), weight=1, uniform="col")

        ctk.CTkLabel(opts, text="Langue de la piste", text_color="#cbd3e3").grid(
            row=0, column=0, sticky="w", padx=12, pady=(10, 2)
        )
        ctk.CTkLabel(opts, text="Encodage du .srt", text_color="#cbd3e3").grid(
            row=0, column=1, sticky="w", padx=12, pady=(10, 2)
        )

        saved_lang = self._settings.get("lang", "Français")
        if saved_lang not in LANGUAGE_OPTIONS:
            saved_lang = "Français"
        self.lang_var = ctk.StringVar(value=saved_lang)
        self.lang_menu = ctk.CTkOptionMenu(
            opts,
            variable=self.lang_var,
            values=list(LANGUAGE_OPTIONS.keys()),
            command=lambda _v: (
                self._save_preferences(),
                self._refresh_sync_track_note(),
            ),
        )
        self.lang_menu.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 8))

        saved_enc = self._settings.get("encoding", "Auto (recommandé)")
        if saved_enc not in ENCODING_OPTIONS:
            saved_enc = "Auto (recommandé)"
        self.enc_var = ctk.StringVar(value=saved_enc)
        self.enc_menu = ctk.CTkOptionMenu(
            opts,
            variable=self.enc_var,
            values=list(ENCODING_OPTIONS.keys()),
            command=lambda _v: (self._save_preferences(), self._recheck_srt()),
        )
        self.enc_menu.grid(row=1, column=1, sticky="ew", padx=12, pady=(0, 8))

        self.default_var = ctk.BooleanVar(
            value=bool(self._settings.get("set_default", True))
        )
        self.default_chk = ctk.CTkCheckBox(
            opts,
            text="Activer ces sous-titres par défaut dans VLC / TV (en conservant les pistes existantes)",
            variable=self.default_var,
            command=lambda: (self._save_preferences(), self._refresh_sync_track_note()),
        )
        self.default_chk.grid(
            row=2, column=0, columnspan=2, sticky="w", padx=12, pady=(2, 12)
        )

        self.run_btn = ctk.CTkButton(
            parent,
            text="3. Lancer le traitement",
            height=46,
            font=ctk.CTkFont(size=15, weight="bold"),
            fg_color="#1f8b4c",
            hover_color="#186f3c",
            command=self._on_single_primary_click,
        )
        self.run_btn.pack(fill="x", padx=8, pady=(4, 6))

    # ---------------- Onglet 2 : Dossier (lot) ----------------

    def _build_batch_tab(self, parent: ctk.CTkFrame) -> None:
        top_box = ctk.CTkFrame(parent, fg_color="#1f2430", corner_radius=8)
        top_box.pack(fill="x", padx=8, pady=(6, 6))

        self.batch_pick_btn = ctk.CTkButton(
            top_box,
            text="Choisir un dossier…",
            width=168,
            height=34,
            command=self._choose_batch_folder,
        )
        self.batch_pick_btn.pack(side="left", padx=10, pady=8)

        self.batch_folder_label = ctk.CTkLabel(
            top_box,
            text="Aucun dossier sélectionné",
            anchor="w",
            text_color="#9aa5bc",
        )
        self.batch_folder_label.pack(side="left", fill="x", expand=True, padx=(2, 8))

        self.batch_refresh_btn = ctk.CTkButton(
            top_box,
            text="Actualiser",
            width=96,
            height=32,
            state="disabled",
            fg_color="#2a3142",
            hover_color="#384259",
            command=self._refresh_batch_scan,
        )
        self.batch_refresh_btn.pack(side="right", padx=10, pady=8)

        opts = ctk.CTkFrame(parent, fg_color="#1f2430", corner_radius=8)
        opts.pack(fill="x", padx=8, pady=(0, 6))
        opts.grid_columnconfigure((0, 1, 2), weight=1)

        self.batch_recursive_var = ctk.BooleanVar(
            value=bool(self._settings.get("batch_recursive", True))
        )
        self.batch_recursive_chk = ctk.CTkCheckBox(
            opts,
            text="Inclure les sous-dossiers",
            variable=self.batch_recursive_var,
            command=self._on_batch_option_changed,
        )
        self.batch_recursive_chk.grid(row=0, column=0, sticky="w", padx=10, pady=(8, 4))

        self.batch_skip_existing_var = ctk.BooleanVar(
            value=bool(self._settings.get("batch_skip_existing", True))
        )
        self.batch_skip_existing_chk = ctk.CTkCheckBox(
            opts,
            text="Ignorer les MKV déjà générés",
            variable=self.batch_skip_existing_var,
            command=self._on_batch_skip_toggled,
        )
        self.batch_skip_existing_chk.grid(
            row=0, column=1, sticky="w", padx=10, pady=(8, 4)
        )

        lang_frame = ctk.CTkFrame(opts, fg_color="transparent")
        lang_frame.grid(row=0, column=2, sticky="e", padx=10, pady=(8, 4))
        ctk.CTkLabel(
            lang_frame,
            text="Langue défaut :",
            font=ctk.CTkFont(size=12),
            text_color="#cbd3e3",
        ).pack(side="left", padx=(0, 6))

        saved_blang = self._settings.get("batch_default_lang", "Français")
        if saved_blang not in LANGUAGE_OPTIONS:
            saved_blang = "Français"
        self.batch_lang_var = ctk.StringVar(value=saved_blang)
        self.batch_lang_menu = ctk.CTkOptionMenu(
            lang_frame,
            variable=self.batch_lang_var,
            width=126,
            height=28,
            values=list(LANGUAGE_OPTIONS.keys()),
            command=lambda _v: self._on_batch_option_changed(),
        )
        self.batch_lang_menu.pack(side="left")

        out_row = ctk.CTkFrame(opts, fg_color="transparent")
        out_row.grid(row=1, column=0, columnspan=3, sticky="ew", padx=10, pady=(2, 8))

        ctk.CTkLabel(
            out_row,
            text="Sortie anti-écrasement :",
            font=ctk.CTkFont(size=12),
            text_color="#cbd3e3",
        ).pack(side="left", padx=(0, 8))

        self.batch_out_mode_var = ctk.StringVar(value=self._active_batch_mode)
        self.batch_out_mode_menu = ctk.CTkOptionMenu(
            out_row,
            variable=self.batch_out_mode_var,
            width=165,
            height=28,
            values=[BATCH_OUT_SUBFOLDER, BATCH_OUT_SUFFIX],
            command=lambda _v: self._on_batch_output_mode_changed(),
        )
        self.batch_out_mode_menu.pack(side="left", padx=(0, 8))

        initial_target = (
            self._batch_subfolder_value
            if self._active_batch_mode == BATCH_OUT_SUBFOLDER
            else self._batch_suffix_value
        )
        self.batch_target_var = ctk.StringVar(value=initial_target)
        self.batch_target_entry = ctk.CTkEntry(
            out_row,
            width=155,
            height=28,
            textvariable=self.batch_target_var,
        )
        self.batch_target_entry.pack(side="left", padx=(0, 10))
        self.batch_target_entry.bind(
            "<FocusOut>", lambda _e: self._on_batch_target_edited()
        )
        self.batch_target_entry.bind(
            "<Return>", lambda _e: self._on_batch_target_edited()
        )

        ctk.CTkLabel(
            out_row,
            text="Pistes MKV existantes : ajout conservé",
            font=ctk.CTkFont(size=11),
            text_color="#8d99b2",
        ).pack(side="right")

        # Barre d'actions de la liste d'aperçu
        toolbar = ctk.CTkFrame(parent, fg_color="transparent")
        toolbar.pack(fill="x", padx=8, pady=(0, 4))

        self.batch_all_btn = ctk.CTkButton(
            toolbar,
            text="Tout cocher",
            width=95,
            height=26,
            font=ctk.CTkFont(size=11),
            fg_color="#2a3142",
            hover_color="#384259",
            command=lambda: self._set_all_batch_checks(True),
        )
        self.batch_all_btn.pack(side="left", padx=(0, 6))

        self.batch_none_btn = ctk.CTkButton(
            toolbar,
            text="Tout décocher",
            width=102,
            height=26,
            font=ctk.CTkFont(size=11),
            fg_color="#2a3142",
            hover_color="#384259",
            command=lambda: self._set_all_batch_checks(False),
        )
        self.batch_none_btn.pack(side="left", padx=(0, 10))

        self.batch_summary_label = ctk.CTkLabel(
            toolbar,
            text="Sélectionnez un dossier pour analyser les vidéos et sous-titres.",
            anchor="w",
            font=ctk.CTkFont(size=12),
            text_color="#aeb8cc",
        )
        self.batch_summary_label.pack(side="left", fill="x", expand=True)

        self.batch_orphans_btn = ctk.CTkButton(
            toolbar,
            text="Orphelins (0)",
            width=112,
            height=26,
            state="disabled",
            font=ctk.CTkFont(size=11),
            fg_color="#4c3c1e",
            hover_color="#665028",
            command=self._show_orphans_dialog,
        )
        self.batch_orphans_btn.pack(side="right")

        # Liste cochable d'aperçu
        self.batch_scroll = ctk.CTkScrollableFrame(
            parent, fg_color="#141821", corner_radius=8, height=195
        )
        self.batch_scroll.pack(fill="both", expand=True, padx=8, pady=(0, 8))

        ctk.CTkLabel(
            self.batch_scroll,
            text="Aperçu vide — les appariements (vidéo ↔ SRTs + langue + encodage) apparaîtront ici.",
            text_color="#7b879e",
            font=ctk.CTkFont(size=12),
        ).pack(pady=36)

        self.batch_run_btn = ctk.CTkButton(
            parent,
            text="Lancer le lot",
            height=42,
            font=ctk.CTkFont(size=14, weight="bold"),
            fg_color="#1f8b4c",
            hover_color="#186f3c",
            command=self._on_batch_primary_click,
        )
        self.batch_run_btn.pack(fill="x", padx=8, pady=(0, 4))

    # ---------------- Onglet 3 : Synchro ----------------

    def _build_sync_tab(self, parent: ctk.CTkFrame) -> None:
        pick_box = ctk.CTkFrame(parent, fg_color="#1f2430", corner_radius=8)
        pick_box.pack(fill="x", padx=8, pady=(6, 6))
        pick_box.grid_columnconfigure((1, 3), weight=1)

        self.sync_vid_btn = ctk.CTkButton(
            pick_box,
            text="Vidéo…",
            width=82,
            height=30,
            command=self._choose_video,
        )
        self.sync_vid_btn.grid(row=0, column=0, padx=(10, 6), pady=7)

        self.sync_video_label = ctk.CTkLabel(
            pick_box,
            text="Aucune vidéo",
            anchor="w",
            font=ctk.CTkFont(size=12),
            text_color="#9aa5bc",
        )
        self.sync_video_label.grid(row=0, column=1, sticky="ew", padx=(0, 12))

        self.sync_srt_btn = ctk.CTkButton(
            pick_box,
            text=".srt…",
            width=74,
            height=30,
            command=self._choose_srt,
        )
        self.sync_srt_btn.grid(row=0, column=2, padx=(0, 6), pady=7)

        self.sync_srt_label = ctk.CTkLabel(
            pick_box,
            text="Aucun .srt",
            anchor="w",
            font=ctk.CTkFont(size=12),
            text_color="#9aa5bc",
        )
        self.sync_srt_label.grid(row=0, column=3, sticky="ew", padx=(0, 10))

        self.sync_track_note = ctk.CTkLabel(
            pick_box,
            text="",
            anchor="w",
            font=ctk.CTkFont(size=11),
            text_color="#8d99b2",
        )
        self.sync_track_note.grid(
            row=1, column=0, columnspan=4, sticky="w", padx=10, pady=(0, 5)
        )
        self._refresh_sync_track_note()

        # Mode de recalage
        mode_box = ctk.CTkFrame(parent, fg_color="#1f2430", corner_radius=8)
        mode_box.pack(fill="x", padx=8, pady=(0, 6))

        mode_top = ctk.CTkFrame(mode_box, fg_color="transparent")
        mode_top.pack(fill="x", padx=10, pady=(7, 4))

        self.sync_mode_var = ctk.StringVar(value="Décalage simple")
        self.sync_mode_seg = ctk.CTkSegmentedButton(
            mode_top,
            values=["Décalage simple", "Conversion FPS", "2 points"],
            variable=self.sync_mode_var,
            command=self._on_sync_mode_changed,
        )
        self.sync_mode_seg.pack(side="left")

        self.sync_formula_label = ctk.CTkLabel(
            mode_top,
            text="Décalage : 0 ms (+0,000 s)",
            anchor="e",
            font=ctk.CTkFont(size=12),
            text_color="#8ec5ff",
        )
        self.sync_formula_label.pack(side="right", fill="x", expand=True, padx=(10, 0))

        # Cadres dynamiques des 3 modes
        self.sync_offset_frame = ctk.CTkFrame(mode_box, fg_color="transparent")
        self.sync_fps_row = ctk.CTkFrame(mode_box, fg_color="transparent")
        self.sync_two_pts_frame = ctk.CTkFrame(mode_box, fg_color="transparent")

        # Contrôle FPS
        ctk.CTkLabel(
            self.sync_fps_row,
            text="Conversion FPS :",
            font=ctk.CTkFont(size=12),
            text_color="#cbd3e3",
        ).pack(side="left", padx=(0, 8))

        self.sync_fps_var = ctk.StringVar(value=list(FPS_PRESETS.keys())[0])
        self.sync_fps_menu = ctk.CTkOptionMenu(
            self.sync_fps_row,
            variable=self.sync_fps_var,
            values=list(FPS_PRESETS.keys()),
            width=260,
            height=28,
            command=lambda _v: self._update_sync_preview(),
        )
        self.sync_fps_menu.pack(side="left")

        # Contrôle décalage constant + raccourcis VLC (-500, -100, +100, +500 ms)
        ctk.CTkLabel(
            self.sync_offset_frame,
            text="Décalage (ms) :",
            font=ctk.CTkFont(size=12),
            text_color="#cbd3e3",
        ).pack(side="left", padx=(0, 8))

        self.sync_offset_var = ctk.StringVar(value="0")
        self.sync_offset_entry = ctk.CTkEntry(
            self.sync_offset_frame,
            width=96,
            height=28,
            textvariable=self.sync_offset_var,
        )
        self.sync_offset_entry.pack(side="left", padx=(0, 8))
        self.sync_offset_entry.bind(
            "<KeyRelease>", lambda _e: self._update_sync_preview()
        )

        self._nudge_btns: list[ctk.CTkButton] = []
        for delta, lbl in (
            (-500, "-500 ms"),
            (-100, "-100 ms"),
            (0, "0"),
            (100, "+100 ms"),
            (500, "+500 ms"),
        ):
            btn = ctk.CTkButton(
                self.sync_offset_frame,
                text=lbl,
                width=70 if delta != 0 else 42,
                height=28,
                font=ctk.CTkFont(size=11),
                fg_color="#2a3142",
                hover_color="#384259",
                command=lambda d=delta: self._nudge_offset(d),
            )
            btn.pack(side="left", padx=2)
            self._nudge_btns.append(btn)

        self.sync_offset_sec_label = ctk.CTkLabel(
            self.sync_offset_frame,
            text="(+0,000 s)",
            font=ctk.CTkFont(size=12),
            text_color="#9aa5bc",
        )
        self.sync_offset_sec_label.pack(side="left", padx=(8, 0))

        # Contrôle 2 points
        self.sync_two_pts_frame.grid_columnconfigure(4, weight=1)
        ctk.CTkLabel(
            self.sync_two_pts_frame,
            text="Point 1 (orig / réel) :",
            font=ctk.CTkFont(size=12),
            text_color="#cbd3e3",
        ).grid(row=0, column=0, sticky="w", padx=(0, 6), pady=2)

        self.sync_p1_orig_var = ctk.StringVar(value="")
        self.sync_p1_real_var = ctk.StringVar(value="")
        self.sync_p1_orig_entry = ctk.CTkEntry(
            self.sync_two_pts_frame,
            width=110,
            height=26,
            textvariable=self.sync_p1_orig_var,
        )
        self.sync_p1_orig_entry.grid(row=0, column=1, padx=2, pady=2)
        ctk.CTkLabel(self.sync_two_pts_frame, text="→").grid(row=0, column=2, padx=4)
        self.sync_p1_real_entry = ctk.CTkEntry(
            self.sync_two_pts_frame,
            width=110,
            height=26,
            textvariable=self.sync_p1_real_var,
        )
        self.sync_p1_real_entry.grid(row=0, column=3, padx=2, pady=2)
        self.sync_p1_hint = ctk.CTkLabel(
            self.sync_two_pts_frame,
            text="",
            anchor="w",
            font=ctk.CTkFont(size=11, slant="italic"),
            text_color="#8d99b2",
        )
        self.sync_p1_hint.grid(row=0, column=4, sticky="ew", padx=(8, 0))

        ctk.CTkLabel(
            self.sync_two_pts_frame,
            text="Point 2 (orig / réel) :",
            font=ctk.CTkFont(size=12),
            text_color="#cbd3e3",
        ).grid(row=1, column=0, sticky="w", padx=(0, 6), pady=2)

        self.sync_p2_orig_var = ctk.StringVar(value="")
        self.sync_p2_real_var = ctk.StringVar(value="")
        self.sync_p2_orig_entry = ctk.CTkEntry(
            self.sync_two_pts_frame,
            width=110,
            height=26,
            textvariable=self.sync_p2_orig_var,
        )
        self.sync_p2_orig_entry.grid(row=1, column=1, padx=2, pady=2)
        ctk.CTkLabel(self.sync_two_pts_frame, text="→").grid(row=1, column=2, padx=4)
        self.sync_p2_real_entry = ctk.CTkEntry(
            self.sync_two_pts_frame,
            width=110,
            height=26,
            textvariable=self.sync_p2_real_var,
        )
        self.sync_p2_real_entry.grid(row=1, column=3, padx=2, pady=2)
        self.sync_p2_hint = ctk.CTkLabel(
            self.sync_two_pts_frame,
            text="",
            anchor="w",
            font=ctk.CTkFont(size=11, slant="italic"),
            text_color="#8d99b2",
        )
        self.sync_p2_hint.grid(row=1, column=4, sticky="ew", padx=(8, 0))

        for ent in (
            self.sync_p1_orig_entry,
            self.sync_p1_real_entry,
            self.sync_p2_orig_entry,
            self.sync_p2_real_entry,
        ):
            ent.bind("<KeyRelease>", lambda _e: self._update_sync_preview())

        self.sync_offset_frame.pack(fill="x", padx=10, pady=(2, 8))

        # Options négatifs et sauvegarde
        sopts = ctk.CTkFrame(parent, fg_color="#1f2430", corner_radius=8)
        sopts.pack(fill="x", padx=8, pady=(0, 6))
        sopts.grid_columnconfigure((0, 1), weight=1, uniform="scol")

        neg_row = ctk.CTkFrame(sopts, fg_color="transparent")
        neg_row.grid(row=0, column=0, sticky="ew", padx=10, pady=7)
        ctk.CTkLabel(
            neg_row,
            text="Négatifs :",
            font=ctk.CTkFont(size=12),
            text_color="#cbd3e3",
        ).pack(side="left", padx=(0, 6))
        saved_neg = self._settings.get("sync_negative_mode", NEG_MODE_CLAMP)
        if saved_neg not in (NEG_MODE_CLAMP, NEG_MODE_DROP):
            saved_neg = NEG_MODE_CLAMP
        self.sync_neg_var = ctk.StringVar(value=saved_neg)
        self.sync_neg_menu = ctk.CTkOptionMenu(
            neg_row,
            variable=self.sync_neg_var,
            values=[NEG_MODE_CLAMP, NEG_MODE_DROP],
            height=28,
            command=lambda _v: (self._save_preferences(), self._update_sync_preview()),
        )
        self.sync_neg_menu.pack(side="left", fill="x", expand=True)

        save_row = ctk.CTkFrame(sopts, fg_color="transparent")
        save_row.grid(row=0, column=1, sticky="ew", padx=10, pady=7)
        ctk.CTkLabel(
            save_row,
            text="Sortie .srt :",
            font=ctk.CTkFont(size=12),
            text_color="#cbd3e3",
        ).pack(side="left", padx=(0, 6))
        saved_ssave = self._settings.get("sync_save_mode", SYNC_SAVE_MKV_ONLY)
        if saved_ssave not in (
            SYNC_SAVE_MKV_ONLY,
            SYNC_SAVE_SRT,
            SYNC_SAVE_SRT_BAK,
        ):
            saved_ssave = SYNC_SAVE_MKV_ONLY
        self.sync_save_var = ctk.StringVar(value=saved_ssave)
        self.sync_save_menu = ctk.CTkOptionMenu(
            save_row,
            variable=self.sync_save_var,
            values=[SYNC_SAVE_MKV_ONLY, SYNC_SAVE_SRT, SYNC_SAVE_SRT_BAK],
            height=28,
            command=lambda _v: self._save_preferences(),
        )
        self.sync_save_menu.pack(side="left", fill="x", expand=True)

        # Alerte négatifs / erreurs de saisie
        self.sync_warning_label = ctk.CTkLabel(
            parent,
            text="",
            anchor="w",
            wraplength=800,
            justify="left",
            font=ctk.CTkFont(size=12),
            text_color="#f5b041",
        )
        self.sync_warning_label.pack(fill="x", padx=10, pady=(0, 2))

        # Aperçu Avant → Après (3 premières + 3 dernières répliques)
        mono_family = "Consolas" if sys.platform == "win32" else "TkFixedFont"
        self.sync_preview_box = ctk.CTkTextbox(
            parent,
            height=130,
            fg_color="#121620",
            text_color="#dce4f2",
            font=ctk.CTkFont(family=mono_family, size=11),
            corner_radius=8,
            wrap="none",
        )
        self.sync_preview_box.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.sync_preview_box.configure(state="disabled")

        # Boutons d'action Synchro
        sbtn_row = ctk.CTkFrame(parent, fg_color="transparent")
        sbtn_row.pack(fill="x", padx=8, pady=(0, 4))

        player_label = (
            f"Tester dans {self._player_info[0]}"
            if self._player_info is not None
            else "VLC / mpv introuvable"
        )
        self.sync_test_btn = ctk.CTkButton(
            sbtn_row,
            text=player_label,
            width=185,
            height=38,
            state=("normal" if self._player_info is not None else "disabled"),
            fg_color="#2a5fa0",
            hover_color="#224c80",
            command=self._test_sync_in_player,
        )
        self.sync_test_btn.pack(side="left", padx=(0, 8))

        self.sync_export_btn = ctk.CTkButton(
            sbtn_row,
            text="Exporter .srt seul",
            width=155,
            height=38,
            fg_color="#2a3142",
            hover_color="#384259",
            command=self._export_synced_srt_only,
        )
        self.sync_export_btn.pack(side="left", padx=(0, 8))

        self.sync_run_btn = ctk.CTkButton(
            sbtn_row,
            text="Générer le MKV synchronisé",
            height=38,
            font=ctk.CTkFont(size=14, weight="bold"),
            fg_color="#1f8b4c",
            hover_color="#186f3c",
            command=self._on_sync_primary_click,
        )
        self.sync_run_btn.pack(side="left", fill="x", expand=True)

    def _refresh_sync_track_note(self) -> None:
        if not hasattr(self, "sync_track_note"):
            return
        lang = self.lang_var.get()
        is_def = "par défaut" if self.default_var.get() else "non par défaut"
        enc = self.enc_var.get()
        self.sync_track_note.configure(
            text=(
                f"Piste MKV héritée de l'onglet Fichier unique : {lang} ({is_def}) · "
                f"Encodage : {enc} · Fichier original .srt jamais écrasé"
            )
        )

    # -----------------------------------------------------------------------
    # Glisser-déposer (sensible à l'onglet et aux dossiers)
    # -----------------------------------------------------------------------

    def _register_drop_zone(self) -> None:
        if not self._dnd_enabled or DND_FILES is None:
            return
        try:
            self.drop_target_register(DND_FILES)
            self.dnd_bind("<<DragEnter>>", self._on_drag_enter)
            self.dnd_bind("<<DragLeave>>", self._on_drag_leave)
            self.dnd_bind("<<Drop>>", self._on_drop_files)
        except Exception:
            log_error("Enregistrement zone glisser-déposer", traceback.format_exc())
            self._dnd_enabled = False

    def _on_drag_enter(self, event):
        if not self.is_running:
            self.card.configure(border_color="#3b8ed0")
        return getattr(event, "action", None)

    def _on_drag_leave(self, _event) -> None:
        self.card.configure(border_color=self._default_card_border)

    @staticmethod
    def _parse_dropped_path(raw: str) -> Path | None:
        cleaned = raw.strip()
        if cleaned.startswith("{") and cleaned.endswith("}"):
            cleaned = cleaned[1:-1]
        if cleaned.startswith("file://"):
            parsed = urlparse(cleaned)
            path_str = unquote(parsed.path)
            if (
                sys.platform == "win32"
                and path_str.startswith("/")
                and len(path_str) > 2
                and path_str[2] == ":"
            ):
                path_str = path_str[1:]
            return Path(path_str)
        return Path(cleaned) if cleaned else None

    def _on_drop_files(self, event):
        self.card.configure(border_color=self._default_card_border)
        if self.is_running:
            return getattr(event, "action", None)

        raw_data = getattr(event, "data", "") or ""
        try:
            raw_paths = self.tk.splitlist(raw_data)
        except Exception:
            raw_paths = (raw_data,)

        dropped_dir: Path | None = None
        dropped_video: Path | None = None
        dropped_srt: Path | None = None
        for item in raw_paths:
            candidate = self._parse_dropped_path(str(item))
            if candidate is None:
                continue
            if candidate.is_dir() and dropped_dir is None:
                dropped_dir = candidate
            elif candidate.is_file():
                ext = candidate.suffix.lower()
                if ext in VIDEO_EXTENSIONS and dropped_video is None:
                    dropped_video = candidate
                elif ext == ".srt" and dropped_srt is None:
                    dropped_srt = candidate

        if dropped_dir is not None:
            self.tabview.set(TAB_BATCH)
            self._set_batch_folder(dropped_dir)
            return getattr(event, "action", None)

        if dropped_video is None and dropped_srt is None:
            self.status_label.configure(
                text="Format non reconnu : déposez une vidéo (.mp4, .mkv…), un .srt ou un dossier."
            )
            return getattr(event, "action", None)

        if self.tabview.get() == TAB_BATCH:
            self.tabview.set(TAB_SINGLE)

        if dropped_video is not None:
            self._set_video(dropped_video, auto_find_srt=(dropped_srt is None))
        if dropped_srt is not None:
            self._set_srt(dropped_srt, auto_note=False)
        return getattr(event, "action", None)

    # -----------------------------------------------------------------------
    # Logique Fichier unique (partagée avec Synchro)
    # -----------------------------------------------------------------------

    def _choose_video(self) -> None:
        kwargs: dict = {
            "title": "Sélectionner la vidéo",
            "filetypes": [
                ("Vidéos", "*.mp4 *.mkv *.avi *.mov *.webm *.wmv *.m4v *.flv"),
                ("Tous les fichiers", "*.*"),
            ],
        }
        if (init_dir := self._get_initial_dir()) is not None:
            kwargs["initialdir"] = str(init_dir)
        path_str = filedialog.askopenfilename(**kwargs)
        if path_str:
            self._set_video(Path(path_str), auto_find_srt=True)

    def _choose_srt(self) -> None:
        init_dir = (
            self.video_path.parent
            if self.video_path is not None
            else self._get_initial_dir()
        )
        kwargs: dict = {
            "title": "Sélectionner le fichier sous-titre (.srt)",
            "filetypes": [("Sous-titres SRT", "*.srt"), ("Tous les fichiers", "*.*")],
        }
        if init_dir is not None and init_dir.is_dir():
            kwargs["initialdir"] = str(init_dir)
        path_str = filedialog.askopenfilename(**kwargs)
        if path_str:
            self._set_srt(Path(path_str), auto_note=False)

    def _set_video(self, path: Path, auto_find_srt: bool = True) -> None:
        self.video_path = path.resolve()
        self._save_last_dir(self.video_path.parent)
        self.video_label.configure(
            text=_short_name(self.video_path), text_color="#eef2fa"
        )
        self.sync_video_label.configure(
            text=_short_name(self.video_path, 34), text_color="#eef2fa"
        )

        matched = find_matching_srt(self.video_path) if auto_find_srt else None
        if matched is not None:
            self._set_srt(matched, auto_note=True)
        else:
            self.status_label.configure(
                text="Vidéo chargée. Sélectionnez maintenant le fichier .srt."
                if not self.srt_path
                else "Vidéo et .srt prêts."
            )

    def _set_srt(self, path: Path, auto_note: bool = False) -> None:
        self.srt_path = path.resolve()
        self._save_last_dir(self.srt_path.parent)
        self.srt_label.configure(text=_short_name(self.srt_path), text_color="#eef2fa")
        self.sync_srt_label.configure(
            text=_short_name(self.srt_path, 34), text_color="#eef2fa"
        )
        self.mojibake_var.set(False)
        guessed = guess_language_from_srt(self.srt_path)
        if guessed in LANGUAGE_OPTIONS:
            self.lang_var.set(guessed)
            self._save_preferences()
            self._refresh_sync_track_note()
        self._recheck_srt(reset_two_points=True)
        if auto_note and self.srt_report and self.srt_report.is_valid:
            self.status_label.configure(
                text="Sous-titre voisin détecté automatiquement. Vérifiez l'aperçu puis lancez."
            )

    def _recheck_srt(self, reset_two_points: bool = False) -> None:
        if self.srt_path is None:
            return
        report = inspect_srt(
            self.srt_path,
            forced_encoding_label=self.enc_var.get(),
            fix_mojibake=bool(self.mojibake_var.get()),
        )
        self.srt_report = report

        if not report.is_valid:
            self.mojibake_chk.pack_forget()
            self.enc_status_label.configure(
                text=f"Erreur : {report.error}", text_color="#ec7063"
            )
            self.preview_label.configure(text="")
            self.sync_cues = []
            self._update_sync_preview()
            self.status_label.configure(
                text="Corrigez le fichier .srt avant de lancer."
            )
            return

        if report.mojibake_detected:
            self.mojibake_chk.pack(anchor="w", padx=12, pady=(0, 8))
        else:
            self.mojibake_chk.pack_forget()

        if report.mojibake_detected and not report.mojibake_fixed:
            status_color = "#f5b041"
        elif report.detected_encoding == "UTF-8" and not report.had_bom:
            status_color = "#58d68d"
        else:
            status_color = "#7fb3f5"

        self.enc_status_label.configure(text=report.summary, text_color=status_color)

        if report.preview_line:
            prefix = (
                "Aperçu (accents) : " if report.preview_has_accents else "Aperçu : "
            )
            self.preview_label.configure(text=f"{prefix}« {report.preview_line} »")
        else:
            self.preview_label.configure(text="")

        self.sync_cues = parse_srt_cues(report.clean_text)
        if reset_two_points and self.sync_cues:
            first_c = self.sync_cues[0]
            last_c = self.sync_cues[-1]
            t1 = format_ms(first_c.start_ms)
            t2 = format_ms(last_c.start_ms)
            self.sync_p1_orig_var.set(t1)
            self.sync_p1_real_var.set(t1)
            self.sync_p2_orig_var.set(t2)
            self.sync_p2_real_var.set(t2)
            self.sync_p1_hint.configure(text=f"« {cue_snippet(first_c, 26)} »")
            self.sync_p2_hint.configure(text=f"« {cue_snippet(last_c, 26)} »")

        self._refresh_sync_track_note()
        self._update_sync_preview()

        if self.video_path is not None and not self.is_running:
            self.status_label.configure(
                text="Prêt ! Vérifiez l'aperçu des accents puis cliquez sur « 3. Lancer le traitement »."
            )

    def _on_single_primary_click(self) -> None:
        if self.is_running:
            self._trigger_cancel()
            return
        self._start_single_mux()

    def _start_single_mux(self) -> None:
        if not self.video_path:
            messagebox.showwarning("Vidéo manquante", "Sélectionnez d'abord une vidéo.")
            return
        if not self.srt_path or self.srt_report is None:
            messagebox.showwarning(
                "Sous-titre manquant", "Sélectionnez d'abord un fichier .srt."
            )
            return
        if not self.srt_report.is_valid:
            messagebox.showerror(
                "Fichier .srt invalide",
                self.srt_report.error or "Le fichier .srt ne peut pas être utilisé.",
            )
            return
        if not find_ffmpeg():
            messagebox.showerror(
                "FFmpeg manquant",
                "Le fichier ffmpeg.exe (ou ffmpeg) est introuvable à côté du logiciel.",
            )
            return

        self.cancel_event.clear()
        self.last_output = None
        self.open_btn.configure(state="disabled")
        self._set_running(True, active_tab=TAB_SINGLE)
        self.progress.set(0.02)
        self.status_label.configure(text="Démarrage…")

        video_path = self.video_path
        report = self.srt_report
        lang_label = self.lang_var.get()
        set_default = bool(self.default_var.get())

        def _worker() -> None:
            try:
                res = mux_video_and_srt(
                    video_path=video_path,
                    srt_report=report,
                    lang_label=lang_label,
                    set_default=set_default,
                    progress_cb=lambda frac, msg: self.msg_queue.put(
                        ("progress", frac, msg)
                    ),
                    cancel_event=self.cancel_event,
                )
                self.msg_queue.put(("done", res))
            except CancelledError:
                self.msg_queue.put(("cancelled",))
            except Exception as exc:
                log_error("Erreur assemblage MKV", traceback.format_exc())
                self.msg_queue.put(("error", str(exc)))

        self._worker_thread = threading.Thread(target=_worker, daemon=True)
        self._worker_thread.start()

    # -----------------------------------------------------------------------
    # Logique Dossier (lot)
    # -----------------------------------------------------------------------

    def _choose_batch_folder(self) -> None:
        kwargs: dict = {"title": "Choisir un dossier contenant des vidéos et .srt"}
        if (init_dir := self._get_initial_dir()) is not None:
            kwargs["initialdir"] = str(init_dir)
        path_str = filedialog.askdirectory(**kwargs)
        if path_str:
            self._set_batch_folder(Path(path_str))

    def _set_batch_folder(self, folder: Path) -> None:
        self.batch_folder = folder.resolve()
        self._save_last_dir(self.batch_folder)
        self.batch_folder_label.configure(
            text=_short_name(self.batch_folder, 52), text_color="#eef2fa"
        )
        self.batch_refresh_btn.configure(state="normal")
        self._refresh_batch_scan()

    def _on_batch_option_changed(self) -> None:
        self._save_preferences()
        if self.batch_folder is not None and not self.is_running:
            self._refresh_batch_scan()

    def _on_batch_skip_toggled(self) -> None:
        self._save_preferences()
        skip = bool(self.batch_skip_existing_var.get())
        for item, var in self._batch_check_vars:
            if item.already_exists and skip:
                var.set(False)
            elif item.already_exists and not skip and item.has_valid_tracks:
                var.set(True)
        self._update_batch_summary_label()

    def _on_batch_output_mode_changed(self) -> None:
        self._commit_active_batch_target()
        new_mode = self.batch_out_mode_var.get()
        self._active_batch_mode = new_mode
        if new_mode == BATCH_OUT_SUBFOLDER:
            self.batch_target_var.set(self._batch_subfolder_value)
        else:
            self.batch_target_var.set(self._batch_suffix_value)
        self._save_preferences()
        if self.batch_folder is not None and not self.is_running:
            self._refresh_batch_scan()

    def _on_batch_target_edited(self) -> None:
        self._commit_active_batch_target()
        self._save_preferences()
        if self.batch_folder is not None and not self.is_running:
            self._refresh_batch_scan()

    def _refresh_batch_scan(self) -> None:
        if self.batch_folder is None or self._is_scanning_batch:
            return
        self._commit_active_batch_target()
        self._is_scanning_batch = True
        self.batch_refresh_btn.configure(state="disabled")
        self.batch_summary_label.configure(text="Analyse du dossier en cours…")
        self.status_label.configure(text="Analyse des vidéos et des sous-titres…")

        folder = self.batch_folder
        recursive = bool(self.batch_recursive_var.get())
        out_mode = (
            "subfolder" if self._active_batch_mode == BATCH_OUT_SUBFOLDER else "suffix"
        )
        subfolder = self._batch_subfolder_value
        suffix = self._batch_suffix_value
        pref_lang = self.batch_lang_var.get()
        enc_label = self.enc_var.get()

        def _scan_worker() -> None:
            try:
                res = scan_folder_for_batch(
                    root_dir=folder,
                    recursive=recursive,
                    output_mode=out_mode,
                    output_subfolder=subfolder,
                    output_suffix=suffix,
                    preferred_lang=pref_lang,
                    forced_encoding_label=enc_label,
                )
                self.msg_queue.put(("batch_scan_done", res))
            except Exception as exc:
                log_error("Erreur analyse dossier", traceback.format_exc())
                self.msg_queue.put(("batch_scan_error", str(exc)))

        threading.Thread(target=_scan_worker, daemon=True).start()

    def _render_batch_list(self, scan: BatchScanResult) -> None:
        for child in self.batch_scroll.winfo_children():
            child.destroy()
        self._batch_check_vars.clear()
        try:
            self.batch_scroll._parent_canvas.yview_moveto(0)
        except Exception:
            pass

        skip_existing = bool(self.batch_skip_existing_var.get())
        if not scan.items:
            msg = (
                "Aucune paire vidéo ↔ .srt trouvée dans ce dossier."
                if not scan.orphan_videos and not scan.orphan_srts
                else "Aucun appariement détecté — consultez le bouton « Orphelins »."
            )
            ctk.CTkLabel(
                self.batch_scroll,
                text=msg,
                text_color="#9aa5bc",
                font=ctk.CTkFont(size=12),
            ).pack(pady=30)
        else:
            for item in scan.items:
                row = ctk.CTkFrame(
                    self.batch_scroll, fg_color="#1d222e", corner_radius=6
                )
                row.pack(fill="x", padx=4, pady=3)

                initial_checked = item.has_valid_tracks and not (
                    skip_existing and item.already_exists
                )
                var = tk.BooleanVar(value=initial_checked)
                self._batch_check_vars.append((item, var))

                header = ctk.CTkFrame(row, fg_color="transparent")
                header.pack(fill="x", padx=8, pady=(5, 2))

                rel_vid = item.video_path
                try:
                    rel_label = str(rel_vid.relative_to(scan.root_dir))
                except ValueError:
                    rel_label = rel_vid.name

                chk = ctk.CTkCheckBox(
                    header,
                    text=rel_label,
                    variable=var,
                    state=("normal" if item.has_valid_tracks else "disabled"),
                    font=ctk.CTkFont(size=12, weight="bold"),
                    command=self._update_batch_summary_label,
                )
                chk.pack(side="left", fill="x", expand=True)

                if item.already_exists:
                    ctk.CTkLabel(
                        header,
                        text="Déjà généré",
                        font=ctk.CTkFont(size=11),
                        text_color="#f5b041",
                    ).pack(side="right", padx=(6, 2))
                elif not item.has_valid_tracks:
                    ctk.CTkLabel(
                        header,
                        text="SRT invalide",
                        font=ctk.CTkFont(size=11),
                        text_color="#ec7063",
                    ).pack(side="right", padx=(6, 2))
                else:
                    ctk.CTkLabel(
                        header,
                        text=f"{len(item.valid_tracks)} piste(s)",
                        font=ctk.CTkFont(size=11),
                        text_color="#8ec5ff",
                    ).pack(side="right", padx=(6, 2))

                for tr in item.tracks:
                    tr_row = ctk.CTkFrame(row, fg_color="transparent")
                    tr_row.pack(fill="x", padx=30, pady=(0, 2))
                    dot, dot_col = _report_led(tr.report)
                    ctk.CTkLabel(
                        tr_row,
                        text=dot,
                        width=14,
                        font=ctk.CTkFont(size=12),
                        text_color=dot_col,
                    ).pack(side="left")

                    tags: list[str] = [tr.lang_label]
                    if tr.is_default:
                        tags.append("défaut")
                    if tr.is_forced:
                        tags.append("forcé")
                    if tr.is_sdh:
                        tags.append("SDH")
                    if tr.match_kind == "épisode":
                        tags.append("ép.")
                    enc_txt = (
                        tr.report.detected_encoding
                        if tr.report.is_valid
                        else f"Erreur: {tr.report.error}"
                    )
                    if tr.report.mojibake_detected and tr.report.is_valid:
                        enc_txt += " ⚠ double enc."

                    ctk.CTkLabel(
                        tr_row,
                        text=f"{tr.srt_path.name}  [{', '.join(tags)}]  · {enc_txt}",
                        anchor="w",
                        font=ctk.CTkFont(size=11),
                        text_color="#c4cde0" if tr.report.is_valid else "#ec7063",
                    ).pack(side="left", fill="x", expand=True, padx=(4, 4))

                ctk.CTkFrame(row, height=3, fg_color="transparent").pack()

        warning_total = sum(len(it.match_warnings) for it in scan.items)
        orphan_total = (
            len(scan.orphan_videos)
            + len(scan.orphan_srts)
            + len(scan.ambiguous_notes)
            + warning_total
        )
        self.batch_orphans_btn.configure(
            text=f"Orphelins ({orphan_total})",
            state=("normal" if orphan_total > 0 else "disabled"),
        )
        self._update_batch_summary_label()

    def _set_all_batch_checks(self, checked: bool) -> None:
        if self.is_running:
            return
        for item, var in self._batch_check_vars:
            if item.has_valid_tracks:
                var.set(checked)
        self._update_batch_summary_label()

    def _update_batch_summary_label(self) -> None:
        if self.batch_scan is None:
            return
        checked_items = [
            it for it, v in self._batch_check_vars if v.get() and it.has_valid_tracks
        ]
        total_tracks = sum(len(it.valid_tracks) for it in checked_items)
        skipped_gen = self.batch_scan.skipped_generated_videos
        parts = [
            f"{len(checked_items)}/{len(self.batch_scan.items)} sélectionnée(s)",
            f"{total_tracks} piste(s)",
        ]
        if skipped_gen:
            parts.append(f"{skipped_gen} sortie(s) ignorée(s)")
        self.batch_summary_label.configure(text=" · ".join(parts))
        if not self.is_running:
            self.batch_run_btn.configure(
                text=f"Lancer le lot ({len(checked_items)} vidéo(s))"
            )

    def _show_orphans_dialog(self) -> None:
        if self.batch_scan is None:
            return
        scan = self.batch_scan
        win = ctk.CTkToplevel(self)
        win.title("Fichiers orphelins et ambiguïtés")
        win.geometry("680x440")
        win.transient(self)

        lines: list[str] = []
        if scan.orphan_videos:
            lines.append(f"=== Vidéos sans .srt ({len(scan.orphan_videos)}) ===")
            for p in scan.orphan_videos:
                try:
                    lines.append(f"  • {p.relative_to(scan.root_dir)}")
                except ValueError:
                    lines.append(f"  • {p}")
            lines.append("")
        if scan.orphan_srts:
            lines.append(
                f"=== Sous-titres .srt sans vidéo ({len(scan.orphan_srts)}) ==="
            )
            for p in scan.orphan_srts:
                try:
                    lines.append(f"  • {p.relative_to(scan.root_dir)}")
                except ValueError:
                    lines.append(f"  • {p}")
            lines.append("")
        if scan.ambiguous_notes:
            lines.append(f"=== Ambiguïtés ignorées ({len(scan.ambiguous_notes)}) ===")
            for note in scan.ambiguous_notes:
                lines.append(f"  • {note}")
            lines.append("")
        item_warnings = [
            f"{it.video_path.name} : {w}"
            for it in scan.items
            for w in it.match_warnings
        ]
        if item_warnings:
            lines.append(f"=== Avertissements ({len(item_warnings)}) ===")
            for note in item_warnings:
                lines.append(f"  • {note}")

        box = ctk.CTkTextbox(win, wrap="word")
        box.pack(fill="both", expand=True, padx=14, pady=(14, 8))
        box.insert("1.0", "\n".join(lines) if lines else "Aucun élément orphelin.")
        box.configure(state="disabled")

        ctk.CTkButton(win, text="Fermer", width=110, command=win.destroy).pack(
            pady=(0, 12)
        )

    def _show_batch_report_dialog(self, outcome: BatchOutcome) -> None:
        win = ctk.CTkToplevel(self)
        win.title(
            "Rapport du lot (interrompu)"
            if outcome.cancelled
            else "Rapport final du lot"
        )
        win.geometry("680x460")
        win.transient(self)

        lines: list[str] = [
            f"Réussites : {len(outcome.succeeded)}",
            f"Ignorés   : {len(outcome.skipped)}",
            f"Erreurs   : {len(outcome.failed)}",
            "",
        ]
        if outcome.succeeded:
            lines.append("=== Réussites ===")
            for vid, out, nb in outcome.succeeded:
                lines.append(f"  ✓ {vid.name} → {out.name} ({nb} piste(s))")
            lines.append("")
        if outcome.skipped:
            lines.append("=== Ignorés ===")
            for vid, reason in outcome.skipped:
                lines.append(f"  – {vid.name} : {reason}")
            lines.append("")
        if outcome.failed:
            lines.append("=== Erreurs (détails dans erreur.log) ===")
            for vid, reason in outcome.failed:
                first_line = (
                    reason.strip().splitlines()[0] if reason.strip() else reason
                )
                lines.append(f"  ✗ {vid.name} : {first_line}")

        box = ctk.CTkTextbox(win, wrap="word")
        box.pack(fill="both", expand=True, padx=14, pady=(14, 8))
        box.insert("1.0", "\n".join(lines))
        box.configure(state="disabled")

        ctk.CTkButton(win, text="Fermer", width=110, command=win.destroy).pack(
            pady=(0, 12)
        )

    def _on_batch_primary_click(self) -> None:
        if self.is_running:
            self._trigger_cancel()
            return
        self._start_batch_mux()

    def _start_batch_mux(self) -> None:
        if self.batch_scan is None or not self._batch_check_vars:
            messagebox.showwarning(
                "Aucun dossier analysé",
                "Sélectionnez d'abord un dossier contenant des vidéos et des .srt.",
            )
            return
        if not find_ffmpeg():
            messagebox.showerror(
                "FFmpeg manquant",
                "Le fichier ffmpeg.exe (ou ffmpeg) est introuvable à côté du logiciel.",
            )
            return

        selected = [it for it, v in self._batch_check_vars if v.get()]
        if not selected:
            messagebox.showwarning(
                "Aucune vidéo cochée", "Cochez au moins une vidéo à traiter."
            )
            return

        self._commit_active_batch_target()
        self._save_preferences()
        skip_existing = bool(self.batch_skip_existing_var.get())
        out_mode = (
            "subfolder" if self._active_batch_mode == BATCH_OUT_SUBFOLDER else "suffix"
        )
        subfolder = self._batch_subfolder_value
        suffix = self._batch_suffix_value

        self.cancel_event.clear()
        self.last_output = None
        self.open_btn.configure(state="disabled")
        self._set_running(True, active_tab=TAB_BATCH)
        self.progress.set(0.01)
        self.status_label.configure(
            text=f"Lancement du lot ({len(selected)} vidéo(s))…"
        )

        def _batch_worker() -> None:
            succeeded: list[tuple[Path, Path, int]] = []
            skipped: list[tuple[Path, str]] = []
            failed: list[tuple[Path, str]] = []
            cancelled = False
            total = len(selected)

            for idx, item in enumerate(selected):
                if self.cancel_event.is_set():
                    cancelled = True
                    break

                valid_tracks = item.valid_tracks
                if not valid_tracks:
                    skipped.append((item.video_path, "aucun .srt valide"))
                    continue

                out_path = build_batch_output_path(
                    item.video_path,
                    output_mode=out_mode,
                    output_subfolder=subfolder,
                    output_suffix=suffix,
                )
                if skip_existing and out_path.is_file() and out_path.stat().st_size > 0:
                    skipped.append((item.video_path, "MKV déjà généré"))
                    continue

                specs = [
                    SubtitleTrackSpec(
                        srt_report=tr.report,
                        lang_label=tr.lang_label,
                        is_default=tr.is_default,
                        is_forced=tr.is_forced,
                        is_sdh=tr.is_sdh,
                        track_title=tr.track_title,
                    )
                    for tr in valid_tracks
                ]

                def _cb(
                    frac: float,
                    msg: str,
                    _i: int = idx,
                    _n: str = item.video_path.name,
                ) -> None:
                    overall = (_i + min(max(frac, 0.0), 1.0)) / max(total, 1)
                    self.msg_queue.put(
                        ("progress", overall, f"[{_i + 1}/{total}] {_n} — {msg}")
                    )

                try:
                    res = mux_video_and_tracks(
                        video_path=item.video_path,
                        tracks=specs,
                        progress_cb=_cb,
                        cancel_event=self.cancel_event,
                        output_path=out_path,
                    )
                    succeeded.append(
                        (item.video_path, res.output_path, res.track_count)
                    )
                except CancelledError:
                    cancelled = True
                    break
                except Exception as exc:
                    log_error(
                        f"Erreur lot ({item.video_path.name})",
                        traceback.format_exc(),
                    )
                    failed.append((item.video_path, str(exc)))

            self.msg_queue.put(
                (
                    "batch_done",
                    BatchOutcome(
                        succeeded=succeeded,
                        skipped=skipped,
                        failed=failed,
                        cancelled=cancelled,
                    ),
                )
            )

        self._worker_thread = threading.Thread(target=_batch_worker, daemon=True)
        self._worker_thread.start()

    # -----------------------------------------------------------------------
    # Logique Synchro (recalcul Python live + test VLC/mpv + export/remux)
    # -----------------------------------------------------------------------

    def _on_sync_mode_changed(self, mode: str) -> None:
        self.sync_offset_frame.pack_forget()
        self.sync_fps_row.pack_forget()
        self.sync_two_pts_frame.pack_forget()

        if mode == "Décalage simple":
            self.sync_offset_frame.pack(fill="x", padx=10, pady=(2, 8))
        elif mode == "Conversion FPS":
            self.sync_fps_row.pack(fill="x", padx=10, pady=(2, 4))
            self.sync_offset_frame.pack(fill="x", padx=10, pady=(0, 8))
        else:
            self.sync_two_pts_frame.pack(fill="x", padx=10, pady=(2, 8))

        self._update_sync_preview()

    def _nudge_offset(self, delta_ms: int) -> None:
        if delta_ms == 0:
            new_val = 0
        else:
            try:
                cur = int(self.sync_offset_var.get().strip() or "0")
            except ValueError:
                cur = 0
            new_val = cur + delta_ms
        self.sync_offset_var.set(str(new_val))
        self._update_sync_preview()

    def _read_current_sync_params(self) -> tuple[float, int, str]:
        """Retourne (scale, offset_ms, summary). Lève ValueError si saisie invalide."""
        mode = self.sync_mode_var.get()
        if mode in ("Décalage simple", "Conversion FPS"):
            raw_off = self.sync_offset_var.get().strip().replace(" ", "")
            if raw_off in ("", "+", "-"):
                offset_ms = 0
            else:
                try:
                    offset_ms = int(raw_off)
                except ValueError as exc:
                    raise ValueError(
                        "Le décalage doit être un nombre entier en millisecondes (ex. -1200)."
                    ) from exc
            self.sync_offset_sec_label.configure(
                text=f"({_format_offset_human(offset_ms)})"
            )
            if mode == "Décalage simple":
                return (
                    1.0,
                    offset_ms,
                    f"Décalage simple : {offset_ms:+d} ms ({_format_offset_human(offset_ms)})",
                )
            fps_label = self.sync_fps_var.get()
            src_fps, dst_fps = FPS_PRESETS[fps_label]
            scale = src_fps / dst_fps
            return (
                scale,
                offset_ms,
                f"FPS ×{scale:.6f} + {offset_ms:+d} ms",
            )

        # Mode 2 points
        o1 = parse_timecode_ms(self.sync_p1_orig_var.get())
        r1 = parse_timecode_ms(self.sync_p1_real_var.get())
        o2 = parse_timecode_ms(self.sync_p2_orig_var.get())
        r2 = parse_timecode_ms(self.sync_p2_real_var.get())
        if o1 is None or r1 is None or o2 is None or r2 is None:
            raise ValueError(
                "Saisissez les 4 timecodes au format HH:MM:SS,mmm ou MM:SS,mmm."
            )
        params = compute_two_point_params(o1, r1, o2, r2)
        return (params.scale, params.offset_ms, params.summary)

    def _set_sync_preview_text(self, content: str) -> None:
        self.sync_preview_box.configure(state="normal")
        self.sync_preview_box.delete("1.0", "end")
        self.sync_preview_box.insert("1.0", content)
        self.sync_preview_box.configure(state="disabled")

    def _update_sync_preview(self) -> None:
        self.sync_last_result = None
        self.sync_last_params = None

        if not self.sync_cues:
            self.sync_warning_label.configure(text="")
            self.sync_formula_label.configure(
                text="Aucun .srt chargé", text_color="#8ec5ff"
            )
            self._set_sync_preview_text(
                "Chargez un fichier .srt pour visualiser en direct les 3 premières et 3 dernières répliques."
            )
            return

        try:
            scale, offset_ms, summary = self._read_current_sync_params()
        except ValueError as exc:
            self.sync_formula_label.configure(
                text="Paramètre incomplet", text_color="#ec7063"
            )
            self.sync_warning_label.configure(text=str(exc), text_color="#ec7063")
            self._set_sync_preview_text(
                "Aperçu suspendu : corrigez les paramètres ci-dessus pour recalculer les timecodes."
            )
            return

        self.sync_formula_label.configure(text=summary, text_color="#8ec5ff")
        neg_mode = "drop" if self.sync_neg_var.get() == NEG_MODE_DROP else "clamp"
        res = apply_sync_to_cues(
            self.sync_cues, scale=scale, offset_ms=offset_ms, negative_mode=neg_mode
        )
        self.sync_last_result = res
        self.sync_last_params = (scale, offset_ms)

        warnings: list[str] = []
        if not (0.5 <= scale <= 2.0):
            warnings.append(
                f"⚠ Facteur d'étirement extrême (×{scale:.3f}) : vérifiez vos deux points."
            )
        if res.negative_start_count > 0:
            if neg_mode == "drop":
                warnings.append(
                    f"⚠ {res.negative_start_count} réplique(s) passent avant 00:00:00,000 "
                    f"({res.dropped_count} supprimée(s), {res.clamped_count} calée(s) à 0)."
                )
            else:
                warnings.append(
                    f"⚠ {res.negative_start_count} réplique(s) passent avant 00:00:00,000 "
                    f"(dont {res.fully_negative_count} entièrement négative(s)) — calées à 00:00:00,000."
                )

        if warnings:
            self.sync_warning_label.configure(
                text="  ".join(warnings), text_color="#f5b041"
            )
        else:
            self.sync_warning_label.configure(
                text=f"✓ {res.output_cues} réplique(s) prêtes (aucun timecode négatif).",
                text_color="#58d68d",
            )

        def _fmt_item(it) -> str:
            orig = format_ms(it.orig_start_ms)
            if it.status == "dropped":
                after = "SUPPRIMÉ    "
            elif it.status == "clamped":
                after = f"{format_ms(it.new_start_ms)}*"
            else:
                after = f"{format_ms(it.new_start_ms)} "
            return f"#{it.cue_index:<4d} {orig} → {after}  « {it.text_snippet} »"

        lines = [_fmt_item(it) for it in res.preview_head]
        if res.preview_tail:
            lines.append("  ...")
            lines.extend(_fmt_item(it) for it in res.preview_tail)
        self._set_sync_preview_text("\n".join(lines))

    def _test_sync_in_player(self) -> None:
        if self._player_info is None:
            messagebox.showwarning(
                "Lecteur introuvable",
                "Ni VLC ni mpv n'a été détecté sur cet ordinateur.",
            )
            return
        if not self.video_path or not self.video_path.is_file():
            messagebox.showwarning(
                "Vidéo manquante",
                "Sélectionnez d'abord une vidéo pour tester la synchro.",
            )
            return
        if self.sync_last_result is None or not self.sync_last_result.clean_text:
            messagebox.showwarning(
                "Sous-titre manquant",
                "Chargez un .srt valide et vérifiez vos paramètres de synchro.",
            )
            return

        player_name, player_bin = self._player_info
        try:
            tmp_srt = write_temp_srt(self.sync_last_result.clean_text)
            self._preview_tmp_files.append(tmp_srt)
            cmd = [player_bin, str(self.video_path), f"--sub-file={tmp_srt}"]
            kwargs: dict = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
            if os.name == "posix":
                kwargs["start_new_session"] = True
            subprocess.Popen(cmd, **kwargs)
            self.status_label.configure(
                text=f"Aperçu ouvert dans {player_name} avec le .srt recalé temporaire."
            )
        except Exception as exc:
            log_error(f"Erreur lancement {player_name}", traceback.format_exc())
            messagebox.showerror(
                "Erreur lecteur", f"Impossible de lancer {player_name} : {exc}"
            )

    def _export_synced_srt_only(self) -> None:
        if not self.srt_path or self.sync_last_result is None:
            messagebox.showwarning(
                "Sous-titre manquant", "Chargez d'abord un fichier .srt valide."
            )
            return
        if not self.sync_last_result.clean_text:
            messagebox.showerror(
                "Aucune réplique restante",
                "Toutes les répliques ont été supprimées par le décalage négatif.",
            )
            return

        create_bak = self.sync_save_var.get() == SYNC_SAVE_SRT_BAK
        try:
            dest = save_synced_srt_file(
                self.srt_path,
                self.sync_last_result.clean_text,
                create_bak=create_bak,
            )
            self.last_output = dest
            self.open_btn.configure(state="normal")
            extra = " (+ sauvegarde .bak)" if create_bak else ""
            self.status_label.configure(
                text=f"SRT synchronisé enregistré : {dest.name}{extra}"
            )
        except Exception as exc:
            log_error("Erreur export SRT synchronisé", traceback.format_exc())
            messagebox.showerror("Erreur export", str(exc))

    def _on_sync_primary_click(self) -> None:
        if self.is_running:
            self._trigger_cancel()
            return
        self._start_sync_mux()

    def _start_sync_mux(self) -> None:
        if not self.video_path:
            messagebox.showwarning("Vidéo manquante", "Sélectionnez d'abord une vidéo.")
            return
        if not self.srt_path or self.srt_report is None or not self.srt_report.is_valid:
            messagebox.showwarning(
                "Sous-titre manquant", "Sélectionnez d'abord un fichier .srt valide."
            )
            return
        if self.sync_last_result is None:
            messagebox.showerror(
                "Paramètres invalides",
                "Corrigez les paramètres de synchronisation avant de lancer.",
            )
            return
        if not self.sync_last_result.clean_text:
            messagebox.showerror(
                "Aucune réplique restante",
                "Toutes les répliques ont été supprimées par le décalage négatif.",
            )
            return
        if not find_ffmpeg():
            messagebox.showerror(
                "FFmpeg manquant",
                "Le fichier ffmpeg.exe (ou ffmpeg) est introuvable à côté du logiciel.",
            )
            return

        save_mode = self.sync_save_var.get()
        synced_text = self.sync_last_result.clean_text
        orig_srt_path = self.srt_path
        video_path = self.video_path
        report = self.srt_report
        lang_label = self.lang_var.get()
        set_default = bool(self.default_var.get())

        self.cancel_event.clear()
        self.last_output = None
        self.open_btn.configure(state="disabled")
        self._set_running(True, active_tab=TAB_SYNC)
        self.progress.set(0.02)
        self.status_label.configure(text="Assemblage du MKV synchronisé…")

        def _sync_worker() -> None:
            try:
                saved_srt: Path | None = None
                if save_mode in (SYNC_SAVE_SRT, SYNC_SAVE_SRT_BAK):
                    saved_srt = save_synced_srt_file(
                        orig_srt_path,
                        synced_text,
                        create_bak=(save_mode == SYNC_SAVE_SRT_BAK),
                    )
                res = mux_video_and_srt(
                    video_path=video_path,
                    srt_report=report,
                    lang_label=lang_label,
                    set_default=set_default,
                    progress_cb=lambda frac, msg: self.msg_queue.put(
                        ("progress", frac, msg)
                    ),
                    cancel_event=self.cancel_event,
                    text_override=synced_text,
                    extra_suffix="_sync",
                )
                self.msg_queue.put(("sync_done", res, saved_srt))
            except CancelledError:
                self.msg_queue.put(("cancelled",))
            except Exception as exc:
                log_error("Erreur assemblage MKV synchronisé", traceback.format_exc())
                self.msg_queue.put(("error", str(exc)))

        self._worker_thread = threading.Thread(target=_sync_worker, daemon=True)
        self._worker_thread.start()

    # -----------------------------------------------------------------------
    # Contrôle d'exécution, file de messages et arrêt propre
    # -----------------------------------------------------------------------

    def _set_running(self, running: bool, active_tab: str = TAB_SINGLE) -> None:
        self.is_running = running
        state = "disabled" if running else "normal"

        widgets = (
            self.video_btn,
            self.srt_btn,
            self.lang_menu,
            self.enc_menu,
            self.default_chk,
            self.mojibake_chk,
            self.batch_pick_btn,
            self.batch_recursive_chk,
            self.batch_skip_existing_chk,
            self.batch_lang_menu,
            self.batch_out_mode_menu,
            self.batch_target_entry,
            self.batch_all_btn,
            self.batch_none_btn,
            self.sync_vid_btn,
            self.sync_srt_btn,
            self.sync_mode_seg,
            self.sync_fps_menu,
            self.sync_offset_entry,
            self.sync_p1_orig_entry,
            self.sync_p1_real_entry,
            self.sync_p2_orig_entry,
            self.sync_p2_real_entry,
            self.sync_neg_menu,
            self.sync_save_menu,
            self.sync_export_btn,
            *self._nudge_btns,
        )
        for w in widgets:
            w.configure(state=state)

        self.batch_refresh_btn.configure(
            state=("disabled" if (running or self.batch_folder is None) else "normal")
        )
        self.sync_test_btn.configure(
            state=("disabled" if (running or self._player_info is None) else "normal")
        )
        try:
            self.tabview._segmented_button.configure(state=state)
        except Exception:
            pass

        if running:
            self.card.configure(border_color=self._default_card_border)
            for btn, is_active in (
                (self.run_btn, active_tab == TAB_SINGLE),
                (self.batch_run_btn, active_tab == TAB_BATCH),
                (self.sync_run_btn, active_tab == TAB_SYNC),
            ):
                if is_active:
                    btn.configure(
                        state="normal",
                        text="Annuler",
                        fg_color="#b03a2e",
                        hover_color="#922b21",
                    )
                else:
                    btn.configure(state="disabled")
        else:
            self.run_btn.configure(
                state="normal",
                text="3. Lancer le traitement",
                fg_color="#1f8b4c",
                hover_color="#186f3c",
            )
            self.batch_run_btn.configure(
                state="normal",
                fg_color="#1f8b4c",
                hover_color="#186f3c",
            )
            self._update_batch_summary_label()
            self.sync_run_btn.configure(
                state="normal",
                text="Générer le MKV synchronisé",
                fg_color="#1f8b4c",
                hover_color="#186f3c",
            )

    def _trigger_cancel(self) -> None:
        self.cancel_event.set()
        terminate_active_ffmpeg(timeout_sec=0.5)
        for btn in (self.run_btn, self.batch_run_btn, self.sync_run_btn):
            if str(btn.cget("text")) == "Annuler":
                btn.configure(state="disabled", text="Annulation…")
        self.status_label.configure(text="Annulation en cours…")

    def _poll_queue(self) -> None:
        if self._closing:
            return
        try:
            while True:
                item = self.msg_queue.get_nowait()
                kind = item[0]
                if kind == "progress":
                    _, frac, msg = item
                    self.progress.set(frac)
                    self.status_label.configure(text=msg)
                elif kind == "done":
                    res: MuxResult = item[1]
                    self._set_running(False)
                    self.last_output = res.output_path
                    self.progress.set(1.0)
                    self.open_btn.configure(state="normal")
                    flag_txt = (
                        "activée par défaut" if res.is_default else "non par défaut"
                    )
                    extra = (
                        f" ({res.converted_existing_subs} piste(s) mov_text convertie(s))"
                        if res.converted_existing_subs
                        else ""
                    )
                    self.status_label.configure(
                        text=(
                            f"Terminé : {res.output_path.name}\n"
                            f"Piste #{res.track_index} ({res.language_label}, {flag_txt}){extra}."
                        )
                    )
                elif kind == "sync_done":
                    res = item[1]
                    saved_srt: Path | None = item[2]
                    self._set_running(False)
                    self.last_output = res.output_path
                    self.progress.set(1.0)
                    self.open_btn.configure(state="normal")
                    extra_srt = f" + {saved_srt.name}" if saved_srt is not None else ""
                    self.status_label.configure(
                        text=f"Terminé (synchronisé) : {res.output_path.name}{extra_srt}."
                    )
                elif kind == "batch_scan_done":
                    self._is_scanning_batch = False
                    self.batch_refresh_btn.configure(state="normal")
                    self.batch_scan = item[1]
                    self._render_batch_list(self.batch_scan)
                    self.status_label.configure(
                        text=(
                            f"Analyse terminée : {len(self.batch_scan.items)} vidéo(s) "
                            f"appariée(s), {len(self.batch_scan.orphan_videos)} vidéo(s) "
                            f"et {len(self.batch_scan.orphan_srts)} .srt orphelin(s)."
                        )
                    )
                elif kind == "batch_scan_error":
                    self._is_scanning_batch = False
                    self.batch_refresh_btn.configure(state="normal")
                    self.batch_summary_label.configure(text=f"Erreur : {item[1]}")
                    self.status_label.configure(text=f"Erreur analyse : {item[1]}")
                elif kind == "batch_done":
                    outcome: BatchOutcome = item[1]
                    self._set_running(False)
                    self.progress.set(0.0 if outcome.cancelled else 1.0)
                    if outcome.succeeded:
                        self.last_output = outcome.succeeded[-1][1]
                        self.open_btn.configure(state="normal")
                    prefix = "Lot interrompu" if outcome.cancelled else "Lot terminé"
                    self.status_label.configure(
                        text=(
                            f"{prefix} — {len(outcome.succeeded)} réussite(s), "
                            f"{len(outcome.skipped)} ignoré(s), {len(outcome.failed)} erreur(s)."
                        )
                    )
                    self._refresh_batch_scan()
                    self._show_batch_report_dialog(outcome)
                elif kind == "cancelled":
                    self._set_running(False)
                    self.progress.set(0.0)
                    self.status_label.configure(text="Traitement annulé.")
                elif kind == "error":
                    err_msg = item[1]
                    self._set_running(False)
                    self.progress.set(0.0)
                    self.status_label.configure(
                        text=f"Erreur : {err_msg} (détail dans erreur.log)"
                    )
                    messagebox.showerror(
                        "Erreur", f"{err_msg}\n\nUn détail a été écrit dans erreur.log."
                    )
        except queue.Empty:
            pass
        finally:
            if not self._closing:
                self.after(100, self._poll_queue)

    def _open_output_folder(self) -> None:
        if not self.last_output:
            return
        if sys.platform == "win32":
            subprocess.Popen(["explorer", f"/select,{self.last_output.resolve()}"])
        else:
            subprocess.Popen(["xdg-open", str(self.last_output.parent.resolve())])

    def _on_quit_click(self) -> None:
        if self._closing:
            return
        if self.is_running:
            confirm = messagebox.askyesno(
                "Quitter",
                "Un traitement FFmpeg est en cours.\n"
                "Arrêter immédiatement et quitter MangOVO ?",
                parent=self,
            )
            if not confirm:
                return

        self._closing = True
        self.cancel_event.set()
        terminate_active_ffmpeg(timeout_sec=1.0)
        self._save_preferences()
        try:
            self.quit_btn.configure(state="disabled", text="Fermeture…")
        except Exception:
            pass

        worker = self._worker_thread
        if worker is not None and worker.is_alive():
            self._wait_worker_then_exit(remaining_checks=25)
        else:
            self._finish_quit()

    def _wait_worker_then_exit(self, remaining_checks: int) -> None:
        worker = self._worker_thread
        if worker is not None and worker.is_alive() and remaining_checks > 0:
            self.after(100, lambda: self._wait_worker_then_exit(remaining_checks - 1))
            return
        self._finish_quit()

    def _cleanup_preview_tmp_files(self) -> None:
        for p in self._preview_tmp_files:
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass
        self._preview_tmp_files.clear()

    def _finish_quit(self) -> None:
        worker = self._worker_thread
        worker_still_alive = worker is not None and worker.is_alive()
        terminate_active_ffmpeg(timeout_sec=0.5)
        self._cleanup_preview_tmp_files()
        gc.collect()
        try:
            self.quit()
        except Exception:
            pass
        try:
            self.destroy()
        except Exception:
            pass
        if worker_still_alive:
            os._exit(0)


if __name__ == "__main__":
    multiprocessing.freeze_support()
    _install_global_error_hooks()
    app = MangOvoSubtitleFactoryApp()
    app.mainloop()
