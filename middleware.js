import { NextResponse } from "next/server";

function redirectToLogin(request) {
  const loginUrl = new URL(process.env.NEXT_PUBLIC_LOGIN_URL?.trim() || "/", request.url);
  const response = NextResponse.redirect(loginUrl);
  response.headers.set("Cache-Control", "no-store");
  return response;
}

export async function middleware(request) {
  const hasSessionCookie = request.cookies.getAll().some(({ name, value }) =>
    /^(?:__Secure-)?authjs\.session-token(?:\.\d+)?$/.test(name) && value
  );
  if (!hasSessionCookie) return redirectToLogin(request);

  const profileUrl = process.env.STUDENT_PROFILE_AUTH_URL ||
    "http://127.0.0.1:8004/students/current";
  try {
    const response = await fetch(profileUrl, {
      headers: { Cookie: request.headers.get("cookie") || "" },
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(8000),
    });
    await response.body?.cancel();
    if (response.ok) return NextResponse.next();
    if ([401, 403, 404].includes(response.status)) return redirectToLogin(request);
  } catch {
    // A verification failure must leave the dashboard closed.
  }

  return new NextResponse("Student sign-in verification is temporarily unavailable.", {
    status: 503,
    headers: { "Cache-Control": "no-store" },
  });
}

export const config = {
  matcher: ["/", "/((?!api/|_next/|.*\\.[^/]+$).*)"],
};
