"use client";

import { useEffect, useRef, useState } from "react";
import AppSelect from "../app-select";
import { getApiBaseUrl } from "../api-base-url";
import { getLoggedInUserEmail } from "../login-session";
import DashboardShell from "../dashboard-shell";
import StudyTabs from "../study-tabs";
import { createTranslatorSpeech, translatorLanguages } from "../translator-speech";

const API_BASE_URL = getApiBaseUrl();

const languages = translatorLanguages;

const sampleText = "Democracy means that people choose their representatives through regular elections.";

async function fetchWithTimeout(url, options = {}, timeoutMs = 35000) {
  const controller = new AbortController();
  const timeoutId = window.setTimeout(() => controller.abort(), timeoutMs);

  try {
    return await fetch(url, {
      ...options,
      signal: controller.signal
    });
  } finally {
    window.clearTimeout(timeoutId);
  }
}

export default function AiTranslatorPage() {
  const [sourceLanguage, setSourceLanguage] = useState("English");
  const [targetLanguage, setTargetLanguage] = useState("Hindi");
  const [text, setText] = useState(sampleText);
  const [translatedText, setTranslatedText] = useState("");
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [isSpeaking, setIsSpeaking] = useState(false);
  const speechRef = useRef(null);

  useEffect(() => {
    if ("speechSynthesis" in window && "SpeechSynthesisUtterance" in window) {
      speechRef.current = createTranslatorSpeech({
        synth: window.speechSynthesis,
        createUtterance: (value) => new window.SpeechSynthesisUtterance(value),
        onStatus: setStatus,
        onError: setError,
        onSpeaking: setIsSpeaking,
      });
      window.speechSynthesis.getVoices();
    }
    return () => {
      speechRef.current?.cancel();
      speechRef.current = null;
    };
  }, []);

  useEffect(() => {
    speechRef.current?.cancel();
  }, [translatedText, targetLanguage]);

  async function handleTranslate() {
    const trimmedText = text.trim();
    if (!trimmedText) {
      setError("Please enter text to translate.");
      setStatus("");
      return;
    }

    setLoading(true);
    setError("");
    setStatus("Translating text...");
    setTranslatedText("");

    try {
      const userEmail = await getLoggedInUserEmail();
      const response = await fetchWithTimeout(`${API_BASE_URL}/ai/translate-text`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          text: trimmedText,
          source_language: sourceLanguage,
          target_language: targetLanguage,
          user_email: userEmail
        })
      });
      const data = await response.json().catch(() => ({}));

      if (!response.ok) {
        throw new Error(typeof data.detail === "string" ? data.detail : "Unable to translate text.");
      }

      setTranslatedText(data.translated_text || "");
      setStatus("Translation ready.");
    } catch (translateError) {
      setError(translateError.name === "AbortError" ? "Translation timed out. Please try again." : translateError.message);
      setStatus("");
    } finally {
      setLoading(false);
    }
  }

  async function handleCopy() {
    if (!translatedText) {
      return;
    }

    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(translatedText);
      } else {
        const textArea = document.createElement("textarea");
        textArea.value = translatedText;
        textArea.setAttribute("readonly", "");
        textArea.style.position = "fixed";
        textArea.style.opacity = "0";
        document.body.appendChild(textArea);
        textArea.select();
        const copied = document.execCommand("copy");
        textArea.remove();
        if (!copied) throw new Error("Copy command was rejected.");
      }
      setError("");
      setStatus("Translated text copied.");
    } catch {
      setStatus("");
      setError("Unable to copy automatically. Please select and copy the translated text manually.");
    }
  }

  function handleSpeak() {
    if (!translatedText || !speechRef.current) {
      setError("Text to voice is not supported in this browser.");
      return;
    }
    speechRef.current.start(translatedText, targetLanguage);
  }

  function handleStopSpeech() {
    speechRef.current?.cancel();
    setStatus("Reading stopped.");
  }

  return (
    <DashboardShell>
      <section className="module-page">
        <StudyTabs />
        <div className="module-content-area">
          <article className="module-card translator-card">
            <div className="card-title-row">
              <div>
                <h2>AI Translator</h2>
                <p>Translate study text into another language script.</p>
              </div>
              <span className="status-pill in-progress">AI Tool</span>
            </div>

            <div className="translator-grid">
              <section className="translator-panel">
                <div className="translator-controls">
                  <label>
                    <span>Source</span>
                    <AppSelect
                      value={sourceLanguage}
                      options={languages.map((language) => ({ value: language, label: language }))}
                      onChange={setSourceLanguage}
                      ariaLabel="Select source language"
                      searchable
                    />
                  </label>
                  <label>
                    <span>Target</span>
                    <AppSelect
                      value={targetLanguage}
                      options={languages.map((language) => ({ value: language, label: language }))}
                      onChange={(value) => {
                        speechRef.current?.cancel();
                        setTargetLanguage(value);
                        setTranslatedText("");
                        setStatus("");
                        setError("");
                      }}
                      ariaLabel="Select target language"
                      searchable
                    />
                  </label>
                </div>
                <textarea value={text} onChange={(event) => setText(event.target.value)} placeholder="Paste study text here" />
              </section>

              <section className="translator-panel output">
                <div className="translator-output-head">
                  <strong>Translated Text</strong>
                  <div>
                    <button className="soft-button" type="button" onClick={handleCopy} disabled={!translatedText}>Copy</button>
                    <button className="soft-button" type="button" onClick={handleSpeak} disabled={!translatedText || isSpeaking}>{isSpeaking ? "Speaking..." : "Speak"}</button>
                    <button className="soft-button" type="button" onClick={handleStopSpeech} disabled={!isSpeaking}>Stop</button>
                  </div>
                </div>
                <div className="translator-output" aria-live="polite">
                  {translatedText || "Translation will appear here."}
                </div>
              </section>
            </div>

            {error && <div className="learning-status error" role="alert">{error}</div>}
            {status && <div className="learning-status success" role="status">{status}</div>}

            <div className="quiz-submit-row">
              <button className="primary-button" type="button" onClick={handleTranslate} disabled={loading}>
                {loading ? "Translating..." : "Translate"}
              </button>
            </div>
          </article>

          <div className="note-box">Use AI Translator for study notes, chapter paragraphs, and assignment instructions.</div>
        </div>
      </section>
    </DashboardShell>
  );
}
