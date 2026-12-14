# -*- coding: utf-8 -*-
"""
Local voice typing manager for Onboard using parecord/arecord + faster-whisper
via a persistent background worker process.
"""

from __future__ import division, print_function, unicode_literals

import json
import logging
import os
import shutil
import signal
import subprocess
import tempfile
import threading

try:
    from gi.repository import GLib
except ImportError:
    GLib = None

_logger = logging.getLogger(__name__)


def list_audio_sources():
    """
    Return a list of PulseAudio/PipeWire source names via `pactl list short sources`.
    """
    if not shutil.which("pactl"):
        return []
    try:
        out = subprocess.check_output(
            ["pactl", "list", "short", "sources"],
            stderr=subprocess.DEVNULL,
            timeout=2.0,
        ).decode("utf-8", errors="replace")
        sources = []
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[1].strip():
                sources.append(parts[1].strip())
        return sources
    except Exception:
        return []


class VoiceTypingManager:
    """
    Manages audio recording and transcription via whisper_worker.py.
    """

    def __init__(self, smart_config):
        self._config = smart_config
        self._lock = threading.Lock()
        self._state = "idle"  # "idle" | "listening" | "transcribing"
        self._rec_proc = None
        self._wav_path = None
        self._worker_proc = None
        self._worker_lock = threading.Lock()

    def get_state(self):
        with self._lock:
            return self._state

    def is_listening(self):
        return self.get_state() == "listening"

    def is_busy(self):
        return self.get_state() != "idle"

    def _emit_state(self, on_state, state):
        if on_state is None:
            return
        if GLib is not None:
            GLib.idle_add(on_state, state)
        else:
            on_state(state)

    def _emit_result(self, on_result, text, error, candidates=None):
        if on_result is None:
            return
        if GLib is not None:
            GLib.idle_add(on_result, text, error, candidates)
        else:
            on_result(text, error, candidates)

    def _ensure_worker(self):
        with self._worker_lock:
            if self._worker_proc is not None and self._worker_proc.poll() is None:
                return self._worker_proc

            py_bin = os.path.expanduser(
                str(self._config.get("whisper_python") or
                    "~/.local/share/whisper-venv/bin/python")
            )
            if not os.path.exists(py_bin):
                raise RuntimeError(
                    "Whisper Python not found at {}".format(py_bin)
                )

            worker_path = os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                "whisper_worker.py",
            )
            self._worker_proc = subprocess.Popen(
                [py_bin, worker_path],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
            return self._worker_proc

    def _build_record_cmd(self, wav_path):
        source = str(self._config.get("voice_source") or "").strip()
        if shutil.which("parecord"):
            cmd = [
                "parecord",
                "--format=s16le",
                "--rate=16000",
                "--channels=1",
                "--file-format=wav",
            ]
            if source:
                cmd.append("--device=" + source)
            cmd.append(wav_path)
            return cmd
        if shutil.which("arecord"):
            cmd = ["arecord", "-f", "S16_LE", "-r", "16000", "-c", "1", "-t", "wav"]
            if source:
                cmd.extend(["-D", source])
            cmd.append(wav_path)
            return cmd
        raise RuntimeError("Neither parecord nor arecord is installed")

    def toggle(self, on_state=None, on_result=None, transform=None):
        """
        Start listening if idle; stop & transcribe if currently listening.
        """
        with self._lock:
            if self._state == "transcribing":
                return False
            if self._state == "idle":
                return self._start_locked(on_state, on_result)
            else:
                return self._stop_and_transcribe_locked(
                    on_state, on_result, transform)

    def _start_locked(self, on_state, on_result):
        run_dir = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
        wav_path = os.path.join(run_dir, "onboard-voice.wav")
        try:
            if os.path.exists(wav_path):
                os.remove(wav_path)
            cmd = self._build_record_cmd(wav_path)
            self._rec_proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as ex:
            _logger.warning("VoiceTyping start failed: %s", ex)
            self._rec_proc = None
            self._state = "idle"
            self._emit_result(on_result, "", str(ex))
            return False

        self._wav_path = wav_path
        self._state = "listening"
        self._emit_state(on_state, "listening")

        # Warm worker in background while user speaks
        threading.Thread(target=self._warm_worker, daemon=True).start()
        return True

    def _warm_worker(self):
        try:
            self._ensure_worker()
        except Exception as ex:
            _logger.debug("Whisper worker warm failed: %s", ex)

    def _stop_and_transcribe_locked(self, on_state, on_result, transform=None):
        proc = self._rec_proc
        wav_path = self._wav_path
        self._rec_proc = None
        self._state = "transcribing"
        self._emit_state(on_state, "transcribing")

        t = threading.Thread(
            target=self._finish_and_transcribe,
            args=(proc, wav_path, on_state, on_result, transform),
            daemon=True,
        )
        t.start()
        return True

    def _finish_and_transcribe(self, proc, wav_path, on_state, on_result,
                               transform=None):
        text = ""
        candidates = None
        error = None
        try:
            if proc is not None and proc.poll() is None:
                proc.send_signal(signal.SIGINT)
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    proc.wait(timeout=1.0)

            if not wav_path or not os.path.exists(wav_path) or os.path.getsize(wav_path) < 128:
                error = "No audio captured"
            else:
                worker = self._ensure_worker()
                req = {
                    "cmd": "transcribe",
                    "wav": wav_path,
                    "model": str(self._config.get("whisper_model") or "medium"),
                    "device": str(self._config.get("whisper_device") or "auto"),
                    "language": str(self._config.get("voice_language") or "en"),
                }
                with self._worker_lock:
                    worker.stdin.write(json.dumps(req) + "\n")
                    worker.stdin.flush()
                    line = worker.stdout.readline()
                if not line:
                    raise RuntimeError("Whisper worker exited unexpectedly")
                resp = json.loads(line)
                if resp.get("ok"):
                    text = (resp.get("text") or "").strip()
                    if text and transform is not None:
                        try:
                            text, candidates = transform(text)
                        except Exception as ex:
                            _logger.debug("Voice transform failed: %s", ex)
                else:
                    error = resp.get("error") or "Transcription failed"
        except Exception as ex:
            _logger.warning("VoiceTyping transcribe failed: %s", ex)
            error = str(ex)
        finally:
            with self._lock:
                self._state = "idle"
            self._emit_state(on_state, "idle")
            self._emit_result(on_result, text, error, candidates)

    def cleanup(self):
        with self._lock:
            if self._rec_proc is not None and self._rec_proc.poll() is None:
                try:
                    self._rec_proc.terminate()
                except Exception:
                    pass
            self._rec_proc = None
        with self._worker_lock:
            if self._worker_proc is not None and self._worker_proc.poll() is None:
                try:
                    self._worker_proc.stdin.write('{"cmd":"quit"}\n')
                    self._worker_proc.stdin.flush()
                    self._worker_proc.wait(timeout=1.0)
                except Exception:
                    try:
                        self._worker_proc.terminate()
                    except Exception:
                        pass
            self._worker_proc = None
