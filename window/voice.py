"""Voice input / output for the Windows CUA client (near full-duplex).

Pipeline
--------
* **Capture**: sounddevice InputStream (16 kHz mono) -> Silero VAD
  (sherpa-onnx) -> endpointed utterance -> SenseVoice ASR (sherpa-onnx,
  offline, zh/en/ja/ko/yue).
* **TTS**: edge-tts neural voice (online; falls back to Windows SAPI offline),
  synthesised sentence-by-sentence and played via sounddevice.
* **Barge-in**: while the assistant is speaking the microphone stays open.
  When the user starts talking over the playback (energy-gated so that
  speaker echo does not trigger it), playback stops immediately and the
  recognised text is delivered as a new utterance; the app routes it through
  its steering mechanism, so the running task yields to the new instruction.

The audio device / voice / models directory can be overridden in config.json:

    "voice_models_dir": "C:/path/to/voice_models",
    "voice_tts_voice": "zh-CN-XiaoxiaoNeural",
    "voice_tts_prefer": "edge",          // "edge" (online) | "sapi" (offline)
    "voice_input_device": null,          // sounddevice device index or name
    "voice_output_device": null,
    "voice_barge_in": true,
    "voice_echo_factor": 0.5,            // barge-in threshold vs playback RMS
    "voice_ack": true,                   // say "好的" when a voice task arrives
    "voice_asr_language": "zh"           // zh (default) | en | ja | ko | yue | auto
"""
from __future__ import annotations

import asyncio
import base64
import io
import os
import queue
import re
import subprocess
import tempfile
import threading
import time
import uuid

import numpy as np

SAMPLE_RATE = 16000
VAD_BLOCK = 512  # 32 ms @ 16 kHz (Silero VAD v5 window)

_STATE_LABELS = {
    "loading": "加载语音模型…",
    "listening": "聆听中…",
    "hearing": "听到你说话…",
    "recognizing": "识别中…",
    "speaking": "播报中…",
    "idle": "",
}


# ---------------------------------------------------------------------------
# model discovery
# ---------------------------------------------------------------------------
def find_models_dir(base_dir: str | None = None, cfg: dict | None = None) -> str:
    """Return a directory that contains vad/silero_vad.onnx + sense-voice/*."""
    cands: list[str] = []
    if isinstance(cfg, dict):
        v = cfg.get("voice_models_dir")
        if v:
            cands.append(str(v))
    env = os.environ.get("CUA_VOICE_MODELS")
    if env:
        cands.append(env)
    if base_dir:
        cands.append(os.path.join(base_dir, "voice_models"))
    cands.append(os.path.join(os.getcwd(), "voice_models"))
    for c in cands:
        if os.path.isfile(os.path.join(c, "vad", "silero_vad.onnx")) and os.path.isfile(
            os.path.join(c, "sense-voice", "model.int8.onnx")
        ):
            return c
    raise FileNotFoundError(
        "未找到语音模型目录（需要 voice_models/vad/silero_vad.onnx 与 "
        "voice_models/sense-voice/model.int8.onnx）；可放到程序同级的 voice_models/，"
        "或在 config.json 里设置 voice_models_dir"
    )


# ---------------------------------------------------------------------------
# text helpers
# ---------------------------------------------------------------------------
_RE_ASR_TAG = re.compile(r"<\|[^|>]*\|>")


def clean_asr_text(text: str) -> str:
    """Drop SenseVoice metadata tags like <|zh|><|NEUTRAL|> and extra spaces."""
    t = _RE_ASR_TAG.sub(" ", text or "")
    t = re.sub(r"\s+", " ", t).strip()
    return t


def clean_for_tts(text: str) -> str:
    """Turn an agent answer into speakable plain text (drop code/markdown)."""
    t = text or ""
    t = re.sub(r"```.*?```", " ", t, flags=re.S)          # fenced code blocks
    t = re.sub(r"`([^`]*)`", r"\1", t)                    # inline code
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", t)           # images
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)        # links
    t = re.sub(r"https?://\S+", " 链接 ", t)              # bare URLs
    t = re.sub(r"^\s{0,3}#{1,6}\s*", "", t, flags=re.M)   # headings
    t = re.sub(r"[*_>|]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def _resample_linear(wav: np.ndarray, sr: int, target_sr: int) -> np.ndarray:
    """Cheap linear resampling (used to fit SAPI's 22.05 kHz into the 24 kHz output stream)."""
    if sr == target_sr or wav.size == 0:
        return wav.astype(np.float32, copy=False)
    n = max(1, int(round(wav.size * target_sr / sr)))
    x = np.linspace(0.0, wav.size - 1, n, dtype=np.float64)
    return np.interp(x, np.arange(wav.size), wav).astype(np.float32)


def split_sentences(text: str, max_len: int = 90) -> list[str]:
    """Split speakable text into TTS-sized chunks (sentence-ish)."""
    text = text.strip()
    if not text:
        return []
    parts = re.split(r"(?<=[。！？!?；;\n])", text)
    out: list[str] = []
    for p in parts:
        p = p.strip()
        if not p:
            continue
        while len(p) > max_len:
            cut = p.rfind("，", 0, max_len)
            if cut < max_len // 3:
                cut = p.rfind("、", 0, max_len)
            if cut < max_len // 3:
                cut = max_len
            out.append(p[: cut + 1].strip())
            p = p[cut + 1 :].strip()
        if p:
            out.append(p)
    return out


# ---------------------------------------------------------------------------
# TTS synthesis (edge-tts primary, Windows SAPI fallback)
# ---------------------------------------------------------------------------
class TtsSynth:
    def __init__(self, voice: str = "zh-CN-XiaoxiaoNeural", prefer: str = "edge"):
        self.voice = voice or "zh-CN-XiaoxiaoNeural"
        self.prefer = (prefer or "edge").lower()
        self._cache: dict[str, tuple[np.ndarray, int] | None] = {}
        self._cache_order: list[str] = []

    def synth(self, text: str):
        """Return (float32 mono waveform, sample_rate) or None on failure."""
        text = (text or "").strip()
        if not text:
            return None
        if text in self._cache:
            return self._cache[text]
        result = None
        order = ["edge", "sapi"] if self.prefer != "sapi" else ["sapi", "edge"]
        for engine in order:
            try:
                result = self._synth_edge(text) if engine == "edge" else self._synth_sapi(text)
            except Exception:  # noqa: BLE001
                result = None
            if result is not None:
                break
        self._remember(text, result)
        return result

    def _remember(self, key: str, val):
        self._cache[key] = val
        self._cache_order.append(key)
        while len(self._cache_order) > 64:
            old = self._cache_order.pop(0)
            self._cache.pop(old, None)

    @staticmethod
    def _decode(data: bytes):
        import soundfile as sf

        wav, sr = sf.read(io.BytesIO(data), dtype="float32", always_2d=False)
        wav = np.asarray(wav, dtype=np.float32)
        if wav.ndim > 1:
            wav = wav.mean(axis=1)
        return wav, int(sr)

    def _synth_edge(self, text: str):
        import edge_tts

        async def _collect() -> bytes:
            comm = edge_tts.Communicate(text, self.voice)
            buf = bytearray()
            async for ch in comm.stream():
                if ch.get("type") == "audio" and ch.get("data"):
                    buf += ch["data"]
            return bytes(buf)

        mp3 = asyncio.run(_collect())
        if not mp3:
            return None
        return self._decode(mp3)

    def _synth_sapi(self, text: str):
        tmp = os.path.join(
            tempfile.gettempdir(), f"cua_tts_{os.getpid()}_{uuid.uuid4().hex[:8]}.wav"
        )
        b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
        ps = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            "$t = [System.Text.Encoding]::UTF8.GetString("
            f"[System.Convert]::FromBase64String('{b64}')); "
            f"$s.SetOutputToWaveFile('{tmp}'); $s.Speak($t); $s.Dispose()"
        )
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
                timeout=90, capture_output=True,
            )
            if not os.path.isfile(tmp) or os.path.getsize(tmp) < 100:
                return None
            wav, sr = self._decode(open(tmp, "rb").read())
            return wav, sr
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# VoiceIO: mic capture + VAD + ASR + TTS playback + barge-in
# ---------------------------------------------------------------------------
class VoiceIO:
    def __init__(
        self,
        models_dir: str,
        on_utterance=None,
        on_state=None,
        on_log=None,
        *,
        tts_voice: str = "zh-CN-XiaoxiaoNeural",
        tts_prefer: str = "edge",
        barge_in: bool = True,
        echo_factor: float = 0.5,
        echo_floor: float = 0.02,
        input_device=None,
        output_device=None,
        num_threads: int = 2,
        asr_language: str = "zh",
    ):
        self.models_dir = models_dir
        self.asr_language = (asr_language or "zh").strip()
        self.on_utterance = on_utterance or (lambda text: None)
        self.on_state = on_state or (lambda state, detail="": None)
        self.on_log = on_log or (lambda msg: None)
        self.barge_in = bool(barge_in)
        self.echo_factor = float(echo_factor)
        self.echo_floor = float(echo_floor)
        self.input_device = input_device
        self.output_device = output_device
        self.num_threads = int(num_threads or 2)
        self.tts = TtsSynth(tts_voice, tts_prefer)

        self._closed = False
        self._started = False
        self._sd = None
        self._vad = None
        self._asr = None
        self._stream = None

        self._blocks: "queue.Queue[np.ndarray]" = queue.Queue(maxsize=800)
        self._utter_q: "queue.Queue[np.ndarray]" = queue.Queue()
        self._tts_q: "queue.Queue[tuple[int, str]]" = queue.Queue()
        self._tts_gen = 0
        self._speaking = False
        self._play_rms = 0.0
        self._in_speech = False
        self._mic_rms = 0.0
        self._threads: list[threading.Thread] = []
        self._state = "idle"

    # ---- lifecycle -----------------------------------------------------
    def start(self):
        if self._started:
            return
        self._started = True
        self._closed = False
        for fn, name in (
            (self._init_loop, "voice-init"),
            (self._asr_loop, "voice-asr"),
            (self._tts_loop, "voice-tts"),
        ):
            th = threading.Thread(target=fn, name=name, daemon=True)
            th.start()
            self._threads.append(th)

    def stop(self):
        self._closed = True
        self.stop_speaking()
        try:
            self._utter_q.put(None)  # type: ignore[arg-type]
        except Exception:  # noqa: BLE001
            pass
        try:
            self._tts_q.put(None)  # type: ignore[arg-type]
        except Exception:  # noqa: BLE001
            pass
        try:
            if self._stream is not None:
                self._stream.stop()
                self._stream.close()
        except Exception:  # noqa: BLE001
            pass

    # ---- TTS API -------------------------------------------------------
    def speak(self, text: str):
        text = clean_for_tts(text)
        if not text or self._closed:
            return
        if len(text) > 900:
            text = text[:900].rstrip() + "。内容较长，其余部分请看屏幕。"
        self._tts_q.put((self._tts_gen, text))

    def stop_speaking(self):
        """Request an immediate stop: drop queued speech and bump the generation
        so the TTS thread abandons whatever it is playing (within ~50 ms).
        Safe to call from any thread -- it never touches PortAudio directly."""
        self._tts_gen += 1
        try:
            while True:
                self._tts_q.get_nowait()
        except queue.Empty:
            pass
        self._speaking = False
        self._play_rms = 0.0

    @property
    def speaking(self) -> bool:
        return self._speaking or not self._tts_q.empty()

    # ---- internals -----------------------------------------------------
    def _emit_state(self, state: str, detail: str = ""):
        self._state = state
        try:
            self.on_state(state, detail)
        except Exception:  # noqa: BLE001
            pass

    def _log(self, msg: str):
        try:
            self.on_log(msg)
        except Exception:  # noqa: BLE001
            pass

    def _init_loop(self):
        try:
            import sounddevice as sd
            import sherpa_onnx

            self._sd = sd
            self._emit_state("loading")
            vad_path = os.path.join(self.models_dir, "vad", "silero_vad.onnx")
            asr_model = os.path.join(self.models_dir, "sense-voice", "model.int8.onnx")
            asr_tokens = os.path.join(self.models_dir, "sense-voice", "tokens.txt")

            cfg = sherpa_onnx.VadModelConfig()
            cfg.silero_vad.model = vad_path
            cfg.silero_vad.threshold = 0.5
            cfg.silero_vad.min_silence_duration = 0.6
            cfg.silero_vad.min_speech_duration = 0.3
            cfg.silero_vad.max_speech_duration = 25.0
            cfg.sample_rate = SAMPLE_RATE
            cfg.num_threads = self.num_threads
            cfg.provider = "cpu"
            self._vad = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=30)

            self._asr = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=asr_model,
                tokens=asr_tokens,
                num_threads=self.num_threads,
                use_itn=True,
                language=self.asr_language,
            )

            def _cb(indata, frames, time_info, status):  # noqa: ANN001
                if status:
                    pass
                try:
                    self._blocks.put_nowait(indata[:, 0].copy())
                except queue.Full:
                    pass

            kwargs = dict(
                samplerate=SAMPLE_RATE,
                channels=1,
                dtype="float32",
                blocksize=VAD_BLOCK,
                callback=_cb,
            )
            if self.input_device not in (None, ""):
                kwargs["device"] = self.input_device
            self._stream = sd.InputStream(**kwargs)
            self._stream.start()

            th = threading.Thread(target=self._capture_loop, name="voice-capture", daemon=True)
            th.start()
            self._threads.append(th)
            self._emit_state("listening")
            self._log("语音输入已就绪（16 kHz，Silero VAD + SenseVoice）")
        except Exception as e:  # noqa: BLE001
            self._emit_state("error", f"{type(e).__name__}: {e}")
            self._log(f"语音初始化失败：{type(e).__name__}: {e}")

    def _capture_loop(self):
        while not self._closed:
            try:
                block = self._blocks.get(timeout=0.2)
            except queue.Empty:
                continue
            if block is None:
                break
            try:
                self._process_block(block)
            except Exception as e:  # noqa: BLE001
                self._log(f"音频处理异常：{e}")
                time.sleep(0.05)

    def _process_block(self, block: np.ndarray):
        rms = float(np.sqrt(np.mean(np.square(block), dtype=np.float64) + 1e-12))
        self._mic_rms = rms
        speaking = self._speaking
        if speaking:
            if not self.barge_in:
                return  # half-duplex: ignore the mic while speaking
            if not self._in_speech:
                # Echo guard: only start feeding the VAD once the mic is clearly
                # louder than the playback (or above the absolute floor).
                thr = max(self.echo_floor, self._play_rms * self.echo_factor)
                if rms < thr:
                    return

        self._vad.accept_waveform(block.astype(np.float32))

        if self._vad.is_speech_detected():
            if not self._in_speech:
                self._in_speech = True
                if self._speaking:
                    self._log("检测到说话，已打断播报")
                    self.stop_speaking()
                    self._emit_state("hearing", "听到你说话（已打断播报）")
                else:
                    self._emit_state("hearing")
        elif self._in_speech:
            self._in_speech = False
            if self._state == "hearing":
                self._emit_state("listening")

        while not self._vad.empty():
            seg = self._vad.front          # sherpa-onnx: front = segment, pop() removes it
            samples = np.asarray(seg.samples, dtype=np.float32)
            self._vad.pop()
            if samples.size >= int(0.25 * SAMPLE_RATE):
                self._utter_q.put(samples)

    def _asr_loop(self):
        while True:
            samples = self._utter_q.get()
            if samples is None or self._closed:
                return
            if self._asr is None:
                continue
            try:
                self._emit_state("recognizing")
                s = self._asr.create_stream()
                s.accept_waveform(SAMPLE_RATE, samples)
                self._asr.decode_stream(s)
                text = clean_asr_text(getattr(s.result, "text", "") or "")
                if text:
                    self.stop_speaking()
                    self._log(f"识别：{text}")
                    self.on_utterance(text)
                elif not self._in_speech:
                    self._emit_state("listening")
            except Exception as e:  # noqa: BLE001
                self._log(f"识别失败：{type(e).__name__}: {e}")
                self._emit_state("listening")

    def _tts_loop(self):
        """Own ONE output stream, touched only by this thread.

        NOTE: we deliberately do NOT use sounddevice's global play()/stop()
        helpers.  They share a module-global `_last_callback`; calling them
        from several threads (TTS thread plays, capture/ASR/UI threads stop)
        races -- `sd.stop()` can close a stream that another thread just
        started while PortAudio is inside its CFFI callback, which crashed
        the process with an access violation in _cffi_backend.  Here
        stop_speaking() only bumps a generation counter; this thread notices
        it between 50 ms blocks and stops writing (plus a short silence flush).
        """
        out = None
        out_sr = 24000
        try:
            import sounddevice as sd
        except Exception as e:  # noqa: BLE001
            self._log(f"无法导入 sounddevice：{type(e).__name__}: {e}")
            return
        try:
            while True:
                item = self._tts_q.get()
                if item is None:
                    return
                gen, text = item
                self._speaking = True
                if out is None:
                    try:
                        kw = dict(samplerate=out_sr, channels=1, dtype="float32")
                        if self.output_device not in (None, ""):
                            kw["device"] = self.output_device
                        out = sd.OutputStream(**kw)
                        out.start()
                    except Exception as e:  # noqa: BLE001
                        out = None
                        self._log(f"打开播放设备失败：{type(e).__name__}: {e}")
                try:
                    for chunk in split_sentences(text):
                        if self._closed or gen != self._tts_gen:
                            break
                        res = self.tts.synth(chunk)
                        if gen != self._tts_gen or self._closed:
                            break
                        if not res:
                            continue
                        wav, sr = res
                        if wav.size == 0 or out is None:
                            continue
                        if sr != out_sr:
                            wav = _resample_linear(wav, sr, out_sr)
                        self._play_rms = float(
                            np.sqrt(np.mean(np.square(wav), dtype=np.float64) + 1e-12)
                        )
                        self._emit_state("speaking")
                        step = 1200  # 50 ms @ 24 kHz
                        n = wav.size
                        pos = 0
                        while pos < n:
                            if self._closed or gen != self._tts_gen:
                                break
                            blk = wav[pos : pos + step]
                            if blk.size < step:
                                blk = np.concatenate(
                                    [blk, np.zeros(step - blk.size, dtype=np.float32)]
                                )
                            out.write(blk.reshape(-1, 1))
                            pos += step
                        if self._closed or gen != self._tts_gen:
                            # interrupted: flush the hardware buffer with brief silence
                            try:
                                silence = np.zeros((step, 1), dtype=np.float32)
                                out.write(silence)
                                out.write(silence)
                            except Exception:  # noqa: BLE001
                                pass
                            break
                except Exception as e:  # noqa: BLE001
                    self._log(f"播报失败：{type(e).__name__}: {e}")
                    try:
                        if out is not None:
                            out.stop()
                            out.close()
                    except Exception:  # noqa: BLE001
                        pass
                    out = None
                finally:
                    if gen == self._tts_gen:
                        self._speaking = False
                        self._play_rms = 0.0
                        if not self._closed and not self._in_speech:
                            self._emit_state("listening")
        finally:
            try:
                if out is not None:
                    out.stop()
                    out.close()
            except Exception:  # noqa: BLE001
                pass
