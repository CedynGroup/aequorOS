/**
 * GET /auth/login — start the OIDC authorization-code flow with PKCE against
 * BoG's identity provider. The state, nonce and verifier are sealed into a
 * short-lived httpOnly cookie scoped to /auth; the browser never sees them.
 */

import { NextResponse, type NextRequest } from "next/server";
import { buildAuthorizeUrl, discover } from "@/lib/auth/oidc";
import { codeChallengeS256, createCodeVerifier, randomUrlSafe } from "@/lib/auth/pkce";
import { publicUrl } from "@/lib/auth/public-url";
import { safeReturnTo } from "@/lib/auth/return-to";
import { nowSeconds, seal } from "@/lib/auth/session-crypto";
import { OAUTH_COOKIE, portalConfig, secureCookies, sessionKey } from "@/lib/server/config";

export const dynamic = "force-dynamic";

/**
 * How long a person has from opening the sign-in page to returning signed in. The
 * first sign-in includes installing an authenticator app and saving recovery codes.
 */
const SIGN_IN_SECONDS = 60 * 60;

function back(req: NextRequest, error: string): NextResponse {
  return NextResponse.redirect(publicUrl(`/sign-in?error=${error}`, portalConfig().baseUrl, req.url), 303);
}

export async function GET(req: NextRequest) {
  const config = portalConfig();
  if (config.mock) return NextResponse.redirect(publicUrl("/sign-in", config.baseUrl, req.url), 303);

  let authorizationEndpoint: string;
  try {
    authorizationEndpoint = (await discover(config.oidc.issuer)).authorization_endpoint;
  } catch {
    return back(req, "idp_unreachable");
  }

  const state = randomUrlSafe(32);
  const nonce = randomUrlSafe(32);
  const verifier = createCodeVerifier();
  const redirectUri = publicUrl("/auth/callback", config.baseUrl, req.url).href;
  const returnTo = safeReturnTo(req.nextUrl.searchParams.get("next"));
  // A sign-in that came back without a second factor is retried once with a fresh
  // sign-in at the provider (see the callback), which asks for the code.
  const reauth = req.nextUrl.searchParams.get("reauth") === "1";

  const url = buildAuthorizeUrl({
    authorizationEndpoint,
    clientId: config.oidc.clientId,
    redirectUri,
    scope: config.oidc.scope,
    state,
    nonce,
    codeChallenge: codeChallengeS256(verifier),
    freshSignIn: reauth,
  });

  const res = NextResponse.redirect(url, 303);
  res.cookies.set(
    OAUTH_COOKIE,
    seal({ state, nonce, verifier, redirect_uri: redirectUri, return_to: returnTo, exp: nowSeconds() + SIGN_IN_SECONDS, reauth }, sessionKey(), OAUTH_COOKIE),
    { httpOnly: true, sameSite: "lax", secure: secureCookies(), path: "/auth", maxAge: SIGN_IN_SECONDS },
  );
  return res;
}
