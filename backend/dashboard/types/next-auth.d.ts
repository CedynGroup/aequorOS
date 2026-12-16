import type { DefaultSession } from "next-auth";

declare module "next-auth" {
  interface Session {
    accessToken?: string;
    /** Set when a silent token refresh failed — the UI should force re-login. */
    error?: "RefreshTokenError";
    user: {
      organizationId?: string;
      roles?: string[];
      authorizationVersion?: number;
    } & DefaultSession["user"];
  }

  interface User {
    organizationId?: string;
    roles?: string[];
    authorizationVersion?: number;
    accessToken?: string;
    refreshToken?: string;
  }
}

declare module "next-auth/jwt" {
  interface JWT {
    accessToken?: string;
    refreshToken?: string;
    /** Epoch ms at which `accessToken` expires (from its `exp` claim). */
    accessTokenExpires?: number;
    organizationId?: string;
    roles?: string[];
    authorizationVersion?: number;
    /** Set when a silent token refresh failed — the UI should force re-login. */
    error?: "RefreshTokenError";
    /**
     * The identity provider's ID token from an SSO sign-in. Server-side only (the
     * session callback never copies it): it is the `id_token_hint` that lets
     * sign-out end the provider's session too.
     */
    ssoIdToken?: string;
  }
}
