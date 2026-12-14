# -*- coding: utf-8 -*-
"""
Persistent faster-whisper worker process for Onboard voice typing.
Communicates via newline-delimited JSON on stdin/stdout.
"""

import json
import sys
import traceback
import wave


def _load_wav_float32(wav_path):
    import numpy as np
    with wave.open(wav_path, "rb") as wf:
        frames = wf.readframes(wf.getnframes())
        ch = wf.getnchannels()
    audio = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        audio = audio.reshape(-1, ch).mean(axis=1)
    return audio


def _load_model(model_name, device, compute_type):
    from faster_whisper import WhisperModel

    if device == "auto":
        attempts = [
            ("cuda", compute_type or "float16"),
            ("cpu", "int8"),
        ]
    elif device == "cuda":
        attempts = [("cuda", compute_type or "float16")]
    else:
        attempts = [("cpu", compute_type or "int8")]

    last_err = None
    for dev, ctype in attempts:
        try:
            m = WhisperModel(model_name, device=dev, compute_type=ctype)
            return m, dev, ctype
        except Exception as ex:
            last_err = ex
    raise last_err


def main():
    model = None
    loaded_key = None

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except Exception as ex:
            sys.stdout.write(json.dumps({"ok": False, "error": str(ex)}) + "\n")
            sys.stdout.flush()
            continue

        cmd = req.get("cmd")
        if cmd == "quit":
            break
        elif cmd == "ping":
            sys.stdout.write(json.dumps({"ok": True, "loaded": model is not None}) + "\n")
            sys.stdout.flush()
        elif cmd == "load":
            mname = req.get("model") or "medium"
            dev = req.get("device") or "auto"
            ctype = req.get("compute_type") or ""
            key = (mname, dev, ctype)
            if model is not None and loaded_key == key:
                sys.stdout.write(json.dumps({"ok": True, "cached": True}) + "\n")
                sys.stdout.flush()
                continue
            try:
                model, used_dev, used_ctype = _load_model(mname, dev, ctype)
                loaded_key = key
                sys.stdout.write(json.dumps({
                    "ok": True,
                    "device": used_dev,
                    "compute_type": used_ctype,
                }) + "\n")
            except Exception as ex:
                sys.stdout.write(json.dumps({
                    "ok": False,
                    "error": str(ex),
                    "trace": traceback.format_exc(),
                }) + "\n")
            sys.stdout.flush()
        elif cmd == "transcribe":
            wav = req.get("wav")
            lang = req.get("language") or None
            mname = req.get("model") or "medium"
            dev = req.get("device") or "auto"
            ctype = req.get("compute_type") or ""
            key = (mname, dev, ctype)
            try:
                if model is None or loaded_key != key:
                    model, _, _ = _load_model(mname, dev, ctype)
                    loaded_key = key
                audio = _load_wav_float32(wav)
                segments, _ = model.transcribe(
                    audio,
                    language=lang,
                    vad_filter=True,
                    beam_size=5,
                )
                text = " ".join(s.text.strip() for s in segments if s.text.strip())
                sys.stdout.write(json.dumps({"ok": True, "text": text}) + "\n")
            except Exception as ex:
                sys.stdout.write(json.dumps({
                    "ok": False,
                    "error": str(ex),
                }) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
