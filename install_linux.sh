#!/usr/bin/env bash
set -e
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
chmod +x "$DIR/uv5r_standalone.py"
mkdir -p "$HOME/.local/share/applications"
cat << DESKTOP > "$HOME/.local/share/applications/uv5rstudio.desktop"
[Desktop Entry]
Type=Application
Name=UV-5R Mini Theme & Flash Studio
Comment=Customize themes, backup codeplugs, and safely flash UV-5R Mini radios
Exec=python3 "$DIR/uv5r_standalone.py"
Path=$DIR
Icon=$DIR/uv5rstudio.png
Terminal=false
Categories=Utility;HamRadio;
DESKTOP
update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true
echo "Installed UV-5R Mini Studio to your Application Menu!"
