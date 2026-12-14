"use client";

import { studentFetch } from "./student-fetch";
import { useEffect, useRef, useState } from "react";
import { getApiBaseUrl } from "./api-base-url";
import { getLoggedInUserEmail } from "./login-session";
import { loadStudentNotifications } from "./student-notifications";

const API_BASE_URL = getApiBaseUrl();

function formatNoticeDate(dateValue) {
  if (!dateValue) {
    return "-";
  }

  const date = new Date(dateValue);
  if (Number.isNaN(date.getTime())) {
    return "-";
  }

  return date.toLocaleDateString("en-IN", {
    day: "2-digit",
    month: "short",
    year: "numeric"
  });
}

function getPriorityLabelClass(priority) {
  if (priority === "high") {
    return "high";
  }
  if (priority === "medium") {
    return "medium";
  }
  return "low";
}

export default function NotificationBell() {
  const menuRef = useRef(null);
  const [notifications, setNotifications] = useState([]);
  const [count, setCount] = useState(0);
  const [open, setOpen] = useState(false);
  const [error, setError] = useState("");
  const [assignmentAlertError, setAssignmentAlertError] = useState("");
  const studentIdentityRef = useRef("");

  useEffect(() => {
    let cancelled = false;

    async function loadNotifications() {
      setError("");

      try {
        const email = await getLoggedInUserEmail();
        if (!email) throw new Error("Logged-in student email is unavailable.");
        studentIdentityRef.current = email;
        const data = await loadStudentNotifications(email);

        if (!cancelled) {
          const nextNotifications = (Array.isArray(data.notifications) ? data.notifications : []).map((item) => ({
            ...item,
            unread: !item.is_read
          }));
          setNotifications(nextNotifications);
          setCount(nextNotifications.filter((item) => item.unread).length);
          setAssignmentAlertError(typeof data.assignment_alert_error === "string" ? data.assignment_alert_error : "");
        }
      } catch (loadError) {
        if (!cancelled) {
          setNotifications([]);
          setCount(0);
          setAssignmentAlertError("");
          setError(loadError.message || "Unable to load notifications.");
        }
      }
    }

    loadNotifications();

    return () => {
      cancelled = true;
    };
  }, []);

  async function toggleNotifications() {
    setOpen(!open);
    if (open || !studentIdentityRef.current) return;

    const unreadIds = notifications.filter((item) => item.unread).map((item) => item.id);
    if (!unreadIds.length) return;

    try {
      for (let offset = 0; offset < unreadIds.length; offset += 100) {
        const response = await studentFetch(API_BASE_URL + "/notifications/read", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            email: studentIdentityRef.current,
            notification_ids: unreadIds.slice(offset, offset + 100)
          })
        });
        if (!response.ok) throw new Error("Unable to update read status.");
      }
      const data = await loadStudentNotifications(studentIdentityRef.current);
      const items = (data.notifications || []).map((item) => ({ ...item, unread: !item.is_read }));
      setNotifications(items);
      setCount(items.filter((item) => item.unread).length);
    } catch (failure) {
      setError(failure.message);
    }
  }

  useEffect(() => {
    if (!open) {
      return undefined;
    }

    function handleOutsideClick(event) {
      if (menuRef.current && !menuRef.current.contains(event.target)) {
        setOpen(false);
      }
    }

    document.addEventListener("pointerdown", handleOutsideClick);

    return () => {
      document.removeEventListener("pointerdown", handleOutsideClick);
    };
  }, [open]);

  return (
    <div className="notification-menu" ref={menuRef}>
      <button className="bell-button" aria-label={`${count} unread notifications`} title="Notifications" type="button" onClick={toggleNotifications}>
        <span className="bell-icon" aria-hidden="true" />
        {count > 0 && <span className="badge">{count}</span>}
      </button>

      {open && (
        <div className="notice-dropdown" role="dialog" aria-label="Notifications">
          <div className="notice-dropdown-head">
            <strong>Notifications</strong>
            <span>{count}</span>
          </div>

          {error && <p className="notice-message">{error}</p>}
          {!error && assignmentAlertError && <p className="notice-message">Assignment AI alert unavailable: {assignmentAlertError}</p>}
          {!error && notifications.length === 0 && <p className="notice-message">No notifications found.</p>}

          {!error && notifications.map((item) => {
            const isAssignment = item.type === "assignment";
            const isResult = item.type === "result";
            const itemDate = isAssignment ? item.due_date : isResult ? item.assessment_date : item.notice_date;
            const meta = isAssignment
              ? [item.subject_name, item.chapter_name].filter(Boolean).join(" - ") || "Assignment"
              : isResult
                ? [item.subject, item.assessment_type].filter(Boolean).join(" - ") || "Result"
                : item.applicable_class || "All";

            return (
              <article className={`notice-item ${item.unread ? "unread" : ""} ${isAssignment ? "assignment-alert" : ""}`} key={item.id}>
                <div>
                  <strong>{item.title || (isAssignment ? "Assignment" : isResult ? "Result" : "Notice")}</strong>
                  <time>{formatNoticeDate(itemDate)}</time>
                </div>
                <p>{item.message || item.body || "-"}</p>
                <footer>
                  <span>{meta}</span>
                  {isAssignment && <span className={`alert-status ${getPriorityLabelClass(item.priority)}`}>{item.status}</span>}
                </footer>
              </article>
            );
          })}
        </div>
      )}
    </div>
  );
}
