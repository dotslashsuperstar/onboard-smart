#!/usr/bin/env bash
# Optional setup helper for Ollama AI suggestions and faster-whisper voice typing.
set -euo pipefail

DO_OLLAMA=false
DO_WHISPER=false
OLLAMA_MODEL="${OLLAMA_MODEL:-llama3.2:latest}"
WHISPER_MODEL="${WHISPER_MODEL:-medium}"
WHISPER_VENV="${WHISPER_VENV:-$HOME/.local/share/whisper-venv}"

usage() {
  cat <<EOF
Usage: $0 [--ollama] [--whisper] [--all]
  --ollama   Verify/install Ollama and pull ${OLLAMA_MODEL}
  --whisper  Create ${WHISPER_VENV}, install faster-whisper + numpy, and pre-cache '${WHISPER_MODEL}'
  --all      Run both --ollama and --whisper (default if no flags given)
EOF
}

if [[ $# -eq 0 ]]; then
  DO_OLLAMA=true
  DO_WHISPER=true
else
  for arg in "$@"; do
    case "$arg" in
      --ollama)  DO_OLLAMA=true ;;
      --whisper) DO_WHISPER=true ;;
      --all)     DO_OLLAMA=true; DO_WHISPER=true ;;
      -h|--help) usage; exit 0 ;;
      *) echo "Unknown option: $arg" >&2; usage; exit 1 ;;
    esac
  done
fi

if $DO_OLLAMA; then
  echo "==> Checking Ollama..."
  if ! command -v ollama >/dev/null 2>&1; then
    echo "Ollama not found. Install it from https://ollama.com/ or run:"
    echo "  curl -fsSL https://ollama.com/install.sh | sh"
  else
    echo "Pulling Ollama model: ${OLLAMA_MODEL}"
    ollama pull "${OLLAMA_MODEL}"
  fi
fi

if $DO_WHISPER; then
  echo "==> Setting up Whisper virtualenv at ${WHISPER_VENV}..."
  if [[ ! -x "${WHISPER_VENV}/bin/python" ]]; then
    python3 -m venv "${WHISPER_VENV}"
  fi
  "${WHISPER_VENV}/bin/pip" install --upgrade pip
  "${WHISPER_VENV}/bin/pip" install faster-whisper numpy

  echo "==> Pre-caching faster-whisper model '${WHISPER_MODEL}'..."
  "${WHISPER_VENV}/bin/python" - <<PY
from faster_whisper import WhisperModel
WhisperModel("${WHISPER_MODEL}", device="cpu", compute_type="int8")
print("Whisper model '${WHISPER_MODEL}' ready.")
PY

  if command -v pactl >/dev/null 2>&1; then
    echo "==> Available PulseAudio/PipeWire microphone sources:"
    pactl list short sources || true
  else
    echo "Note: install pulseaudio-utils (parecord/pactl) or alsa-utils (arecord) for audio capture."
  fi
fi

echo "Done. Configure options in Onboard Preferences -> Word Suggestions -> Smart, Shell & AI Suggestions."
