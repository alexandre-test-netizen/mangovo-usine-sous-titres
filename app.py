from __future__ import annotations

import datetime
import multiprocessing
import queue
import subprocess
import sys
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
    LANGUAGE_OPTIONS,
    VIDEO_EXTENSIONS,
    CancelledError,
    MuxResult,
    SrtReport,
    app_base_dir,
    find_ffmpeg,
    find_matching_srt,
    guess_language_from_srt,
    inspect_srt,
    mux_video_and_srt,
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


def _short_name(path: Path, max_len: int = 52) -> str:
    name = path.name
    if len(name) > max_len:
        half = (max_len - 1) // 2
        return name[:half] + "…" + name[-(max_len - half - 1) :]
    return name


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
        self.geometry("860x660")
        self.minsize(780, 620)
        self.configure(fg_color="#12151c")

        self.video_path: Path | None = None
        self.srt_path: Path | None = None
        self.srt_report: SrtReport | None = None
        self.last_output: Path | None = None
        self.msg_queue: queue.Queue = queue.Queue()
        self.cancel_event = threading.Event()
        self.is_running = False

        self._raw_bg_image = None
        self._bg_photo = None
        self._bg_item: int | None = None
        self._bg_resize_job: str | None = None
        self._last_bg_size: tuple[int, int] = (0, 0)
        self._load_background_image()

        self._build_ui()
        self._register_drop_zone()
        self.after(100, self._poll_queue)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def report_callback_exception(self, exc, val, tb) -> None:
        details = "".join(traceback.format_exception(exc, val, tb))
        log_error("Erreur interface Tkinter", details)
        messagebox.showerror(
            "Erreur inattendue", f"{val}\n\nDétail enregistré dans erreur.log."
        )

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
            # Légère atténuation pour garder le panneau central bien lisible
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

    def _build_ui(self) -> None:
        # Toile d'arrière-plan plein cadre (reste toujours derrière le panneau)
        self._bg_canvas = tk.Canvas(self, highlightthickness=0, bd=0, bg="#12151c")
        self._bg_canvas.place(x=0, y=0, relwidth=1, relheight=1)
        self._bg_canvas.bind("<Configure>", self._on_bg_resize)
        tk.Misc.lower(self._bg_canvas)

        # Panneau central compact laissant apparaître l'image de fond tout autour
        self._default_card_border = "#3d465b"
        self.card = ctk.CTkFrame(
            self,
            fg_color="#161922",
            border_width=2,
            border_color=self._default_card_border,
            corner_radius=0,
        )
        self.card.pack(expand=True, fill="x", padx=56, pady=42)

        inner = ctk.CTkFrame(self.card, fg_color="transparent")
        inner.pack(fill="both", expand=True, padx=26, pady=22)

        # En-tête
        ctk.CTkLabel(
            inner,
            text=APP_TITLE,
            font=ctk.CTkFont(size=23, weight="bold"),
            text_color="#eef2fa",
        ).pack(anchor="w")

        hint_sub = (
            "Assemblage MKV instantané sans réencodage — glissez-déposez vidéo et .srt dans la fenêtre"
            if self._dnd_enabled
            else "Assemblage MKV instantané sans réencodage (contrôle automatique UTF-8)"
        )
        ctk.CTkLabel(
            inner,
            text=hint_sub,
            font=ctk.CTkFont(size=12),
            text_color="#9aa5bc",
        ).pack(anchor="w", pady=(2, 18))

        # Bouton 1 : vidéo
        video_box = ctk.CTkFrame(inner, fg_color="#1f2430", corner_radius=8)
        video_box.pack(fill="x", pady=(0, 12))

        self.video_btn = ctk.CTkButton(
            video_box,
            text="1. Sélectionner la vidéo…",
            width=215,
            height=40,
            command=self._choose_video,
        )
        self.video_btn.pack(side="left", padx=12, pady=12)

        self.video_label = ctk.CTkLabel(
            video_box,
            text="Aucune vidéo sélectionnée",
            anchor="w",
            text_color="#9aa5bc",
        )
        self.video_label.pack(side="left", fill="x", expand=True, padx=(4, 12))

        # Bouton 2 : sous-titres SRT + vérification encodage / accents
        srt_box = ctk.CTkFrame(inner, fg_color="#1f2430", corner_radius=8)
        srt_box.pack(fill="x", pady=(0, 12))

        srt_top = ctk.CTkFrame(srt_box, fg_color="transparent")
        srt_top.pack(fill="x", padx=12, pady=(12, 6))

        self.srt_btn = ctk.CTkButton(
            srt_top,
            text="2. Sélectionner le .srt…",
            width=215,
            height=40,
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
            wraplength=620,
            justify="left",
            font=ctk.CTkFont(size=12),
            text_color="#8d99b2",
        )
        self.enc_status_label.pack(fill="x", padx=12, pady=(0, 2))

        self.preview_label = ctk.CTkLabel(
            srt_box,
            text="",
            anchor="w",
            wraplength=620,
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

        # Options discrètes : langue, piste par défaut, encodage manuel
        opts = ctk.CTkFrame(inner, fg_color="#1f2430", corner_radius=8)
        opts.pack(fill="x", pady=(0, 16))
        opts.grid_columnconfigure((0, 1), weight=1, uniform="col")

        ctk.CTkLabel(opts, text="Langue de la piste", text_color="#cbd3e3").grid(
            row=0, column=0, sticky="w", padx=12, pady=(10, 2)
        )
        ctk.CTkLabel(opts, text="Encodage du .srt", text_color="#cbd3e3").grid(
            row=0, column=1, sticky="w", padx=12, pady=(10, 2)
        )

        self.lang_var = ctk.StringVar(value="Français")
        self.lang_menu = ctk.CTkOptionMenu(
            opts,
            variable=self.lang_var,
            values=list(LANGUAGE_OPTIONS.keys()),
        )
        self.lang_menu.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 8))

        self.enc_var = ctk.StringVar(value="Auto (recommandé)")
        self.enc_menu = ctk.CTkOptionMenu(
            opts,
            variable=self.enc_var,
            values=list(ENCODING_OPTIONS.keys()),
            command=lambda _v: self._recheck_srt(),
        )
        self.enc_menu.grid(row=1, column=1, sticky="ew", padx=12, pady=(0, 8))

        self.default_var = ctk.BooleanVar(value=True)
        self.default_chk = ctk.CTkCheckBox(
            opts,
            text="Activer ces sous-titres par défaut dans VLC / TV (en conservant les pistes existantes)",
            variable=self.default_var,
        )
        self.default_chk.grid(
            row=2, column=0, columnspan=2, sticky="w", padx=12, pady=(2, 12)
        )

        # Bouton 3 : lancer le traitement
        self.run_btn = ctk.CTkButton(
            inner,
            text="3. Lancer le traitement",
            height=48,
            font=ctk.CTkFont(size=15, weight="bold"),
            fg_color="#1f8b4c",
            hover_color="#186f3c",
            command=self._on_primary_click,
        )
        self.run_btn.pack(fill="x", pady=(0, 12))

        # Barre de progression & statut
        self.progress = ctk.CTkProgressBar(inner, height=12)
        self.progress.set(0.0)
        self.progress.pack(fill="x", pady=(0, 6))

        self.status_label = ctk.CTkLabel(
            inner,
            text="Prêt.",
            anchor="w",
            wraplength=640,
            justify="left",
            text_color="#c6cfdf",
        )
        self.status_label.pack(fill="x", pady=(0, 10))

        self.open_btn = ctk.CTkButton(
            inner,
            text="Ouvrir le dossier",
            height=34,
            state="disabled",
            fg_color="transparent",
            border_width=1,
            border_color="#4b566e",
            text_color="#dbe2f0",
            command=self._open_output_folder,
        )
        self.open_btn.pack(anchor="e")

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

        dropped_video: Path | None = None
        dropped_srt: Path | None = None
        for item in raw_paths:
            candidate = self._parse_dropped_path(str(item))
            if candidate is None or not candidate.is_file():
                continue
            ext = candidate.suffix.lower()
            if ext in VIDEO_EXTENSIONS and dropped_video is None:
                dropped_video = candidate
            elif ext == ".srt" and dropped_srt is None:
                dropped_srt = candidate

        if dropped_video is None and dropped_srt is None:
            self.status_label.configure(
                text="Format non reconnu : déposez une vidéo (.mp4, .mkv…) et/ou un fichier .srt."
            )
            return getattr(event, "action", None)

        if dropped_video is not None:
            self._set_video(dropped_video, auto_find_srt=(dropped_srt is None))
        if dropped_srt is not None:
            self._set_srt(dropped_srt, auto_note=False)
        return getattr(event, "action", None)

    def _choose_video(self) -> None:
        path_str = filedialog.askopenfilename(
            title="Sélectionner la vidéo",
            filetypes=[
                ("Vidéos", "*.mp4 *.mkv *.avi *.mov *.webm *.wmv *.m4v *.flv"),
                ("Tous les fichiers", "*.*"),
            ],
        )
        if path_str:
            self._set_video(Path(path_str), auto_find_srt=True)

    def _choose_srt(self) -> None:
        initial_dir = (
            str(self.video_path.parent) if self.video_path else str(Path.home())
        )
        path_str = filedialog.askopenfilename(
            title="Sélectionner le fichier sous-titre (.srt)",
            initialdir=initial_dir,
            filetypes=[("Sous-titres SRT", "*.srt"), ("Tous les fichiers", "*.*")],
        )
        if path_str:
            self._set_srt(Path(path_str), auto_note=False)

    def _set_video(self, path: Path, auto_find_srt: bool = True) -> None:
        self.video_path = path.resolve()
        self.video_label.configure(
            text=_short_name(self.video_path), text_color="#eef2fa"
        )
        matched = find_matching_srt(self.video_path) if auto_find_srt else None
        if matched is not None:
            self._set_srt(matched, auto_note=True)
        else:
            self.status_label.configure(
                text="Vidéo chargée. Sélectionnez maintenant le fichier .srt."
                if not self.srt_path
                else "Vidéo et .srt prêts. Cliquez sur « 3. Lancer le traitement »."
            )

    def _set_srt(self, path: Path, auto_note: bool = False) -> None:
        self.srt_path = path.resolve()
        self.srt_label.configure(text=_short_name(self.srt_path), text_color="#eef2fa")
        self.mojibake_var.set(False)
        guessed = guess_language_from_srt(self.srt_path)
        if guessed in LANGUAGE_OPTIONS:
            self.lang_var.set(guessed)
        self._recheck_srt()
        if auto_note and self.srt_report and self.srt_report.is_valid:
            self.status_label.configure(
                text="Sous-titre voisin détecté automatiquement. Vérifiez l'aperçu puis lancez."
            )

    def _recheck_srt(self) -> None:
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
            self.status_label.configure(
                text="Corrigez le fichier .srt avant de lancer."
            )
            return

        if report.mojibake_detected:
            self.mojibake_chk.pack(anchor="w", padx=12, pady=(0, 10))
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

        if self.video_path is not None:
            self.status_label.configure(
                text="Prêt ! Vérifiez l'aperçu des accents puis cliquez sur « 3. Lancer le traitement »."
            )

    def _set_running(self, running: bool) -> None:
        self.is_running = running
        state = "disabled" if running else "normal"
        for w in (
            self.video_btn,
            self.srt_btn,
            self.lang_menu,
            self.enc_menu,
            self.default_chk,
            self.mojibake_chk,
        ):
            w.configure(state=state)

        if running:
            self.card.configure(border_color=self._default_card_border)
            self.run_btn.configure(
                state="normal",
                text="Annuler",
                fg_color="#b03a2e",
                hover_color="#922b21",
            )
        else:
            self.run_btn.configure(
                state="normal",
                text="3. Lancer le traitement",
                fg_color="#1f8b4c",
                hover_color="#186f3c",
            )

    def _on_primary_click(self) -> None:
        if self.is_running:
            self.cancel_event.set()
            self.run_btn.configure(state="disabled", text="Annulation…")
            self.status_label.configure(text="Annulation en cours…")
            return
        self._start_mux()

    def _start_mux(self) -> None:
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
        self._set_running(True)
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

        threading.Thread(target=_worker, daemon=True).start()

    def _poll_queue(self) -> None:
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
            self.after(100, self._poll_queue)

    def _open_output_folder(self) -> None:
        if not self.last_output:
            return
        if sys.platform == "win32":
            subprocess.Popen(["explorer", f"/select,{self.last_output.resolve()}"])
        else:
            subprocess.Popen(["xdg-open", str(self.last_output.parent.resolve())])

    def _on_close(self) -> None:
        self.cancel_event.set()
        self.destroy()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    _install_global_error_hooks()
    app = MangOvoSubtitleFactoryApp()
    app.mainloop()
