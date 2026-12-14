const dateParts = new Intl.DateTimeFormat("en-IN", {
  day: "2-digit",
  month: "2-digit",
  year: "numeric"
});

const time = new Intl.DateTimeFormat("en-IN", {
  hour: "2-digit",
  minute: "2-digit"
});

export function formatDate(value, empty = "-") {
  if (!value) return empty;
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return empty;

  // A database date has no timezone. Keep its calendar day as supplied.
  if (typeof value === "string" && /^\d{4}-\d{2}-\d{2}$/.test(value)) {
    return value.split("-").reverse().join("-");
  }

  const parts = Object.fromEntries(dateParts.formatToParts(date).map(({ type, value }) => [type, value]));
  return `${parts.day}-${parts.month}-${parts.year}`;
}

export function formatDateTime(value) {
  const formattedDate = formatDate(value);
  return formattedDate === "-" ? formattedDate : `${formattedDate}, ${time.format(new Date(value))}`;
}
