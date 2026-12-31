#!/bin/bash
# Yvara AI – Installation (Linux, auch Server ohne Bildschirm). Getestet mit Ubuntu 24.04.
set -e
cd "$(dirname "$0")"
echo "=== Yvara AI – Installation (Linux) ==="
SUDO=""; [ "$(id -u)" -eq 0 ] || SUDO="sudo"
if command -v apt-get >/dev/null; then
  $SUDO apt-get update -qq
  $SUDO apt-get install -y python3 python3-venv ffmpeg curl fonts-dejavu-core libpulse0 libportaudio2 libgomp1 unzip
else
  for t in python3 ffmpeg curl; do command -v $t >/dev/null || { echo "Bitte zuerst installieren: python3 (mit venv), ffmpeg, curl"; exit 1; }; done
fi
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || { echo "Python 3.11 oder neuer wird gebraucht (Ubuntu 24.04 hat es dabei)."; exit 1; }
[ -d .venv ] || python3 -m venv .venv
source .venv/bin/activate
python -m pip install --quiet --upgrade pip
pip install -r requirements.txt
command -v deno >/dev/null || pip install deno || echo "Hinweis: Ohne Deno laden manche YouTube-Videos nicht."

if [ ! -f config.yaml ]; then
  cp config.example.yaml config.yaml
  if ! command -v nvidia-smi >/dev/null; then  # ohne Grafikkarte: kleines Modell, schnelle Stimme
    sed -i -E '0,/^  local_model: *[^ ]+/s//  local_model: gemma3:4b/; 0,/^  engine: *[^ ]+/s//  engine: supertonic/' config.yaml
  fi
fi
[ -f .env ] || cp .env.example .env
if ! command -v ollama >/dev/null; then
  echo
  echo "Ollama (die lokale KI) fehlt noch. Einmal ausführen, dann ./start_linux.sh:"
  echo "    curl -fsSL https://ollama.com/install.sh | sh"
fi
echo
echo "Fertig! Start: ./start_linux.sh   (ohne Discord: ./start_linux.sh local)"
echo "Die Oberfläche ist absichtlich nur auf dem Server selbst erreichbar. Von deinem PC aus:"
echo "    ssh -L 8765:127.0.0.1:8765 $(whoami)@$(hostname)     und dann im Browser http://127.0.0.1:8765"
