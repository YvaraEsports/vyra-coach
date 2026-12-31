#!/bin/bash
# Yvara AI auf Linux starten. Ohne Bildschirm (Server) laufen Bildschirm- und Mikrofon-Teil nicht mit.
cd "$(dirname "$0")"
source .venv/bin/activate
CMD="${1:-run}"; [ $# -gt 0 ] && shift
EXTRA=()
[ -n "$DISPLAY$WAYLAND_DISPLAY" ] || EXTRA=(--no-vision)
while true; do
  python -m coach "$CMD" "${EXTRA[@]}" "$@"
  [ $? -eq 42 ] || break   # 42 = Update installiert -> neu starten
done
