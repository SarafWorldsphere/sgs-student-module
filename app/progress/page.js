"use client";

import { studentFetch } from "../student-fetch";
import { useEffect, useState } from "react";
import { getApiBaseUrl } from "../api-base-url";
import AppSelect from "../app-select";
import DashboardShell from "../dashboard-shell";
import { getLoggedInUserEmail } from "../login-session";

const API_BASE_URL = getApiBaseUrl();

function percentage(value) {
  return value == null ? "-" : `${Math.round(Number(value))}%`;
}

function score(value) {
  return value == null ? "-" : Number(value).toLocaleString("en-IN", { maximumFractionDigits: 2 });
}

function formatDate(value) {
  if (!value) return "-";
  return new Intl.DateTimeFormat("en-IN", { day: "2-digit", month: "short", year: "numeric" }).format(new Date(value));
}

export default function ProgressPage() {
  const [identity, setIdentity] = useState("");
  const [report, setReport] = useState(null);
  const [academicYear, setAcademicYear] = useState("");
  const [period, setPeriod] = useState("overall");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  useEffect(() => {
    let cancelled = false;
    getLoggedInUserEmail().then((value) => {
      if (cancelled) return;
      if (!value) {
        setError("Logged-in student identity is unavailable.");
        setLoading(false);
        return;
      }
      setIdentity(value);
    });
    return () => { cancelled = true; };
  }, []);

  useEffect(() => {
    if (!identity) return undefined;
    let cancelled = false;
    async function loadProgress() {
      setLoading(true);
      setError("");
      try {
        const params = new URLSearchParams({ email: identity });
        if (academicYear) params.set("academic_year", academicYear);
        if (period !== "overall") params.set("month", period);
        const response = await studentFetch(`${API_BASE_URL}/student-progress?${params}`, { cache: "no-store" });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Unable to load progress report.");
        if (cancelled) return;
        setReport(data);
        if (!academicYear && data.filters?.selected_academic_year) setAcademicYear(data.filters.selected_academic_year);
      } catch (loadError) {
        if (!cancelled) setError(loadError.message || "Unable to load progress report.");
      } finally {
        if (!cancelled) setLoading(false);
      }
    }
    loadProgress();
    return () => { cancelled = true; };
  }, [identity, academicYear, period]);

  const filters = report?.filters || {};
  const summary = report?.summary || {};
  const subjects = report?.subjects || [];
  const yearOptions = (filters.academic_years || []).map((value) => ({ value, label: value }));
  const periodOptions = [{ value: "overall", label: "Overall Academic Progress" }, ...(filters.months || [])];
  const isMonthlyView = period !== "overall";

  function changeYear(value) {
    setAcademicYear(value);
    setPeriod("overall");
  }

  return (
    <DashboardShell>
      <section className="module-page progress-report-page">
        <div className="module-content-area">
          {loading && !report && <div className="analysis-state" role="status">Loading progress report...</div>}
          {!loading && error && <div className="analysis-state error" role="alert">{error}</div>}
          {report && !error && (
            <>
              <header className="progress-report-header">
                <div><span className="progress-report-kicker">Student Progress</span><h1>{report.student.full_name}&apos;s Progress Report</h1><p>Monthly CT performance and overall academic progress.</p></div>
                <div className="progress-overall-score"><strong>{percentage(summary.overall_average)}</strong><span>{isMonthlyView ? "Monthly CT Progress" : "Overall Average"}</span></div>
              </header>

              <div className="progress-filter-bar">
                <label><span>Academic Year</span><AppSelect value={academicYear} options={yearOptions} onChange={changeYear} variant="dark" disabled={!yearOptions.length || loading} /></label>
                <label><span>View Progress</span><AppSelect value={period} options={periodOptions} onChange={setPeriod} variant="dark" disabled={loading} /></label>
                {loading && <span className="progress-filter-loading">Updating...</span>}
              </div>

              <div className="progress-summary-grid">
                <article className="progress-summary-card"><span>Subjects</span><strong>{summary.subject_count || 0}</strong><small>Subjects with marks records</small></article>
                <article className="progress-summary-card"><span>Tests Completed</span><strong>{summary.completed_assessment_count || 0}</strong><small>{isMonthlyView ? "Weekly tests / CTs" : "PTs, CTs and academic exams"}</small></article>
                <article className="progress-summary-card positive"><span>Strongest Subject</span><strong>{summary.strongest_subject || "-"}</strong><small>Highest current average</small></article>
                <article className="progress-summary-card attention"><span>Needs Attention</span><strong>{summary.improvement_subject || "-"}</strong><small>Lowest current average</small></article>
              </div>

              {subjects.length === 0 ? <div className="analysis-state">No marks are available for the selected period.</div> : (
                <div className="progress-report-grid">
                  <article className="module-card progress-history-card">
                    <div className="progress-card-heading"><div><h2>{isMonthlyView ? "Monthly CT Progress" : "Academic Progress"}</h2><p>{isMonthlyView ? "Subject-wise weekly test / CT results" : "Subject-wise PT, CT and academic exam results"}</p></div></div>
                    <div className="progress-history-table-wrap">
                      <table className="data-table progress-ct-table">
                        <thead><tr><th>Subject</th><th>Test Type</th><th>Assessment</th><th>Date</th><th>Marks</th><th>Result</th></tr></thead>
                        <tbody>{subjects.flatMap((subject) => subject.assessments.map((assessment) => <tr key={assessment.assessment_id}>
                          <td><strong>{subject.subject_name}</strong></td>
                          <td>{assessment.exam_type}</td>
                          <td>{assessment.title}</td>
                          <td>{formatDate(assessment.assessment_date)}</td>
                          <td>{assessment.is_absent ? "Absent" : `${score(assessment.marks_obtained)} / ${score(assessment.max_marks)}`}</td>
                          <td><span className={`status-pill ${assessment.is_absent ? "pending" : "completed"}`}>{assessment.is_absent ? "Absent" : percentage(assessment.percentage)}</span></td>
                        </tr>))}</tbody>
                      </table>
                    </div>
                  </article>

                  <article className="module-card progress-subject-card">
                    <h2>Subject-wise Progress</h2>
                    <div className="progress-subject-list">{subjects.map((subject) => <div className="progress-subject-row" key={subject.subject_name}>
                      <div><strong>{subject.subject_name}</strong><span>{percentage(subject.overall_percentage)}</span></div>
                      <div className="progress-track"><i style={{ width: `${Math.min(100, Number(subject.overall_percentage) || 0)}%` }} /></div>
                    </div>)}</div>
                  </article>

                  <article className="module-card progress-latest-card">
                    <h2>Monthly Progress</h2>
                    {(report.monthly_progress || []).length ? <div className="progress-month-list">{report.monthly_progress.map((item) => <div key={item.month}><span>{item.label}<small>{score(item.marks_obtained)} / {score(item.max_marks)}</small></span><strong>{percentage(item.average_percentage)}</strong></div>)}</div> : <p>No monthly CT marks are available.</p>}
                  </article>
                </div>
              )}
            </>
          )}
        </div>
      </section>
    </DashboardShell>
  );
}
