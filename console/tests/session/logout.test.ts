import assert from "node:assert/strict";
import { createServer } from "node:http";
import { registerHooks } from "node:module";
import { resolve } from "node:path";
import test from "node:test";
import { NextRequest } from "next/server";
import { encodeCookie, SESSION_COOKIE } from "../../lib/server-auth";
import { endSessionUrl } from "../../lib/workforce-oidc";

registerHooks({
  resolve(specifier, context, nextResolve) {
    return nextResolve(
      specifier.startsWith("@/")
        ? `${resolve(__dirname, "../..", specifier.slice(2))}.js`
        : specifier,
      context,
    );
  },
});

const envKeys = [
  "OPERATOR_OIDC_ISSUER",
  "OPERATOR_OIDC_CLIENT_ID",
  "NODE_ENV",
  "TLS_ALLOW_PLAINTEXT",
  "CONSOLE_BASE_URL",
];

async function withProvider(
  discovery: Record<string, string>,
  run: (issuer: string) => Promise<void>,
) {
  let issuer = "";
  const server = createServer((_req, res) => {
    res.setHeader("Content-Type", "application/json");
    res.end(
      JSON.stringify({ issuer, ...discovery }).replaceAll("ISSUER", issuer),
    );
  });
  await new Promise<void>((done) => server.listen(0, "127.0.0.1", done));
  const address = server.address();
  assert.ok(address && typeof address !== "string");
  issuer = `http://127.0.0.1:${address.port}`;
  const saved = envKeys.map((key) => process.env[key]);
  Object.assign(process.env, {
    NODE_ENV: "test",
    TLS_ALLOW_PLAINTEXT: "1",
    CONSOLE_BASE_URL: "http://console.example",
    OPERATOR_OIDC_ISSUER: issuer,
    OPERATOR_OIDC_CLIENT_ID: "aequoros-console",
  });
  try {
    await run(issuer);
  } finally {
    envKeys.forEach((key, index) => {
      if (saved[index] === undefined) delete process.env[key];
      else process.env[key] = saved[index];
    });
    await new Promise<void>((done) => server.close(() => done()));
  }
}

function signedIn(): NextRequest {
  const req = new NextRequest("http://console.example/api/auth/logout", {
    method: "POST",
  });
  req.cookies.set(
    SESSION_COOKIE,
    encodeCookie({
      id_token: "fixture-id-token",
      email: "a@aequoros.com",
      exp: 1,
      mode: "oidc",
    }),
  );
  return req;
}

test("the end-session URL carries the token hint, client and return page", () => {
  const url = new URL(
    endSessionUrl(
      "https://sso.example/realms/aequoros/protocol/openid-connect/logout",
      {
        idToken: "tok",
        clientId: "aequoros-console",
        afterLogout: "https://console.example/login",
      },
    ),
  );
  assert.equal(
    url.origin + url.pathname,
    "https://sso.example/realms/aequoros/protocol/openid-connect/logout",
  );
  assert.equal(url.searchParams.get("id_token_hint"), "tok");
  assert.equal(url.searchParams.get("client_id"), "aequoros-console");
  assert.equal(
    url.searchParams.get("post_logout_redirect_uri"),
    "https://console.example/login",
  );
});

test("signing out with Keycloak ends its session too", async () => {
  await withProvider(
    {
      authorization_endpoint: "ISSUER/auth",
      token_endpoint: "ISSUER/token",
      end_session_endpoint: "ISSUER/logout",
    },
    async (issuer) => {
      const { POST } = await import("../../app/api/auth/logout/route");
      const res = await POST(signedIn());
      const body = (await res.json()) as {
        ok: boolean;
        end_session_url?: string;
      };
      assert.equal(body.ok, true);
      assert.ok(body.end_session_url);
      const url = new URL(body.end_session_url);
      assert.equal(url.origin + url.pathname, `${issuer}/logout`);
      assert.equal(url.searchParams.get("id_token_hint"), "fixture-id-token");
      assert.equal(
        url.searchParams.get("post_logout_redirect_uri"),
        "http://console.example/login",
      );
      // The console cookie is cleared either way.
      assert.equal(res.cookies.get(SESSION_COOKIE)?.value, "");
    },
  );
});

test("a provider without RP-initiated logout (Google) only clears the cookie", async () => {
  await withProvider(
    { authorization_endpoint: "ISSUER/auth", token_endpoint: "ISSUER/token" },
    async () => {
      const { POST } = await import("../../app/api/auth/logout/route");
      const res = await POST(signedIn());
      assert.deepEqual(await res.json(), { ok: true });
      assert.equal(res.cookies.get(SESSION_COOKIE)?.value, "");
    },
  );
});
