#!/usr/bin/env bash
set -e
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
chmod +x "$DIR/corerf.py"
mkdir -p "$HOME/.local/share/applications"
cat << DESKTOP > "$HOME/.local/share/applications/corerf.desktop"
[Desktop Entry]
Type=Application
Name=UV-5R Mini Theme & Flash Studio
Comment=Customize themes, backup codeplugs, and safely flash UV-5R Mini radios
Exec=python3 "$DIR/corerf.py"
Path=$DIR
Icon=$DIR/corerf.png
Terminal=false
Categories=Utility;HamRadio;
DESKTOP
update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true
echo "Installed UV-5R Mini Studio to your Application Menu!"
