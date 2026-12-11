"use client";

import { studentFetch } from "./student-fetch";

import { useEffect, useState } from "react";
import AppSelect from "./app-select";
import { formatDate } from "./display-date.mjs";
import { getApiBaseUrl } from "./api-base-url";

export async function practiceRequest(path, options = {}) {
  const response = await studentFetch(`${getApiBaseUrl()}${path}`, {
    credentials: "include",
    cache: "no-store",
    ...options
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Unable to load saved work.");
  return data;
}

export function restorePracticeAnswers(progress) {
  return Object.fromEntries(
    (progress?.answers ?? []).flatMap((answer, index) => answer == null ? [] : [[index, answer]])
  );
}

export function PracticeTabs({ saved, onChange, generateLabel, savedLabel, disabled, history, onHistory }) {
  return (
    <div className="quiz-submit-row" role="group" aria-label="Practice view">
      {generateLabel && (
        <button type="button" className={saved || history ? "soft-button" : "primary-button"} aria-pressed={!saved && !history} disabled={disabled} onClick={() => onChange(false)}>{generateLabel}</button>
      )}
      <button type="button" className={saved ? "primary-button" : "soft-button"} aria-pressed={saved} disabled={disabled} onClick={() => onChange(true)}>{savedLabel}</button>
      {onHistory && <button type="button" className={history ? "primary-button" : "soft-button"} aria-pressed={history} disabled={disabled} onClick={onHistory}>Attempt History</button>}
    </div>
  );
}

export function SavedPracticeList({ path, emptyText, renderItem }) {
  const [items, setItems] = useState(null);
  const [error, setError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    practiceRequest(path, { signal: controller.signal })
      .then((data) => { if (!controller.signal.aborted) setItems(data.items); })
      .catch((failure) => { if (!controller.signal.aborted) setError(failure.message); });
    return () => controller.abort();
  }, [path]);

  return (
    <article className="module-card">
      {error && <p role="alert">{error}</p>}
      {!items && !error && <p role="status">Loading saved work...</p>}
      {items?.length === 0 && <p role="status">{emptyText}</p>}
      {items?.length > 0 && <ul>{items.map(renderItem)}</ul>}
    </article>
  );
}


export function SavedTestItem({ item, disabled, onOpen }) {
  return (
    <li>
      <button className="soft-button" type="button" disabled={disabled} onClick={() => onOpen(item.test_id)}>
        {item.subject_name ? `${item.subject_name} - ` : ""}{item.chapter_title}
      </button>
      {item.attempts.length > 0 && (
        <ul aria-label="Attempt history">
          {item.attempts.map((attempt, index) => (
            <li key={index}>{attempt.score} / {attempt.total_marks}{attempt.date && ` - ${formatDate(attempt.date.slice(0, 10))}`}</li>
          ))}
        </ul>
      )}
    </li>
  );
}


export function PracticeAttemptHistory({ testType }) {
  const [items, setItems] = useState(null);
  const [error, setError] = useState("");
  const [subject, setSubject] = useState("");
  const [chapter, setChapter] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    practiceRequest(`/practice-attempt-history/${testType}`, { signal: controller.signal })
      .then((data) => { if (!controller.signal.aborted) setItems(data.items); })
      .catch((failure) => { if (!controller.signal.aborted) setError(failure.message); });
    return () => controller.abort();
  }, [testType]);

  const subjectNames = [...new Set(items?.map((item) => item.subject_name))].sort();
  const selectedSubject = subject || subjectNames[0];
  const subjectItems = items?.filter((item) => item.subject_name === selectedSubject) ?? [];
  const chapterOptions = [...new Map(subjectItems.map((item) => [
    String(item.chapter_id ?? "unknown"),
    item.chapter_name || (item.chapter_id == null ? "Unknown chapter" : `Chapter ${item.chapter_id}`)
  ])).entries()];
  const selectedChapter = chapter || chapterOptions[0]?.[0];
  const attempts = subjectItems.filter((item) => String(item.chapter_id ?? "unknown") === selectedChapter);

  return (
    <article className="module-card">
      <h2>{testType === "quiz" ? "Quiz Attempt History" : "Mock Test Attempt History"}</h2>
      {error && <p role="alert">{error}</p>}
      {!items && !error && <p role="status">Loading attempt history...</p>}
      {items?.length === 0 && <p role="status">No submitted attempts yet.</p>}
      {items?.length > 0 && <>
        <div className="material-filter-row">
          <AppSelect value={selectedSubject} options={subjectNames.map((name) => ({ value: name, label: name }))}
            onChange={(value) => { setSubject(value); setChapter(""); }} ariaLabel="Select subject" />
          <AppSelect value={selectedChapter} options={chapterOptions.map(([value, label]) => ({ value, label }))}
            onChange={setChapter} ariaLabel="Select chapter" />
        </div>
        <p role="status">Total attempts for this chapter: <strong>{attempts.length}</strong></p>
        <table className="data-table">
          <thead><tr><th scope="col">Attempt</th><th scope="col">Date</th><th scope="col">Marks</th></tr></thead>
          <tbody>
            {attempts.map((item, index) => (
              <tr key={item.attempt_id}>
                <td>{attempts.length - index}</td>
                <td>{formatDate(item.attempted_at)}</td>
                <td>{item.score ?? "-"} / {item.total_marks ?? "-"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </>}
    </article>
  );
}
