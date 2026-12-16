// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import React from "react";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const nav = vi.hoisted(() => ({
  params: new URLSearchParams(""),
  push: vi.fn(),
  refresh: vi.fn(),
}));
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: nav.push, refresh: nav.refresh }),
  useSearchParams: () => nav.params,
}));

const auth = vi.hoisted(() => ({
  signIn: vi.fn(
    async (
      _provider: string,
      _options?: Record<string, unknown>,
    ): Promise<{ error?: string; code?: string } | undefined> => undefined,
  ),
}));
vi.mock("next-auth/react", () => ({ signIn: auth.signIn }));

const { default: LoginForm } = await import("../../app/login/LoginForm");

function organizationAnswers(organizationId: string | null, ok = true) {
  const fetcher = vi.fn(
    async (_input: RequestInfo | URL, _init?: RequestInit) =>
      Response.json(
        { organization_id: organizationId },
        { status: ok ? 200 : 500 },
      ),
  );
  vi.stubGlobal("fetch", fetcher);
  return fetcher;
}

beforeEach(() => {
  nav.params = new URLSearchParams("");
  nav.push.mockReset();
  nav.refresh.mockReset();
  auth.signIn.mockReset();
  auth.signIn.mockResolvedValue(undefined);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("password sign-in", () => {
  it("signs in and goes to the requested page", async () => {
    nav.params = new URLSearchParams("callbackUrl=/liquidity");
    render(<LoginForm />);
    await userEvent.type(screen.getByLabelText("Email"), "ama@bank.example");
    await userEvent.type(screen.getByLabelText("Password"), "secret");
    await userEvent.click(screen.getByRole("button", { name: /^Sign in$/ }));
    expect(auth.signIn).toHaveBeenCalledWith("credentials", {
      email: "ama@bank.example",
      password: "secret",
      redirect: false,
    });
    await waitFor(() => expect(nav.push).toHaveBeenCalled());
    expect(String(nav.push.mock.calls[0]?.[0])).toMatch(/\/liquidity$/);
    expect(nav.refresh).toHaveBeenCalled();
  });

  it("shows why a sign-in was refused and stays on the page", async () => {
    auth.signIn.mockResolvedValue({ error: "CredentialsSignin" });
    render(<LoginForm />);
    await userEvent.type(screen.getByLabelText("Email"), "ama@bank.example");
    await userEvent.type(screen.getByLabelText("Password"), "wrong");
    await userEvent.click(screen.getByRole("button", { name: /^Sign in$/ }));
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(nav.push).not.toHaveBeenCalled();
  });

  it("offers no SSO button when the bank has no SSO", () => {
    render(<LoginForm />);
    expect(
      screen.queryByRole("button", { name: "Sign in with SSO" }),
    ).not.toBeInTheDocument();
  });
});

describe("notices", () => {
  it.each([
    ["reason=access_changed", /Your access was updated/],
    ["reason=session_ended", /Your session ended/],
    ["error=AccessDenied", /Single sign-on could not complete/],
  ])("%s explains itself", (query, text) => {
    nav.params = new URLSearchParams(query);
    organizationAnswers(null);
    render(<LoginForm ssoEnabled />);
    expect(screen.getByText(text)).toBeInTheDocument();
  });
});

describe("single sign-on", () => {
  it("asks for a work email before starting", async () => {
    const fetcher = organizationAnswers("OR-Q4RGR5EW");
    render(<LoginForm ssoEnabled />);
    expect(
      screen.getByText(
        "Enter your work email above, then choose Sign in with SSO.",
      ),
    ).toBeInTheDocument();
    await userEvent.click(
      screen.getByRole("button", { name: "Sign in with SSO" }),
    );
    expect(screen.getByRole("status")).toHaveTextContent(
      "Enter your work email first, then choose Sign in with SSO.",
    );
    expect(screen.getByLabelText("Email")).toHaveFocus();
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("starts the organization's sign-in found from the email domain", async () => {
    nav.params = new URLSearchParams("callbackUrl=/capital");
    const fetcher = organizationAnswers("OR-Q4RGR5EW");
    render(<LoginForm ssoEnabled />);
    await userEvent.type(screen.getByLabelText("Email"), " ama@bank.example ");
    await userEvent.click(
      screen.getByRole("button", { name: "Sign in with SSO" }),
    );
    await waitFor(() =>
      expect(auth.signIn).toHaveBeenCalledWith("sso", {
        callbackUrl: "/capital",
      }),
    );
    expect(fetcher.mock.calls[0]?.[0]).toBe("/api/auth/sso-organization");
    expect(JSON.parse(String(fetcher.mock.calls[0]?.[1]?.body))).toEqual({
      email: "ama@bank.example",
    });
    expect(
      screen.getByRole("button", {
        name: "Taking you to your organization's sign-in…",
      }),
    ).toBeDisabled();
  });

  it("offers the password when the domain has no SSO here", async () => {
    organizationAnswers(null);
    render(<LoginForm ssoEnabled />);
    await userEvent.type(
      screen.getByLabelText("Email"),
      "kofi@elsewhere.example",
    );
    await userEvent.click(
      screen.getByRole("button", { name: "Sign in with SSO" }),
    );
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Your organization does not sign in with single sign-on here.",
    );
    expect(auth.signIn).not.toHaveBeenCalled();
    expect(
      screen.getByRole("button", { name: "Sign in with SSO" }),
    ).toBeEnabled();
  });

  it("treats an unreachable sign-in service as no SSO", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        throw new TypeError("fetch failed");
      }),
    );
    render(<LoginForm ssoEnabled />);
    await userEvent.type(screen.getByLabelText("Email"), "ama@bank.example");
    await userEvent.click(
      screen.getByRole("button", { name: "Sign in with SSO" }),
    );
    expect(await screen.findByRole("status")).toHaveTextContent(
      "does not sign in with single sign-on here",
    );
    expect(auth.signIn).not.toHaveBeenCalled();
  });

  it("starts an invitation's organization at once", async () => {
    nav.params = new URLSearchParams("organization=OR-Q4RGR5EW");
    const fetcher = organizationAnswers("OR-Q4RGR5EW");
    render(<LoginForm ssoEnabled />);
    await waitFor(() =>
      expect(auth.signIn).toHaveBeenCalledWith("sso", { callbackUrl: "/" }),
    );
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(JSON.parse(String(fetcher.mock.calls[0]?.[1]?.body))).toEqual({
      organization: "OR-Q4RGR5EW",
    });
  });

  it("explains an invitation link that no longer works", async () => {
    nav.params = new URLSearchParams("organization=OR-AAAAAAAA");
    organizationAnswers(null, false);
    render(<LoginForm ssoEnabled />);
    expect(await screen.findByRole("status")).toHaveTextContent(
      "This sign-in link is no longer valid.",
    );
    expect(auth.signIn).not.toHaveBeenCalled();
  });

  it("does not retry an invitation's sign-in that just came back failed", () => {
    nav.params = new URLSearchParams(
      "organization=OR-Q4RGR5EW&error=OAuthCallback",
    );
    const fetcher = organizationAnswers("OR-Q4RGR5EW");
    render(<LoginForm ssoEnabled />);
    expect(fetcher).not.toHaveBeenCalled();
    expect(auth.signIn).not.toHaveBeenCalled();
  });
});
