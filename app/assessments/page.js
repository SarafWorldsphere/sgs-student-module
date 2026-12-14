"use client";

import { studentFetch } from "../student-fetch";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { getApiBaseUrl } from "../api-base-url";
import { getLoggedInUserEmail } from "../login-session";
import { practiceRequest, PracticeAttemptHistory, PracticeTabs, restorePracticeAnswers, SavedPracticeList, SavedTestItem } from "../saved-practice";
import AppSelect from "../app-select";
import DashboardShell from "../dashboard-shell";
import StudyTabs from "../study-tabs";
import StudentAnalysisView from "./student-analysis-view";

const API_BASE_URL = getApiBaseUrl();
const MOCK_TEST_DURATION_SECONDS = 15 * 60;

async function fetchWithTimeout(url, options = {}, timeoutMs = 60000) {
  const controller = new AbortController();
  const timeoutId = window.setTimeout(() => controller.abort(), timeoutMs);

  try {
    return await studentFetch(url, { ...options, signal: controller.signal });
  } finally {
    window.clearTimeout(timeoutId);
  }
}

function formatMockTimer(totalSeconds) {
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return `${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}`;
}

function MockTestView() {
  const [testId, setTestId] = useState(null);
  const [practiceView, setPracticeView] = useState("generate");
  const showSaved = practiceView === "saved";
  const showHistory = practiceView === "history";
  const [libraryStatus, setLibraryStatus] = useState("");
  const [libraryBusy, setLibraryBusy] = useState(false);
  const [libraryError, setLibraryError] = useState("");
  const [studentEmail, setStudentEmail] = useState("");
  const [subjects, setSubjects] = useState([]);
  const [subjectId, setSubjectId] = useState("");
  const [mockTestChapters, setMockTestChapters] = useState([]);
  const [chapterId, setChapterId] = useState("");
  const [chapterTitle, setChapterTitle] = useState("Select Chapter");
  const [questions, setQuestions] = useState([]);
  const [answers, setAnswers] = useState({});
  const [reviewed, setReviewed] = useState([]);
  const [currentQuestion, setCurrentQuestion] = useState(0);
  const [timeLeft, setTimeLeft] = useState(MOCK_TEST_DURATION_SECONDS);
  const [phase, setPhase] = useState("setup");
  const [loading, setLoading] = useState(false);
  const [loadingChapters, setLoadingChapters] = useState(true);
  const [error, setError] = useState("");
  const [showSubmitConfirmation, setShowSubmitConfirmation] = useState(false);
  const [autoSubmitted, setAutoSubmitted] = useState(false);
  const [attemptToken, setAttemptToken] = useState("");
  const [savedResult, setSavedResult] = useState(null);
  const [savingResult, setSavingResult] = useState(false);
  const [saveError, setSaveError] = useState("");
  const submitting = useRef(false);

  const selectedChapter = useMemo(
    () => mockTestChapters.find((chapter) => String(chapter.chapter_id) === String(chapterId)) || null,
    [chapterId, mockTestChapters]
  );
  const answeredCount = Object.keys(answers).length;
  const score = Number(savedResult?.score ?? 0);
  const activeQuestion = questions[currentQuestion];

  useEffect(() => {
    let cancelled = false;

    async function loadMockTestSubjects() {
      setLoadingChapters(true);
      setError("");

      try {
        const email = await getLoggedInUserEmail();
        if (!email) throw new Error("Logged-in student email is unavailable.");
        const studentResponse = await studentFetch(`${API_BASE_URL}/students/current?${new URLSearchParams({ email }).toString()}`);
        const studentData = await studentResponse.json().catch(() => ({}));
        if (!studentResponse.ok) throw new Error(typeof studentData.detail === "string" ? studentData.detail : "Unable to load student class.");
        const response = await studentFetch(`${API_BASE_URL}/subjects?${new URLSearchParams({ class_id: String(studentData.student?.class_id), email }).toString()}`);
        const data = await response.json().catch(() => ({}));

        if (!response.ok) {
          throw new Error(typeof data.detail === "string" ? data.detail : "Unable to load mock-test subjects.");
        }

        const availableSubjects = Array.isArray(data.subjects) ? data.subjects : [];
        if (!cancelled) {
          setStudentEmail(email);
          setSubjects(availableSubjects);
          setSubjectId(availableSubjects[0] ? String(availableSubjects[0].subject_id) : "");
          if (availableSubjects.length === 0) setError("No subjects are assigned to this class.");
        }
      } catch (loadError) {
        if (!cancelled) {
          setError(loadError.message || "Unable to load mock-test chapters.");
        }
      } finally {
        if (!cancelled) {
          setLoadingChapters(false);
        }
      }
    }

    loadMockTestSubjects();
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    let cancelled = false;
    async function loadMockTestChapters() {
      setMockTestChapters([]);
      setChapterId("");
      setChapterTitle("Select Chapter");
      setQuestions([]);
      setPhase("setup");
      if (!studentEmail || !subjectId) return;
      setLoadingChapters(true);
      setError("");
      try {
        const params = new URLSearchParams({ email: studentEmail, subject_id: subjectId });
        const response = await studentFetch(`${API_BASE_URL}/quiz-chapters?${params.toString()}`);
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Unable to load mock-test chapters.");
        const availableChapters = Array.isArray(data.chapters) ? data.chapters : [];
        if (!cancelled) {
          setMockTestChapters(availableChapters);
          const firstChapter = availableChapters[0];
          setChapterId(firstChapter ? String(firstChapter.chapter_id) : "");
          setChapterTitle(firstChapter?.content_title || "Select Chapter");
          if (availableChapters.length === 0) setError("No linked chapters are available for this subject.");
        }
      } catch (loadError) {
        if (!cancelled) setError(loadError.message || "Unable to load mock-test chapters.");
      } finally {
        if (!cancelled) setLoadingChapters(false);
      }
    }
    loadMockTestChapters();
    return () => { cancelled = true; };
  }, [studentEmail, subjectId]);

  const submitMockTest = useCallback(async (automatic = false) => {
    if (submitting.current || !attemptToken) return;
    submitting.current = true;
    setSavingResult(true);
    setSaveError("");
    setShowSubmitConfirmation(false);
    if (automatic) setAutoSubmitted(true);
    try {
      const response = await fetchWithTimeout(`${API_BASE_URL}/mock-test-results`, {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          attempt_token: attemptToken,
          answers: questions.map((_, index) => answers[index] ?? null)
        })
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok || !data.result) {
        throw new Error(typeof data.detail === "string" ? data.detail : "Unable to save Mock Test result.");
      }
      setSavedResult(data.result);
      if (data.quiz) setQuestions(data.quiz);
      setPhase("results");
    } catch (submitError) {
      setSaveError(submitError.message || "Unable to save Mock Test result.");
    } finally {
      submitting.current = false;
      setSavingResult(false);
    }
  }, [answers, attemptToken, questions]);

  useEffect(() => {
    if (phase !== "testing" || savingResult || saveError || libraryBusy) return undefined;

    if (timeLeft <= 0) {
      void submitMockTest(true);
      return undefined;
    }

    const timerId = window.setTimeout(() => setTimeLeft((current) => Math.max(0, current - 1)), 1000);
    return () => window.clearTimeout(timerId);
  }, [phase, timeLeft, savingResult, saveError, libraryBusy, submitMockTest]);

  async function generateMockTest() {
    if (!selectedChapter) {
      setError("Select a chapter before generating the mock test.");
      return;
    }

    setLoading(true);
    setError("");
    setQuestions([]);
    setAnswers({});
    setReviewed([]);
    setCurrentQuestion(0);
    setTimeLeft(MOCK_TEST_DURATION_SECONDS);
    setPhase("setup");
    setAutoSubmitted(false);
    setAttemptToken("");
    setSavedResult(null);
    setSaveError("");

    try {
      const response = await fetchWithTimeout(`${API_BASE_URL}/ai/generate-mock-test`, {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ chapter_id: Number(chapterId) })
      });
      const data = await response.json().catch(() => ({}));

      if (!response.ok) {
        throw new Error(typeof data.detail === "string" ? data.detail : "Unable to generate mock test.");
      }

      const generatedQuestions = Array.isArray(data.quiz) ? data.quiz : [];
      if (generatedQuestions.length !== 5 || !data.attempt_token) {
        throw new Error("AI must return exactly 5 valid questions. Please generate again.");
      }

      setQuestions(generatedQuestions);
      setTestId(data.test_id);
      setLibraryStatus("");
      setChapterTitle(data.chapter_title || selectedChapter.content_title);
      setTimeLeft(Number(data.duration_minutes || 15) * 60);
      setPhase("preview");
    } catch (generationError) {
      setError(
        generationError.name === "AbortError"
          ? "AI question generation timed out. Please try again."
          : generationError.message
      );
    } finally {
      setLoading(false);
    }
  }

  async function saveMock() {
    setLibraryBusy(true);
    setLibraryError("");
    setLibraryStatus("");
    try {
      await practiceRequest(`/saved-practice/mock/${testId}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          answers: questions.map((_, index) => answers[index] ?? null),
          remaining_seconds: phase === "results" ? null : timeLeft
        })
      });
      setLibraryStatus("Mock test saved.");
      if (phase === "testing") {
        setPhase("setup");
        setPracticeView("saved");
      }
    } catch (failure) {
      setLibraryError(failure.message);
    } finally {
      setLibraryBusy(false);
    }
  }

  async function openMock(id, start) {
    setLibraryBusy(true);
    setLibraryError("");
    setLibraryStatus("");
    try {
      const data = await practiceRequest(`/saved-practice/mock/${id}`);
      setTestId(data.test_id);
      setQuestions(data.quiz);
      setChapterTitle(data.chapter_title);
      setAttemptToken(data.attempt_token);
      setTimeLeft(data.saved_progress?.remaining_seconds ?? data.duration_minutes * 60);
      const restoredAnswers = restorePracticeAnswers(data.saved_progress);
      setAnswers(restoredAnswers);
      setReviewed([]);
      const firstUnanswered = data.quiz.findIndex((_, index) => restoredAnswers[index] == null);
      setCurrentQuestion(Math.max(0, firstUnanswered));
      setSavedResult(null);
      setAutoSubmitted(false);
      setSaveError("");
      setPracticeView("generate");
      const resume = data.saved_progress?.remaining_seconds != null;
      setPhase(start || resume ? "testing" : "preview");
    } catch (failure) {
      setLibraryError(failure.message);
    } finally {
      setLibraryBusy(false);
    }
  }

  function selectAnswer(optionIndex) {
    if (phase !== "testing" || submitting.current || saveError || timeLeft <= 0) return;
    setAnswers((current) => ({ ...current, [currentQuestion]: optionIndex }));
  }

  function toggleReview() {
    setReviewed((current) => (
      current.includes(currentQuestion)
        ? current.filter((index) => index !== currentQuestion)
        : [...current, currentQuestion]
    ));
  }

  function resetMockTest() {
    setQuestions([]);
    setAnswers({});
    setReviewed([]);
    setCurrentQuestion(0);
    setTimeLeft(MOCK_TEST_DURATION_SECONDS);
    setPhase("setup");
    setError("");
    setSaveError("");
    setLibraryError("");
    setLibraryStatus("");
    setSavedResult(null);
    setAutoSubmitted(false);
    setShowSubmitConfirmation(false);
    setChapterTitle(selectedChapter?.content_title ?? "");
  }

  const percentage = Number(savedResult?.percentage ?? 0);
  const backTabLabel = showSaved || showHistory
    ? (phase === "results" ? "Back to Result" : "Back to Mock Test")
    : null;

  return (
    <section className="mock-test-view">
      <PracticeTabs saved={showSaved} history={showHistory} onHistory={() => setPracticeView("history")} onChange={(saved) => setPracticeView(saved ? "saved" : "generate")} generateLabel={backTabLabel} savedLabel="Saved Mock Tests" disabled={loading || libraryBusy || phase === "testing"} />
      {libraryError && <p role="alert">{libraryError}</p>}
      {libraryStatus && <div className="learning-status success" role="status">{libraryStatus}</div>}
      {showHistory && <PracticeAttemptHistory testType="mock" />}
      {showSaved && <SavedPracticeList path="/saved-practice/mock" emptyText="No saved mock tests yet." renderItem={(item) => (
        <SavedTestItem key={item.test_id} item={item} disabled={libraryBusy} onOpen={() => openMock(item.test_id, false)} />
      )} />}
      {!showSaved && !showHistory && phase === "preview" && (
        <article className="module-card">
          <h2>{chapterTitle}</h2>
          <ol>{questions.map((item, index) => <li key={index}>{item.question}</li>)}</ol>
          <div className="quiz-submit-row">
            <button className="primary-button" type="button" disabled={libraryBusy} onClick={() => openMock(testId, true)}>Start Mock Test</button>
            <button className="soft-button" type="button" disabled={libraryBusy || !testId} onClick={saveMock}>Save Mock Test</button>
            <button className="soft-button" type="button" disabled={libraryBusy} onClick={() => setPhase("setup")}>Back</button>
          </div>
        </article>
      )}
      {!showSaved && !showHistory && phase === "setup" && (
        <article className="module-card mock-test-setup-card">
          <div className="mock-test-setup-copy">
            <span className="mock-test-kicker">AI-powered practice exam</span>
            <h2>Generate a 5-Question Mock Test</h2>
            <p>AI will create exactly five multiple-choice questions from the selected chapter.</p>
          </div>

          <div className="mock-test-instructions">
            <div><strong>5</strong><span>Questions</span></div>
            <div><strong>15 min</strong><span>Duration</span></div>
            <div><strong>5</strong><span>Total Marks</span></div>
          </div>

          <label className="mock-test-chapter-field">
            <span>Select Subject</span>
            <AppSelect
              value={subjectId}
              options={subjects.map((subject) => ({ value: subject.subject_id, label: subject.subject_name }))}
              onChange={(value) => setSubjectId(String(value))}
              disabled={loading || subjects.length === 0}
              placeholder="Select Subject"
              ariaLabel="Select mock test subject"
              searchable
            />
          </label>

          <label className="mock-test-chapter-field">
            <span>Select Chapter</span>
            <AppSelect
              value={chapterId}
              options={mockTestChapters.map((chapter) => ({
                value: chapter.chapter_id,
                label: chapter.content_title
              }))}
              onChange={(value) => {
                const nextChapter = mockTestChapters.find((chapter) => String(chapter.chapter_id) === String(value));
                setChapterId(String(value));
                setChapterTitle(nextChapter?.content_title || "Select Chapter");
                setError("");
              }}
              disabled={loading || loadingChapters || mockTestChapters.length === 0}
              placeholder={loadingChapters ? "Loading Chapters..." : "Select Chapter"}
              ariaLabel="Select mock test chapter"
              searchable
            />
          </label>

          {error && <div className="learning-status error" role="alert">{error}</div>}
          <div className="quiz-submit-row">
            <button className="primary-button" type="button" onClick={generateMockTest} disabled={loading || loadingChapters || !selectedChapter}>
              {loading ? "AI is generating 5 questions..." : "Ask AI"}
            </button>
          </div>
          {loading && <p className="mock-generation-note">This may take a few seconds. Questions are generated only from the selected chapter content.</p>}
        </article>
      )}

      {!showSaved && !showHistory && (phase === "testing" || phase === "results") && (
        <div className="mock-test-layout">
          <article className="module-card mock-question-card">
            <div className="mock-question-head">
              <div>
                <span>Question {currentQuestion + 1} of 5</span>
                <h2>{chapterTitle}</h2>
              </div>
              <span className={`mock-timer ${timeLeft <= 120 && phase === "testing" ? "urgent" : ""}`}>
                {phase === "results" ? "Completed" : formatMockTimer(timeLeft)}
              </span>
            </div>

            {activeQuestion && (
              <fieldset className="quiz-question mock-question" disabled={phase === "results" || savingResult || libraryBusy || Boolean(saveError) || timeLeft <= 0}>
                <legend>{currentQuestion + 1}. {activeQuestion.question}</legend>
                <div className="quiz-options">
                  {activeQuestion.options.map((option, optionIndex) => {
                    const selected = answers[currentQuestion] === optionIndex;
                    const correct = phase === "results" && activeQuestion.answer === optionIndex;
                    const wrong = phase === "results" && selected && activeQuestion.answer !== optionIndex;

                    return (
                      <label
                        className={`quiz-option ${selected ? "selected" : ""} ${correct ? "correct" : ""} ${wrong ? "wrong" : ""}`}
                        key={option}
                      >
                        <input
                          type="radio"
                          name={`mock-question-${currentQuestion}`}
                          checked={selected}
                          onChange={() => selectAnswer(optionIndex)}
                        />
                        <span>{option}</span>
                      </label>
                    );
                  })}
                </div>
                {phase === "results" && (
                  <p className="quiz-explanation">
                    <strong>{answers[currentQuestion] === activeQuestion.answer ? "Correct. " : "Correct answer shown above. "}</strong>
                    {activeQuestion.explanation || "Review this topic in the chapter material."}
                  </p>
                )}
              </fieldset>
            )}

            <div className="mock-question-actions">
              <button className="soft-button" type="button" onClick={() => setCurrentQuestion((current) => Math.max(0, current - 1))} disabled={currentQuestion === 0}>Previous</button>
              {phase === "testing" && (
                <button className={`soft-button ${reviewed.includes(currentQuestion) ? "review-active" : ""}`} type="button" onClick={toggleReview}>
                  {reviewed.includes(currentQuestion) ? "Remove Review Mark" : "Mark for Review"}
                </button>
              )}
              <button className="soft-button" type="button" onClick={() => setCurrentQuestion((current) => Math.min(4, current + 1))} disabled={currentQuestion === 4}>Next</button>
            </div>
          </article>

          <aside className="module-card mock-test-sidebar">
            <h2>{phase === "results" ? "Mock Test Result" : "Question Palette"}</h2>
            <div className="mock-question-palette">
              {questions.map((question, index) => (
                <button
                  className={`${currentQuestion === index ? "current" : ""} ${answers[index] !== undefined ? "answered" : ""} ${reviewed.includes(index) ? "reviewed" : ""}`}
                  type="button"
                  onClick={() => setCurrentQuestion(index)}
                  key={question.question}
                  aria-label={`Open question ${index + 1}`}
                >
                  {index + 1}
                </button>
              ))}
            </div>

            {phase === "testing" ? (
              <>
                <div className="mock-progress-details">
                  <div><span>Answered</span><strong>{answeredCount}/5</strong></div>
                  <div><span>For Review</span><strong>{reviewed.length}</strong></div>
                  <div><span>Unanswered</span><strong>{5 - answeredCount}</strong></div>
                </div>
                {saveError && <div className="learning-status error" role="alert">{saveError}</div>}
                <button className="soft-button" type="button" disabled={libraryBusy || savingResult || timeLeft <= 0 || !testId} onClick={saveMock}>
                  {libraryBusy ? "Saving..." : "Save & Exit"}
                </button>
                <button className="primary-button mock-submit-button" type="button" disabled={savingResult || libraryBusy}
                  onClick={() => saveError ? void submitMockTest() : setShowSubmitConfirmation(true)}>
                  {savingResult ? "Saving..." : saveError ? "Retry Saving" : "Submit Mock Test"}
                </button>
              </>
            ) : (
              <>
                {autoSubmitted && <div className="submission-warning">Time completed, so the mock test was submitted automatically.</div>}
                <div className="mock-score">
                  <strong>{score} / 5</strong>
                  <span>{percentage}%</span>
                </div>
                <p className="mock-result-message">
                  {percentage >= 80 ? "Excellent work!" : percentage >= 60 ? "Good attempt—review the explanations." : "Keep practicing this chapter."}
                </p>
                <button className="soft-button" type="button" disabled={libraryBusy || !testId} onClick={saveMock}>
                  Save Mock Test
                </button>
                <button className="primary-button mock-submit-button" type="button" disabled={libraryBusy} onClick={resetMockTest}>Generate New Test</button>
              </>
            )}
          </aside>
        </div>
      )}

      {showSubmitConfirmation && (
        <div className="confirmation-backdrop" role="presentation">
          <section className="submission-confirmation" role="dialog" aria-modal="true" aria-labelledby="mock-submit-title">
            <div className="confirmation-icon">?</div>
            <h2 id="mock-submit-title">Submit Mock Test?</h2>
            <p>You answered {answeredCount} of 5 questions.</p>
            {answeredCount < 5 && <div className="submission-warning">{5 - answeredCount} question(s) are unanswered.</div>}
            <div className="confirmation-actions">
              <button className="soft-button" type="button" onClick={() => setShowSubmitConfirmation(false)}>Continue Test</button>
              <button className="primary-button" type="button" onClick={() => void submitMockTest()}>Submit Now</button>
            </div>
          </section>
        </div>
      )}
    </section>
  );
}

function CompetitiveExamView() {
  const [exams, setExams] = useState(null);
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    async function load() {
      const email = await getLoggedInUserEmail();
      if (!email) throw new Error("Sign in to view available exams.");
      const response = await studentFetch(
        API_BASE_URL + "/competitive-exams?" + new URLSearchParams({ email }),
        { signal: controller.signal }
      );
      if (!response.ok) throw new Error("Unable to load available exams.");
      setExams((await response.json()).items);
    }
    load().catch((failure) => { if (!controller.signal.aborted) setError(failure.message); });
    return () => controller.abort();
  }, []);
  return (
    <section className="competitive-view">
      <h2>Available Exams</h2>
      {error && <p role="alert">{error}</p>}
      {!error && !exams && <p role="status">Loading available exams...</p>}
      {exams?.length === 0 && <p role="status">No competitive exams available.</p>}
      {exams?.map((exam) => (
        <article className="module-card" key={exam.code}>
          <h3>{exam.label}</h3>
          <p>{exam.target}</p>
          <p>{exam.question_count} questions, {exam.marks_each} marks each, {exam.minutes} minutes</p>
        </article>
      ))}
    </section>
  );
}


export default function AssessmentsPage() {
  const [activeOption, setActiveOption] = useState("mock-test");

  useEffect(() => {
    function applyRequestedView() {
      const requestedView = new URLSearchParams(window.location.search).get("view");
      if (["mock-test", "competitive-exams", "student-analysis"].includes(requestedView)) {
        setActiveOption(requestedView);
      }
    }

    applyRequestedView();
    window.addEventListener("popstate", applyRequestedView);
    return () => window.removeEventListener("popstate", applyRequestedView);
  }, []);

  return (
    <DashboardShell>
      <section className="module-page">
        <StudyTabs onAssessmentViewChange={setActiveOption} />
        <div className="module-content-area assessment-content-area">
          {activeOption === "mock-test" && <MockTestView />}
          {activeOption === "competitive-exams" && <CompetitiveExamView />}
          {activeOption === "student-analysis" && <StudentAnalysisView />}
        </div>
      </section>
    </DashboardShell>
  );
}
