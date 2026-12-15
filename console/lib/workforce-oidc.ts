/** Google policy may be exercised with a stand-in issuer only on local/test. */
export function usesGooglePolicy(
  issuer: string,
  env: Readonly<Record<string, string | undefined>> = process.env,
): boolean {
  const testMode = ["1", "true", "yes", "on"].includes(
    env.OPERATOR_OIDC_GOOGLE_POLICY_TEST_MODE?.trim().toLowerCase() ?? "",
  );
  if (testMode && !["local", "test"].includes(env.APP_ENV ?? "")) {
    throw new Error(
      "OPERATOR_OIDC_GOOGLE_POLICY_TEST_MODE is limited to local/test.",
    );
  }
  return issuer === "https://accounts.google.com" || testMode;
}

export function oidcSessionMaxAge(
  issuer: string,
  env: Readonly<Record<string, string | undefined>> = process.env,
): number {
  if (!usesGooglePolicy(issuer, env)) return 0;
  const raw = env.OPERATOR_OIDC_SESSION_MAX_AGE_SECONDS?.trim();
  if (!raw || raw === "0") return 0;
  const seconds = Number(raw);
  if (!Number.isInteger(seconds) || seconds < 1 || seconds > 43200) {
    throw new Error("Invalid OPERATOR_OIDC_SESSION_MAX_AGE_SECONDS.");
  }
  return seconds;
}

export function applyWorkforcePolicy(
  url: URL,
  issuer: string,
  env: Readonly<Record<string, string | undefined>> = process.env,
): void {
  if (!usesGooglePolicy(issuer, env)) return;
  const domain = env.OPERATOR_OIDC_ALLOWED_DOMAIN?.trim() || "aequoros.com";
  url.searchParams.set("hd", domain);
}

/** Cookie expiry mirrors the API's cap on the signed token's original iat. */
export function oidcSessionExpiry(
  exp: number,
  issued: unknown,
  limit: number,
  now = Math.floor(Date.now() / 1000),
): number | null {
  if (!limit) return exp > now ? exp : null;
  if (
    typeof issued !== "number" ||
    !Number.isInteger(issued) ||
    issued < 0 ||
    issued > now
  ) {
    return null;
  }
  const expires = Math.min(exp, issued + limit);
  return expires > now ? expires : null;
}

/**
 * Where to send the browser so the identity provider's own session ends too.
 *
 * Clearing the console cookie alone leaves the provider's session alive, so the next
 * "Sign in" would come straight back without a password or code. The ID token is the
 * hint the provider needs to end the right session without asking.
 */
export function endSessionUrl(
  endpoint: string,
  input: { idToken: string; clientId: string; afterLogout: string },
): string {
  const url = new URL(endpoint);
  url.searchParams.set("id_token_hint", input.idToken);
  url.searchParams.set("client_id", input.clientId);
  url.searchParams.set("post_logout_redirect_uri", input.afterLogout);
  return url.toString();
}

/** RFC 8176 ``amr`` values that prove a second factor (same set as the operator API). */
const SECOND_FACTOR_METHODS = new Set(["otp", "hwk", "swk"]);

export function hasSecondFactor(
  claims: Readonly<Record<string, unknown>>,
): boolean {
  const amr = claims.amr;
  if (!Array.isArray(amr)) return false;
  // An explicit "mfa", or a password together with a possession factor; a single
  // method such as "otp" or "hwk" alone is one factor, not two.
  const methods = amr.filter((m): m is string => typeof m === "string");
  return (
    methods.includes("mfa") ||
    (methods.includes("pwd") &&
      methods.some((m) => SECOND_FACTOR_METHODS.has(m)))
  );
}

/**
 * Whether a sign-in from this issuer must carry a second factor in ``amr``. Google is
 * checked by its own policy instead; every other provider (Keycloak) must, unless the
 * operator API was told otherwise for local work.
 */
export function secondFactorRequired(
  issuer: string,
  env: Readonly<Record<string, string | undefined>> = process.env,
): boolean {
  if (usesGooglePolicy(issuer, env)) return false;
  return (
    env.OPERATOR_OIDC_REQUIRE_SECOND_FACTOR?.trim().toLowerCase() !== "false"
  );
}
