/**
 * Smart AI Gateway Voice-First Interaction Module (Render Free Browser-Native)
 * Uses browser SpeechRecognition & SpeechSynthesis with English (en-IN) / Hindi (hi-IN)
 * BCP-47 mapping, full state machine (idle/listening/processing/speaking/interrupted/error),
 * Indian voice preference, speech speed config, infinite-restart-loop protection,
 * microphone feedback prevention, and graceful text fallback.
 *
 * Privacy note: Browser SpeechRecognition may use your browser vendor's cloud service;
 * raw audio is never sent to or stored on the Smart AI Gateway backend.
 */
(function (global) {
  const LANG_TO_BCP47 = {
    en: "en-IN",
    hi: "hi-IN",
  };

  const MAX_CONSECUTIVE_ERRORS = 3;
  const MAX_FAST_RESTARTS = 4;
  const FAST_RESTART_WINDOW_MS = 1200;
  const FATAL_STT_ERRORS = new Set([
    "not-allowed",
    "service-not-allowed",
    "audio-capture",
    "network",
  ]);

  const SpeechRecognition =
    global.SpeechRecognition || global.webkitSpeechRecognition || null;

  let recognition = null;
  let isRecording = false;
  let isStarting = false;
  let manualStopRequested = false;
  let ttsEnabled = true;
  let continuousMode = false;
  let selectedVoiceURI = "";
  let speechRate = 1.0;
  try {
    const savedRate = parseFloat(global.localStorage?.getItem("smartai_voice_rate") || "1.0");
    if (!Number.isNaN(savedRate) && savedRate >= 0.5 && savedRate <= 2.0) {
      speechRate = savedRate;
    }
  } catch (_) {}

  // idle | listening | processing | speaking | interrupted | error
  let currentState = "idle";
  let stateListeners = [];
  let consecutiveErrors = 0;
  let consecutiveFastRestarts = 0;
  let lastStartTimestamp = 0;

  function notifyState(nextState, detail = "") {
    currentState = nextState;
    stateListeners.forEach((fn) => {
      try {
        fn(nextState, detail);
      } catch (_) {}
    });
  }

  function cleanTextForSpeech(text) {
    return String(text || "")
      .replace(/```[\s\S]*?```/g, " code block ")
      .replace(/`([^`]+)`/g, "$1")
      .replace(/[*_#>~]+/g, " ")
      .replace(/\[([^\]]+)\]\([^\)]+\)/g, "$1")
      .replace(/\s+/g, " ")
      .trim();
  }

  function rankVoice(voice, prefix) {
    const lang = String(voice.lang || "").toLowerCase();
    const target = (LANG_TO_BCP47[prefix] || "").toLowerCase();
    let score = 0;
    if (lang === target) score += 100;
    else if (lang.startsWith(prefix + "-")) score += 50;
    else if (lang === prefix) score += 40;
    if (voice.localService) score += 10;
    if (voice.default) score += 5;
    return score;
  }

  const VoiceController = {
    isSttSupported() {
      return Boolean(SpeechRecognition);
    },

    isTtsSupported() {
      return Boolean(global.speechSynthesis);
    },

    isRecording() {
      return isRecording;
    },

    isTtsEnabled() {
      return ttsEnabled;
    },

    getState() {
      return currentState;
    },

    setState(state, detail = "") {
      notifyState(state, detail);
    },

    onState(listener) {
      if (typeof listener === "function") {
        stateListeners.push(listener);
      }
    },

    setContinuous(enabled) {
      continuousMode = Boolean(enabled);
      if (continuousMode) {
        consecutiveErrors = 0;
        consecutiveFastRestarts = 0;
      }
    },

    isContinuous() {
      return continuousMode;
    },

    setRate(rate) {
      const parsed = parseFloat(rate);
      if (Number.isNaN(parsed)) return speechRate;
      speechRate = Math.min(2.0, Math.max(0.5, parsed));
      try {
        global.localStorage?.setItem("smartai_voice_rate", String(speechRate));
      } catch (_) {}
      return speechRate;
    },

    getRate() {
      return speechRate;
    },

    setMuted(muted) {
      ttsEnabled = !muted;
      if (!ttsEnabled && global.speechSynthesis) {
        global.speechSynthesis.cancel();
        if (currentState === "speaking") {
          notifyState("idle");
        }
      }
      return ttsEnabled;
    },

    toggleTts() {
      return this.setMuted(ttsEnabled);
    },

    getVoicesForLanguage(langCode = "en") {
      if (!global.speechSynthesis || typeof global.speechSynthesis.getVoices !== "function") {
        return [];
      }
      const prefix = String(langCode || "en").toLowerCase().split("-")[0];
      return global.speechSynthesis
        .getVoices()
        .filter((v) => String(v.lang || "").toLowerCase().startsWith(prefix))
        .sort((a, b) => rankVoice(b, prefix) - rankVoice(a, prefix));
    },

    setSelectedVoice(voiceURI) {
      selectedVoiceURI = voiceURI || "";
    },

    speak(text, langCode = "en", callbacks = {}) {
      if (!ttsEnabled || !global.speechSynthesis || !text) {
        if (callbacks.onEnd) callbacks.onEnd();
        return false;
      }

      // Microphone feedback prevention: ensure recognition is stopped before speaking
      if (isRecording || isStarting) {
        this.stopListening();
      }

      const prefix = String(langCode || "en").toLowerCase().split("-")[0];
      const matchingVoices = this.getVoicesForLanguage(prefix);

      // Do not silently substitute an English voice for Hindi
      if (prefix === "hi" && matchingVoices.length === 0) {
        if (callbacks.onUnavailable) {
          callbacks.onUnavailable("No Hindi browser speech voice is available on this device. Response shown as text.");
        }
        if (callbacks.onEnd) callbacks.onEnd();
        return false;
      }

      try {
        // Prevent overlapping speech playback
        global.speechSynthesis.cancel();
        const clean = cleanTextForSpeech(text);
        if (!clean) {
          if (callbacks.onEnd) callbacks.onEnd();
          return false;
        }
        const utter = new SpeechSynthesisUtterance(clean.slice(0, 1500));
        utter.lang = LANG_TO_BCP47[prefix] || "en-IN";
        utter.rate = speechRate;

        if (selectedVoiceURI) {
          const chosen = matchingVoices.find((v) => v.voiceURI === selectedVoiceURI);
          if (chosen) utter.voice = chosen;
          else if (matchingVoices.length > 0) utter.voice = matchingVoices[0];
        } else if (matchingVoices.length > 0) {
          utter.voice = matchingVoices[0];
        }

        let settled = false;
        const finish = (nextState = "idle") => {
          if (settled) return;
          settled = true;
          if (currentState === "speaking") {
            notifyState(nextState);
          }
          if (callbacks.onEnd) callbacks.onEnd();
        };

        utter.onstart = () => {
          notifyState("speaking");
          if (callbacks.onStart) callbacks.onStart();
        };
        utter.onend = () => finish("idle");
        utter.onerror = () => finish("idle");

        global.speechSynthesis.speak(utter);
        return true;
      } catch (_) {
        if (callbacks.onEnd) callbacks.onEnd();
        return false;
      }
    },

    stopSpeaking(markInterrupted = false) {
      const wasSpeaking = currentState === "speaking";
      if (global.speechSynthesis) {
        global.speechSynthesis.cancel();
      }
      if (wasSpeaking) {
        notifyState(markInterrupted ? "interrupted" : "idle");
      }
    },

    stopAll() {
      manualStopRequested = true;
      continuousMode = false;
      consecutiveErrors = 0;
      consecutiveFastRestarts = 0;
      this.stopListening();
      this.stopSpeaking(false);
      notifyState("idle");
    },

    startListening({ langCode = "en", onResult, onFinal, onStateChange, onError }) {
      if (!SpeechRecognition) {
        continuousMode = false;
        notifyState("error", "SpeechRecognition unsupported");
        if (onError) {
          onError("Voice input is not supported in this browser (requires Chrome/Edge/Safari). Please type your prompt.");
        }
        return false;
      }

      if (isRecording || isStarting) {
        // Prevent starting multiple simultaneous recognition sessions
        if (isRecording && recognition) {
          this.stopListening();
        }
        return false;
      }

      // Interrupt any active TTS playback (barge-in) and prevent mic feedback
      if (currentState === "speaking") {
        this.stopSpeaking(true);
      } else {
        this.stopSpeaking(false);
      }

      manualStopRequested = false;
      isStarting = true;

      try {
        recognition = new SpeechRecognition();
        const prefix = String(langCode || "en").toLowerCase().split("-")[0];
        recognition.lang = LANG_TO_BCP47[prefix] || "en-IN";
        recognition.interimResults = true;
        recognition.continuous = false;
        recognition.maxAlternatives = 1;

        let latestTranscript = "";
        let emittedFinal = false;

        recognition.onstart = () => {
          isStarting = false;
          isRecording = true;
          lastStartTimestamp = Date.now();
          notifyState("listening");
          if (onStateChange) onStateChange(true);
        };

        recognition.onresult = (event) => {
          consecutiveErrors = 0;
          consecutiveFastRestarts = 0;
          let transcript = "";
          for (let i = 0; i < event.results.length; i++) {
            transcript += event.results[i][0].transcript;
          }
          latestTranscript = transcript.trim();
          const isFinal = event.results[event.results.length - 1].isFinal;
          if (onResult) onResult(latestTranscript, isFinal);
          if (isFinal && latestTranscript && !emittedFinal) {
            emittedFinal = true;
            if (onFinal) onFinal(latestTranscript);
          }
        };

        recognition.onerror = (event) => {
          isStarting = false;
          isRecording = false;
          const errCode = String(event?.error || "unknown");

          if (errCode === "aborted" && manualStopRequested) {
            notifyState("idle");
            if (onStateChange) onStateChange(false);
            return;
          }

          consecutiveErrors += 1;
          const isFatal = FATAL_STT_ERRORS.has(errCode) || consecutiveErrors >= MAX_CONSECUTIVE_ERRORS;
          if (isFatal) {
            continuousMode = false;
          }

          notifyState("error", errCode);
          if (onStateChange) onStateChange(false);

          let msg = `Voice input unavailable (${errCode}). Please type your prompt.`;
          if (errCode === "not-allowed" || errCode === "service-not-allowed") {
            msg = "Microphone permission denied. Please allow microphone access in browser settings or type your prompt.";
          } else if (errCode === "audio-capture") {
            msg = "No microphone detected or microphone is in use. Falling back to text input.";
          } else if (errCode === "network") {
            msg = "Browser speech recognition service is unreachable. Falling back to text input.";
          } else if (errCode === "no-speech") {
            msg = isFatal
              ? "No speech detected repeatedly. Voice listening paused — click Mic to resume or type your prompt."
              : "No speech detected. Speak clearly or type your prompt.";
          }

          if (onError) onError(msg, { code: errCode, fatal: isFatal });
        };

        recognition.onend = () => {
          isStarting = false;
          isRecording = false;
          const elapsed = Date.now() - lastStartTimestamp;
          if (elapsed < FAST_RESTART_WINDOW_MS && !emittedFinal && !manualStopRequested) {
            consecutiveFastRestarts += 1;
          } else if (emittedFinal) {
            consecutiveFastRestarts = 0;
          }

          if (consecutiveFastRestarts >= MAX_FAST_RESTARTS) {
            continuousMode = false;
            notifyState("error", "restart-loop-prevented");
            if (onError) {
              onError("Voice recognition stopped to prevent an infinite restart loop. Click Mic to try again or type your prompt.", {
                code: "restart-loop-prevented",
                fatal: true,
              });
            }
          } else if (currentState === "listening") {
            notifyState("idle");
          }
          if (onStateChange) onStateChange(false);
        };

        recognition.start();
        return true;
      } catch (err) {
        isStarting = false;
        isRecording = false;
        continuousMode = false;
        notifyState("error", "start-failed");
        if (onStateChange) onStateChange(false);
        if (onError) onError("Unable to access microphone. Please type your prompt.", { code: "start-failed", fatal: true });
        return false;
      }
    },

    stopListening() {
      manualStopRequested = true;
      isStarting = false;
      if (recognition && isRecording) {
        try {
          recognition.stop();
        } catch (_) {}
      }
      isRecording = false;
    },
  };

  global.SmartAIVoice = VoiceController;
})(window);
