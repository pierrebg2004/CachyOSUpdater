#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Mises à jour — gestionnaire de mises à jour pour CachyOS / Arch.

- Détecte les mises à jour des dépôts (checkupdates) et de l'AUR (paru/yay).
- Installe tout avec résolution automatique des dépendances (pacman -Syu).
- Nettoie le cache pacman après chaque mise à jour (paccache).
- Icône de notification (AppIndicator) avec menu et compteur.
- Vérification automatique au démarrage puis toutes les 6 heures.
"""

import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Pango", "1.0")
gi.require_version("AyatanaAppIndicator3", "0.1")

from gi.repository import (  # noqa: E402
    AyatanaAppIndicator3 as AppIndicator,
    Gdk,
    GdkPixbuf,
    GLib,
    Gtk,
    Pango,
)

APP_ID = "io.cachyos.MisesAJour"
APP_NAME = "Mises à jour"
APP_VERSION = "1.0.0"
BASE_DIR = Path(__file__).resolve().parent
ASSETS_DIR = BASE_DIR / "assets"
CACHE_DIR = Path(GLib.get_user_cache_dir()) / "mises-a-jour"
PACMAN_CACHE = Path("/var/cache/pacman/pkg")
CACHE_AUTO_LIMIT = 2 * 1024 ** 3  # au-delà de 2 Go, le cache est nettoyé tout seul
AUTO_CHECK_SECONDS = 6 * 3600
BACKGROUND = "--background" in sys.argv
SELF_TEST = "--self-test" in sys.argv

UPDATE_RE = re.compile(r"^(\S+)\s+(\S+)\s+->\s+(\S+)\s*$")


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def human_size(num):
    value = float(num)
    for unit in ("o", "Ko", "Mo", "Go", "To"):
        if value < 1024 or unit == "To":
            if unit == "o":
                return f"{int(value)} o"
            return f"{value:.1f} {unit}".replace(".", ",")
        value /= 1024
    return f"{num} o"


def now_clock():
    return datetime.now().strftime("%H:%M")


def log_time():
    return datetime.now().strftime("%H:%M:%S")


def parse_updates(output):
    updates = []
    for line in output.splitlines():
        match = UPDATE_RE.match(line.strip())
        if match:
            name, old, new = match.groups()
            updates.append({"name": name, "old": old, "new": new})
    return updates


def run_capture(cmd, timeout=120):
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            env=env,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError:
        return 127, "", f"{cmd[0]} est introuvable"
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout or ""
        if isinstance(out, bytes):
            out = out.decode(errors="replace")
        return 124, out, "Délai dépassé"
    except OSError as exc:
        return 1, "", str(exc)


def find_aur_helper():
    for helper in ("paru", "yay"):
        if shutil.which(helper):
            return helper
    return None


ASKPASS_SCRIPT = """#!/bin/sh
# Répond à `sudo -A`. Le mot de passe n'est demandé qu'une seule fois
# par opération, puis mémorisé brièvement dans $XDG_RUNTIME_DIR (0600).
cache="${SUDO_ASKPASS_CACHE:-}"
if [ -n "$cache" ] && [ -s "$cache" ]; then
    cat "$cache"
    exit 0
fi
prompt="${1:-Mot de passe administrateur requis}"
if command -v ksshaskpass >/dev/null 2>&1; then
    pw=$(ksshaskpass "$prompt")
elif command -v zenity >/dev/null 2>&1; then
    pw=$(zenity --password --title="Mises à jour")
else
    exit 1
fi
[ -n "$pw" ] || exit 1
if [ -n "$cache" ]; then
    umask 077
    printf '%s\\n' "$pw" > "$cache"
fi
printf '%s\\n' "$pw"
"""


def _runtime_dir():
    base = Path(os.environ.get("XDG_RUNTIME_DIR", str(CACHE_DIR)))
    folder = base / "mises-a-jour"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        os.chmod(folder, 0o700)
        return folder
    except OSError:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        return CACHE_DIR


def askpass_cache_path():
    return _runtime_dir() / "askpass.cache"


def clear_askpass_cache():
    try:
        askpass_cache_path().unlink(missing_ok=True)
    except OSError:
        pass


def find_askpass():
    """Askpass avec mémorisation : un seul mot de passe pour toute l'opération."""
    if not shutil.which("ksshaskpass") and not shutil.which("zenity"):
        return None
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        script = CACHE_DIR / "askpass-cache.sh"
        script.write_text(ASKPASS_SCRIPT, encoding="utf-8")
        script.chmod(0o755)
        return str(script)
    except OSError:
        return None


def sudo_passwordless():
    """Vrai si la règle sudoers « mises à jour sans mot de passe » est active."""
    sudo = shutil.which("sudo")
    if not sudo:
        return False
    try:
        probe = subprocess.run(
            [sudo, "-n", "-l", "/usr/bin/pacman"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        return probe.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def build_aur_command(helper):
    """Commande paru/yay entièrement graphique (mot de passe via askpass),
    ou sans aucune authentification quand la règle sudoers est installée."""
    if os.geteuid() == 0:
        return None, None, "L'AUR ne peut pas être mis à jour en root."

    helper_path = shutil.which(helper)
    sudo = shutil.which("sudo")
    if not helper_path or not sudo:
        return None, None, f"{helper} ou sudo est introuvable."

    if sudo_passwordless():
        # WildOS : les mises à jour ne demandent aucun mot de passe.
        update = [
            helper_path, "-Syu", "--noconfirm", "--needed", "--cleanafter",
        ]
        script = (
            _join_command(update)
            + "; ec=$?; if [ $ec -eq 0 ]; then "
              "sudo -n paccache -rk0; sudo -n paccache -ruk0; fi; exit $ec"
        )
        return ["sh", "-c", script], None, None

    askpass = find_askpass()
    if not askpass:
        return None, None, "Aucun outil graphique de mot de passe (ksshaskpass ou zenity)."

    env = os.environ.copy()
    env["SUDO_ASKPASS"] = askpass
    env["SUDO_ASKPASS_CACHE"] = str(askpass_cache_path())
    env["LC_ALL"] = "C"

    # Le cache pacman est nettoyé dans la même opération, juste après la mise à jour.
    cache_clean = (
        "sudo -A paccache -rk0; sudo -A paccache -ruk0"
        if shutil.which("paccache")
        else "sudo -A pacman -Sc --noconfirm"
    )

    update = [
        helper_path, "-Syu", "--noconfirm", "--needed",
        "--cleanafter",
        "--sudo", sudo, "--sudoflags=-A",
    ]

    script = (
        _join_command(update)
        + f"; ec=$?; if [ $ec -eq 0 ]; then {cache_clean}; fi; exit $ec"
    )
    return ["sh", "-c", script], env, None


def _join_command(parts):
    return " ".join(shlex.quote(part) for part in parts)


def notify(title, body):
    icon = ASSETS_DIR / "icon.png"
    if shutil.which("notify-send"):
        try:
            subprocess.Popen(
                ["notify-send", "-a", APP_NAME, "-i", str(icon), title, body],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            pass


def pixbuf(asset, size):
    try:
        return GdkPixbuf.Pixbuf.new_from_file_at_size(
            str(ASSETS_DIR / asset), size, size
        )
    except Exception:
        fallback = GdkPixbuf.Pixbuf.new(
            GdkPixbuf.Colorspace.RGB, True, 8, size, size
        )
        fallback.fill(0x0067C0FF)
        return fallback


def theme_is_dark():
    try:
        settings = Gtk.Settings.get_default()
        if settings is None:
            return False
        if settings.get_property("gtk-application-prefer-dark-theme"):
            return True
        name = (settings.get_property("gtk-theme-name") or "").lower()
        return "dark" in name
    except Exception:
        return False


def build_css(dark):
    if dark:
        c = {
            "bg": "#202020", "card": "#2b2b2b", "border": "#3a3a3a",
            "soft": "#333333", "text": "#f3f3f3", "muted": "#a8a8a8",
            "hover": "#343434", "log": "#242424", "track": "#3b3b3b",
            "accent": "#4cc2ff", "accent_hover": "#6ecbff",
            "accent_text": "#002b3d", "disabled": "#3a3a3a",
            "disabled_text": "#8b8b8b", "badge_bg": "#123247",
            "badge_text": "#8fd6ff", "aur_bg": "#3a2e13", "aur_text": "#f0c674",
        }
    else:
        c = {
            "bg": "#f3f3f3", "card": "#ffffff", "border": "#e3e3e3",
            "soft": "#f0f0f0", "text": "#1b1b1b", "muted": "#5f5f5f",
            "hover": "#f7f7f7", "log": "#fafafa", "track": "#e4e4e4",
            "accent": "#0067c0", "accent_hover": "#0078d4",
            "accent_text": "#ffffff", "disabled": "#c9c9c9",
            "disabled_text": "#f4f4f4", "badge_bg": "#e5f1fb",
            "badge_text": "#0067c0", "aur_bg": "#fdf0d5", "aur_text": "#8a5a00",
        }

    return f"""
    @define-color accent {c['accent']};
    window, .background {{
        background-color: {c['bg']};
        color: {c['text']};
    }}
    headerbar {{
        background-color: {c['bg']};
        color: {c['text']};
        border-bottom: 1px solid {c['border']};
        box-shadow: none;
        min-height: 38px;
    }}
    headerbar .title {{ font-weight: 700; }}
    headerbar .subtitle {{ color: {c['muted']}; }}

    .card {{
        background-color: {c['card']};
        border: 1px solid {c['border']};
        border-radius: 10px;
        box-shadow: 0 1px 3px rgba(0, 0, 0, 0.06);
    }}
    label.status-title {{ font-size: 17px; font-weight: 700; color: {c['text']}; }}
    label.status-sub {{ font-size: 12px; color: {c['muted']}; }}
    label.section-title {{ font-size: 13px; font-weight: 700; color: {c['text']}; }}
    label.muted {{ font-size: 11.5px; color: {c['muted']}; }}
    label.row-name {{ font-size: 13px; font-weight: 600; color: {c['text']}; }}
    label.row-versions {{ font-size: 11.5px; color: {c['muted']}; }}
    label.badge {{
        font-size: 10px;
        font-weight: 700;
        padding: 2px 8px;
        border-radius: 8px;
        background-color: {c['badge_bg']};
        color: {c['badge_text']};
    }}
    label.badge-aur {{ background-color: {c['aur_bg']}; color: {c['aur_text']}; }}

    button {{
        border-radius: 5px;
        padding: 6px 12px;
        color: {c['text']};
    }}
    button.suggested-action {{
        background-image: none;
        background-color: {c['accent']};
        color: {c['accent_text']};
        border: 1px solid rgba(0, 0, 0, 0.08);
        box-shadow: none;
        text-shadow: none;
        font-weight: 600;
        padding: 8px 16px;
    }}
    button.suggested-action:hover {{ background-color: {c['accent_hover']}; }}
    button.suggested-action:disabled {{
        background-color: {c['disabled']};
        color: {c['disabled_text']};
    }}
    button.refresh {{
        padding: 4px 10px;
        background-image: none;
        background-color: transparent;
        border: 1px solid {c['border']};
        box-shadow: none;
        color: {c['muted']};
    }}
    button.refresh:hover {{ background-color: {c['hover']}; }}

    list {{ background-color: transparent; }}
    scrolledwindow, viewport {{ background-color: transparent; }}
    list row {{
        background-color: transparent;
        border-bottom: 1px solid {c['soft']};
    }}
    list row:last-child {{ border-bottom: none; }}
    list row:hover {{ background-color: {c['hover']}; }}

    progressbar trough {{
        min-height: 4px;
        border-radius: 2px;
        background-color: {c['track']};
    }}
    progressbar progress {{
        min-height: 4px;
        border-radius: 2px;
        background-color: {c['accent']};
    }}
    textview {{
        background-color: {c['log']};
        color: {c['muted']};
        font-family: monospace;
        font-size: 11px;
    }}
    expander title {{ font-size: 12px; color: {c['muted']}; }}
    checkbutton {{ color: {c['text']}; }}
    button.secondary {{
        background-image: none;
        background-color: {c['card']};
        color: {c['text']};
        border: 1px solid {c['border']};
        border-bottom-color: {c['muted']};
        box-shadow: none;
        text-shadow: none;
        padding: 6px 12px;
    }}
    button.secondary:hover {{ background-color: {c['hover']}; }}
    button.secondary:disabled {{ color: {c['muted']}; }}
    .empty-state {{ font-size: 12px; color: {c['muted']}; }}
    .aur-hint {{ font-size: 11px; color: {c['muted']}; }}
    """


# --------------------------------------------------------------------------
# Commandes (thread + streaming)
# --------------------------------------------------------------------------

class CommandRunner:
    def __init__(self):
        self.busy = False

    def run(self, cmd, on_line, on_done, env=None):
        self.busy = True
        threading.Thread(
            target=self._worker, args=(cmd, on_line, on_done, env), daemon=True
        ).start()

    def _worker(self, cmd, on_line, on_done, base_env):
        env = dict(base_env) if base_env else os.environ.copy()
        env.setdefault("LC_ALL", "C")
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
            )
        except (FileNotFoundError, OSError) as exc:
            GLib.idle_add(on_line, f"[erreur] {exc}")
            self.busy = False
            GLib.idle_add(on_done, 127)
            return

        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                GLib.idle_add(on_line, line.rstrip("\n"))
            code = proc.wait()
        except Exception as exc:  # ne jamais laisser l'interface bloquée
            GLib.idle_add(on_line, f"[erreur] {exc}")
            code = 1
        self.busy = False
        GLib.idle_add(on_done, code)


def check_updates():
    """Retourne (mises à jour dépôts, mises à jour AUR, message d'erreur)."""
    repo, error = [], None

    if shutil.which("checkupdates"):
        code, out, err = run_capture(["checkupdates"])
        if code == 0:
            repo = parse_updates(out)
        elif code == 2:
            repo = []
        else:
            error = (err or out).strip().splitlines()
            error = error[-1][:200] if error else f"checkupdates a échoué (code {code})"
    else:
        code, out, err = run_capture(["pacman", "-Qu"])
        if code in (0, 1):
            repo = parse_updates(out)
        else:
            error = (err or out).strip().splitlines()
            error = error[-1][:200] if error else f"pacman -Qu a échoué (code {code})"

    aur = []
    helper = find_aur_helper()
    if helper:
        code, out, _err = run_capture([helper, "-Qua"])
        if code in (0, 1):
            aur = parse_updates(out)

    return repo, aur, error


# --------------------------------------------------------------------------
# Fenêtre principale
# --------------------------------------------------------------------------

class UpdatesWindow(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title=APP_NAME)
        self.app = app
        self.set_default_size(560, 640)
        self.set_size_request(470, 520)
        self.set_icon(pixbuf("icon.svg", 128))

        self.runner = CommandRunner()
        self.repo_updates = []
        self.aur_updates = []
        self.checking = False
        self.updating = False
        self.cleaning = False
        self.last_check = None
        self.last_notified = -1
        self._skip_auto = False
        self._cache_cleaned = False
        self._cache_note = ""
        self.cache_bytes = 0
        self.reboot_required = False
        self._pulse_id = None
        self._first_close = True
        self.can_hide_to_tray = False
        self.log_buffer = Gtk.TextBuffer()

        self._load_css()
        self._build_ui()

        self.connect("delete-event", self._on_delete)
        self.connect("destroy", lambda *_: (self._stop_pulse(), clear_askpass_cache()))

    # ---------------------------------------------------------------- style
    def _load_css(self):
        provider = Gtk.CssProvider()
        provider.load_from_data(build_css(True).encode("utf-8"))
        screen = Gdk.Screen.get_default()
        if screen:
            Gtk.StyleContext.add_provider_for_screen(
                screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )
        self._css_provider = provider

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        header = Gtk.HeaderBar()
        header.set_show_close_button(True)
        header.set_title(APP_NAME)
        header.set_subtitle("CachyOS Linux")
        self.set_titlebar(header)

        outer = Gtk.ScrolledWindow()
        outer.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.add(outer)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        content.set_margin_top(18)
        content.set_margin_bottom(18)
        content.set_margin_start(18)
        content.set_margin_end(18)
        outer.add(content)

        # ---- Statut -------------------------------------------------
        status_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        status_card.get_style_context().add_class("card")

        status_inner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        status_inner.set_margin_top(16)
        status_inner.set_margin_bottom(16)
        status_inner.set_margin_start(16)
        status_inner.set_margin_end(16)

        self.status_image = Gtk.Image()
        self.status_image.set_from_pixbuf(pixbuf("check.svg", 46))
        self.status_image.set_valign(Gtk.Align.START)
        status_inner.pack_start(self.status_image, False, False, 0)

        status_text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        status_text.set_valign(Gtk.Align.CENTER)

        self.status_title = Gtk.Label(label="Votre système est à jour", xalign=0)
        self.status_title.get_style_context().add_class("status-title")
        self.status_title.set_line_wrap(True)

        self.status_sub = Gtk.Label(label="En attente de vérification…", xalign=0)
        self.status_sub.get_style_context().add_class("status-sub")
        self.status_sub.set_line_wrap(True)

        status_text.pack_start(self.status_title, False, False, 0)
        status_text.pack_start(self.status_sub, False, False, 0)
        status_inner.pack_start(status_text, True, True, 0)

        status_card.pack_start(status_inner, False, False, 0)
        content.pack_start(status_card, False, False, 0)

        # ---- Progression -------------------------------------------
        self.progress = Gtk.ProgressBar()
        self.progress.set_show_text(False)
        self.progress.set_no_show_all(True)
        self.progress.hide()
        content.pack_start(self.progress, False, False, 0)

        # ---- Action unique ------------------------------------------
        self.check_button = Gtk.Button(label="Rechercher des mises à jour")
        self.check_button.get_style_context().add_class("suggested-action")
        self.check_button.set_tooltip_text(
            "Recherche les mises à jour puis les installe automatiquement, "
            "sans mot de passe, comme sous WildOS."
        )
        self.check_button.connect("clicked", self.check_now)
        content.pack_start(self.check_button, False, False, 0)

        # ---- Options / cache ---------------------------------------
        options = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)

        helper = find_aur_helper()
        if helper:
            aur_note = Gtk.Label(label=f"AUR inclus par défaut ({helper})", xalign=0)
        else:
            aur_note = Gtk.Label(label="AUR : aucun assistant installé", xalign=0)
        aur_note.get_style_context().add_class("aur-hint")
        aur_note.set_tooltip_text(
            "Les paquets AUR sont mis à jour automatiquement avec les dépôts, "
            "sans terminal et sans mot de passe."
            if helper
            else "Installez paru ou yay pour inclure les paquets AUR."
        )
        options.pack_start(aur_note, False, False, 0)

        spacer = Gtk.Box()
        options.pack_start(spacer, True, True, 0)

        self.cache_label = Gtk.Label(label="Cache : calcul…", xalign=1)
        self.cache_label.get_style_context().add_class("muted")
        options.pack_end(self.cache_label, False, False, 0)

        content.pack_start(options, False, False, 0)

        # ---- Liste des mises à jour --------------------------------
        updates_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        updates_card.get_style_context().add_class("card")

        updates_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        updates_header.set_margin_top(13)
        updates_header.set_margin_bottom(10)
        updates_header.set_margin_start(16)
        updates_header.set_margin_end(16)

        self.updates_title = Gtk.Label(label="Mises à jour disponibles", xalign=0)
        self.updates_title.get_style_context().add_class("section-title")
        updates_header.pack_start(self.updates_title, True, True, 0)

        self.count_label = Gtk.Label(label="", xalign=1)
        self.count_label.get_style_context().add_class("muted")
        updates_header.pack_end(self.count_label, False, False, 0)
        updates_card.pack_start(updates_header, False, False, 0)

        updates_card.pack_start(Gtk.Separator(), False, False, 0)

        self.listbox = Gtk.ListBox()
        self.listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        self.listbox.set_activate_on_single_click(False)

        list_scroll = Gtk.ScrolledWindow()
        list_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        list_scroll.set_min_content_height(96)
        list_scroll.set_max_content_height(250)
        list_scroll.set_propagate_natural_height(True)
        list_scroll.add(self.listbox)
        updates_card.pack_start(list_scroll, False, False, 0)

        content.pack_start(updates_card, False, False, 0)

        # ---- Journal ------------------------------------------------
        self.log_expander = Gtk.Expander(label="Journal des opérations")
        self.log_expander.set_expanded(False)

        self.log_view = Gtk.TextView(buffer=self.log_buffer)
        self.log_view.set_editable(False)
        self.log_view.set_cursor_visible(False)
        self.log_view.set_monospace(True)
        self.log_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.log_view.set_left_margin(10)
        self.log_view.set_right_margin(10)
        self.log_view.set_top_margin(8)
        self.log_view.set_bottom_margin(8)

        log_scroll = Gtk.ScrolledWindow()
        log_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        log_scroll.set_min_content_height(140)
        log_scroll.set_max_content_height(220)
        log_scroll.add(self.log_view)
        self.log_expander.add(log_scroll)
        content.pack_start(self.log_expander, False, False, 0)

        passwordless = sudo_passwordless()
        helper_note = Gtk.Label(
            label="Les dépendances sont résolues automatiquement par pacman"
                  + (f" et {helper}" if helper else "")
                  + ". Le cache est nettoyé automatiquement dès qu'il dépasse 2 Go, "
                    "et après chaque mise à jour."
                  + (
                      " Aucun mot de passe n'est demandé."
                      if passwordless
                      else " Le mot de passe système peut être demandé une fois."
                  ),
            xalign=0,
        )
        helper_note.get_style_context().add_class("aur-hint")
        helper_note.set_line_wrap(True)
        content.pack_start(helper_note, False, False, 0)

        self.refresh_list()
        self.append_log(f"Mises à jour {APP_VERSION} — CachyOS.")
        if not helper:
            self.append_log("[i] Aucun assistant AUR (paru/yay) détecté : mises à jour des dépôts uniquement.")
        self.measure_cache()

    # --------------------------------------------------------------- état
    def set_busy(self, busy):
        self.check_button.set_sensitive(not busy)

    def start_pulse(self):
        if self._pulse_id is not None:
            return
        self.progress.show()
        self.progress.pulse()
        self._pulse_id = GLib.timeout_add(120, self._pulse_tick)

    def _pulse_tick(self):
        self.progress.pulse()
        return True

    def _stop_pulse(self):
        if self._pulse_id is not None:
            GLib.source_remove(self._pulse_id)
            self._pulse_id = None
        self.progress.hide()

    def set_status(self, icon, title, subtitle):
        self.status_image.set_from_pixbuf(pixbuf(icon, 46))
        self.status_title.set_text(title)
        self.status_sub.set_text(subtitle or "")

    def idle_status(self):
        total = len(self.repo_updates) + len(self.aur_updates)
        checked = f"Dernière vérification : {self.last_check}" if self.last_check else "Jamais vérifié"
        if self.reboot_required:
            checked += " · Redémarrage recommandé"

        if total == 0:
            self.set_status("check.svg", "Votre système est à jour", checked)
        else:
            plural = "s" if total > 1 else ""
            sub_parts = []
            if self.repo_updates:
                sub_parts.append(f"{len(self.repo_updates)} paquet(s) de dépôt")
            if self.aur_updates:
                sub_parts.append(f"{len(self.aur_updates)} AUR")
            sub = " · ".join(sub_parts) + f" — {checked}"
            self.set_status("update.svg", f"{total} mise{plural} à jour disponible{plural}", sub)

    def refresh_list(self):
        for child in self.listbox.get_children():
            self.listbox.remove(child)

        all_updates = sorted(
            [(item, "dépôt", False) for item in self.repo_updates]
            + [(item, "AUR", True) for item in self.aur_updates],
            key=lambda entry: entry[0]["name"].lower(),
        )

        for item, source, is_aur in all_updates:
            row = Gtk.ListBoxRow()
            row.set_activatable(False)

            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            box.set_margin_top(9)
            box.set_margin_bottom(9)
            box.set_margin_start(16)
            box.set_margin_end(16)

            texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            name = Gtk.Label(label=item["name"], xalign=0)
            name.get_style_context().add_class("row-name")
            name.set_ellipsize(Pango.EllipsizeMode.END)

            versions = Gtk.Label(
                label=f"{item['old']}  →  {item['new']}", xalign=0
            )
            versions.get_style_context().add_class("row-versions")
            versions.set_ellipsize(Pango.EllipsizeMode.END)

            texts.pack_start(name, False, False, 0)
            texts.pack_start(versions, False, False, 0)
            box.pack_start(texts, True, True, 0)

            badge = Gtk.Label(label=source)
            badge.get_style_context().add_class("badge")
            if is_aur:
                badge.get_style_context().add_class("badge-aur")
            badge.set_valign(Gtk.Align.CENTER)
            box.pack_end(badge, False, False, 0)

            row.add(box)
            self.listbox.add(row)

        if not all_updates:
            empty_row = Gtk.ListBoxRow()
            empty_row.set_activatable(False)
            empty_row.set_selectable(False)
            empty_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
            empty_box.set_margin_top(20)
            empty_box.set_margin_bottom(20)
            empty_label = Gtk.Label(label="Aucune mise à jour en attente.")
            empty_label.get_style_context().add_class("empty-state")
            empty_label.set_halign(Gtk.Align.CENTER)
            empty_box.pack_start(empty_label, True, True, 0)
            empty_row.add(empty_box)
            self.listbox.add(empty_row)

        total = len(all_updates)
        self.updates_title.set_text(
            "Mises à jour disponibles" + (f" ({total})" if total else "")
        )
        self.count_label.set_text(
            f"{len(self.repo_updates)} dépôt · {len(self.aur_updates)} AUR"
            if total else ""
        )
        self.listbox.show_all()

    def append_log(self, line):
        if line is None:
            return
        end = self.log_buffer.get_end_iter()
        self.log_buffer.insert(end, line + "\n")

        if self.log_buffer.get_line_count() > 900:
            start = self.log_buffer.get_start_iter()
            cut = self.log_buffer.get_iter_at_line(300)
            self.log_buffer.delete(start, cut)

        self.log_view.scroll_to_iter(
            self.log_buffer.get_end_iter(), 0.0, False, 0.0, 0.0
        )

    def append_section(self, title):
        self.append_log(f"\n── {log_time()} · {title} ──")

    # ---------------------------------------------------------- vérifier
    def check_now(self, *_args):
        if self.checking or self.updating or self.cleaning:
            return
        self.checking = True
        self.set_busy(True)
        self.check_button.set_label("Recherche en cours…")
        self.start_pulse()
        self.set_status(
            "update.svg",
            "Recherche de mises à jour…",
            "Interrogation des dépôts et de l'AUR…",
        )
        threading.Thread(target=self._check_worker, daemon=True).start()

    def _check_worker(self):
        try:
            repo, aur, error = check_updates()
        except Exception as exc:  # la vérification ne doit jamais faire planter l'app
            repo, aur, error = [], [], f"Erreur interne : {exc}"
        GLib.idle_add(self._on_checked, repo, aur, error)

    def _on_checked(self, repo, aur, error):
        post_update = self._skip_auto
        self.checking = False
        self._stop_pulse()
        self.set_busy(False)
        self.check_button.set_label("Rechercher des mises à jour")

        if error and not repo and not aur:
            self.last_check = now_clock()
            self.append_log(f"[!] Vérification impossible : {error}")
            self.set_status("error.svg", "Vérification impossible", error)
            notify("Vérification impossible", error)
            return False

        self.repo_updates = repo
        self.aur_updates = aur
        self.last_check = now_clock()

        if error:
            self.append_log(f"[!] Avertissement : {error}")

        self.refresh_list()
        self.idle_status()

        total = len(repo) + len(aur)
        self.append_log(
            f"{total} mise(s) à jour trouvée(s)." if total else "Système à jour."
        )

        if self.app.tray:
            self.app.tray.set_count(total)

        if total:
            if self._skip_auto:
                self.append_log(
                    "Des mises à jour restent disponibles — relancez la recherche."
                )
            else:
                notify(
                    f"{total} mise{'s' if total > 1 else ''} à jour disponible{'s' if total > 1 else ''}",
                    "Installation automatique en cours…",
                )
                self.append_log(
                    "Installation automatique lancée — aucun mot de passe requis."
                )
                GLib.timeout_add(400, self._auto_install)
        self._skip_auto = False
        self.last_notified = total

        # Le cache est nettoyé automatiquement dès qu'il devient volumineux,
        # même quand il n'y a aucune mise à jour à installer.
        if total == 0 and not post_update:
            GLib.timeout_add(500, self._maybe_auto_clean)

        return False

    def _auto_install(self):
        if not (self.checking or self.updating):
            self.start_update()
        return False

    # ---------------------------------------------------------- mise à jour
    def _pacman_locked(self):
        if Path("/var/lib/pacman/db.lck").exists():
            self._error(
                "Un autre gestionnaire de paquets utilise déjà pacman "
                "(verrou /var/lib/pacman/db.lck).\n"
                "Fermez-le puis réessayez — rien n'a été modifié."
            )
            return True
        return False

    def _update_command(self):
        """(commande, environnement, description) — jamais de terminal."""
        helper = find_aur_helper()
        use_aur = bool(helper)

        if use_aur:
            cmd, env, error = build_aur_command(helper)
            if error is None:
                return cmd, env, f"{helper} · dépôts + AUR"
            self.append_log(f"[!] AUR ignoré : {error}")
            self.append_log("[i] Mise à jour des dépôts uniquement.")

        clean = (
            "paccache -rk0; paccache -ruk0"
            if shutil.which("paccache")
            else "pacman -Sc --noconfirm"
        )

        if sudo_passwordless():
            # WildOS : aucune demande de mot de passe.
            if shutil.which("paccache"):
                clean = "sudo -n paccache -rk0; sudo -n paccache -ruk0"
            else:
                clean = "sudo -n pacman -Sc --noconfirm"
            script = (
                "sudo -n pacman -Syu --noconfirm --needed; "
                "ec=$?; "
                f"if [ $ec -eq 0 ]; then {clean}; fi; "
                "exit $ec"
            )
            return ["sh", "-c", script], None, "pacman · dépôts (sans mot de passe)"

        if not shutil.which("pkexec"):
            return None, None, None

        script = (
            "pacman -Syu --noconfirm --needed; "
            "ec=$?; "
            f"if [ $ec -eq 0 ]; then {clean}; fi; "
            "exit $ec"
        )
        return ["pkexec", "sh", "-c", script], None, "pacman · dépôts"

    def start_update(self, *_args):
        if self.checking or self.updating or self.cleaning:
            return
        if os.geteuid() == 0:
            self._error(
                "Mises à jour ne doit pas être lancé en root.\n"
                "Lancez-le avec votre compte utilisateur habituel."
            )
            return
        if not shutil.which("pacman"):
            self._error("pacman est introuvable : ce système n'est pas basé sur Arch ?")
            return
        if self._pacman_locked():
            return

        cmd, env, mode = self._update_command()
        if cmd is None:
            self._error(
                "Impossible de lancer la mise à jour : pkexec est introuvable.\n"
                "Installez polkit puis réessayez."
            )
            return

        self.updating = True
        self.set_busy(True)
        self.start_pulse()
        self.log_expander.set_expanded(True)
        self.check_button.set_label("Mise à jour en cours…")
        self.set_status(
            "update.svg",
            "Mise à jour en cours…",
            "Résolution des dépendances et installation des paquets.",
        )
        self._update_names = {
            item["name"] for item in self.repo_updates + self.aur_updates
        }
        self.append_section("Mise à jour du système")
        self.append_log(
            f"Mode : {mode}. Dépendances résolues automatiquement, "
            "cache nettoyé dans la même opération."
        )
        self.runner.run(cmd, self.append_log, self._on_update_done, env=env)

    def _on_update_done(self, code):
        clear_askpass_cache()
        self.updating = False
        self._stop_pulse()
        self.set_busy(False)
        self.check_button.set_label("Rechercher des mises à jour")

        if code == 0:
            names = getattr(self, "_update_names", set())
            if any(
                name.startswith(("linux", "nvidia", "mesa", "amdgpu"))
                for name in names
            ):
                self.reboot_required = True
                notify(
                    "Redémarrage recommandé",
                    "Un noyau ou un pilote a été mis à jour.",
                )
            self.append_log(
                "Mise à jour terminée avec succès. Cache nettoyé automatiquement."
            )
            notify("Mise à jour terminée", "Votre système est à jour.")
            self.measure_cache()
            self._skip_auto = True
            self.check_now()
        else:
            self.append_log(
                f"[!] La mise à jour n'a pas abouti (code {code}). "
                "Aucune opération supplémentaire n'a été lancée."
            )
            self.set_status(
                "error.svg",
                "La mise à jour a échoué",
                f"Code de sortie {code} — consultez le journal pour le détail.",
            )
            notify("Échec de la mise à jour", "Consultez le journal des opérations.")

    # -------------------------------------------------------------- cache
    def _cache_size_now(self):
        total = 0
        try:
            for root, _dirs, files in os.walk(PACMAN_CACHE):
                for filename in files:
                    try:
                        total += os.path.getsize(os.path.join(root, filename))
                    except OSError:
                        pass
        except OSError:
            total = 0
        return total

    def _maybe_auto_clean(self):
        if self.checking or self.updating or self.cleaning:
            return False
        if self._cache_cleaned or not sudo_passwordless():
            return False

        size = self._cache_size_now()
        self._on_cache_size(size)
        if size < CACHE_AUTO_LIMIT:
            return False

        self._cache_cleaned = True
        self._auto_clean_cache(size)
        return False

    def _auto_clean_cache(self, size=None):
        if self.checking or self.updating or self.cleaning:
            return
        if not sudo_passwordless():
            return
        if size is None:
            size = self.cache_bytes
        self._cache_before_clean = size

        self.cleaning = True
        self.set_busy(True)
        self.start_pulse()
        self.set_status(
            "update.svg",
            "Nettoyage du cache…",
            f"Cache de {human_size(size)} — les anciennes versions sont supprimées.",
        )
        self.append_section("Nettoyage automatique du cache")
        self.append_log(
            f"Cache avant nettoyage : {human_size(size)}. "
            "Suppression de toutes les copies en cache (les paquets installés ne sont pas touchés)."
        )

        if shutil.which("paccache"):
            script = "sudo -n paccache -rk0; sudo -n paccache -ruk0"
        else:
            script = "sudo -n pacman -Sc --noconfirm"

        self.runner.run(
            ["sh", "-c", script], self.append_log, self._on_auto_cache_done
        )

    def _on_auto_cache_done(self, code):
        self.cleaning = False
        self._stop_pulse()
        self.set_busy(False)

        before = getattr(self, "_cache_before_clean", self.cache_bytes)
        if code == 0:
            after = self._cache_size_now()
            freed = max(0, before - after)
            if freed >= 1024 * 1024:
                self._cache_note = ""
                self.append_log(
                    f"Cache nettoyé automatiquement : {human_size(freed)} libérés."
                )
                notify("Cache nettoyé", f"{human_size(freed)} libérés.")
            else:
                self._cache_note = " · à jour"
                self.append_log(
                    "Cache déjà propre : aucune ancienne version à supprimer."
                )
            self._on_cache_size(after)
        else:
            self.append_log(
                f"[!] Nettoyage automatique du cache impossible (code {code})."
            )
        self.idle_status()

    def measure_cache(self):
        threading.Thread(target=self._measure_cache_worker, daemon=True).start()

    def _measure_cache_worker(self):
        GLib.idle_add(self._on_cache_size, self._cache_size_now())

    def _on_cache_size(self, total):
        self.cache_bytes = total
        self.cache_label.set_text(
            f"Cache : {human_size(total)}{getattr(self, '_cache_note', '')}"
        )
        return False

    # -------------------------------------------------------------- fin
    def _error(self, message):
        self.append_log(f"[!] {message}")
        dialog = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=Gtk.MessageType.ERROR,
            buttons=Gtk.ButtonsType.CLOSE,
            text="Action impossible",
        )
        dialog.format_secondary_text(message)
        dialog.run()
        dialog.destroy()

    def _on_delete(self, *_args):
        if self.can_hide_to_tray:
            self.hide()
            if self._first_close:
                self._first_close = False
                notify(
                    APP_NAME,
                    "L'application continue dans la zone de notification.",
                )
            return True
        return False

    def set_can_hide_to_tray(self, value):
        self.can_hide_to_tray = value


# --------------------------------------------------------------------------
# Icône de notification
# --------------------------------------------------------------------------

class Tray:
    def __init__(self, app, window):
        self.app = app
        self.window = window

        icon = ASSETS_DIR / "icon.png"
        self.indicator = AppIndicator.Indicator.new(
            APP_ID,
            str(icon),
            AppIndicator.IndicatorCategory.APPLICATION_STATUS,
        )
        self.indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)
        self.indicator.set_title(APP_NAME)

        menu = Gtk.Menu()

        def add(label, callback):
            item = Gtk.MenuItem(label=label)
            item.connect("activate", lambda *_: callback())
            menu.append(item)
            return item

        add("Ouvrir Mises à jour", app.show_window)
        menu.append(Gtk.SeparatorMenuItem())
        self.check_item = add("Rechercher des mises à jour", window.check_now)
        menu.append(Gtk.SeparatorMenuItem())
        add("Quitter", app.quit_app)

        menu.show_all()
        self.indicator.set_menu(menu)
        self.menu = menu

    def set_count(self, count):
        icon = "icon-available.png" if count else "icon.png"
        try:
            self.indicator.set_icon_full(str(ASSETS_DIR / icon), APP_NAME)
        except AttributeError:
            self.indicator.set_icon(str(ASSETS_DIR / icon))

        try:
            self.indicator.set_label(str(count) if count else "", "00")
        except Exception:
            pass

        self.indicator.set_title(
            f"{APP_NAME} — {count} disponible(s)" if count else APP_NAME
        )


# --------------------------------------------------------------------------
# Application
# --------------------------------------------------------------------------

class MisesAJourApp(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID)
        self.win = None
        self.tray = None
        self._first_activate = True

    def do_activate(self):
        first = self._first_activate
        self._first_activate = False

        if self.win is None:
            self.win = UpdatesWindow(self)
            self.win.show_all()

            try:
                self.tray = Tray(self, self.win)
                self.win.set_can_hide_to_tray(True)
            except Exception as exc:  # icône indisponible : on reste utilisable
                self.tray = None
                self.win.append_log(f"[!] Icône de notification indisponible : {exc}")

            GLib.timeout_add_seconds(2, self._startup_check)
            GLib.timeout_add_seconds(AUTO_CHECK_SECONDS, self._periodic_check)

            if BACKGROUND and first and self.tray is not None:
                self.win.hide()
        else:
            self.show_window()

    def _startup_check(self):
        if self.win:
            self.win.check_now()
        return False

    def _periodic_check(self):
        if self.win:
            self.win.check_now()
        return True

    def show_window(self, *_args):
        if self.win is None:
            return
        self.win.show()
        self.win.present()

    def quit_app(self, *_args):
        clear_askpass_cache()
        if self.win is not None:
            self.win.destroy()
        self.quit()


def main():
    GLib.set_prgname("mises-a-jour")
    GLib.set_application_name(APP_NAME)
    clear_askpass_cache()

    # Thème sombre, quel que soit le thème GTK du système.
    settings = Gtk.Settings.get_default()
    if settings is not None:
        settings.set_property("gtk-application-prefer-dark-theme", True)
        for theme in ("Breeze-Dark", "Adwaita-dark"):
            if (Path("/usr/share/themes") / theme).is_dir():
                settings.set_property("gtk-theme-name", theme)
                break

    if SELF_TEST:
        repo, aur, error = check_updates()
        print(f"dépôts: {len(repo)} | AUR: {len(aur)} | erreur: {error or 'aucune'}")
        for item in repo:
            print(f"  [dépôt] {item['name']} {item['old']} -> {item['new']}")
        for item in aur:
            print(f"  [AUR]   {item['name']} {item['old']} -> {item['new']}")
        return 0

    if os.geteuid() == 0:
        print(
            "Mises à jour ne doit pas être lancé en root (les paquets AUR "
            "doivent être compilés par votre utilisateur).",
            file=sys.stderr,
        )
        return 1

    app = MisesAJourApp()
    return app.run([sys.argv[0]])


if __name__ == "__main__":
    sys.exit(main())
