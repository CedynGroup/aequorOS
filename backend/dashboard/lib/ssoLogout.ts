import { checkOutboundUrl, guardedFetchFor } from "./outbound";

/**
 * RP-initiated logout (OpenID Connect RP-Initiated Logout 1.0): the URL that asks
 * the SSO provider to end its session and send the browser back to `afterLogout`,
 * which must be registered with the provider (`/login` for the bank client).
 */
export function endSessionUrl(
  endpoint: string,
  input: { idToken: string; clientId: string; afterLogout: string },
): string {
  const url = new URL(endpoint);
  url.searchParams.set("id_token_hint", input.idToken);
  url.searchParams.set("client_id", input.clientId);
  url.searchParams.set("post_logout_redirect_uri", input.afterLogout);
  return url.href;
}

/** Read the sign-out answer; anything but an https/http URL is ignored. */
export function readEndSessionUrl(body: unknown): string | null {
  if (typeof body !== "object" || body === null) return null;
  const value = (body as { end_session_url?: unknown }).end_session_url;
  if (typeof value !== "string") return null;
  try {
    const url = new URL(value);
    return url.protocol === "https:" || url.protocol === "http:"
      ? url.href
      : null;
  } catch {
    return null;
  }
}

/**
 * The provider's end-session URL for this sign-in, or null when the connection
 * is off or the provider offers no RP-initiated logout.
 *
 * Discovery goes through the egress guard like every other server-side OIDC
 * fetch. The end-session URL is not fetched here (the browser navigates to it),
 * but the discovery document names it, so it is held to the same rule.
 */
export async function providerEndSessionUrl(
  config: {
    enabled: boolean;
    issuer?: string | null;
    client_id?: string | null;
  } | null,
  idToken: string,
  afterLogout: string,
): Promise<string | null> {
  if (!config?.enabled || !config.issuer || !config.client_id) return null;
  try {
    const discovery = await guardedFetchFor("OIDC endpoint")(
      `${config.issuer.replace(/\/+$/, "")}/.well-known/openid-configuration`,
      { cache: "no-store", signal: AbortSignal.timeout(3000) },
    );
    if (!discovery.ok) return null;
    const endpoint = (
      (await discovery.json()) as { end_session_endpoint?: unknown }
    ).end_session_endpoint;
    if (typeof endpoint !== "string" || !endpoint) return null;
    await checkOutboundUrl(endpoint, { field: "OIDC end-session endpoint" });
    return endSessionUrl(endpoint, {
      idToken,
      clientId: config.client_id,
      afterLogout,
    });
  } catch {
    // Provider unreachable or its endpoint refused: AequorOS's own session still
    // ends; the provider's ends at its idle timeout.
    return null;
  }
}
