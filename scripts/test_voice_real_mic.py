"""Real microphone & speaker verification script for Smart AI Voice System.

Run manually with:
    .venv\\Scripts\\python.exe scripts\\test_voice_real_mic.py
"""

from __future__ import annotations

import sys

from smart_ai_cli.voice.audio import AudioEngine, check_audio_devices
from smart_ai_cli.voice.stt import FasterWhisperSTT
from smart_ai_cli.voice.tts import TTSManager


def main() -> int:
    print("=== Smart AI Voice Real-Hardware Verification ===")

    mic = check_audio_devices()
    print(f"1. Microphone: available={mic.available}, device={mic.input_device_name}, err={mic.error}")
    if not mic.available:
        return 1

    tts = TTSManager(engine="auto", voice="charvi")
    print("2. Loading Mithi v1 Edge TTS locally...")
    tts_status = tts.initialize()
    print(f"   TTS active_engine={tts_status.active_engine}, mithi_available={tts_status.mithi_available}, err={tts_status.mithi_error}")

    stt = FasterWhisperSTT(model_size="base")
    print("3. Loading faster-whisper (base) locally...")
    stt.initialize()
    print("   faster-whisper loaded successfully.")

    audio = AudioEngine(sample_rate=16000)

    if tts_status.active_engine != "unavailable":
        import numpy as np
        from smart_ai_cli.voice.tts import TTSUnavailableError

        print("4. Testing English & Hindi spoken output through speakers + faster-whisper roundtrip...")
        try:
            res_en = tts.synthesize_or_speak("Smart AI Gateway voice mode is ready.", lang="en")
            if res_en:
                en_audio, en_sr = res_en
                audio.play_audio(en_audio, sample_rate=en_sr)
                en_16k = np.interp(
                    np.linspace(0, len(en_audio) - 1, int(len(en_audio) * 16000 / en_sr)),
                    np.arange(len(en_audio)),
                    en_audio,
                ).astype(np.float32)
                tr_en = stt.transcribe(en_16k, language="en")
                print(f"   EN roundtrip ({tr_en.language}): {tr_en.text}")
        except TTSUnavailableError as exc:
            print(f"   EN TTS skipped: {exc}")

        try:
            res_hi = tts.synthesize_or_speak("नमस्ते! स्मार्ट एआई गेटवे वॉइस मोड तैयार है।", lang="hi")
            if res_hi:
                hi_audio, hi_sr = res_hi
                audio.play_audio(hi_audio, sample_rate=hi_sr)
                hi_16k = np.interp(
                    np.linspace(0, len(hi_audio) - 1, int(len(hi_audio) * 16000 / hi_sr)),
                    np.arange(len(hi_audio)),
                    hi_audio,
                ).astype(np.float32)
                tr_hi = stt.transcribe(hi_16k, language="hi")
                print(f"   HI roundtrip ({tr_hi.language}): {tr_hi.text}")
        except TTSUnavailableError as exc:
            print(f"   HI TTS skipped (expected on OS without Hindi voice): {exc}")
        print("   Speaker playback & roundtrip completed.")

    import sounddevice as sd

    with sd.InputStream(samplerate=16000, channels=1, dtype="float32") as stream:
        frames, overflowed = stream.read(3200)
        print(f"5. Real microphone stream read {len(frames)} frames (overflowed={overflowed}).")

    if "--mic" in sys.argv:
        print("5. Speak into your microphone now (up to 6 seconds)...")
        captured = audio.capture_utterance()
        if captured is not None:
            tr = stt.transcribe(captured, language="auto")
            print(f"   Transcribed ({tr.language}): {tr.text}")
        else:
            print("   No speech detected.")

    print("=== Verification Complete ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
