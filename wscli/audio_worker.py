"""Persistent local audio ML worker (Silero VAD + openWakeWord + faster-whisper).

Runs inside the isolated ``audio-venv`` Python 3.12 environment and speaks
over a Unix domain socket using :mod:`wscli.audio_ipc`.
"""
from __future__ import annotations

import argparse
import os
import signal
import socket
import sys
import threading
import time
import wave
from pathlib import Path

import numpy as np

from . import audio_ipc


class _VadEngine:
    """Stateful Silero VAD + optional openWakeWord scorer."""

    def __init__(self, wake_model: str = "", wake_threshold: float = 0.5):
        from faster_whisper import vad

        self._vad = vad.get_vad_model()
        self._lock = threading.Lock()
        self._wake_threshold = wake_threshold
        self._oww = None
        self._oww_buf = np.zeros(0, dtype=np.int16)
        self.wake_models: list[str] = []
        self.reset()
        if wake_model:
            self._load_wake(wake_model)

    def _load_wake(self, wake_model: str) -> None:
        try:
            import openwakeword
            from openwakeword.model import Model

            path = Path(os.path.expanduser(wake_model))
            if path.exists():
                models = [str(path)]
            elif wake_model in openwakeword.models:
                models = [openwakeword.models[wake_model]["model_path"]]
            else:
                raise FileNotFoundError(f"wake model '{wake_model}' not found")
            self._oww = Model(wakeword_model_paths=models)
            self.wake_models = list(self._oww.models.keys())
        except Exception as exc:
            print(f"audio_worker: wake model '{wake_model}' disabled: {exc}",
                  file=sys.stderr, flush=True)
            self._oww = None
            self.wake_models = []

    def reset(self) -> None:
        with self._lock:
            self._h = np.zeros((1, 1, 128), dtype="float32")
            self._c = np.zeros((1, 1, 128), dtype="float32")
            self._ctx = np.zeros((1, 64), dtype="float32")
            self._oww_buf = np.zeros(0, dtype=np.int16)
            if self._oww is not None:
                try:
                    self._oww.reset()
                except Exception:
                    pass

    def step(self, pcm_bytes: bytes, reset: bool = False) -> tuple[float, str, float]:
        if reset:
            self.reset()
        samples_i16 = np.frombuffer(pcm_bytes, dtype=np.int16)
        if not samples_i16.size:
            return 0.0, "", 0.0
        samples_f32 = samples_i16.astype(np.float32) / 32768.0
        max_prob = 0.0
        wake_name = ""
        wake_score = 0.0

        with self._lock:
            n = (samples_f32.size // 512) * 512
            if n > 0:
                chunks = samples_f32[:n].reshape(-1, 512)
                for idx in range(chunks.shape[0]):
                    frame = chunks[idx:idx + 1]
                    inp = np.concatenate([self._ctx, frame], axis=1)
                    out, self._h, self._c = self._vad.session.run(
                        None, {"input": inp, "h": self._h, "c": self._c},
                    )
                    self._ctx = frame[:, -64:]
                    prob = float(np.asarray(out).reshape(-1)[0])
                    if prob > max_prob:
                        max_prob = prob

            if self._oww is not None:
                self._oww_buf = np.concatenate([self._oww_buf, samples_i16])
                while self._oww_buf.size >= 1280:
                    frame_1280 = self._oww_buf[:1280]
                    self._oww_buf = self._oww_buf[1280:]
                    preds = self._oww.predict(frame_1280)
                    for name, score in (preds or {}).items():
                        val = float(score)
                        if val >= self._wake_threshold and val > wake_score:
                            wake_name = str(name)
                            wake_score = val

        return max_prob, wake_name, wake_score


class _SttEngine:
    """Lazy-loaded faster-whisper engine with automatic CUDA -> CPU fallback."""

    def __init__(self, model_name: str, device: str = "auto"):
        self.model_name = model_name
        self.requested_device = device
        self.active_device = "loading"
        self.error = ""
        self._model = None
        self._lock = threading.Lock()
        self._ready = threading.Event()
        threading.Thread(target=self._load, daemon=True).start()

    def _load(self) -> None:
        import ctranslate2
        from faster_whisper import WhisperModel

        candidates: list[tuple[str, str]] = []
        if self.requested_device in ("auto", "cuda"):
            try:
                if ctranslate2.get_cuda_device_count() > 0:
                    candidates.append(("cuda", "int8"))
            except Exception:
                pass
        candidates.append(("cpu", "int8"))

        for dev, ctype in candidates:
            try:
                kwargs: dict = {"device": dev, "compute_type": ctype}
                if dev == "cpu":
                    kwargs["cpu_threads"] = max(2, min(8, os.cpu_count() or 4))
                model = WhisperModel(self.model_name, **kwargs)
                # Run a tiny dummy inference on CUDA to confirm cuBLAS/cuDNN libraries load.
                if dev == "cuda":
                    silent = np.zeros(8000, dtype=np.float32)
                    list(model.transcribe(silent, language="en", beam_size=1)[0])
                self._model = model
                self.active_device = dev
                self.error = ""
                print(f"audio_worker: loaded faster-whisper '{self.model_name}' on {dev} ({ctype})",
                      flush=True)
                self._ready.set()
                return
            except Exception as exc:
                self.error = f"{dev}: {exc}"
                print(f"audio_worker: failed loading '{self.model_name}' on {dev}: {exc}",
                      file=sys.stderr, flush=True)
        self.active_device = "error"
        self._ready.set()

    def _read_wav_f32(self, wav_path: str) -> np.ndarray | str:
        """Fast stdlib WAV decode for 16kHz mono PCM (bypasses PyAV version quirks)."""
        try:
            with wave.open(wav_path, "rb") as wf:
                if wf.getframerate() == 16000 and wf.getnchannels() == 1 and wf.getsampwidth() == 2:
                    raw = wf.readframes(wf.getnframes())
                    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        except Exception:
            pass
        return wav_path

    def transcribe(self, wav_path: str, prompt: str = "", language: str = "en") -> tuple[bool, str, str]:
        if not self._ready.is_set() and self._model is None:
            return False, "", "model still loading"
        if self._model is None:
            return False, "", self.error or "model unavailable"
        audio_input = self._read_wav_f32(wav_path)
        with self._lock:
            segments, _info = self._model.transcribe(
                audio_input,
                language=language or "en",
                beam_size=2,
                best_of=2,
                vad_filter=False,
                condition_on_previous_text=False,
                initial_prompt=prompt or None,
            )
            text = " ".join(seg.text.strip() for seg in segments if seg.text).strip()
            return True, text, ""


def serve(sock_path: Path, model_name: str, device: str, wake_model: str) -> int:
    sock_path.parent.mkdir(parents=True, exist_ok=True)
    if sock_path.exists():
        try:
            sock_path.unlink()
        except OSError:
            pass

    vad_engine = _VadEngine(wake_model=wake_model)
    stt_engine = _SttEngine(model_name=model_name, device=device)

    stop_event = threading.Event()

    def _handle_signal(_sig, _frame):
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(sock_path))
    server.listen(16)
    server.settimeout(0.5)
    print(f"audio_worker: listening on {sock_path}", flush=True)

    def handle_conn(conn: socket.socket) -> None:
        with conn:
            conn.settimeout(60.0)
            while not stop_event.is_set():
                try:
                    hdr, payload = audio_ipc.recv_msg(conn)
                except (EOFError, OSError, ValueError):
                    break
                cmd = str(hdr.get("cmd") or "")
                try:
                    if cmd == "ping":
                        audio_ipc.send_msg(conn, {
                            "ok": True,
                            "device": stt_engine.active_device,
                            "stt_ready": stt_engine._model is not None,
                            "stt_model": model_name,
                            "vad": True,
                            "wake": bool(vad_engine.wake_models),
                            "wake_models": vad_engine.wake_models,
                        })
                    elif cmd == "vad_chunk":
                        prob, wname, wscore = vad_engine.step(payload, reset=bool(hdr.get("reset")))
                        audio_ipc.send_msg(conn, {
                            "ok": True,
                            "prob": round(prob, 4),
                            "wake": wname,
                            "wake_score": round(wscore, 4),
                        })
                    elif cmd == "reset_vad":
                        vad_engine.reset()
                        audio_ipc.send_msg(conn, {"ok": True})
                    elif cmd == "transcribe_wav":
                        t0 = time.time()
                        ok, text, err = stt_engine.transcribe(
                            str(hdr.get("path") or ""),
                            prompt=str(hdr.get("prompt") or ""),
                            language=str(hdr.get("language") or "en"),
                        )
                        audio_ipc.send_msg(conn, {
                            "ok": ok,
                            "text": text,
                            "error": err,
                            "elapsed_ms": int((time.time() - t0) * 1000),
                        })
                    elif cmd == "shutdown":
                        audio_ipc.send_msg(conn, {"ok": True})
                        stop_event.set()
                        break
                    else:
                        audio_ipc.send_msg(conn, {"ok": False, "error": f"unknown cmd: {cmd}"})
                except Exception as exc:
                    print(f"audio_worker: cmd '{cmd}' failed: {exc}", file=sys.stderr, flush=True)
                    try:
                        audio_ipc.send_msg(conn, {"ok": False, "error": str(exc)})
                    except OSError:
                        break

    try:
        while not stop_event.is_set():
            try:
                conn, _ = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=handle_conn, args=(conn,), daemon=True).start()
    finally:
        try:
            server.close()
        except OSError:
            pass
        try:
            sock_path.unlink()
        except OSError:
            pass
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="Khonshu local audio ML worker")
    p.add_argument("--sock", required=True)
    p.add_argument("--model", default="large-v3-turbo")
    p.add_argument("--device", default="auto")
    p.add_argument("--wake-model", default="")
    args = p.parse_args()
    return serve(Path(args.sock), args.model, args.device, args.wake_model)


if __name__ == "__main__":
    sys.exit(main())
