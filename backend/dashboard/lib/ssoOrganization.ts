/**
 * Which organization's single sign-on the login page starts.
 *
 * Several organizations can each sign in through their own identity provider
 * client. Before the browser is sent anywhere, the dashboard must know which one:
 * from the person's work email domain, or from the invitation link they followed
 * (`/login?organization=OR-…`). The answer is kept in an httpOnly cookie that the
 * NextAuth handler reads to build the "sso" provider for that organization.
 *
 * The cookie only decides where the browser is sent. Which tenant the sign-in
 * lands in is still decided by the backend from the verified token's issuer and
 * audience, so a forged cookie can at most start a sign-in that then fails.
 */

export const SSO_ORGANIZATION_COOKIE = "aq_sso_org";

/** Kept for a month, so a returning person goes straight to their organization. */
export const SSO_ORGANIZATION_MAX_AGE_SECONDS = 30 * 24 * 60 * 60;

const ORGANIZATION_ID = /^OR-[0-9A-Z]{8}$/;

/** The organization id in canonical form, or null when it is not one. */
export function normalizeOrganizationId(
  value: string | null | undefined,
): string | null {
  const candidate = (value ?? "").trim().toUpperCase();
  return ORGANIZATION_ID.test(candidate) ? candidate : null;
}
