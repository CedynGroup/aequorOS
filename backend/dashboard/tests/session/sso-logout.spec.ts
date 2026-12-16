import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  endSessionUrl,
  providerEndSessionUrl,
  readEndSessionUrl,
} from "../../lib/ssoLogout";

// The egress guard resolves DNS; these tests own the network through `fetch`, so
// the guard is reduced to "allow" and its own suite keeps covering its rules.
const outbound = vi.hoisted(() => ({
  check: vi.fn(async (_target: unknown): Promise<void> => undefined),
}));
vi.mock("../../lib/outbound", async (importOriginal) => {
  const real = await importOriginal<typeof import("../../lib/outbound")>();
  return {
    ...real,
    checkOutboundUrl: outbound.check,
    guardedFetchFor: () => (input: RequestInfo | URL, init?: RequestInit) =>
      fetch(input, init),
  };
});

const ISSUER = "https://sso.example/realms/aequoros";
const END_SESSION = `${ISSUER}/protocol/openid-connect/logout`;

const CONNECTION = {
  enabled: true,
  issuer: ISSUER,
  client_id: "aequoros-bank",
};

function provider(discovery: Record<string, unknown>) {
  return vi.fn(async (input: RequestInfo | URL) =>
    String(input) === `${ISSUER}/.well-known/openid-configuration`
      ? Response.json({ issuer: ISSUER, ...discovery })
      : new Response(null, { status: 404 }),
  );
}

describe("SSO sign-out URL", () => {
  it("carries the token hint, the client and the registered return page", () => {
    const url = new URL(
      endSessionUrl(END_SESSION, {
        idToken: "id-token",
        clientId: "aequoros-bank",
        afterLogout: "https://bank.example/login",
      }),
    );
    expect(url.origin + url.pathname).toBe(END_SESSION);
    expect(url.searchParams.get("id_token_hint")).toBe("id-token");
    expect(url.searchParams.get("client_id")).toBe("aequoros-bank");
    expect(url.searchParams.get("post_logout_redirect_uri")).toBe(
      "https://bank.example/login",
    );
  });

  it.each([
    [{ end_session_url: `${END_SESSION}?x=1` }, `${END_SESSION}?x=1`],
    [{ end_session_url: "javascript:alert(1)" }, null],
    [{ end_session_url: "not a url" }, null],
    [{}, null],
    [null, null],
  ])("the sign-out menu only follows a web address (%j)", (body, expected) => {
    expect(readEndSessionUrl(body)).toBe(expected);
  });
});

describe("providerEndSessionUrl", () => {
  beforeEach(() => {
    outbound.check.mockReset();
    outbound.check.mockImplementation(async () => undefined);
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("asks the provider to end its session after an SSO sign-in", async () => {
    vi.stubGlobal("fetch", provider({ end_session_endpoint: END_SESSION }));
    const url = await providerEndSessionUrl(
      CONNECTION,
      "id-token",
      "https://bank.example/login",
    );
    expect(url).not.toBeNull();
    const parsed = new URL(url!);
    expect(parsed.origin + parsed.pathname).toBe(END_SESSION);
    expect(parsed.searchParams.get("id_token_hint")).toBe("id-token");
    expect(parsed.searchParams.get("client_id")).toBe("aequoros-bank");
    expect(parsed.searchParams.get("post_logout_redirect_uri")).toBe(
      "https://bank.example/login",
    );
    // The provider names the endpoint, so it passes the egress guard too.
    expect(outbound.check).toHaveBeenCalledWith(END_SESSION, {
      field: "OIDC end-session endpoint",
    });
  });

  it.each([
    ["no connection", null],
    ["a switched-off connection", { ...CONNECTION, enabled: false }],
    ["a connection without an issuer", { ...CONNECTION, issuer: null }],
  ])("asks nothing of the network for %s", async (_label, config) => {
    const fetchMock = provider({ end_session_endpoint: END_SESSION });
    vi.stubGlobal("fetch", fetchMock);
    expect(
      await providerEndSessionUrl(
        config,
        "id-token",
        "https://bank.example/login",
      ),
    ).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("falls back to an AequorOS-only sign-out when the provider has no end-session endpoint", async () => {
    vi.stubGlobal("fetch", provider({}));
    expect(
      await providerEndSessionUrl(
        CONNECTION,
        "id-token",
        "https://bank.example/login",
      ),
    ).toBeNull();
  });

  it("falls back when the provider is unreachable", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        throw new TypeError("fetch failed");
      }),
    );
    expect(
      await providerEndSessionUrl(
        CONNECTION,
        "id-token",
        "https://bank.example/login",
      ),
    ).toBeNull();
  });

  it("falls back when the guard refuses the end-session endpoint", async () => {
    vi.stubGlobal(
      "fetch",
      provider({ end_session_endpoint: "http://169.254.169.254/x" }),
    );
    outbound.check.mockImplementation(async (target: unknown) => {
      if (String(target).startsWith("http://169.254.169.254"))
        throw new Error("blocked");
    });
    expect(
      await providerEndSessionUrl(
        CONNECTION,
        "id-token",
        "https://bank.example/login",
      ),
    ).toBeNull();
  });
});
