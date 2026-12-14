# Onboard Smart Fork — Repository Guide (`GEMINI.md`)

> Repo-local instructions for maintaining, testing, and deploying this Onboard fork. Never commit personal hostnames, usernames, IPs, API keys, or shell history dumps here.

## 1. Repository Layout & Key Modules
- **`Onboard/TextContext.py`**:
  - `AtspiTextContext` with automatic `InputLine` fallback when AT-SPI is unavailable (`_accessible is None` or `DomainNOP`), **strictly excluding `DomainPassword`**.
  - Hooks `GlobalKeyListener` (ignoring `XTEST` synthetic events) for physical keyboard and VNC typing sync.
  - Polls `LiveContextBridge` (`/run/user/$UID/onboard-{zsh,nvim}.json`) every `200ms` while in fallback mode.
- **`Onboard/SmartSuggest.py`**:
  - `SmartSuggestConfig`: Persists settings to `~/.config/onboard/smart_suggest.json` with `mtime` auto-reload.
  - `SuggestionStore`: Mode-separated (`prose`, `shell`, `code`) persistent unigram/bigram store at `~/.local/share/onboard/suggestions.json`.
  - `ShellHistoryProvider`: Indexes `~/.zsh_history`, `~/.bash_history`, `~/.bashrc`, and `~/.zshrc`.
  - `LiveContextBridge`: Reads `onboard-zsh.json` and `onboard-nvim.json` with `WM_CLASS` terminal filtering.
  - `OllamaSuggestProvider`: Debounced, async HTTP client for Ollama (`/api/tags`, `/api/generate`).
  - `VoiceCommandResolver`: Spoken-CLI normalization + fuzzy history matching + optional Ollama refinement.
- **`Onboard/VoiceTyping.py` & `Onboard/whisper_worker.py`**:
  - Captures 16 kHz mono WAV via `parecord` / `arecord` and transcribes via a persistent `faster-whisper` worker (`~/.local/share/whisper-venv/bin/python`).
  - `whisper_worker.py` decodes WAV via `wave` + `numpy` to avoid `av.open(..., metadata_errors=...)` mismatches.
- **`Onboard/WordSuggestions.py`**:
  - Wires `SmartSuggestManager` into `_update_prediction_choices()`, keeping `is_terminal` scoped to `force_term_mode`, `DomainTerminal`, or `is_terminal_wm_class() is True`.
  - `WordListPanel._clone_wordlist_button()` dynamically adds `term-mode` and `voice-typing` buttons to all layouts.
- **`Onboard/Keyboard.py`**:
  - `BCTermMode` (`term-mode`), `BCVoiceTyping` (`voice-typing`), `BCMove` (`move`), and `BCShowClick` / `BCHoverClick` (`disable_showclick_button` VNC guard).
- **`Onboard/ConfigUtils.py`**:
  - Fixed `_get_resource_filename()` to return valid absolute icon paths directly.
- **`Onboard/settings.py`**:
  - `PageWordSuggestions._init_smart_suggest_ui()` renders the **Smart, Shell & AI Suggestions** frame in Onboard Preferences.
- **`Onboard/icons/{terminal,microphone}.svg`**:
  - Monochrome `16x16` SVG icons matching Onboard's built-in theme colorizer.

## 2. Verification Commands
Run from the repository root after any edit:
```bash
PYTHONPATH=. python3 -m py_compile Onboard/*.py
PYTHONPATH=. python3 -m doctest Onboard/TextContext.py Onboard/WordSuggestions.py
```

## 3. Deployment & Updates
- Deploy by syncing the repo (excluding `.git`, `__pycache__`, `*.pyc`) to the install directory on `PYTHONPATH` (e.g. `/usr/local/zApps/onboard` or `/opt/onboard-smart`), never by overwriting distro files in `/usr/lib/python3/dist-packages/Onboard/` unless necessary.
- Restart only the current user's Onboard process:
  ```bash
  pkill -u "$USER" -f /usr/bin/onboard; sleep 0.5; onboard &
  ```
