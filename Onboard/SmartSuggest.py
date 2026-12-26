# -*- coding: utf-8 -*-

# Copyright © 2026
#
# This file is part of Onboard.
#
# Onboard is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 3 of the License, or
# (at your option) any later version.

"""
Smart suggestion providers for Onboard:
  1. ShellHistoryProvider: indexes ~/.bash_history, ~/.zsh_history, ~/.bashrc,
     and ~/.zshrc (commands, aliases, functions, and command->subcommand bigrams).
  2. OllamaSuggestProvider: non-blocking, debounced local Ollama next-token
     completion with an in-memory cache.
"""

from __future__ import division, print_function, unicode_literals

import json
import logging
import os
import re
import shlex
import threading
import time
import urllib.error
import urllib.request
from collections import Counter, OrderedDict, defaultdict
from difflib import SequenceMatcher

try:
    from gi.repository import GLib, Gdk
except ImportError:
    GLib = None
    Gdk = None

_logger = logging.getLogger(__name__)

_PREFERRED_OLLAMA_MODELS = (
    "llama3.2:latest",
    "llama3.2:3b",
    "llama3.2:1b",
    "cogito:3b",
    "qwen3:8b",
    "qwen2.5:3b",
    "deepseek-coder:6.7b",
)

_SKIP_MODEL_SUBSTRINGS = ("llava", "nsfw", "embed", "vision")

_ALIAS_RE = re.compile(r"^\s*alias\s+([A-Za-z0-9_.-]+)=")
_FUNC_RE = re.compile(
    r"^\s*(?:function\s+)?([A-Za-z0-9_.-]+)\s*\(\s*\)\s*\{?"
)
_ZSH_HIST_RE = re.compile(r"^:\s*\d+:\d+;(.*)$")


class SmartSuggestConfig:
    """
    Persistent user settings for SmartSuggest stored in
    ~/.config/onboard/smart_suggest.json. Auto-reloads on file mtime change
    so changes made in onboard-settings take effect live.
    """

    DEFAULTS = {
        "ollama_enabled": True,
        "ollama_url": "http://127.0.0.1:11434",
        "ollama_model": "",
        "prioritize_shell_history": True,
        "prioritize_code_completion": True,
        "lsp_enabled": True,
        "suppress_english_in_code": True,
        "global_key_tracking": True,
        "suggestions_file": os.path.join(
            os.path.expanduser("~"), ".local", "share", "onboard",
            "suggestions.json"
        ),
        "voice_typing_enabled": True,
        "whisper_python": "~/.local/share/whisper-venv/bin/python",
        "whisper_model": "medium",
        "whisper_device": "auto",
        "voice_language": "en",
        "voice_source": "",
        "voice_auto_space": True,
        "voice_resolve_commands": True,
        "voice_resolve_with_ollama": True,
        "force_term_mode": False,
        "show_term_button": True,
        "force_on_top": False,
        "show_force_top_button": True,
        "disable_move_button": False,
        "disable_showclick_button": True,
    }

    def __init__(self, config_path=None):
        self._path = config_path or os.path.join(
            os.path.expanduser("~"), ".config", "onboard", "smart_suggest.json"
        )
        self._stamp = None
        self._data = dict(self.DEFAULTS)
        self.reload(force=True)

    def reload(self, force=False):
        try:
            st = os.stat(self._path)
            stamp = (st.st_mtime_ns, st.st_ino)
        except OSError:
            if force or self._stamp is not None:
                self._stamp = None
                self._data = dict(self.DEFAULTS)
            return self._data

        if not force and stamp == self._stamp:
            return self._data

        try:
            with open(self._path, "r", encoding="utf-8", errors="replace") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                merged = dict(self.DEFAULTS)
                for k, v in loaded.items():
                    if k in self.DEFAULTS:
                        merged[k] = v
                self._data = merged
                self._stamp = stamp
        except Exception as ex:
            _logger.debug("SmartSuggestConfig load failed: %s", ex)
        return self._data

    def get(self, key):
        self.reload()
        return self._data.get(key, self.DEFAULTS.get(key))

    def set(self, key, value):
        if key not in self.DEFAULTS:
            return
        self.reload()
        self._data[key] = value
        self.save()

    def save(self):
        parent = os.path.dirname(self._path)
        os.makedirs(parent, exist_ok=True)
        tmp = self._path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._data, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, self._path)
        try:
            st = os.stat(self._path)
            self._stamp = (st.st_mtime_ns, st.st_ino)
        except OSError:
            pass


def _extract_last_command_tokens(context):
    """
    Split the current command segment (after the last ';', '|', '&&', '||')
    into whitespace tokens and return (tokens, trailing_space).
    """
    if not context:
        return [], False

    # Look only at the last line and last pipeline/command segment
    last_line = context.rsplit("\n", 1)[-1]
    segment = re.split(r"(?:&&|\|\||[;|])", last_line)[-1]
    trailing_space = len(segment) > 0 and segment[-1].isspace()
    tokens = segment.strip().split()
    return tokens, trailing_space


class ShellHistoryProvider:
    """
    Indexes local shell history and rc aliases/functions for fast prefix
    and command-bigram suggestions.
    """

    def __init__(self, home_dir=None, refresh_interval=30.0):
        self._home = home_dir or os.path.expanduser("~")
        self._refresh_interval = refresh_interval
        self._last_check = 0.0
        self._mtimes = {}

        self._cmd_counts = Counter()
        self._arg_counts = Counter()
        self._bigrams = defaultdict(Counter)
        self._full_cmds = Counter()
        self._aliases = set()
        self._lock = threading.Lock()

    def _source_files(self):
        return (
            ("zsh_history", os.path.join(self._home, ".zsh_history")),
            ("bash_history", os.path.join(self._home, ".bash_history")),
            ("bashrc", os.path.join(self._home, ".bashrc")),
            ("zshrc", os.path.join(self._home, ".zshrc")),
        )

    def _maybe_refresh(self):
        now = time.monotonic()
        if now - self._last_check < self._refresh_interval:
            return
        self._last_check = now

        changed = False
        new_mtimes = {}
        for _, path in self._source_files():
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                mtime = None
            new_mtimes[path] = mtime
            if self._mtimes.get(path) != mtime:
                changed = True

        if not changed:
            return

        cmd_counts = Counter()
        arg_counts = Counter()
        bigrams = defaultdict(Counter)
        full_cmds = Counter()
        aliases = set()

        for kind, path in self._source_files():
            if new_mtimes.get(path) is None:
                continue
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    if kind in ("bashrc", "zshrc"):
                        self._parse_rc_file(f, aliases, cmd_counts)
                    else:
                        self._parse_history_file(
                            f, cmd_counts, arg_counts, bigrams, full_cmds)
            except OSError as ex:
                _logger.debug("ShellHistoryProvider read failed for %s: %s",
                              path, ex)

        with self._lock:
            self._mtimes = new_mtimes
            self._cmd_counts = cmd_counts
            self._arg_counts = arg_counts
            self._bigrams = bigrams
            self._full_cmds = full_cmds
            self._aliases = aliases

    @staticmethod
    def _parse_rc_file(handle, aliases, cmd_counts):
        for line in handle:
            m = _ALIAS_RE.match(line)
            if m:
                name = m.group(1)
                aliases.add(name)
                cmd_counts[name] += 5
                continue
            m = _FUNC_RE.match(line)
            if m:
                name = m.group(1)
                aliases.add(name)
                cmd_counts[name] += 5

    @staticmethod
    def _parse_history_file(handle, cmd_counts, arg_counts, bigrams,
                            full_cmds=None):
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
            m = _ZSH_HIST_RE.match(line)
            if m:
                line = m.group(1).strip()
            if not line or line.startswith("#"):
                continue

            if full_cmds is not None and 2 <= len(line) <= 80:
                full_cmds[line] += 1

            # Split chained commands cleanly without failing on unbalanced quotes
            for seg in re.split(r"(?:&&|\|\||[;|])", line):
                seg = seg.strip()
                if not seg:
                    continue
                try:
                    parts = shlex.split(seg, comments=False)
                except ValueError:
                    parts = seg.split()
                if not parts:
                    continue

                # Skip leading env assignments (FOO=bar cmd ...)
                idx = 0
                while idx < len(parts) and "=" in parts[idx] and \
                        not parts[idx].startswith("-"):
                    idx += 1
                if idx >= len(parts):
                    continue

                cmd = parts[idx]
                if len(cmd) <= 64 and not any(c.isspace() for c in cmd):
                    cmd_counts[cmd] += 1

                prev = cmd
                for tok in parts[idx + 1:]:
                    if not tok or len(tok) > 80 or any(c.isspace() for c in tok):
                        continue
                    arg_counts[tok] += 1
                    bigrams[prev][tok] += 1
                    prev = tok

    def suggest(self, context, word_prefix="", limit=5):
        """
        Return up to `limit` shell-history/alias suggestions matching
        `word_prefix` in the given `context`.
        """
        self._maybe_refresh()

        tokens, trailing_space = _extract_last_command_tokens(context)
        prefix = word_prefix or ""
        prefix_lower = prefix.lower()

        with self._lock:
            cmd_counts = self._cmd_counts
            arg_counts = self._arg_counts
            bigrams = self._bigrams

            candidates = Counter()

            # Case 1: Start of a command (first token, or typing the first token)
            if not tokens or (len(tokens) == 1 and not trailing_space):
                for cmd, cnt in cmd_counts.items():
                    if not prefix or cmd.startswith(prefix) or \
                       cmd.lower().startswith(prefix_lower):
                        candidates[cmd] += cnt * 2
            else:
                # Case 2: Subsequent argument/subcommand
                prev_tok = tokens[-1] if trailing_space else tokens[-2]
                if prev_tok in bigrams:
                    for nxt, cnt in bigrams[prev_tok].items():
                        if not prefix or nxt.startswith(prefix) or \
                           nxt.lower().startswith(prefix_lower):
                            candidates[nxt] += cnt * 5

                if prefix:
                    for tok, cnt in arg_counts.items():
                        if tok.startswith(prefix) or \
                           tok.lower().startswith(prefix_lower):
                            candidates[tok] += cnt
                    for cmd, cnt in cmd_counts.items():
                        if cmd.startswith(prefix) or \
                           cmd.lower().startswith(prefix_lower):
                            candidates[cmd] += cnt

        if not candidates:
            return []

        # Prefer exact-case prefix matches first, then higher frequency
        ranked = sorted(
            candidates.items(),
            key=lambda kv: (kv[0].startswith(prefix), kv[1]),
            reverse=True,
        )
        return [tok for tok, _ in ranked[:limit]]

    def suggest_full_commands(self, query, limit=4):
        """
        Fuzzy-match a spoken/normalized query against full shell history
        commands, returning top matching commands.
        """
        self._maybe_refresh()
        q = (query or "").strip().lower()
        if not q:
            return []
        q_tokens = set(q.split())

        with self._lock:
            full_cmds = list(self._full_cmds.most_common(1500))

        scored = []
        for cmd, cnt in full_cmds:
            cmd_low = cmd.lower()
            cmd_tokens = set(cmd_low.split())
            overlap = len(q_tokens & cmd_tokens)
            ratio = SequenceMatcher(None, q, cmd_low).ratio()
            if overlap == 0 and ratio < 0.52:
                continue
            score = ratio * 3.0 + overlap * 1.5 + min(cnt, 20) * 0.05
            scored.append((score, cmd))

        scored.sort(key=lambda x: x[0], reverse=True)
        return [cmd for _, cmd in scored[:limit]]


class OllamaSuggestProvider:
    """
    Debounced, non-blocking local Ollama completion provider.
    """

    def __init__(self, base_url=None, model=None, debounce_sec=0.35,
                 timeout_sec=4.0, max_cache=128, config=None):
        self._config = config
        self._override_url = base_url
        self._override_model = model
        self._resolved_model = None
        self._model_checked = False
        self._last_url = None
        self._last_model_cfg = None
        self._unavailable_until = 0.0

        self._debounce_sec = debounce_sec
        self._timeout_sec = timeout_sec
        self._max_cache = max_cache

        self._cache = OrderedDict()
        self._timer = None
        self._lock = threading.Lock()
        self._latest_seq = 0

    def _is_enabled(self):
        env_enabled = os.environ.get("ONBOARD_OLLAMA_ENABLED", "").strip()
        if env_enabled:
            return env_enabled not in ("0", "false", "False", "no")
        if self._config is not None:
            return bool(self._config.get("ollama_enabled"))
        return True

    def _get_base_url(self):
        url = (
            self._override_url
            or os.environ.get("ONBOARD_OLLAMA_URL", "").strip()
            or (self._config.get("ollama_url") if self._config else "")
            or "http://127.0.0.1:11434"
        )
        return str(url).rstrip("/")

    def _get_configured_model(self):
        return (
            self._override_model
            or os.environ.get("ONBOARD_OLLAMA_MODEL", "").strip()
            or (self._config.get("ollama_model") if self._config else "")
            or ""
        ).strip()

    def get_cached(self, context):
        with self._lock:
            if context in self._cache:
                self._cache.move_to_end(context)
                return list(self._cache[context])
        return None

    def request_async(self, context, word_prefix, is_terminal, on_results,
                      filetype=""):
        """
        Schedule a debounced Ollama query for `context`.
        Calls `on_results(context, suggestions)` on the GTK main loop if
        available, or directly from the worker thread otherwise.
        """
        if not self._is_enabled() or not context or len(context.strip()) < 2:
            return

        if time.monotonic() < self._unavailable_until:
            return

        with self._lock:
            self._latest_seq += 1
            seq = self._latest_seq
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(
                self._debounce_sec,
                self._run_query,
                args=(seq, context, word_prefix, is_terminal,
                      filetype, on_results),
            )
            self._timer.daemon = True
            self._timer.start()

    def _resolve_model(self, base_url):
        cfg_model = self._get_configured_model()
        if cfg_model != self._last_model_cfg or base_url != self._last_url:
            self._last_model_cfg = cfg_model
            self._last_url = base_url
            self._model_checked = False
            self._resolved_model = None
            self._unavailable_until = 0.0

        if cfg_model:
            return cfg_model
        if self._model_checked:
            return self._resolved_model

        self._model_checked = True
        try:
            req = urllib.request.Request(
                base_url + "/api/tags",
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=1.0) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            names = [m.get("name", "") for m in data.get("models", [])
                     if m.get("name")]
            for pref in _PREFERRED_OLLAMA_MODELS:
                if pref in names:
                    self._resolved_model = pref
                    return pref
            for name in names:
                low = name.lower()
                if not any(bad in low for bad in _SKIP_MODEL_SUBSTRINGS):
                    self._resolved_model = name
                    return name
        except Exception as ex:
            _logger.debug("Ollama model discovery failed: %s", ex)
            self._unavailable_until = time.monotonic() + 30.0
            self._model_checked = False
        return None

    def _run_query(self, seq, context, word_prefix, is_terminal,
                   filetype, on_results):
        with self._lock:
            if seq != self._latest_seq:
                return

        base_url = self._get_base_url()
        model = self._resolve_model(base_url)
        if not model:
            return

        if filetype:
            kind = "{} code".format(filetype)
        elif is_terminal:
            kind = "Linux shell command/argument"
        else:
            kind = "natural conversational English"
        prompt = (
            "Predict up to 4 single-token next {kind} completions for the "
            "cursor position at the end of the snippet below.\n"
            "Rules: output ONLY a comma-separated list of single words/tokens "
            "(no spaces inside a token, no quotes, no explanation). "
            "If completing a partial word, each suggestion must start with "
            "that exact partial word.\n"
            "Snippet: {snippet!r}\n"
            "Partial word: {prefix!r}\n"
            "Completions:"
        ).format(kind=kind, snippet=context[-160:], prefix=word_prefix)

        payload = json.dumps({
            "model": model,
            "prompt": prompt,
            "stream": False,
            "keep_alive": "5m",
            "options": {
                "num_predict": 24,
                "temperature": 0.2,
                "stop": ["\n"],
            },
        }).encode("utf-8")

        try:
            req = urllib.request.Request(
                base_url + "/api/generate",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=self._timeout_sec) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            raw = data.get("response", "")
        except Exception as ex:
            _logger.debug("Ollama generate failed: %s", ex)
            self._unavailable_until = time.monotonic() + 15.0
            return

        suggestions = self._parse_suggestions(
            raw, word_prefix, prose_only=(not is_terminal and not filetype))
        with self._lock:
            self._cache[context] = list(suggestions)
            self._cache.move_to_end(context)
            while len(self._cache) > self._max_cache:
                self._cache.popitem(last=False)
            if seq != self._latest_seq:
                return

        if suggestions:
            if GLib is not None:
                GLib.idle_add(on_results, context, suggestions)
            else:
                on_results(context, suggestions)

    @staticmethod
    def _parse_suggestions(raw, word_prefix, prose_only=False):
        if not raw:
            return []
        prefix_lower = (word_prefix or "").lower()
        results = []
        seen = set()
        for part in re.split(r"[,\n]+", raw):
            tok = part.strip().strip("`'\"")
            if not tok or any(c.isspace() for c in tok) or len(tok) > 48:
                continue
            if prose_only and not word_prefix:
                if any(ch in tok for ch in ("_", "/", "\\", "$", "=", "--")):
                    continue
            if word_prefix and not tok.lower().startswith(prefix_lower):
                continue
            if tok not in seen:
                seen.add(tok)
                results.append(tok)
            if len(results) >= 4:
                break
        return results


_TERMINAL_WM_CLASSES = (
    "kitty",
    "xterm",
    "xfce4-terminal",
    "gnome-terminal",
    "alacritty",
    "urxvt",
    "rxvt",
    "terminator",
    "tilix",
    "konsole",
    "wezterm",
    "foot",
    "st-256color",
    "st",
)


def get_active_wm_class():
    """
    Return the lowercase WM_CLASS string of the currently active X11 window,
    or '' if unavailable (e.g. headless or non-X11).
    """
    if Gdk is None:
        return ""
    try:
        screen = Gdk.Screen.get_default()
        if screen is None:
            return ""
        win = screen.get_active_window()
        if win is None:
            return ""
        prop = win.property_get(
            Gdk.Atom.intern("WM_CLASS", False),
            Gdk.Atom.intern("STRING", False),
            0, 256, False,
        )
        if prop and len(prop) >= 4 and prop[3]:
            raw = prop[3]
            if isinstance(raw, (bytes, bytearray)):
                return raw.decode("utf-8", errors="replace").replace("\x00", " ").lower().strip()
            return str(raw).replace("\x00", " ").lower().strip()
    except Exception:
        pass
    return ""


def is_terminal_wm_class(wm_class=None):
    if wm_class is None:
        wm_class = get_active_wm_class()
    if not wm_class:
        return None  # unknown (e.g. headless/test)
    parts = wm_class.split()
    for part in parts:
        for term in _TERMINAL_WM_CLASSES:
            if term == part or term in part:
                return True
    return False


class SuggestionStore:
    """
    Persistent user suggestion file (default ~/.local/share/onboard/suggestions.json)
    storing learned word/command frequencies and bigrams separated by mode
    ('prose', 'shell', 'code') so shell/code tokens never pollute chat prose.
    """

    MODES = ("prose", "shell", "code")

    def __init__(self, config=None, path=None, max_words=5000, max_bigrams=2000):
        self._config = config
        self._override_path = path
        self._max_words = max_words
        self._max_bigrams = max_bigrams
        self._modes = {
            m: {"words": Counter(), "bigrams": defaultdict(Counter)}
            for m in self.MODES
        }
        self._dirty = False
        self._last_save = time.monotonic()
        self._loaded_path = None
        self._lock = threading.Lock()
        self._load()

    def _get_path(self):
        if self._override_path:
            return self._override_path
        if self._config is not None:
            p = str(self._config.get("suggestions_file") or "").strip()
            if p:
                return os.path.expanduser(p)
        return os.path.join(
            os.path.expanduser("~"), ".local", "share", "onboard",
            "suggestions.json"
        )

    @classmethod
    def _norm_mode(cls, mode):
        return mode if mode in cls.MODES else "prose"

    @staticmethod
    def _is_clean_prose_token(tok):
        if not tok or len(tok) > 48:
            return False
        if any(ch in tok for ch in ("/", "\\", "$", "=", "{", "}", "|", ";")):
            return False
        return True

    def _load(self):
        path = self._get_path()
        if path == self._loaded_path:
            return
        self._loaded_path = path
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                data = json.load(f)
            if isinstance(data, dict):
                modes = {
                    m: {"words": Counter(), "bigrams": defaultdict(Counter)}
                    for m in self.MODES
                }
                raw_modes = data.get("modes")
                if isinstance(raw_modes, dict):
                    for m in self.MODES:
                        bucket = raw_modes.get(m) or {}
                        modes[m]["words"] = Counter(bucket.get("words") or {})
                        for k, v in (bucket.get("bigrams") or {}).items():
                            if isinstance(v, dict):
                                modes[m]["bigrams"][k] = Counter(v)
                else:
                    # Legacy flat format -> load into prose
                    modes["prose"]["words"] = Counter(data.get("words") or {})
                    for k, v in (data.get("bigrams") or {}).items():
                        if isinstance(v, dict):
                            modes["prose"]["bigrams"][k] = Counter(v)
                with self._lock:
                    self._modes = modes
        except OSError:
            pass
        except Exception as ex:
            _logger.debug("SuggestionStore load failed: %s", ex)

    def record_text(self, text, weight=1, mode="prose"):
        """
        Tokenize `text` and record unigram and bigram frequencies in `mode`.
        """
        if not text:
            return
        self._load()
        m = self._norm_mode(mode)
        tokens = [t for t in text.strip().split() if 1 <= len(t) <= 64]
        if m == "prose":
            tokens = [t for t in tokens if self._is_clean_prose_token(t)]
        if not tokens:
            return

        with self._lock:
            bucket = self._modes[m]
            prev = None
            for tok in tokens:
                bucket["words"][tok] += weight
                if prev is not None:
                    bucket["bigrams"][prev][tok] += weight
                prev = tok
            self._dirty = True

        self.save_if_dirty()

    def record_choice(self, context, choice, mode="prose"):
        """
        Record an accepted suggestion choice in `context` with higher weight.
        """
        if not choice:
            return
        self._load()
        m = self._norm_mode(mode)
        tokens = (context or "").strip().split()
        prev = tokens[-1] if tokens else None
        with self._lock:
            bucket = self._modes[m]
            for tok in choice.strip().split():
                if 1 <= len(tok) <= 64:
                    if m == "prose" and not self._is_clean_prose_token(tok):
                        continue
                    bucket["words"][tok] += 2
                    if prev is not None:
                        bucket["bigrams"][prev][tok] += 2
                    prev = tok
            self._dirty = True
        self.save_if_dirty()

    def suggest(self, context, word_prefix="", limit=5, mode="prose"):
        self._load()
        m = self._norm_mode(mode)
        prefix = word_prefix or ""
        prefix_lower = prefix.lower()
        tokens = (context or "").strip().split()
        trailing_space = bool(context and context[-1].isspace())
        prev_tok = None
        if tokens:
            if trailing_space:
                prev_tok = tokens[-1]
            elif len(tokens) >= 2:
                prev_tok = tokens[-2]

        candidates = Counter()
        with self._lock:
            bucket = self._modes[m]
            words = bucket["words"]
            bigrams = bucket["bigrams"]

            if prev_tok and prev_tok in bigrams:
                for nxt, cnt in bigrams[prev_tok].items():
                    if not prefix or nxt.lower().startswith(prefix_lower):
                        candidates[nxt] += cnt * 5

            if prefix:
                for w, cnt in words.items():
                    if w.lower().startswith(prefix_lower) and w != prefix:
                        candidates[w] += cnt
            elif not candidates:
                for w, cnt in words.most_common(limit * 3):
                    candidates[w] += cnt

        ranked = sorted(
            candidates.items(),
            key=lambda kv: (kv[0].startswith(prefix), kv[1]),
            reverse=True,
        )
        return [tok for tok, _ in ranked[:limit]]

    def save_if_dirty(self, force=False):
        now = time.monotonic()
        if not self._dirty:
            return
        if not force and (now - self._last_save) < 8.0:
            return

        path = self._get_path()
        with self._lock:
            modes_out = {}
            for m in self.MODES:
                bucket = self._modes[m]
                words_dict = dict(bucket["words"].most_common(self._max_words))
                bigrams_items = sorted(
                    bucket["bigrams"].items(),
                    key=lambda kv: sum(kv[1].values()),
                    reverse=True,
                )[:self._max_bigrams]
                bigrams_dict = {
                    k: dict(v.most_common(20)) for k, v in bigrams_items
                }
                modes_out[m] = {
                    "words": words_dict,
                    "bigrams": bigrams_dict,
                }
            self._dirty = False
            self._last_save = now

        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"modes": modes_out}, f, indent=2)
                f.write("\n")
            os.replace(tmp, path)
        except OSError as ex:
            _logger.debug("SuggestionStore save failed: %s", ex)


class LiveContextBridge:
    """
    Reads live state written by ~/.zshrc (onboard-zsh.json) and
    ~/.config/nvim/lua/onboard_bridge.lua (onboard-nvim.json) from tmpfs.
    """

    def __init__(self, runtime_dir=None):
        self._runtime_dir = runtime_dir or (
            os.environ.get("XDG_RUNTIME_DIR")
            or "/run/user/{}".format(os.getuid())
        )
        self._cache = {}  # kind -> (mtime, data)

    def _read_json(self, kind, filename):
        path = os.path.join(self._runtime_dir, filename)
        try:
            st = os.stat(path)
            stamp = (st.st_mtime_ns, st.st_ino)
        except OSError:
            self._cache.pop(kind, None)
            return None

        cached = self._cache.get(kind)
        if cached is not None and cached[0] == stamp:
            return cached[1]

        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                data = json.load(f)
        except Exception:
            return cached[1] if cached is not None else None

        self._cache[kind] = (stamp, data)
        return data

    def get_live_state(self, max_age=300.0, check_wm_class=True):
        """
        Return the newest active live state dict (with 'kind' = 'nvim'|'zsh'),
        or None if neither is active/recent or the focused X11 window is
        known to be a non-terminal GUI app.
        """
        if check_wm_class:
            is_term = is_terminal_wm_class()
            if is_term is False:
                return None

        now = time.time()
        candidates = []

        nvim = self._read_json("nvim", "onboard-nvim.json")
        if isinstance(nvim, dict) and nvim.get("active"):
            ts = float(nvim.get("ts") or 0.0)
            if now - ts <= max_age:
                item = dict(nvim)
                item["kind"] = "nvim"
                candidates.append((ts, item))

        zsh = self._read_json("zsh", "onboard-zsh.json")
        if isinstance(zsh, dict) and zsh.get("active"):
            ts = float(zsh.get("ts") or 0.0)
            if now - ts <= max_age:
                item = dict(zsh)
                item["kind"] = "zsh"
                candidates.append((ts, item))

        if not candidates:
            return None
        candidates.sort(key=lambda x: x[0], reverse=True)
        return candidates[0][1]

    @staticmethod
    def suggest_from_live(live, context, word_prefix, limit=5,
                          lsp_enabled=True):
        """
        Extract immediate suggestions from active zsh (zsh-autosuggestions
        POSTDISPLAY + PWD files) or nvim (pum_words, lsp_words, buf_words).
        """
        if not live:
            return []

        results = []
        seen = set()
        prefix = word_prefix or ""
        prefix_lower = prefix.lower()

        if live.get("kind") == "nvim":
            sources = [live.get("pum_words") or ()]
            if lsp_enabled:
                sources.append(live.get("lsp_words") or ())
            sources.append(live.get("buf_words") or ())
            for src in sources:
                for w in src:
                    if w and (not prefix or w.lower().startswith(prefix_lower)):
                        if w not in seen:
                            seen.add(w)
                            results.append(w)
                            if len(results) >= limit:
                                return results
            return results

        # Zsh live state: 1) zsh-autosuggestions ghost text ($POSTDISPLAY)
        sugg = live.get("suggestion") or ""
        if sugg:
            if sugg[0].isspace():
                stripped = sugg.strip()
                first_tok = stripped.split(None, 1)[0] if stripped else ""
                if first_tok and (not prefix or first_tok.lower().startswith(prefix_lower)):
                    seen.add(first_tok)
                    results.append(first_tok)
                if stripped and stripped != first_tok and len(stripped) <= 48 and not prefix:
                    if stripped not in seen:
                        seen.add(stripped)
                        results.append(stripped)
            else:
                # Ghost text completes the current partial word (and optionally full line)
                rest = sugg.split(None, 1)[0]
                completed = prefix + rest
                if completed and completed not in seen:
                    seen.add(completed)
                    results.append(completed)
                full_line = (prefix + sugg).strip()
                if full_line and full_line != completed and len(full_line) <= 48:
                    if full_line not in seen:
                        seen.add(full_line)
                        results.append(full_line)

        # Zsh live state: 2) files/dirs in current PWD when in argument position
        pwd = live.get("pwd") or ""
        tokens, trailing_space = _extract_last_command_tokens(context)
        in_arg_pos = (len(tokens) >= 1 and trailing_space) or len(tokens) >= 2
        if pwd and in_arg_pos and len(results) < limit:
            try:
                if "/" in prefix:
                    dir_part, base_part = prefix.rsplit("/", 1)
                    search_dir = os.path.expanduser(dir_part) if dir_part else "/"
                    if not os.path.isabs(search_dir):
                        search_dir = os.path.join(pwd, search_dir)
                    base_lower = base_part.lower()
                    head = dir_part + "/"
                else:
                    search_dir = pwd
                    base_part = prefix
                    base_lower = prefix_lower
                    head = ""

                if os.path.isdir(search_dir):
                    entries = sorted(os.listdir(search_dir))
                    for name in entries:
                        if name.startswith(".") and not base_part.startswith("."):
                            continue
                        if not base_part or name.lower().startswith(base_lower):
                            cand = head + name
                            if cand not in seen:
                                seen.add(cand)
                                results.append(cand)
                                if len(results) >= limit:
                                    break
            except OSError:
                pass

        return results[:limit]


class PhraseSuggestProvider:
    """
    Debounced, non-blocking full-command and sentence continuation provider.
    Returns (display_label, insertion_text) pairs so clicking a phrase chip
    appends the exact remaining text after `context`.
    """

    def __init__(self, ollama, shell, debounce_sec=0.45, timeout_sec=3.5,
                 max_cache=128):
        self._ollama = ollama
        self._shell = shell
        self._debounce_sec = debounce_sec
        self._timeout_sec = timeout_sec
        self._max_cache = max_cache
        self._cache = OrderedDict()
        self._timer = None
        self._lock = threading.Lock()
        self._latest_seq = 0

    @staticmethod
    def _suffix_for_context(context, full_phrase):
        ctx = context or ""
        phrase = (full_phrase or "").strip()
        if not phrase:
            return None
        # Exact prefix match
        if ctx and phrase.lower().startswith(ctx.lower()):
            rem = phrase[len(ctx):]
            return (phrase, rem) if rem else None
        # Partial last word overlap
        last_line = ctx.rsplit("\n", 1)[-1]
        if last_line and not last_line[-1].isspace():
            last_tok = last_line.split()[-1]
            if phrase.lower().startswith(last_tok.lower()):
                rem = phrase[len(last_tok):]
                return (phrase, rem) if rem else None
        # Continuation after space
        if ctx and ctx[-1].isspace():
            return (phrase, phrase)
        return (phrase, " " + phrase)

    def get_cached(self, key):
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                return list(self._cache[key])
        return None

    def request_async(self, context, is_terminal, filetype, on_results):
        if not self._ollama._is_enabled():
            return
        min_len = 3 if is_terminal else 6
        if not context or len(context.strip()) < min_len:
            return
        if time.monotonic() < self._ollama._unavailable_until:
            return

        cache_key = (is_terminal, filetype, context[-120:])
        with self._lock:
            self._latest_seq += 1
            seq = self._latest_seq
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(
                self._debounce_sec,
                self._run_query,
                args=(seq, cache_key, context, is_terminal,
                      filetype, on_results),
            )
            self._timer.daemon = True
            self._timer.start()

    def _run_query(self, seq, cache_key, context, is_terminal,
                   filetype, on_results):
        with self._lock:
            if seq != self._latest_seq:
                return

        base_url = self._ollama._get_base_url()
        model = self._ollama._resolve_model(base_url)
        if not model:
            return

        if filetype:
            style = "{} code".format(filetype)
        elif is_terminal:
            style = "Linux shell command"
        else:
            style = "natural conversational English sentence"

        prompt = (
            "Complete the {style} below with up to 2 short, natural "
            "continuations (3 to 7 words each).\n"
            "Rules: output ONLY the continuation text that comes AFTER the "
            "snippet, one option per line, no quotes, no numbering, no "
            "explanation.\n"
            "Snippet: {snippet!r}\n"
            "Continuations:"
        ).format(style=style, snippet=context[-160:])

        payload = json.dumps({
            "model": model,
            "prompt": prompt,
            "stream": False,
            "keep_alive": "5m",
            "options": {"num_predict": 32, "temperature": 0.25},
        }).encode("utf-8")

        try:
            req = urllib.request.Request(
                base_url + "/api/generate",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=self._timeout_sec) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            raw = data.get("response", "")
        except Exception as ex:
            _logger.debug("Ollama phrase failed: %s", ex)
            return

        phrases = []
        seen = set()
        for line in raw.splitlines():
            p = line.strip().strip("`'\"")
            if not p or len(p) > 72 or len(p.split()) < 2:
                continue
            if not is_terminal and not filetype:
                if any(ch in p for ch in ("```", "${", "--", "::")):
                    continue
            pair = self._suffix_for_context(context, p)
            if pair and pair[0] not in seen:
                seen.add(pair[0])
                phrases.append(pair)
            if len(phrases) >= 2:
                break

        with self._lock:
            self._cache[cache_key] = list(phrases)
            self._cache.move_to_end(cache_key)
            while len(self._cache) > self._max_cache:
                self._cache.popitem(last=False)
            if seq != self._latest_seq:
                return

        if phrases:
            if GLib is not None:
                GLib.idle_add(on_results, context, phrases)
            else:
                on_results(context, phrases)


_EMAIL_DOMAINS = (
    "gmail.com",
    "outlook.com",
    "yahoo.com",
    "icloud.com",
    "proton.me",
    "hotmail.com",
    "comcast.net",
    "live.com",
    "protonmail.com",
    "aol.com",
    "me.com",
    "att.net",
    "verizon.net",
)
_EMAIL_CTX_RE = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]*)$")


def suggest_email_domains(context, extra_domains=(), limit=5):
    """
    If `context` ends with an email username@<partial-domain>, return matching
    domain/TLD completions aligned with WPLocalEngine.get_last_context_fragment().
    """
    m = _EMAIL_CTX_RE.search(context or "")
    if not m:
        return []

    domain_prefix = m.group(1) or ""
    dp_low = domain_prefix.lower()
    pool = []
    seen = set()
    for d in tuple(extra_domains) + _EMAIL_DOMAINS:
        dl = (d or "").strip().lower()
        if dl and "." in dl and dl not in seen:
            seen.add(dl)
            pool.append(dl)

    matches = [d for d in pool if d.startswith(dp_low)]
    if "." in domain_prefix:
        # WPLocalEngine.get_last_context_fragment returns only the fragment after '.'
        dot_idx = domain_prefix.rfind(".")
        out = []
        seen_out = set()
        for d in matches:
            part = d[dot_idx + 1:]
            if part and part not in seen_out:
                seen_out.add(part)
                out.append(part)
        return out[:limit]

    return matches[:limit]


class SmartSuggestManager:
    """
    Combines live Zsh/Neovim bridge, shell-history/rc suggestions, persistent
    mode-separated SuggestionStore, PhraseSuggestProvider, and async Ollama
    suggestions for Onboard's WordSuggestions.
    """

    def __init__(self, config=None):
        self.config = config or SmartSuggestConfig()
        self.store = SuggestionStore(config=self.config)
        self.live = LiveContextBridge()
        self.shell = ShellHistoryProvider()
        self.ollama = OllamaSuggestProvider(config=self.config)
        self.phrases = PhraseSuggestProvider(self.ollama, self.shell)

    def record_text(self, text, mode="prose"):
        self.store.record_text(text, mode=mode)

    def record_choice(self, context, choice, mode="prose"):
        self.store.record_choice(context, choice, mode=mode)

    def flush(self):
        self.store.save_if_dirty(force=True)

    def _get_learned_email_domains(self):
        """
        Return email domains previously seen in SuggestionStore (e.g. from
        user@domain.tld or accepted domain choices), sorted by frequency.
        """
        self.store._load()
        domain_counts = Counter()
        with self.store._lock:
            for m in self.store.MODES:
                for tok, cnt in self.store._modes[m]["words"].items():
                    if "@" in tok and not tok.startswith("@"):
                        dom = tok.rsplit("@", 1)[-1].lower()
                        if "." in dom and not any(c.isspace() for c in dom):
                            domain_counts[dom] += cnt * 2
                    elif "." in tok and not tok.startswith(".") and \
                            not tok.endswith(".") and "/" not in tok:
                        tld = tok.rsplit(".", 1)[-1].lower()
                        if tld in ("com", "net", "org", "edu", "gov", "io",
                                   "me", "co", "uk", "ca", "de", "app", "dev"):
                            domain_counts[tok.lower()] += cnt
        return [d for d, _ in domain_counts.most_common(30)]

    def resolve_voice_command(self, text, pwd="", use_ollama=True):
        """
        Resolve a raw voice transcript (e.g. 'system CTL start SSH') into
        (best_command, candidate_list) using deterministic CLI normalization,
        shell history fuzzy matching, and optional local Ollama refinement.
        """
        return VoiceCommandResolver.resolve(
            text=text,
            shell=self.shell,
            ollama=self.ollama if use_ollama else None,
            pwd=pwd,
        )

    def get_suggestions(self, context, word_prefix, is_terminal,
                        allow_ollama=True, on_ollama_results=None, limit=5):
        """
        Return (suggestions, suppress_english) where `suppress_english` is
        True when terminal/code matches should take priority over generic
        English dictionary predictions.
        """
        results = []
        seen = set()

        email_suggs = suggest_email_domains(
            context,
            extra_domains=self._get_learned_email_domains(),
            limit=limit,
        )
        if email_suggs:
            return email_suggs, True

        prio_shell = bool(self.config.get("prioritize_shell_history"))
        prio_code = bool(self.config.get("prioritize_code_completion"))
        lsp_enabled = bool(self.config.get("lsp_enabled"))
        suppress_cfg = bool(self.config.get("suppress_english_in_code"))
        force_term = bool(self.config.get("force_term_mode"))

        live_state = self.live.get_live_state(check_wm_class=not force_term)
        is_nvim = bool(live_state and live_state.get("kind") == "nvim")
        is_zsh = bool(live_state and live_state.get("kind") == "zsh")
        filetype = live_state.get("filetype", "") if is_nvim else ""

        if is_nvim:
            mode = "code"
        elif is_terminal or is_zsh or force_term:
            mode = "shell"
        else:
            mode = "prose"

        if live_state and (
            (is_nvim and prio_code) or ((is_zsh or force_term) and prio_shell)
        ):
            for s in self.live.suggest_from_live(
                    live_state, context, word_prefix,
                    limit=limit, lsp_enabled=lsp_enabled):
                if s not in seen:
                    seen.add(s)
                    results.append(s)

        if mode == "shell" and prio_shell:
            for s in self.shell.suggest(context, word_prefix, limit=limit):
                if s not in seen:
                    seen.add(s)
                    results.append(s)

        # Persistent mode-separated SuggestionStore
        for s in self.store.suggest(
                context, word_prefix, limit=limit, mode=mode):
            if s not in seen:
                seen.add(s)
                results.append(s)

        if allow_ollama:
            cached = self.ollama.get_cached(context)
            if cached is not None:
                for s in cached:
                    if s not in seen:
                        seen.add(s)
                        results.append(s)
            elif on_ollama_results is not None:
                self.ollama.request_async(
                    context, word_prefix, (mode == "shell"),
                    on_ollama_results, filetype=filetype)

        suppress_english = bool(
            suppress_cfg and results and mode in ("code", "shell")
        )
        return results[:limit], suppress_english

    def get_phrases(self, context, is_terminal, allow_ollama=True,
                    on_phrase_results=None, limit=2):
        """
        Return immediate [(display_label, insertion_text), ...] phrase chips
        and schedule async Ollama phrase/sentence completion if uncached.
        """
        if not self.config.get("show_phrase_bar") or not context:
            return []

        force_term = bool(self.config.get("force_term_mode"))
        live_state = self.live.get_live_state(check_wm_class=not force_term)
        is_nvim = bool(live_state and live_state.get("kind") == "nvim")
        is_zsh = bool(live_state and live_state.get("kind") == "zsh")
        filetype = live_state.get("filetype", "") if is_nvim else ""
        term_mode = bool(is_terminal or is_zsh or force_term)

        phrases = []
        seen = set()

        if term_mode and not is_nvim:
            if is_zsh:
                sugg = (live_state.get("suggestion") or "").strip()
                if sugg and " " in sugg and len(sugg) <= 72:
                    pair = self.phrases._suffix_for_context(
                        context, (context.split()[-1] if context and not context[-1].isspace() else "") + live_state.get("suggestion", ""))
                    if pair and pair[0] not in seen:
                        seen.add(pair[0])
                        phrases.append(pair)
            if len(context.strip()) >= 3:
                for cmd in self.shell.suggest_full_commands(context, limit=limit):
                    pair = self.phrases._suffix_for_context(context, cmd)
                    if pair and pair[0] not in seen and " " in pair[0]:
                        seen.add(pair[0])
                        phrases.append(pair)
                        if len(phrases) >= limit:
                            return phrases[:limit]

        if allow_ollama and len(phrases) < limit:
            cache_key = (term_mode, filetype, context[-120:])
            cached = self.phrases.get_cached(cache_key)
            if cached is not None:
                for pair in cached:
                    if pair[0] not in seen:
                        seen.add(pair[0])
                        phrases.append(pair)
            elif on_phrase_results is not None:
                self.phrases.request_async(
                    context, term_mode, filetype, on_phrase_results)

        return phrases[:limit]


_SPOKEN_CLI_RULES = (
    (re.compile(r"\b(?:pseudo|sue\s+do|su\s+do)\b", re.I), "sudo"),
    (re.compile(r"\bsystem\s*c\s*t\s*l\b", re.I), "systemctl"),
    (re.compile(r"\bjournal\s*c\s*t\s*l\b", re.I), "journalctl"),
    (re.compile(r"\bkube\s*c\s*t\s*l\b", re.I), "kubectl"),
    (re.compile(r"\bdocker\s+compose\b", re.I), "docker compose"),
    (re.compile(r"\b(?:get|kid)\s+(status|diff|commit|push|pull|checkout|branch|log|add|clone)\b", re.I), r"git \1"),
    (re.compile(r"\b(?:see\s+d|c\s+d)\b", re.I), "cd"),
    (re.compile(r"\b(?:l\s+s|el\s+es)\b", re.I), "ls"),
    (re.compile(r"\b(?:r\s+m|are\s+em)\b", re.I), "rm"),
    (re.compile(r"\b(?:m\s+k\s*dir|make\s+dir)\b", re.I), "mkdir"),
    (re.compile(r"\b(?:s\s+s\s+h)\b", re.I), "ssh"),
    (re.compile(r"\b(?:n\s*vim|neo\s*vim)\b", re.I), "nvim"),
    (re.compile(r"\bpipe\b", re.I), "|"),
    (re.compile(r"\bdash\s+dash\s+([A-Za-z0-9_-]+)", re.I), r"--\1"),
    (re.compile(r"\bdash\s+([A-Za-z0-9])\b", re.I), r"-\1"),
)


class VoiceCommandResolver:
    """
    Resolves spoken voice transcripts into Linux shell commands using:
      1. Deterministic spoken-CLI normalization
      2. ShellHistoryProvider fuzzy full-command matching
      3. Optional local Ollama refinement
    """

    @staticmethod
    def normalize_spoken_cli(text):
        s = (text or "").strip()
        if s.endswith(".") and not s.endswith(".."):
            s = s[:-1].strip()
        for pat, repl in _SPOKEN_CLI_RULES:
            s = pat.sub(repl, s)
        # Collapse extra spaces
        s = " ".join(s.split())
        # Lowercase leading word if it looks like capitalized English for a CLI cmd
        parts = s.split()
        if parts:
            low0 = parts[0].lower()
            if low0 in (
                "sudo", "systemctl", "journalctl", "kubectl", "docker", "git",
                "cd", "ls", "rm", "mkdir", "cp", "mv", "ssh", "scp", "rsync",
                "grep", "rg", "find", "cat", "less", "head", "tail", "chmod",
                "chown", "ps", "top", "htop", "kill", "pkill", "apt", "dpkg",
                "python3", "pip", "nvim", "vim", "curl", "wget", "ping",
                "nmap", "nft", "ip", "ss", "journalctl", "mount", "umount",
            ):
                parts[0] = low0
            # Common service names spoken in uppercase (SSH -> ssh)
            if len(parts) >= 2 and parts[0] in ("systemctl", "service", "sudo"):
                parts = [p.lower() if p.isupper() and len(p) <= 6 else p
                         for p in parts]
            s = " ".join(parts)
        return s

    @classmethod
    def resolve(cls, text, shell=None, ollama=None, pwd="", limit=4):
        normalized = cls.normalize_spoken_cli(text)
        if not normalized:
            return "", []

        candidates = []
        seen = set()

        def add_cand(c):
            c = (c or "").strip()
            if c and "\n" not in c and len(c) <= 120 and c not in seen:
                seen.add(c)
                candidates.append(c)

        history_matches = []
        if shell is not None:
            history_matches = shell.suggest_full_commands(
                normalized, limit=limit)
            for h in history_matches:
                add_cand(h)

        # If Ollama is available and enabled, ask it to resolve into exact commands
        if ollama is not None and ollama._is_enabled():
            base_url = ollama._get_base_url()
            model = ollama._resolve_model(base_url)
            if model:
                hist_hint = ", ".join(repr(h) for h in history_matches[:4]) or "none"
                prompt = (
                    "Convert this spoken Linux terminal dictation into up to 3 "
                    "exact shell commands, most likely first.\n"
                    "Rules: output ONLY the shell commands, one per line, "
                    "no numbering, no backticks, no explanation.\n"
                    "Spoken: {spoken!r}\n"
                    "Normalized: {norm!r}\n"
                    "PWD: {pwd!r}\n"
                    "Recent matching history: {hist}\n"
                    "Commands:"
                ).format(
                    spoken=text,
                    norm=normalized,
                    pwd=pwd or "",
                    hist=hist_hint,
                )
                payload = json.dumps({
                    "model": model,
                    "prompt": prompt,
                    "stream": False,
                    "keep_alive": "5m",
                    "options": {"num_predict": 48, "temperature": 0.1},
                }).encode("utf-8")
                try:
                    req = urllib.request.Request(
                        base_url + "/api/generate",
                        data=payload,
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=3.0) as resp:
                        data = json.loads(
                            resp.read().decode("utf-8", errors="replace"))
                    raw = data.get("response", "")
                    ollama_cmds = []
                    for line in raw.splitlines():
                        cmd = line.strip().strip("`")
                        if cmd and not cmd.startswith("#") and len(cmd) <= 120:
                            ollama_cmds.append(cmd)
                    # Put Ollama's top pick first if history didn't have an exact match
                    if ollama_cmds:
                        merged = []
                        for c in ollama_cmds + candidates:
                            if c not in merged:
                                merged.append(c)
                        candidates = merged[:limit]
                except Exception as ex:
                    _logger.debug("Ollama voice command resolve failed: %s", ex)

        add_cand(normalized)

        # Pick best command: exact/strong history match or Ollama top pick, else normalized
        best = candidates[0] if candidates else normalized
        if history_matches and SequenceMatcher(
            None, normalized.lower(), history_matches[0].lower()
        ).ratio() >= 0.78:
            best = history_matches[0]

        return best, candidates[:limit]
