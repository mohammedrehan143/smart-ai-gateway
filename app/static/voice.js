/**
 * Smart AI Gateway Voice-First Interaction Module
 * Uses browser SpeechRecognition & SpeechSynthesis with language-aware BCP-47 mapping
 * and graceful text fallback when microphone/speech APIs are unavailable.
 */
(function (global) {
  const LANG_TO_BCP47 = {
    en: "en-IN",
    hi: "hi-IN",
    kn: "kn-IN",
  };

  const SpeechRecognition = global.SpeechRecognition || global.webkitSpeechRecognition || null;
  let recognition = null;
  let isRecording = false;
  let ttsEnabled = false;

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

    toggleTts() {
      ttsEnabled = !ttsEnabled;
      if (!ttsEnabled && global.speechSynthesis) {
        global.speechSynthesis.cancel();
      }
      return ttsEnabled;
    },

    speak(text, langCode = "en") {
      if (!ttsEnabled || !global.speechSynthesis || !text) return;
      try {
        global.speechSynthesis.cancel();
        // Strip markdown code blocks for cleaner spoken output
        const clean = String(text).replace(/```[\s\S]*?```/g, " code block ").replace(/[*_`#]/g, "").trim();
        const utter = new SpeechSynthesisUtterance(clean.slice(0, 1200));
        utter.lang = LANG_TO_BCP47[langCode] || "en-IN";
        global.speechSynthesis.speak(utter);
      } catch (_) {}
    },

    stopSpeaking() {
      if (global.speechSynthesis) {
        global.speechSynthesis.cancel();
      }
    },

    startListening({ langCode = "en", onResult, onStateChange, onError }) {
      if (!SpeechRecognition) {
        if (onError) onError("Voice input is not supported in this browser. Please type your prompt.");
        return false;
      }
      if (isRecording && recognition) {
        recognition.stop();
        return false;
      }
      try {
        recognition = new SpeechRecognition();
        recognition.lang = LANG_TO_BCP47[langCode] || "en-IN";
        recognition.interimResults = true;
        recognition.maxAlternatives = 1;

        recognition.onstart = () => {
          isRecording = true;
          if (onStateChange) onStateChange(true);
        };
        recognition.onresult = (event) => {
          let transcript = "";
          for (let i = 0; i < event.results.length; i++) {
            transcript += event.results[i][0].transcript;
          }
          const isFinal = event.results[event.results.length - 1].isFinal;
          if (onResult) onResult(transcript, isFinal);
        };
        recognition.onerror = (event) => {
          isRecording = false;
          if (onStateChange) onStateChange(false);
          const msg =
            event.error === "not-allowed"
              ? "Microphone permission denied. Falling back to text input."
              : `Voice input unavailable (${event.error}). Please type your prompt.`;
          if (onError) onError(msg);
        };
        recognition.onend = () => {
          isRecording = false;
          if (onStateChange) onStateChange(false);
        };
        recognition.start();
        return true;
      } catch (err) {
        isRecording = false;
        if (onStateChange) onStateChange(false);
        if (onError) onError("Unable to access microphone. Please type your prompt.");
        return false;
      }
    },

    stopListening() {
      if (recognition && isRecording) {
        recognition.stop();
      }
      isRecording = false;
    },
  };

  global.SmartAIVoice = VoiceController;
})(window);
