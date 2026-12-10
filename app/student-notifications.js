import { getApiBaseUrl } from "./api-base-url";

const API_BASE_URL = getApiBaseUrl();
let notificationRequest = null;

export function loadStudentNotifications() {
  if (!notificationRequest) {
    notificationRequest = fetch(
      `${API_BASE_URL}/notifications`,
      { cache: "no-store", credentials: "include" }
    ).then(async (response) => {
      const data = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw new Error(typeof data.detail === "string" ? data.detail : "Unable to load notifications.");
      }
      return data;
    }).finally(() => {
      notificationRequest = null;
    });
  }

  return notificationRequest;
}
