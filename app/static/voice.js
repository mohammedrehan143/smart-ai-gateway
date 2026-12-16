/**
 * Smart AI Gateway Voice-First Interaction Module
 * Uses browser SpeechRecognition & SpeechSynthesis with English/Hindi BCP-47 mapping,
 * explicit state indicators (idle/listening/processing/speaking), voice selection,
 * continuous conversation support, and graceful text fallback.
 */
(function (global) {
  const LANG_TO_BCP47 = {
    en: "en-IN",
    hi: "hi-IN",
  };

  const SpeechRecognition = global.SpeechRecognition || global.webkitSpeechRecognition || null;
  let recognition = null;
  let isRecording = false;
  let ttsEnabled = true;
  let continuousMode = false;
  let selectedVoiceURI = "";
  let currentState = "idle"; // idle | listening | processing | speaking
  let stateListeners = [];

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
    },

    isContinuous() {
      return continuousMode;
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
        .filter((v) => String(v.lang || "").toLowerCase().startsWith(prefix));
    },

    setSelectedVoice(voiceURI) {
      selectedVoiceURI = voiceURI || "";
    },

    speak(text, langCode = "en", callbacks = {}) {
      if (!ttsEnabled || !global.speechSynthesis || !text) {
        if (callbacks.onEnd) callbacks.onEnd();
        return false;
      }
      const prefix = String(langCode || "en").toLowerCase().split("-")[0];
      const matchingVoices = this.getVoicesForLanguage(prefix);

      // Do not silently substitute an English voice for Hindi
      if (prefix === "hi" && matchingVoices.length === 0) {
        if (callbacks.onUnavailable) {
          callbacks.onUnavailable("No Hindi browser speech voice is available on this device.");
        }
        if (callbacks.onEnd) callbacks.onEnd();
        return false;
      }

      try {
        global.speechSynthesis.cancel();
        const clean = cleanTextForSpeech(text);
        if (!clean) {
          if (callbacks.onEnd) callbacks.onEnd();
          return false;
        }
        const utter = new SpeechSynthesisUtterance(clean.slice(0, 1500));
        utter.lang = LANG_TO_BCP47[prefix] || "en-IN";
        if (selectedVoiceURI) {
          const chosen = matchingVoices.find((v) => v.voiceURI === selectedVoiceURI);
          if (chosen) utter.voice = chosen;
        } else if (matchingVoices.length > 0) {
          utter.voice = matchingVoices[0];
        }

        utter.onstart = () => {
          notifyState("speaking");
          if (callbacks.onStart) callbacks.onStart();
        };
        utter.onend = () => {
          if (currentState === "speaking") notifyState("idle");
          if (callbacks.onEnd) callbacks.onEnd();
        };
        utter.onerror = () => {
          if (currentState === "speaking") notifyState("idle");
          if (callbacks.onEnd) callbacks.onEnd();
        };
        global.speechSynthesis.speak(utter);
        return true;
      } catch (_) {
        if (callbacks.onEnd) callbacks.onEnd();
        return false;
      }
    },

    stopSpeaking() {
      if (global.speechSynthesis) {
        global.speechSynthesis.cancel();
      }
      if (currentState === "speaking") {
        notifyState("idle");
      }
    },

    stopAll() {
      continuousMode = false;
      this.stopListening();
      this.stopSpeaking();
      notifyState("idle");
    },

    startListening({ langCode = "en", onResult, onFinal, onStateChange, onError }) {
      if (!SpeechRecognition) {
        if (onError) onError("Voice input is not supported in this browser. Please type your prompt.");
        return false;
      }
      if (isRecording && recognition) {
        recognition.stop();
        return false;
      }
      // Interrupt any active TTS playback (barge-in)
      this.stopSpeaking();

      try {
        recognition = new SpeechRecognition();
        const prefix = String(langCode || "en").toLowerCase().split("-")[0];
        recognition.lang = LANG_TO_BCP47[prefix] || "en-IN";
        recognition.interimResults = true;
        recognition.maxAlternatives = 1;

        let latestTranscript = "";
        let emittedFinal = false;

        recognition.onstart = () => {
          isRecording = true;
          notifyState("listening");
          if (onStateChange) onStateChange(true);
        };
        recognition.onresult = (event) => {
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
          isRecording = false;
          notifyState("idle");
          if (onStateChange) onStateChange(false);
          const msg =
            event.error === "not-allowed"
              ? "Microphone permission denied. Falling back to text input."
              : `Voice input unavailable (${event.error}). Please type your prompt.`;
          if (onError) onError(msg);
        };
        recognition.onend = () => {
          isRecording = false;
          if (currentState === "listening") {
            notifyState("idle");
          }
          if (onStateChange) onStateChange(false);
        };
        recognition.start();
        return true;
      } catch (err) {
        isRecording = false;
        notifyState("idle");
        if (onStateChange) onStateChange(false);
        if (onError) onError("Unable to access microphone. Please type your prompt.");
        return false;
      }
    },

    stopListening() {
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
