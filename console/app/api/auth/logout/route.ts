/**
 * POST /api/auth/logout — end the workforce session.
 *
 * Clears the console cookie and, when the identity provider supports RP-initiated
 * logout (Keycloak does; Google does not), answers with the provider's end-session
 * URL so the browser ends that session as well. Without it the next "Sign in" would
 * return straight away, with no password or authenticator code.
 */

import { NextResponse, type NextRequest } from "next/server";
import {
  SESSION_COOKIE,
  consoleBaseUrl,
  decodeCookie,
  discover,
  oidcEnv,
  type OperatorSession,
} from "@/lib/server-auth";
import { endSessionUrl } from "@/lib/workforce-oidc";

export const dynamic = "force-dynamic";

export async function POST(req: NextRequest) {
  const session = decodeCookie<OperatorSession>(
    req.cookies.get(SESSION_COOKIE)?.value,
  );
  const env = oidcEnv();
  let end_session_url: string | undefined;
  if (env && session?.id_token) {
    try {
      const endpoint = (await discover(env.issuer)).end_session_endpoint;
      if (endpoint) {
        end_session_url = endSessionUrl(endpoint, {
          idToken: session.id_token,
          clientId: env.clientId,
          afterLogout: `${consoleBaseUrl(req)}/login`,
        });
      }
    } catch {
      // Provider unreachable: the console session still ends; the provider's own
      // session ends at its idle timeout.
    }
  }
  const res = NextResponse.json(
    end_session_url ? { ok: true, end_session_url } : { ok: true },
  );
  res.cookies.delete(SESSION_COOKIE);
  return res;
}
