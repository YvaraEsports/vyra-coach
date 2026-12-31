#!/bin/bash
# Ollama sofort beenden und Autostart abschalten. Danach läuft Ollama nur noch, solange Yvara AI offen ist.
cd "$(dirname "$0")"
source .venv/bin/activate 2>/dev/null
python3 -m coach ollama-aus
read -n 1 -s -r -p "Fertig – Taste drücken zum Schließen"
