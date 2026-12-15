/**
 * POST /api/auth/sso-logout — the SSO provider's end-session URL for the signed-in
 * user, called by the sign-out menu just before it clears the AequorOS session.
 *
 * Answers `{ end_session_url }` when the session came from SSO and the provider
 * supports RP-initiated logout, otherwise `{}`; the caller then signs out as
 * before. The ID token stays server-side until this moment and travels only as
 * the `id_token_hint` the provider asks for.
 */

import { NextResponse, type NextRequest } from "next/server";
import { getToken } from "next-auth/jwt";
import { ssoEndSessionUrl } from "@/auth";
import { requestOrigin } from "@/lib/requestOrigin";

export const dynamic = "force-dynamic";

export async function POST(req: NextRequest): Promise<NextResponse> {
  const origin = requestOrigin(req);
  const token = await getToken({
    req,
    secret: process.env.AUTH_SECRET,
    secureCookie: origin.startsWith("https://"),
  });
  const url = await ssoEndSessionUrl(
    token?.ssoIdToken,
    `${origin}/login`,
    typeof token?.organizationId === "string" ? token.organizationId : null,
  );
  return NextResponse.json(url ? { end_session_url: url } : {}, {
    headers: { "Cache-Control": "no-store" },
  });
}
