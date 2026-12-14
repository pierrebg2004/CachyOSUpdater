#!/usr/bin/env bash
# Installation locale de « Mises à jour » (sans droits root).
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="$HOME/.local/share/mises-a-jour"
APPS="$HOME/.local/share/applications"
AUTOSTART="$HOME/.config/autostart"

if [[ "${1:-}" == "--uninstall" ]]; then
  rm -rf "$DEST"
  rm -f "$APPS/mises-a-jour.desktop" "$AUTOSTART/mises-a-jour.desktop"
  command -v update-desktop-database >/dev/null && update-desktop-database "$APPS" || true
  if sudo -n -l /usr/bin/pacman >/dev/null 2>&1; then
    pkexec rm -f /etc/sudoers.d/mises-a-jour >/dev/null 2>&1 \
      && echo "Règle « mises à jour sans mot de passe » retirée." \
      || echo "Règle sudoers conservée (non supprimée)."
  fi
  echo "Mises à jour désinstallé."
  exit 0
fi

echo "Vérification des dépendances…"
missing=()
command -v python3 >/dev/null || missing+=("python")
python3 -c 'import gi; gi.require_version("Gtk", "3.0")' 2>/dev/null || missing+=("python-gobject")
python3 -c 'import gi; gi.require_version("AyatanaAppIndicator3", "0.1")' 2>/dev/null || missing+=("libayatana-appindicator")
command -v pkexec >/dev/null || missing+=("polkit")
command -v sudo >/dev/null || missing+=("sudo")
command -v checkupdates >/dev/null || missing+=("pacman-contrib")
command -v paccache >/dev/null || missing+=("pacman-contrib")
command -v notify-send >/dev/null || missing+=("libnotify")
if ! command -v ksshaskpass >/dev/null && ! command -v zenity >/dev/null; then
  missing+=("ksshaskpass (ou zenity)")
fi

if ((${#missing[@]})); then
  echo "Paquets manquants : ${missing[*]}"
  echo "Installez-les avec :"
  echo "  sudo pacman -S --needed python-gobject gtk3 libayatana-appindicator polkit pacman-contrib libnotify ksshaskpass"
  exit 1
fi

if ! command -v paru >/dev/null && ! command -v yay >/dev/null; then
  echo "Note : ni paru ni yay n'est installé — les paquets AUR ne seront pas gérés."
fi

echo "Installation dans $DEST…"
mkdir -p "$DEST" "$APPS" "$AUTOSTART"
install -m 755 "$SRC/app.py" "$DEST/app.py"
rm -rf "$DEST/assets"
cp -r "$SRC/assets" "$DEST/assets"

sed "s|@APP@|$DEST|g" "$SRC/mises-a-jour.desktop.in" > "$APPS/mises-a-jour.desktop"

sed -e "s|@APP@|$DEST|g" -e "s|app.py|app.py --background|" \
  "$SRC/mises-a-jour.desktop.in" > "$AUTOSTART/mises-a-jour.desktop"
printf 'X-GNOME-Autostart-enabled=true\n' >> "$AUTOSTART/mises-a-jour.desktop"

command -v update-desktop-database >/dev/null && update-desktop-database "$APPS" || true

# Mises à jour sans mot de passe (comme WildOS) : règle sudoers pour wheel.
SUDOERS_DST=/etc/sudoers.d/mises-a-jour
if sudo -n -l /usr/bin/pacman >/dev/null 2>&1; then
  echo "Mises à jour sans mot de passe : déjà configurées."
elif command -v pkexec >/dev/null; then
  echo "Configuration des mises à jour sans mot de passe…"
  echo "  (une fenêtre système va demander votre mot de passe une dernière fois)"
  tmp="$(mktemp)"
  install -m 600 "$SRC/system/mises-a-jour.sudoers" "$tmp"
  if pkexec sh -c "visudo -cf '$tmp' >/dev/null && install -m 0440 '$tmp' '$SUDOERS_DST'"; then
    echo "  · Règle installée : plus aucun mot de passe pour les mises à jour."
  else
    echo "  · Règle non installée : un mot de passe pourra être demandé."
  fi
  rm -f "$tmp"
fi

echo
echo "✓ Mises à jour installé."
echo "  · Lancement : menu applications → « Mises à jour »"
echo "  · Ou en terminal : python3 \"$DEST/app.py\""
echo "  · Démarrage automatique ajouté (icône de notification)."
