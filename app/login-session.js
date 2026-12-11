import { getApiBaseUrl } from "./api-base-url";
import { studentFetch } from "./student-fetch";

const CONFIGURED_LOGIN_SERVICE_URL = (process.env.NEXT_PUBLIC_LOGIN_URL || "").trim().replace(/\/+$/, "");
const API_BASE_URL = getApiBaseUrl();

function getLoginServiceUrl() {
  if (CONFIGURED_LOGIN_SERVICE_URL) {
    return CONFIGURED_LOGIN_SERVICE_URL;
  }

  return typeof window !== "undefined" ? window.location.origin : "";
}

let sessionPromise = null;

function waitForSessionRetry(delayMs) {
  return new Promise((resolve) => window.setTimeout(resolve, delayMs));
}

export function getSessionUserIdentity(session) {
  const user = session?.user || {};
  if (user.studentLogin?.method === "phone" && typeof user.studentLogin.identifier === "string") {
    return user.studentLogin.identifier;
  }
  const candidates = [
    user.email,
    user.phone,
    user.phoneNumber,
    user.phone_number,
    user.phoneNo,
    user.phone_no,
    user.mobile,
    user.mobileNumber,
    user.mobile_number,
    user.mobileNo,
    user.mobile_no,
    user.contactNumber,
    user.contact_number,
    user.identifier,
    session?.email,
    session?.phone,
    session?.phoneNumber,
    session?.phone_number,
    session?.phoneNo,
    session?.phone_no,
    session?.mobile,
    session?.mobileNumber,
    session?.mobile_number,
    session?.mobileNo,
    session?.mobile_no,
    session?.contactNumber,
    session?.contact_number,
    session?.identifier
  ];

  const identity = candidates.find((value) => typeof value === "string" && value.trim());
  if (identity) return identity.trim();

  // Some phone-based NextAuth providers place the login number in `name`.
  const name = typeof user.name === "string" ? user.name.trim() : "";
  return name.replace(/\D/g, "").length >= 10 ? name : null;
}

export async function getLoggedInUserEmail() {
  if (!sessionPromise) {
    sessionPromise = (async () => {
      try {
        const response = await studentFetch(`${API_BASE_URL}/students/current?selected=true`, { cache: "no-store" });
        if (response.ok) {
          const { student } = await response.json();
          const identity = student?.student_email?.trim() || String(student?.student_phone ?? "").trim();
          if (identity) return identity;
        }
      } catch {
        // Older deployments may obtain their student identity from the login service.
      }
      for (let attempt = 0; attempt < 4; attempt += 1) {
        try {
          const response = await fetch(`${getLoginServiceUrl()}/api/auth/session`, {
            credentials: "include",
            cache: "no-store"
          });
          if (response.ok) {
            const session = await response.json().catch(() => ({}));
            const identity = getSessionUserIdentity(session);
            if (identity) return identity;
          }
        } catch {
          // The auth session may still be settling immediately after OTP redirect.
        }

        if (attempt < 3) await waitForSessionRetry(300);
      }

      if (process.env.NODE_ENV !== "production") {
        const demoEmail = process.env.NEXT_PUBLIC_DEMO_STUDENT_EMAIL?.trim();
        if (demoEmail) return demoEmail;
        try {
          const response = await studentFetch(`${API_BASE_URL}/students/current`);
          if (response.ok) {
            const data = await response.json().catch(() => ({}));
            return data?.student?.student_email?.trim() || null;
          }
        } catch {
          return null;
        }
      }

      return null;
    })();
  }

  const identity = await sessionPromise;
  if (!identity) sessionPromise = null;
  return identity;
}
