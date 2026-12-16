"""In-memory microphone capture, VAD, and audio playback for Smart AI Voice Mode.

Privacy & Safety:
- Audio is captured strictly in-memory as float32 numpy arrays; raw audio is never written to disk.
- Microphone capture only runs while an interactive voice session is active.
- Echo gating pauses/mutes capture during assistant TTS playback + cooldown tail to prevent feedback.
"""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, List, Optional


class AudioUnavailableError(RuntimeError):
    """Raised when microphone or audio playback hardware/dependencies are unavailable."""


@dataclass
class AudioDeviceStatus:
    available: bool
    input_device_name: Optional[str] = None
    output_device_name: Optional[str] = None
    sample_rate: int = 16000
    error: Optional[str] = None


def check_audio_devices(input_device: Optional[int | str] = None, sample_rate: int = 16000) -> AudioDeviceStatus:
    """Checks if sounddevice and an input microphone are available without recording."""
    try:
        import sounddevice as sd
    except ImportError as exc:
        return AudioDeviceStatus(
            available=False,
            sample_rate=sample_rate,
            error=f"sounddevice not installed ({exc}). Install with: pip install 'smart-ai-gateway[voice]'",
        )

    try:
        devices = sd.query_devices()
        in_dev = None
        if input_device is not None:
            in_dev = sd.query_devices(input_device, kind="input")
        else:
            try:
                default_in = sd.default.device[0]
            except (TypeError, IndexError):
                default_in = sd.default.device
            if default_in is not None and int(default_in) >= 0:
                in_dev = sd.query_devices(int(default_in), kind="input")
            else:
                for d in devices:
                    if d.get("max_input_channels", 0) > 0:
                        in_dev = d
                        break

        if not in_dev or in_dev.get("max_input_channels", 0) <= 0:
            return AudioDeviceStatus(
                available=False,
                sample_rate=sample_rate,
                error="No microphone input device detected.",
            )

        out_name = None
        try:
            default_out = sd.default.device[1]
            if default_out is not None and int(default_out) >= 0:
                out_dev = sd.query_devices(int(default_out), kind="output")
                out_name = out_dev.get("name")
        except Exception:
            out_name = None

        return AudioDeviceStatus(
            available=True,
            input_device_name=str(in_dev.get("name", "Default Microphone")),
            output_device_name=out_name,
            sample_rate=sample_rate,
        )
    except Exception as exc:
        return AudioDeviceStatus(available=False, sample_rate=sample_rate, error=str(exc))


class VoiceActivityDetector:
    """Adaptive RMS energy VAD with configurable sensitivity (0.0 = least sensitive, 1.0 = most sensitive)."""

    def __init__(self, sensitivity: float = 0.5, sample_rate: int = 16000, frame_ms: int = 30):
        self.sensitivity = max(0.0, min(1.0, float(sensitivity)))
        self.sample_rate = sample_rate
        self.frame_ms = frame_ms
        # Map sensitivity [0..1] to RMS threshold [0.035..0.004]
        self.base_threshold = 0.035 - (self.sensitivity * 0.031)
        self._noise_floor = self.base_threshold * 0.5
        self._calibrated_frames = 0

    @property
    def threshold(self) -> float:
        return max(self.base_threshold, self._noise_floor * (2.6 - self.sensitivity * 0.8))

    def is_speech(self, frame: Any) -> bool:
        import numpy as np

        if frame is None or len(frame) == 0:
            return False
        rms = float(np.sqrt(np.mean(np.square(frame, dtype=np.float32))))
        is_active = rms >= self.threshold
        if not is_active and self._calibrated_frames < 50:
            # Exponential moving average for ambient noise floor during silence
            self._noise_floor = 0.9 * self._noise_floor + 0.1 * rms
            self._calibrated_frames += 1
        return is_active


class AudioEngine:
    """Manages in-memory microphone capture with VAD and interruptible audio playback."""

    def __init__(
        self,
        sample_rate: int = 16000,
        input_device: Optional[int | str] = None,
        vad_sensitivity: float = 0.5,
        silence_duration_sec: float = 1.1,
        max_utterance_sec: float = 30.0,
        min_speech_sec: float = 0.3,
    ):
        self.sample_rate = sample_rate
        self.input_device = input_device
        self.vad_sensitivity = vad_sensitivity
        self.silence_duration_sec = silence_duration_sec
        self.max_utterance_sec = max_utterance_sec
        self.min_speech_sec = min_speech_sec

        self._stop_event = threading.Event()
        self._playback_stop_event = threading.Event()
        self._capture_lock = threading.Lock()
        self._is_speaking_lock = threading.Lock()
        self._is_speaking = False
        self._echo_cooldown_until = 0.0

    @property
    def is_speaking(self) -> bool:
        with self._is_speaking_lock:
            return self._is_speaking

    def stop_all(self) -> None:
        self._stop_event.set()
        self.interrupt_playback()

    def reset_stop(self) -> None:
        self._stop_event.clear()

    def interrupt_playback(self) -> None:
        self._playback_stop_event.set()
        try:
            import sounddevice as sd

            sd.stop()
        except Exception:
            pass

    def capture_utterance(
        self,
        on_partial_audio: Optional[Callable[[Any], None]] = None,
        on_speech_start: Optional[Callable[[], None]] = None,
    ) -> Optional[Any]:
        """Captures one speech utterance from microphone using VAD and silence detection.

        Returns float32 1-D numpy array at `self.sample_rate`, or None if stopped/empty.
        """
        try:
            import numpy as np
            import sounddevice as sd
        except ImportError as exc:
            raise AudioUnavailableError(f"Audio dependencies unavailable: {exc}") from exc

        vad = VoiceActivityDetector(sensitivity=self.vad_sensitivity, sample_rate=self.sample_rate)
        block_size = int(self.sample_rate * 0.03)  # 30ms frames
        audio_q: queue.Queue = queue.Queue(maxsize=256)

        def _callback(indata, frames, time_info, status):
            if self._stop_event.is_set():
                return
            # Echo gate: ignore frames while assistant is speaking or within cooldown tail
            if self.is_speaking or time.monotonic() < self._echo_cooldown_until:
                return
            try:
                audio_q.put_nowait(indata[:, 0].copy())
            except queue.Full:
                pass

        speech_frames: List[Any] = []
        pre_buffer: List[Any] = []
        pre_buffer_max = 10  # ~300ms pre-roll
        speaking_started = False
        silence_frames = 0
        max_silence_frames = max(1, int(self.silence_duration_sec / 0.03))
        max_total_frames = max(1, int(self.max_utterance_sec / 0.03))
        min_speech_frames = max(1, int(self.min_speech_sec / 0.03))
        partial_interval_frames = int(1.5 / 0.03)  # ~1.5s chunked partial callback
        frames_since_partial = 0

        if not self._capture_lock.acquire(blocking=False):
            raise AudioUnavailableError("Microphone capture is already active.")
        try:
            with sd.InputStream(
                samplerate=self.sample_rate,
                channels=1,
                dtype="float32",
                blocksize=block_size,
                device=self.input_device,
                callback=_callback,
            ):
                while not self._stop_event.is_set():
                    try:
                        frame = audio_q.get(timeout=0.1)
                    except queue.Empty:
                        continue

                    if vad.is_speech(frame):
                        if not speaking_started:
                            speaking_started = True
                            speech_frames.extend(pre_buffer)
                            pre_buffer.clear()
                            if on_speech_start:
                                on_speech_start()
                        speech_frames.append(frame)
                        silence_frames = 0
                        frames_since_partial += 1
                        if on_partial_audio and frames_since_partial >= partial_interval_frames:
                            frames_since_partial = 0
                            try:
                                on_partial_audio(np.concatenate(speech_frames))
                            except Exception:
                                pass
                    else:
                        if speaking_started:
                            speech_frames.append(frame)
                            silence_frames += 1
                            if silence_frames >= max_silence_frames:
                                break
                        else:
                            pre_buffer.append(frame)
                            if len(pre_buffer) > pre_buffer_max:
                                pre_buffer.pop(0)

                    if speaking_started and len(speech_frames) >= max_total_frames:
                        break
        except Exception as exc:
            raise AudioUnavailableError(f"Microphone capture failed: {exc}") from exc
        finally:
            self._capture_lock.release()

        if not speaking_started or len(speech_frames) < min_speech_frames:
            return None

        return np.concatenate(speech_frames).astype(np.float32)

    def capture_push_to_talk(
        self,
        release_event: threading.Event,
        on_partial_audio: Optional[Callable[[Any], None]] = None,
    ) -> Optional[Any]:
        """Captures microphone audio until `release_event` or `self._stop_event` is set."""
        try:
            import numpy as np
            import sounddevice as sd
        except ImportError as exc:
            raise AudioUnavailableError(f"Audio dependencies unavailable: {exc}") from exc

        if not self._capture_lock.acquire(blocking=False):
            raise AudioUnavailableError("Microphone capture is already active.")

        block_size = int(self.sample_rate * 0.03)
        audio_q: queue.Queue = queue.Queue(maxsize=256)
        speech_frames: List[Any] = []
        max_total_frames = max(1, int(self.max_utterance_sec / 0.03))
        min_speech_frames = max(1, int(self.min_speech_sec / 0.03))
        partial_interval_frames = int(1.5 / 0.03)
        frames_since_partial = 0

        def _callback(indata, frames, time_info, status):
            if self._stop_event.is_set() or release_event.is_set():
                return
            try:
                audio_q.put_nowait(indata[:, 0].copy())
            except queue.Full:
                pass

        try:
            with sd.InputStream(
                samplerate=self.sample_rate,
                channels=1,
                dtype="float32",
                blocksize=block_size,
                device=self.input_device,
                callback=_callback,
            ):
                while not self._stop_event.is_set() and not release_event.is_set():
                    try:
                        frame = audio_q.get(timeout=0.08)
                    except queue.Empty:
                        continue
                    speech_frames.append(frame)
                    frames_since_partial += 1
                    if on_partial_audio and frames_since_partial >= partial_interval_frames:
                        frames_since_partial = 0
                        try:
                            on_partial_audio(np.concatenate(speech_frames))
                        except Exception:
                            pass
                    if len(speech_frames) >= max_total_frames:
                        break
        except Exception as exc:
            raise AudioUnavailableError(f"Push-to-talk capture failed: {exc}") from exc
        finally:
            self._capture_lock.release()

        if len(speech_frames) < min_speech_frames:
            return None
        return np.concatenate(speech_frames).astype(np.float32)

    def play_audio(
        self,
        audio: Any,
        sample_rate: int = 24000,
        allow_interrupt: bool = True,
    ) -> bool:
        """Plays float32 numpy audio array through default output device.

        Returns True if completed normally, False if interrupted.
        """
        try:
            import numpy as np
            import sounddevice as sd
        except ImportError as exc:
            raise AudioUnavailableError(f"Audio playback unavailable: {exc}") from exc

        if audio is None or len(audio) == 0:
            return True

        samples = np.asarray(audio, dtype=np.float32).flatten()
        self._playback_stop_event.clear()

        with self._is_speaking_lock:
            self._is_speaking = True

        interrupted = False
        try:
            sd.play(samples, samplerate=sample_rate)
            duration = len(samples) / float(sample_rate)
            deadline = time.monotonic() + duration + 0.05
            while time.monotonic() < deadline:
                if self._stop_event.is_set() or (allow_interrupt and self._playback_stop_event.is_set()):
                    sd.stop()
                    interrupted = True
                    break
                time.sleep(0.04)
        finally:
            with self._is_speaking_lock:
                self._is_speaking = False
            # 350ms echo cooldown tail so speaker reverb doesn't trigger mic
            self._echo_cooldown_until = time.monotonic() + 0.35

        return not interrupted
