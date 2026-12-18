# Onboard Smart Fork

An enhanced fork of the **Onboard** on-screen keyboard (`1.4.1-10.1`, Debian 13+) adding non-AT-SPI app support, mode-aware predictive text, local AI & shell/LSP integration, and built-in Whisper voice typing.

## Features
- **Universal `InputLine` Fallback ([`Onboard/TextContext.py`](Onboard/TextContext.py))**:
  - Word suggestions work in terminals (`kitty`, `xterm`, `alacritty`, etc.) and non-AT-SPI GUI apps (Electron/Chromium, games, custom widgets) while **excluding password fields (`DomainPassword`)** and respecting `stealth_mode`.
  - Optional `GlobalKeyListener` tracking for physical keyboards and VNC / remote typing.
- **Mode-Separated Smart Suggestions ([`Onboard/SmartSuggest.py`](Onboard/SmartSuggest.py))**:
  - Isolates learned history into **`prose`**, **`shell`**, and **`code`** buckets in `~/.local/share/onboard/suggestions.json` so terminal commands and code symbols never pollute natural-language chat.
  - **Shell History & RC Indexing**: Indexes `~/.zsh_history`, `~/.bash_history`, `~/.bashrc`, and `~/.zshrc` (commands, aliases, functions, and command-to-subcommand bigrams).
  - **Email `@` Autocomplete**: Suppresses the auto-space before/after `@` and suggests common + history-learned email domains (`gmail.com`, `outlook.com`, `comcast.net`, etc.).
  - **Quick `Term` Toggle Button**: Forces terminal mode on/off in one tap from the suggestion bar.
- **Live Zsh & Neovim LSP Bridges (Optional)**:
  - **Zsh**: Reads `/run/user/$UID/onboard-zsh.json` (`buffer`, `cursor`, `pwd`, and `zsh-autosuggestions` `$POSTDISPLAY`).
  - **Neovim**: Reads `/run/user/$UID/onboard-nvim.json` (`pum_words`, async `vim.lsp.buf_request_all` LSP completions, and buffer identifiers).
  - **Active-Window `WM_CLASS` Filtering**: Keeps terminal/editor bridges scoped to terminal windows.
- **Local Ollama AI Predictions**:
  - Debounced, non-blocking next-token suggestions from a local or LAN Ollama server (`http://127.0.0.1:11434`).
- **Built-in Whisper Voice Typing ([`Onboard/VoiceTyping.py`](Onboard/VoiceTyping.py), [`Onboard/whisper_worker.py`](Onboard/whisper_worker.py))**:
  - **`Mic` Button**: Records 16 kHz mono WAV via `parecord` (or `arecord`) and transcribes via a persistent `faster-whisper` worker process.
  - **Voice-to-Command Resolver**: Normalizes spoken CLI phrases (e.g., `"system CTL start SSH"` -> `systemctl start ssh`) and fuzzy-matches shell history / Ollama when a terminal is focused.
- **VNC Hover-Lock Guard**:
  - Option to disable the `showclick` / `hoverclick` button (enabled by default) while keeping the `move` button intact.
- **Preferences UI ([`Onboard/settings.py`](Onboard/settings.py))**:
  - All options are configurable under **Onboard Preferences -> Word Suggestions -> Smart, Shell & AI Suggestions** (persisted to `~/.config/onboard/smart_suggest.json`).

---

## Installation & Reproduction

### 1. System Prerequisites (Debian / Ubuntu)
Install the base `onboard` package first — it provides `/usr/bin/onboard`, the `/usr/share/onboard/` layouts/themes/UI files, GSettings schemas, and system dependencies:
```bash
sudo apt update
sudo apt install onboard python3-gi gir1.2-gtk-3.0 pulseaudio-utils
```

### 2. Optional: Ollama & Whisper Setup
Run the included helper script or configure manually:
```bash
./setup_ai_voice.sh --all
```

**Manual Ollama Setup:**
1. Install [Ollama](https://ollama.com/) (`curl -fsSL https://ollama.com/install.sh | sh`) and ensure the service is running (`http://127.0.0.1:11434`).
2. Pull a fast local model:
   ```bash
   ollama pull llama3.2:latest
   ```
3. *(Optional)* Point **Onboard Preferences -> Word Suggestions -> Ollama URL / Ollama Model** to a LAN Ollama server if running remotely.

**Manual Whisper Voice Typing Setup:**
1. Create the virtualenv and install `faster-whisper` + `numpy`:
   ```bash
   python3 -m venv ~/.local/share/whisper-venv
   ~/.local/share/whisper-venv/bin/pip install faster-whisper numpy
   ```
2. Verify your microphone source (`pactl list short sources`). For Bluetooth headsets, switch the card profile to Hands-Free (`handsfree_head_unit` / HSP/HFP) so the mic source appears, and optionally set **Audio Source** / **Whisper Model** (`tiny`, `base`, `small`, `medium`) / **Whisper Device** (`auto`, `cuda`, `cpu`) in Onboard Preferences.

### 3. Install the Fork Without Overwriting `apt` Files
Clone the repository to `/opt/onboard-smart` and create wrapper scripts in `/usr/local/bin/` so `apt upgrade` never overwrites your changes:
```bash
git clone https://github.com/dotslashsuperstar/onboard-smart.git
sudo mkdir -p /opt/onboard-smart
sudo rsync -a --exclude='.git' --exclude='__pycache__' onboard-smart/ /opt/onboard-smart/

sudo tee /usr/local/bin/onboard >/dev/null <<'EOF'
#!/bin/sh
export PYTHONPATH="/opt/onboard-smart${PYTHONPATH:+:$PYTHONPATH}"
exec /usr/bin/python3 /usr/bin/onboard "$@"
EOF

sudo tee /usr/local/bin/onboard-settings >/dev/null <<'EOF'
#!/bin/sh
export PYTHONPATH="/opt/onboard-smart${PYTHONPATH:+:$PYTHONPATH}"
exec /usr/bin/python3 /usr/bin/onboard-settings "$@"
EOF

sudo chmod 0755 /usr/local/bin/onboard /usr/local/bin/onboard-settings
```
Restart Onboard:
```bash
pkill -u "$USER" -f /usr/bin/onboard; sleep 0.5; onboard &
```

### 3. Optional: Zsh Live Bridge (`~/.zshrc`)
Add to `~/.zshrc` to sync live `buffer`, `cursor`, `pwd`, and `zsh-autosuggestions` (`$POSTDISPLAY`) to `/run/user/$UID/onboard-zsh.json`:
```zsh
if [[ -o interactive ]]; then
  zmodload zsh/datetime 2>/dev/null
  autoload -Uz add-zsh-hook add-zle-hook-widget 2>/dev/null
  _onboard_json_escape() {
    local s="${1//\\/\\\\}"
    s="${s//\"/\\\"}"
    s="${s//$'\n'/\\n}"
    s="${s//$'\r'/\\r}"
    s="${s//$'\t'/\\t}"
    REPLY="$s"
  }
  _onboard_zsh_write() {
    local active="$1" run_dir="${XDG_RUNTIME_DIR:-/run/user/$UID}"
    [[ -d "$run_dir" ]] || return 0
    local out="$run_dir/onboard-zsh.json" tmp="$run_dir/.onboard-zsh.$$.tmp" eb ep es
    if [[ "$active" == "true" ]]; then
      _onboard_json_escape "${BUFFER:-}"; eb="$REPLY"
      _onboard_json_escape "${PWD:-}"; ep="$REPLY"
      _onboard_json_escape "${POSTDISPLAY:-}"; es="$REPLY"
      printf '{"active":true,"buffer":"%s","cursor":%d,"pwd":"%s","suggestion":"%s","ts":%s}\n' \
        "$eb" "${CURSOR:-0}" "$ep" "$es" "${EPOCHREALTIME:-0}" >| "$tmp" 2>/dev/null && mv -f "$tmp" "$out" 2>/dev/null
    else
      _onboard_json_escape "${PWD:-}"; ep="$REPLY"
      printf '{"active":false,"buffer":"","cursor":0,"pwd":"%s","suggestion":"","ts":%s}\n' \
        "$ep" "${EPOCHREALTIME:-0}" >| "$tmp" 2>/dev/null && mv -f "$tmp" "$out" 2>/dev/null
    fi
  }
  _onboard_zle_sync() { _onboard_zsh_write true; }
  _onboard_preexec()  { _onboard_zsh_write false; }
  add-zle-hook-widget zle-line-init _onboard_zle_sync 2>/dev/null
  add-zle-hook-widget zle-line-pre-redraw _onboard_zle_sync 2>/dev/null
  add-zsh-hook preexec _onboard_preexec 2>/dev/null
  add-zsh-hook zshexit _onboard_preexec 2>/dev/null
fi
```

### 4. Preferences Reference (`Onboard Preferences -> Word Suggestions -> Smart, Shell & AI Suggestions`)
Settings are saved automatically to `~/.config/onboard/smart_suggest.json` and take effect immediately without restarting Onboard:

| Field | Default / Example | How to Fill It In |
| :--- | :--- | :--- |
| **Ollama URL** | `http://127.0.0.1:11434` | Base URL of your Ollama server (no `/api/generate` suffix). Use `http://<lan-ip>:11434` for a remote machine. |
| **Ollama Model** | *(blank = auto)* | Leave blank to auto-pick the fastest installed model (`llama3.2:latest`, `cogito:3b`, etc.), or enter an exact `ollama list` tag (e.g. `llama3.2:latest`). |
| **Suggestions File** | `~/.local/share/onboard/suggestions.json` | JSON file storing mode-separated (`prose`, `shell`, `code`) word/command frequencies and learned email domains. |
| **Whisper Python** | `~/.local/share/whisper-venv/bin/python` | Path to the Python interpreter that has `faster-whisper` and `numpy` installed. |
| **Whisper Model** | `medium` | Any `faster-whisper` model size (`tiny`, `base`, `small`, `medium`, `large-v3`). Smaller models load faster on CPU. |
| **Whisper Device** | `auto` | `auto` (tries CUDA `float16`, falls back to CPU `int8`), `cuda` (GPU), or `cpu`. |
| **Voice Language** | `en` | ISO-639-1 language code (`en`, `es`, `fr`, etc.) or leave blank for auto-detect. |
| **Audio Source** | *(blank = system default)* | Leave blank to use your default PulseAudio/PipeWire mic, or paste a source name from `pactl list short sources` (e.g. `bluez_source.<MAC>.handsfree_head_unit`). |

### 5. Updating
```bash
git pull
sudo rsync -a --delete --exclude='.git' --exclude='__pycache__' --exclude='*.pyc' ./ /opt/onboard-smart/
pkill -u "$USER" -f /usr/bin/onboard; sleep 0.5; onboard &
```

---

## Testing
```bash
PYTHONPATH=. python3 -m py_compile Onboard/*.py
PYTHONPATH=. python3 -m doctest Onboard/TextContext.py Onboard/WordSuggestions.py
```

---

## License
This repository is a derivative work of **Onboard**, which is licensed under the **GNU General Public License v3.0 or later (`GPL-3.0-or-later`)**. See [`LICENSE`](LICENSE) for the full text.

## Support & Donations

- **Ko-fi:** [https://ko-fi.com/dotslashsuperstar](https://ko-fi.com/dotslashsuperstar)
- **Bitcoin (BTC):** `bc1qu0me8tyyz0slhuwgxf6dnj7hg98n9ea8nxlyrp`
