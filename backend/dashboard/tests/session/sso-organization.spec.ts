import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";
import {
  SSO_ORGANIZATION_COOKIE,
  normalizeOrganizationId,
} from "../../lib/ssoOrganization";

const auth = vi.hoisted(() => ({
  fetchSsoConfig: vi.fn(
    async (_organization?: string | null) =>
      null as { enabled: boolean } | null,
  ),
}));
vi.mock("@/auth", () => ({ fetchSsoConfig: auth.fetchSsoConfig }));

const { POST } = await import("../../app/api/auth/sso-organization/route");

function request(body: unknown): NextRequest {
  return new NextRequest("https://bank.example/api/auth/sso-organization", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      host: "bank.example",
      "x-forwarded-proto": "https",
    },
    body: JSON.stringify(body),
  });
}

describe("normalizeOrganizationId", () => {
  it.each([
    ["OR-Q4RGR5EW", "OR-Q4RGR5EW"],
    [" or-q4rgr5ew ", "OR-Q4RGR5EW"],
    ["OR-123", null],
    ["BK-Q4RGR5EW", null],
    ["", null],
    [null, null],
  ])("%j → %j", (value, expected) => {
    expect(normalizeOrganizationId(value)).toBe(expected);
  });
});

describe("POST /api/auth/sso-organization", () => {
  beforeEach(() => {
    auth.fetchSsoConfig.mockReset();
    auth.fetchSsoConfig.mockImplementation(async (organization) =>
      organization === "OR-Q4RGR5EW" ? { enabled: true } : null,
    );
  });
  afterEach(() => vi.unstubAllGlobals());

  it("remembers the organization an email domain signs in with", async () => {
    const discover = vi.fn(async (_input: RequestInfo | URL) =>
      Response.json({ organization_id: "OR-Q4RGR5EW" }),
    );
    vi.stubGlobal("fetch", discover);
    const response = await POST(request({ email: "ama@bank.example" }));
    expect(await response.json()).toEqual({ organization_id: "OR-Q4RGR5EW" });
    expect(String(discover.mock.calls[0]?.[0])).toMatch(
      /\/auth\/sso\/discover$/,
    );
    const cookie = response.cookies.get(SSO_ORGANIZATION_COOKIE);
    expect(cookie?.value).toBe("OR-Q4RGR5EW");
    expect(cookie?.httpOnly).toBe(true);
    expect(cookie?.secure).toBe(true);
  });

  it("starts an invited organization's sign-in without asking for an email", async () => {
    const discover = vi.fn();
    vi.stubGlobal("fetch", discover);
    const response = await POST(request({ organization: "or-q4rgr5ew" }));
    expect(await response.json()).toEqual({ organization_id: "OR-Q4RGR5EW" });
    expect(discover).not.toHaveBeenCalled();
  });

  it("forgets the choice when the domain signs in with no SSO here", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json({ organization_id: null })),
    );
    const response = await POST(request({ email: "kofi@elsewhere.example" }));
    expect(await response.json()).toEqual({ organization_id: null });
    expect(response.cookies.get(SSO_ORGANIZATION_COOKIE)?.value).toBe("");
  });

  it("refuses an organization whose sign-in cannot start", async () => {
    const response = await POST(request({ organization: "OR-AAAAAAAA" }));
    expect(await response.json()).toEqual({ organization_id: null });
  });

  it("treats an unreachable backend as no SSO", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        throw new TypeError("fetch failed");
      }),
    );
    const response = await POST(request({ email: "ama@bank.example" }));
    expect(await response.json()).toEqual({ organization_id: null });
  });
  it("treats a refused discovery as no SSO", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(null, { status: 503 })),
    );
    const response = await POST(request({ email: "ama@bank.example" }));
    expect(await response.json()).toEqual({ organization_id: null });
  });

  it("refuses a body that is not JSON", async () => {
    const response = await POST(
      new NextRequest("https://bank.example/api/auth/sso-organization", {
        method: "POST",
        headers: { "Content-Type": "application/json", host: "bank.example" },
        body: "{not json",
      }),
    );
    expect(response.status).toBe(400);
    expect(await response.json()).toEqual({ error: "invalid_body" });
  });
});
