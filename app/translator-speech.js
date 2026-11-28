export const translatorLanguages = ["English", "Hindi", "Telugu"];

const speechLanguages = { English: "en-IN", Hindi: "hi-IN", Telugu: "te-IN" };

function findVoice(voices, language) {
  const code = speechLanguages[language];
  if (!code) return null;
  const normalize = (value) => String(value || "").replaceAll("_", "-").toLowerCase();
  return voices.find((voice) => normalize(voice.lang) === normalize(code))
    || voices.find((voice) => normalize(voice.lang).split("-")[0] === code.split("-")[0])
    || null;
}

export function createTranslatorSpeech({ synth, createUtterance, onStatus, onError, onSpeaking, voiceTimeoutMs = 2000 }) {
  let generation = 0;
  let utterance = null; // Keep the current utterance alive while it is speaking.
  let timer = null;
  let voiceListener = null;

  function clearVoiceWait() {
    clearTimeout(timer);
    timer = null;
    if (voiceListener) synth.removeEventListener("voiceschanged", voiceListener);
    voiceListener = null;
  }

  function cancel() {
    generation += 1;
    clearVoiceWait();
    utterance = null;
    synth.cancel();
    onSpeaking(false);
  }

  function start(text, language) {
    cancel();
    const run = generation;
    onError("");
    onSpeaking(true);
    onStatus(`Loading ${language} voice...`);
    // Unicode-safe chunks preserve all characters, including unspaced text.
    const chunks = String(text).match(/[\s\S]{1,160}/gu) || [];

    function fail(message) {
      if (run !== generation) return;
      generation += 1;
      clearVoiceWait();
      utterance = null;
      synth.cancel();
      onSpeaking(false);
      onStatus("");
      onError(message);
    }

    function speak(index, voice) {
      if (run !== generation) return;
      if (index >= chunks.length) {
        utterance = null;
        onSpeaking(false);
        onStatus("Reading completed.");
        return;
      }
      utterance = createUtterance(chunks[index]);
      utterance.lang = speechLanguages[language];
      utterance.voice = voice;
      utterance.rate = 0.92;
      let started = false;
      utterance.onstart = () => {
        if (run !== generation) return;
        clearTimeout(timer);
        timer = null;
        started = true;
        onStatus(`Reading translated text in ${language}...`);
      };
      utterance.onend = () => {
        if (run !== generation) return;
        clearTimeout(timer);
        timer = null;
        if (!started) {
          fail(`The ${language} voice did not start. Please try another browser or enable a ${language} speech voice.`);
          return;
        }
        speak(index + 1, voice);
      };
      utterance.onerror = () => fail(`Unable to play the ${language} voice. Please check your browser's speech support and try again.`);
      try {
        timer = setTimeout(() => fail(`The ${language} voice did not start. Please try again or use another browser.`), 8000);
        synth.resume();
        synth.speak(utterance);
      } catch {
        fail(`Unable to play the ${language} voice in this browser.`);
      }
    }

    function tryVoice() {
      if (run !== generation) return false;
      const voice = findVoice(synth.getVoices(), language);
      if (!voice) return false;
      clearVoiceWait();
      speak(0, voice);
      return true;
    }

    if (!tryVoice()) {
      voiceListener = tryVoice;
      synth.addEventListener("voiceschanged", voiceListener);
      timer = setTimeout(() => {
        if (!tryVoice()) fail(`${language} speech voice is not available in this browser/device. Please enable a ${language} voice or use a browser that supports it.`);
      }, voiceTimeoutMs);
      tryVoice(); // Covers voices becoming available between the first read and listener registration.
    }
  }

  return { start, cancel };
}
