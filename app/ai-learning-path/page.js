"use client";

import { useEffect, useState } from "react";
import AppSelect from "../app-select";
import { getApiBaseUrl } from "../api-base-url";
import { getLoggedInUserEmail } from "../login-session";
import DashboardShell from "../dashboard-shell";
import StudyTabs from "../study-tabs";

const API_BASE_URL = getApiBaseUrl();
const learnerTracks = [
  {
    key: "Fast Reader",
    title: "Fast Reader Material",
    description: "Quick revision notes, challenge questions, and enrichment work.",
    markers: ["Short notes", "Timed quiz", "Advanced practice"]
  },
  {
    key: "Average Reader",
    title: "Average Reader Material",
    description: "Balanced chapter notes with guided checkpoints and practice.",
    markers: ["Section reading", "Key points", "Quiz correction"]
  },
  {
    key: "Slow Reader",
    title: "Slow Reader Material",
    description: "Smaller reading blocks, recap support, and retry guidance.",
    markers: ["Audio support", "Keyword help", "Step practice"]
  }
];

async function fetchJson(url, options = {}) {
  const response = await fetch(url, { credentials: "include", cache: "no-store", ...options });
  const data = await response.json().catch(() => ({}));

  if (!response.ok) {
    throw new Error(typeof data.detail === "string" ? data.detail : "Request failed.");
  }

  return data;
}

function metricValue(value) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "Not graded";
  }

  return `${Number(value).toFixed(1).replace(/\.0$/, "")}%`;
}

export default function AiLearningPathPage() {
  const [student, setStudent] = useState(null);
  const [studentEmail, setStudentEmail] = useState("");
  const [performance, setPerformance] = useState(null);
  const [performanceRevision, setPerformanceRevision] = useState(0);
  const [loadingPerformance, setLoadingPerformance] = useState(false);
  const [subjects, setSubjects] = useState([]);
  const selectedClass = student?.class_id ? String(student.class_id) : "";
  const [selectedSubject, setSelectedSubject] = useState("");
  const [learningPath, setLearningPath] = useState(null);
  const [openedPath, setOpenedPath] = useState(null);
  const [savingPath, setSavingPath] = useState(false);
  const [showSaved, setShowSaved] = useState(false);
  const [savedPaths, setSavedPaths] = useState(null);
  const [loadingSavedPaths, setLoadingSavedPaths] = useState(false);
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");
  const [loadingPage, setLoadingPage] = useState(true);
  const [loadingSubjects, setLoadingSubjects] = useState(false);
  const [generatingPath, setGeneratingPath] = useState(false);

  const visiblePath = learningPath || openedPath;
  const classification = performance?.classification || null;

  useEffect(() => {
    let cancelled = false;

    async function loadInitialData() {
      setLoadingPage(true);
      setError("");

      try {
        const email = await getLoggedInUserEmail();
        if (!email) throw new Error("Logged-in student email is unavailable.");
        const studentData = await fetchJson(`${API_BASE_URL}/students/current`);
        const currentStudent = studentData.student;
        if (!currentStudent?.class_id) throw new Error("No class is assigned to this student.");

        if (!cancelled) {
          setStudentEmail(email);
          setStudent(currentStudent);
        }
      } catch (loadError) {
        if (!cancelled) {
          setError(loadError.message || "Unable to load AI learning data.");
        }
      } finally {
        if (!cancelled) {
          setLoadingPage(false);
        }
      }
    }

    loadInitialData();

    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    let cancelled = false;

    async function loadSubjects() {
      if (!selectedClass || !studentEmail) {
        setSubjects([]);
        setSelectedSubject("");
        return;
      }

      setLoadingSubjects(true);
      setSubjects([]);
      setSelectedSubject("");

      try {
        const params = new URLSearchParams({ class_id: selectedClass, email: studentEmail });
        const data = await fetchJson(`${API_BASE_URL}/subjects?${params.toString()}`);
        if (!cancelled) {
          setSubjects(Array.isArray(data.subjects) ? data.subjects : []);
        }
      } catch (loadError) {
        if (!cancelled) {
          setError(loadError.message || "Unable to load subjects.");
        }
      } finally {
        if (!cancelled) {
          setLoadingSubjects(false);
        }
      }
    }

    loadSubjects();

    return () => {
      cancelled = true;
    };
  }, [selectedClass, studentEmail]);

  useEffect(() => {
    if (!student?.student_id || !selectedSubject) return;

    const controller = new AbortController();
    const params = new URLSearchParams({ student_id: student.student_id, subject_id: selectedSubject });
    setLoadingPerformance(true);
    fetchJson(`${API_BASE_URL}/student-performance-summary?${params}`, { signal: controller.signal })
      .then((data) => {
        if (!controller.signal.aborted) setPerformance(data);
      })
      .catch((loadError) => {
        if (!controller.signal.aborted) setError(loadError.message || "Unable to load subject marks.");
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoadingPerformance(false);
      });
    return () => controller.abort();
  }, [student, selectedSubject, performanceRevision]);

  function clearSubjectResults() {
    setPerformance(null);
    setLearningPath(null);
    setOpenedPath(null);
    setStatus("");
    setError("");
  }

  async function generateLearningPath() {
    if (!student || !selectedSubject || !classification) {
      return;
    }

    setGeneratingPath(true);
    setLearningPath(null);
    setOpenedPath(null);
    setStatus("Generating AI learning path...");
    setError("");

    try {
      const data = await fetchJson(`${API_BASE_URL}/learning-path/generate-overall`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          student_id: student.student_id,
          subject_id: Number(selectedSubject)
        })
      });
      setPerformance(data.performance);
      setLearningPath(data.learning_path);
      setStatus("AI learning path generated for the selected subject.");
    } catch (generateError) {
      setError(generateError.message || "Unable to generate learning path.");
    } finally {
      setGeneratingPath(false);
    }
  }

  async function savePath() {
    if (!selectedSubject || !classification || !learningPath) return;

    setSavingPath(true);
    setError("");
    try {
      await fetchJson(`${API_BASE_URL}/saved-learning-paths`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          subject_id: Number(selectedSubject),
          classification,
          learning_path: learningPath,
        }),
      });
      setLearningPath(null);
      setSavedPaths(null);
      setStatus("Learning path saved.");
      if (showSaved) await loadSavedPaths();
    } catch (failure) {
      setError(failure.message || "Unable to save this learning path.");
    } finally {
      setSavingPath(false);
    }
  }

  async function loadSavedPaths() {
    setLoadingSavedPaths(true);
    try {
      const data = await fetchJson(`${API_BASE_URL}/saved-learning-paths`);
      setSavedPaths(data.items || []);
    } catch (failure) {
      setError(failure.message || "Unable to load saved learning paths.");
    } finally {
      setLoadingSavedPaths(false);
    }
  }

  return (
    <DashboardShell>
      <section className="module-page learning-path-page">
        <StudyTabs />
        <div className="module-content-area">
          <article className="module-card ai-learning-card">
            <div className="card-title-row">
              <div>
                <h2>AI Learning Path</h2>
              </div>
              <span className={`status-pill ${classification ? "completed" : "not-started"}`}>{classification || (selectedSubject ? "Awaiting marks" : "Select a subject")}</span>
            </div>

            <div className="learning-track-grid">
              {learnerTracks.map((track) => (
                <section className={`learning-track ${classification === track.key ? "selected" : ""}`} key={track.key}>
                  <h3>{track.title}</h3>
                  <p>{track.description}</p>
                  <div className="track-marker-row">
                    {track.markers.map((marker) => <span key={marker}>{marker}</span>)}
                  </div>
                </section>
              ))}
            </div>

            {performance && <div className="result-grid learning-marks-grid" aria-label="Marks used for learning path">
              <div><span>Weekly Test</span><strong>{metricValue(performance?.weekly_test_marks)}</strong></div>
              <div><span>Monthly Test</span><strong>{metricValue(performance?.monthly_test_marks)}</strong></div>
              <div><span>Quarterly Exam</span><strong>{metricValue(performance?.quarterly_exam_marks)}</strong></div>
              <div><span>Half-Yearly Exam</span><strong>{metricValue(performance?.half_yearly_exam_marks)}</strong></div>
            </div>}
            {loadingPerformance && <div className="learning-status" role="status">Loading subject marks...</div>}
            {performance && !classification && <div className="learning-status notice" role="status">No graded marks for this subject.</div>}
            <div className="learning-form-grid">
              <label>
                <span>Subject</span>
                <AppSelect
                  value={selectedSubject}
                  options={subjects.map((subject) => ({ value: subject.subject_id, label: subject.subject_name }))}
                  disabled={!selectedClass || loadingSubjects || generatingPath || savingPath}
                  onChange={(value) => {
                    clearSubjectResults();
                    setLoadingPerformance(Boolean(value));
                    setSelectedSubject(value);
                  }}
                  placeholder={loadingSubjects ? "Loading Subjects" : "Select Subject"}
                  ariaLabel="Select subject"
                  searchable
                />
              </label>
            </div>

            <div className="quiz-submit-row">
              <button className="soft-button" type="button" onClick={() => {
                clearSubjectResults();
                setPerformanceRevision((revision) => revision + 1);
              }} disabled={loadingPage || !selectedSubject || loadingPerformance || generatingPath || savingPath}>Refresh Performance</button>
              <button className="primary-button" type="button" onClick={generateLearningPath} disabled={!classification || generatingPath || savingPath}>
                {generatingPath ? "Generating..." : "Generate Path"}
              </button>
            </div>

            <button className="soft-button" type="button" aria-expanded={showSaved} onClick={() => {
              setShowSaved(!showSaved);
              if (!showSaved && !savedPaths && !loadingSavedPaths) loadSavedPaths();
            }}>My Learning Paths</button>
            {showSaved && (
              loadingSavedPaths ? <p>Loading saved learning paths...</p> :
              savedPaths?.length ? <ul>
                {savedPaths.map((item) => (
                  <li key={item.id}>
                    <button className="soft-button" type="button" disabled={savingPath || generatingPath} onClick={() => {
                      setLearningPath(null);
                      setOpenedPath(item.generated_path);
                    }}>{item.generated_path.saved_subject || item.chapter_title}</button>
                  </li>
                ))}
              </ul> : savedPaths && <p>No saved learning paths yet.</p>
            )}
            {status && <div className="learning-status success" role="status">{status}</div>}
            {error && <div className="learning-status error" role="alert">{error}</div>}
          </article>

          {visiblePath && (
            <article className="module-card generated-path-card">
              <div className="card-title-row">
                <div>
                  <h2>{visiblePath.track_title}</h2>
                  <p>{visiblePath.summary}</p>
                </div>
                <span className="status-pill in-progress">{visiblePath.provider}</span>
              </div>
              <div className="learning-focus-box">
                <strong>Focus Area</strong>
                <p>{visiblePath.focus_area}</p>
              </div>
              <ol className="learning-step-list">
                {(visiblePath.steps || []).map((step) => <li key={step}>{step}</li>)}
              </ol>
              <div className="recommended-materials">
                <h3>Recommended Material</h3>
                {(visiblePath.recommended_materials || []).map((material) => <span key={material}>{material}</span>)}
              </div>
              {learningPath && (
                <button className="soft-button" type="button" disabled={savingPath || !classification} onClick={savePath}>
                  {savingPath ? "Saving..." : "Save Path"}
                </button>
              )}
            </article>
          )}

        </div>
      </section>
    </DashboardShell>
  );
}
