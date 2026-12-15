/**
 * POST /api/auth/sso-organization — choose which organization's single sign-on
 * the login page starts.
 *
 * Body: `{ email }` (the person's work email; its domain names the organization)
 * or `{ organization }` (from an invitation link, `/login?organization=OR-…`).
 * Answers `{ organization_id }` and sets the routing cookie when that
 * organization signs in with SSO, otherwise `{ organization_id: null }` and
 * clears it, so the page can offer email and password instead.
 *
 * The cookie only chooses where the browser is sent; see lib/ssoOrganization.ts.
 */

import { NextResponse, type NextRequest } from "next/server";
import { fetchSsoConfig } from "@/auth";
import { requestOrigin } from "@/lib/requestOrigin";
import {
  SSO_ORGANIZATION_COOKIE,
  SSO_ORGANIZATION_MAX_AGE_SECONDS,
  normalizeOrganizationId,
} from "@/lib/ssoOrganization";

export const dynamic = "force-dynamic";

const apiOrigin = (
  process.env.NEXT_PUBLIC_RISK_API_BASE_URL ?? "http://localhost:8000"
).replace(/\/api\/v1\/?$/, "");

async function discover(email: string): Promise<string | null> {
  try {
    const res = await fetch(`${apiOrigin}/api/v1/auth/sso/discover`, {
      redirect: "error",
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email }),
      cache: "no-store",
      signal: AbortSignal.timeout(3000),
    });
    if (!res.ok) return null;
    const body = (await res.json()) as { organization_id?: string | null };
    return normalizeOrganizationId(body.organization_id);
  } catch {
    return null;
  }
}

export async function POST(req: NextRequest): Promise<NextResponse> {
  let body: { email?: unknown; organization?: unknown } = {};
  try {
    body = (await req.json()) as typeof body;
  } catch {
    return NextResponse.json({ error: "invalid_body" }, { status: 400 });
  }
  const email = typeof body.email === "string" ? body.email.trim() : "";
  const named =
    typeof body.organization === "string"
      ? normalizeOrganizationId(body.organization)
      : null;
  const candidate =
    named ?? (email.includes("@") ? await discover(email) : null);
  // Only an organization whose sign-in can actually start is remembered.
  const config = candidate ? await fetchSsoConfig(candidate) : null;
  const organizationId = config?.enabled ? candidate : null;

  const response = NextResponse.json(
    { organization_id: organizationId },
    { headers: { "Cache-Control": "no-store" } },
  );
  const secure = requestOrigin(req).startsWith("https://");
  if (organizationId) {
    response.cookies.set(SSO_ORGANIZATION_COOKIE, organizationId, {
      httpOnly: true,
      sameSite: "lax",
      secure,
      path: "/",
      maxAge: SSO_ORGANIZATION_MAX_AGE_SECONDS,
    });
  } else {
    response.cookies.delete(SSO_ORGANIZATION_COOKIE);
  }
  return response;
}
