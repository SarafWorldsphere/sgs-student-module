"use client";

import { useEffect, useState } from "react";
import AppSelect from "../app-select";
import DashboardShell from "../dashboard-shell";
import StudyTabs from "../study-tabs";
import { getApiBaseUrl } from "../api-base-url";
import { getLoggedInUserEmail } from "../login-session";
import { studentFetch } from "../student-fetch";

const api = getApiBaseUrl();

async function request(route, options) {
  const response = await studentFetch(api + route, options);
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Unable to load learning path.");
  return data;
}

export default function SubjectLearningPath() {
  const [subjects, setSubjects] = useState([]);
  const [subject, setSubject] = useState("");
  const [report, setReport] = useState(null);
  const [path, setPath] = useState(null);
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    const options = { signal: controller.signal };
    async function load() {
      const email = await getLoggedInUserEmail();
      if (!email) throw new Error("Sign in to view your subjects.");
      const profile = await request("/students/current?" + new URLSearchParams({ email }), options);
      if (!profile.student?.class_id) throw new Error("No class is assigned to your profile.");
      const data = await request("/subjects?" + new URLSearchParams({
        email, class_id: profile.student.class_id
      }), options);
      setSubjects(data.subjects);
    }
    load().catch((failure) => { if (!controller.signal.aborted) setError(failure.message); });
    return () => controller.abort();
  }, []);

  useEffect(() => {
    if (!subject) return;
    const controller = new AbortController();
    request("/subject-learning-path?" + new URLSearchParams({ subject_id: subject }), { signal: controller.signal })
      .then((data) => {
        if (controller.signal.aborted) return;
        setReport(data);
        setPath(data.saved_path);
        setSaved(Boolean(data.saved_path));
      })
      .catch((failure) => { if (!controller.signal.aborted) setError(failure.message); });
    return () => controller.abort();
  }, [subject]);

  async function action(method) {
    setBusy(true);
    setError("");
    try {
      const payload = { subject_id: Number(subject) };
      const data = await request("/subject-learning-path", {
        method,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(method === "PUT" ? { payload, path } : payload)
      });
      if (method === "PUT") setSaved(true);
      else {
        setPath(data.learning_path);
        setSaved(false);
      }
    } catch (failure) {
      setError(failure.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <DashboardShell>
      <StudyTabs />
      <div className="module-content-area">
        <article className="module-card ai-learning-card">
          <h2>AI Learning Path</h2>
          <AppSelect
            value={subject}
            options={subjects.map((item) => ({ value: item.subject_id, label: item.subject_name }))}
            disabled={busy || !subjects.length}
            ariaLabel="Subject"
            placeholder="Select Subject"
            onChange={(value) => {
              setReport(null);
              setPath(null);
              setSaved(false);
              setError("");
              setSubject(value);
            }}
          />
          {report && (
            <div className="result-grid">
              {report.assessments.map((assessment) => (
                <div key={assessment.id}>
                  <span>{assessment.name || "Assessment"}</span>
                  <strong>{assessment.percentage}% ({assessment.marks}/{assessment.maximum})</strong>
                </div>
              ))}
              {report.overall_score === null ? <p>No graded marks are available for this subject.</p> :
                <div><span>Overall Score</span><strong>{report.overall_score}%</strong></div>}
            </div>
          )}
          <button type="button" className="primary-button"
            disabled={busy || report?.overall_score == null} onClick={() => action("POST")}>
            Generate Path
          </button>
          {error && <p role="alert">{error}</p>}
        </article>
        {path && (
          <article className="module-card generated-path-card">
            <h2>{path.track_title}</h2>
            <p>{path.summary}</p>
            <p>{path.focus_area}</p>
            <ol className="learning-step-list">
              {(path.steps || []).map((step, index) => <li key={index}>{step}</li>)}
            </ol>
            {(path.recommended_materials || []).map((material, index) => <p key={index}>{material}</p>)}
            <button type="button" className="soft-button" disabled={busy || saved} onClick={() => action("PUT")}>
              {saved ? "Saved" : "Save Path"}
            </button>
          </article>
        )}
      </div>
    </DashboardShell>
  );
}
