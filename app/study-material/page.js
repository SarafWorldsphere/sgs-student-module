"use client";

import { studentFetch } from "../student-fetch";

import { useEffect, useState } from "react";
import AppSelect from "../app-select";
import { getApiBaseUrl } from "../api-base-url";
import { getLoggedInUserEmail } from "../login-session";
import DashboardShell from "../dashboard-shell";
import StudyTabs from "../study-tabs";

const API_BASE_URL = getApiBaseUrl();

async function fetchJson(url, signal) {
  const response = await studentFetch(url, { credentials: "include", cache: "no-store", signal });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(typeof data.detail === "string" ? data.detail : "Unable to load study material.");
  }
  return data;
}

export default function StudyMaterialPage() {
  const [subjects, setSubjects] = useState([]);
  const [studentClassId, setStudentClassId] = useState("");
  const [selectedSubject, setSelectedSubject] = useState("");
  const [selectedChapter, setSelectedChapter] = useState("");
  const [studentEmail, setStudentEmail] = useState("");
  const [materials, setMaterials] = useState([]);
  const [previewMaterial, setPreviewMaterial] = useState(null);
  const [loading, setLoading] = useState(false);
  const [loadingSubjects, setLoadingSubjects] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    let cancelled = false;

    async function loadStudentClass() {
      try {
        const email = await getLoggedInUserEmail();
        if (!email) throw new Error("Logged-in student email is unavailable.");
        const data = await fetchJson(`${API_BASE_URL}/students/current`);
        if (!data.student?.class_id) throw new Error("No class is assigned to this student.");
        if (!cancelled) {
          setStudentEmail(email);
          setStudentClassId(String(data.student.class_id));
        }
      } catch (loadError) {
        if (!cancelled) {
          setError(loadError.message || "Unable to load student class.");
        }
      }
    }

    loadStudentClass();
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    let cancelled = false;
    setSelectedSubject("");
    setSelectedChapter("");
    setSubjects([]);
    setMaterials([]);
    setPreviewMaterial(null);

    if (!studentClassId || !studentEmail) {
      return () => {
        cancelled = true;
      };
    }

    async function loadSubjects() {
      setLoadingSubjects(true);
      setError("");
      try {
        const params = new URLSearchParams({ class_id: studentClassId, email: studentEmail });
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
  }, [studentClassId, studentEmail]);

  useEffect(() => {
    setSelectedChapter("");
    setMaterials([]);
    setPreviewMaterial(null);

    if (!selectedSubject || !studentEmail) {
      setLoading(false);
      return;
    }

    const controller = new AbortController();
    const params = new URLSearchParams({ subject_id: selectedSubject, email: studentEmail });
    setLoading(true);
    setError("");
    fetchJson(`${API_BASE_URL}/study-materials?${params}`, controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) setMaterials(Array.isArray(data.materials) ? data.materials : []);
      })
      .catch((failure) => {
        if (!controller.signal.aborted) setError(failure.message || "Unable to load study materials.");
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });

    return () => controller.abort();
  }, [selectedSubject, studentEmail]);

  const chapterOptions = Array.from(new Map(materials.map((item) => [
    String(item.chapter_id), { value: String(item.chapter_id), label: item.chapter_name || item.content_title }
  ])).values()).sort((a, b) => a.label.localeCompare(b.label));
  const visibleMaterials = selectedChapter
    ? materials.filter((item) => String(item.chapter_id) === selectedChapter)
    : materials;

  return (
    <DashboardShell>
      <section className="module-page">
        <StudyTabs />
        <div className="module-content-area">
          <div
            className="chapter-selector chapter-page-selector material-selector"
            aria-label="Study material selection"
          >
            <AppSelect
              value={selectedSubject}
              options={subjects.map((item) => ({ value: item.subject_id, label: item.subject_name }))}
              ariaLabel="Select subject"
              onChange={setSelectedSubject}
              disabled={!studentClassId || loadingSubjects}
              placeholder={loadingSubjects ? "Loading Subjects..." : "Select Subject..."}
              searchable
              className="chapter-app-select"
            />
            <AppSelect
              value={selectedChapter}
              options={chapterOptions}
              ariaLabel="Available Chapters"
              onChange={(value) => {
                setSelectedChapter(String(value));
                setPreviewMaterial(null);
              }}
              disabled={!selectedSubject || loading || !chapterOptions.length}
              placeholder={loading ? "Loading Chapters..." : "Available Chapters"}
              searchable
              className="chapter-app-select chapter-title-app-select"
            />
          </div>

          <article className="module-card material-card">
            <h2>Chapter Content & Study Material</h2>
            {error && <div className="material-status error" role="alert">{error}</div>}
            <div className="material-table-wrap">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Content Type</th>
                    <th>Title</th>
                    <th>Description</th>
                    <th>File / Link</th>
                    <th>Action</th>
                  </tr>
                </thead>
                <tbody>
                  {visibleMaterials.map((material) => (
                    <tr key={material.file_id}>
                      <td><span className="file-badge">{material.content_type}</span></td>
                      <td>{material.content_title}</td>
                      <td>Study material for the selected chapter.</td>
                      <td>{material.file_name}</td>
                      <td>
                        <div className="material-actions">
                          {material.view_url && <button
                            className="table-action"
                            type="button"
                            onClick={() => setPreviewMaterial(material)}
                          >
                            View
                          </button>}
                          <a className="table-action" href={material.download_url}>
                            Download
                          </a>
                        </div>
                      </td>
                    </tr>
                  ))}
                  {!error && visibleMaterials.length === 0 && (
                    <tr>
                      <td colSpan="5">{loading ? "Loading study material..." : selectedSubject
                        ? "No study material has been uploaded for this subject yet."
                        : "Select a subject to see available study material."}</td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          </article>

          {previewMaterial && (
            <article className="module-card pdf-view-card">
              <div className="card-title-row">
                <h2>{previewMaterial.content_title}</h2>
                <div className="pdf-view-actions">
                  <a className="soft-button" href={previewMaterial.download_url}>Download file</a>
                  <button className="soft-button" type="button" onClick={() => setPreviewMaterial(null)}>
                    Close
                  </button>
                </div>
              </div>
              <iframe
                className="pdf-document-frame"
                src={previewMaterial.view_url}
                title={previewMaterial.file_name}
              />
            </article>
          )}
        </div>
      </section>
    </DashboardShell>
  );
}
