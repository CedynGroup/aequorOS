import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const calls = vi.hoisted(() => ({ backendRequest: vi.fn() }));
vi.mock("next/headers", () => ({ cookies: vi.fn() }));
vi.mock("../../lib/backendRequest", () => ({
  backendRequest: calls.backendRequest,
}));

const { fetchClientConfig } = await import("../../lib/attestation/stepUp");

describe("fetchClientConfig", () => {
  beforeEach(() => {
    calls.backendRequest.mockReset();
    calls.backendRequest.mockResolvedValue(
      Response.json({ enabled: true, issuer: "https://idp.example.test" }),
    );
    vi.stubEnv("SSO_INTERNAL_KEY", "synthetic-internal-key");
  });
  afterEach(() => vi.unstubAllEnvs());

  it("asks for the signer's own organization's client", async () => {
    await fetchClientConfig(" or-q4rgr5ew ");
    expect(String(calls.backendRequest.mock.calls[0]?.[0])).toMatch(
      /\/auth\/sso\/client-config\?organization=OR-Q4RGR5EW$/,
    );
  });

  it("names no organization when the session has none", async () => {
    await fetchClientConfig(undefined);
    expect(String(calls.backendRequest.mock.calls[0]?.[0])).toMatch(
      /\/auth\/sso\/client-config$/,
    );
  });

  it("reads SSO as off without an internal key", async () => {
    vi.stubEnv("SSO_INTERNAL_KEY", "");
    expect(await fetchClientConfig("OR-Q4RGR5EW")).toEqual({ enabled: false });
    expect(calls.backendRequest).not.toHaveBeenCalled();
  });
});
