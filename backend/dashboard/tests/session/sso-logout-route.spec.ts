import { beforeEach, describe, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";

const jwt = vi.hoisted(() => ({
  getToken: vi.fn(
    async (_options: unknown): Promise<Record<string, unknown> | null> => null,
  ),
}));
vi.mock("next-auth/jwt", () => ({ getToken: jwt.getToken }));

const auth = vi.hoisted(() => ({
  ssoEndSessionUrl: vi.fn(
    async (
      _idToken: unknown,
      _returnTo: string,
      _organization: string | null,
    ): Promise<string | null> => null,
  ),
}));
vi.mock("@/auth", () => ({ ssoEndSessionUrl: auth.ssoEndSessionUrl }));

const { POST } = await import("../../app/api/auth/sso-logout/route");

function request(): NextRequest {
  return new NextRequest("https://bank.example/api/auth/sso-logout", {
    method: "POST",
    headers: { host: "bank.example", "x-forwarded-proto": "https" },
  });
}

describe("POST /api/auth/sso-logout", () => {
  beforeEach(() => {
    jwt.getToken.mockReset();
    auth.ssoEndSessionUrl.mockReset();
  });

  it("answers the provider's sign-out URL for an SSO session", async () => {
    jwt.getToken.mockResolvedValue({
      ssoIdToken: "id-token",
      organizationId: "OR-Q4RGR5EW",
    });
    auth.ssoEndSessionUrl.mockResolvedValue("https://id.example/logout?x=1");
    const response = await POST(request());
    expect(await response.json()).toEqual({
      end_session_url: "https://id.example/logout?x=1",
    });
    expect(response.headers.get("Cache-Control")).toBe("no-store");
    expect(auth.ssoEndSessionUrl).toHaveBeenCalledWith(
      "id-token",
      "https://bank.example/login",
      "OR-Q4RGR5EW",
    );
    expect(jwt.getToken).toHaveBeenCalledWith(
      expect.objectContaining({ secureCookie: true }),
    );
  });

  it("answers nothing when the session did not come from SSO", async () => {
    jwt.getToken.mockResolvedValue(null);
    const response = await POST(request());
    expect(await response.json()).toEqual({});
    expect(auth.ssoEndSessionUrl).toHaveBeenCalledWith(
      undefined,
      "https://bank.example/login",
      null,
    );
  });
});
