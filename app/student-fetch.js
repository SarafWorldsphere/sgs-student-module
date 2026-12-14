export function studentFetch(input, options) {
  return fetch(input, { ...options, credentials: "include" });
}
