"use server";

import { cookies, headers } from "next/headers";
import { redirect } from "next/navigation";
import { discover, endSessionUrl } from "../auth/oidc";
import { publicUrl } from "../auth/public-url";
import { SESSION_COOKIE, portalConfig } from "./config";
import { getSession } from "./session";

const SIGNED_OUT = "/sign-in?signed_out=1";

/**
 * Clears the portal session and, where the provider offers RP-initiated logout
 * (Keycloak), ends the provider's session as well. The gateway's own provider has
 * no end-session endpoint and keeps no session of its own, so the cookie is all.
 */
export async function signOut(): Promise<void> {
  const session = await getSession();
  const store = await cookies();
  store.set(SESSION_COOKIE, "", { path: "/", maxAge: 0 });
  const config = portalConfig();
  let target: string = SIGNED_OUT;
  if (!config.mock && session?.id_token) {
    try {
      const endpoint = (await discover(config.oidc.issuer))
        .end_session_endpoint;
      const origin = (await headers()).get("origin");
      if (endpoint && (config.baseUrl ?? origin)) {
        const afterLogout = publicUrl(
          SIGNED_OUT,
          config.baseUrl,
          origin ?? "",
        ).href;
        target = endSessionUrl(endpoint, {
          idToken: session.id_token,
          clientId: config.oidc.clientId,
          afterLogout,
        }).href;
      }
    } catch {
      // The provider is unreachable: the portal session is still gone.
    }
  }
  redirect(target);
}
