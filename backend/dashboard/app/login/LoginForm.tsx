"use client";

import { useEffect, useRef, useState } from "react";
import { signIn } from "next-auth/react";
import { useRouter, useSearchParams } from "next/navigation";
import { ArrowRight } from "lucide-react";
import { loginErrorMessage } from "./loginErrors";
import { sessionRedirect } from "../../lib/requestOrigin";

export default function LoginForm({
  ssoEnabled = false,
}: {
  ssoEnabled?: boolean;
}) {
  const router = useRouter();
  const params = useSearchParams();
  const callbackUrl = params.get("callbackUrl") ?? "/";
  // NextAuth lands failed SSO attempts back here with ?error=. The most common
  // legitimate case is a recorded access request awaiting account-admin approval.
  const ssoFailed = Boolean(params.get("error"));
  // Set by the app when it signs someone out on purpose (see lib/loginUrl.ts):
  // a grant they saved for themselves, or a session an administrator ended.
  const reason = params.get("reason");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const [ssoPending, setSsoPending] = useState(false);
  const [ssoMessage, setSsoMessage] = useState<string | null>(null);
  const emailInput = useRef<HTMLInputElement>(null);
  // An invitation email returns here as /login?organization=OR-…: start that
  // organization's sign-in at once, unless an attempt just came back failed.
  const invitedOrganization = params.get("organization");
  const autoStarted = useRef(false);

  async function startSso(choice: { email?: string; organization?: string }) {
    setSsoPending(true);
    setSsoMessage(null);
    let organizationId: string | null = null;
    try {
      const res = await fetch("/api/auth/sso-organization", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(choice),
      });
      if (res.ok) {
        organizationId = (
          (await res.json()) as { organization_id: string | null }
        ).organization_id;
      }
    } catch {
      organizationId = null;
    }
    if (!organizationId) {
      setSsoPending(false);
      setSsoMessage(
        choice.organization
          ? "This sign-in link is no longer valid. Enter your work email and choose Sign in with SSO, or ask your administrator for a new invitation."
          : "Your organization does not sign in with single sign-on here. Sign in with your email and password instead.",
      );
      return;
    }
    await signIn("sso", { callbackUrl });
  }

  function onSso() {
    const address = email.trim();
    if (!address.includes("@")) {
      setSsoMessage(
        "Enter your work email first, then choose Sign in with SSO.",
      );
      emailInput.current?.focus();
      return;
    }
    void startSso({ email: address });
  }

  useEffect(() => {
    if (!invitedOrganization || ssoFailed || autoStarted.current) return;
    autoStarted.current = true;
    void startSso({ organization: invitedOrganization });
    // startSso is stable for this purpose; run once per page load.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [invitedOrganization, ssoFailed]);

  async function onSubmit(event: React.FormEvent) {
    event.preventDefault();
    setPending(true);
    setError(null);
    const result = await signIn("credentials", {
      email,
      password,
      redirect: false,
    });
    setPending(false);
    if (result?.error) {
      setError(loginErrorMessage(result));
      return;
    }
    router.push(sessionRedirect(callbackUrl, window.location.origin));
    router.refresh();
  }

  return (
    <form onSubmit={onSubmit} className="mt-8 space-y-4">
      {reason === "access_changed" ? (
        <p
          role="status"
          className="px-3 py-2.5 border border-border rounded-md bg-surface text-caption text-slate leading-relaxed"
        >
          Your access was updated, so your previous session ended. Sign in again
          to continue with your new permissions.
        </p>
      ) : reason === "session_ended" ? (
        <p
          role="status"
          className="px-3 py-2.5 border border-border rounded-md bg-surface text-caption text-slate leading-relaxed"
        >
          Your session ended. That usually means an administrator updated your
          access, or the session expired. Sign in again to continue.
        </p>
      ) : null}
      {ssoFailed ? (
        <p
          role="status"
          className="px-3 py-2.5 border border-border rounded-md bg-surface text-caption text-slate leading-relaxed"
        >
          Single sign-on could not complete. If you just requested access, an
          administrator must approve your account before you can sign in —
          otherwise contact your administrator.
        </p>
      ) : null}
      <label className="block">
        <span className="block text-caption font-medium text-navy mb-1.5">
          Email
        </span>
        <input
          ref={emailInput}
          type="email"
          required
          autoComplete="email"
          value={email}
          onChange={(e) => setEmail(e.target.value)}
          className="w-full px-3 py-2.5 border border-border rounded-md bg-surface text-body text-navy"
        />
      </label>

      <label className="block">
        <span className="block text-caption font-medium text-navy mb-1.5">
          Password
        </span>
        <input
          type="password"
          required
          autoComplete="current-password"
          value={password}
          onChange={(e) => setPassword(e.target.value)}
          className="w-full px-3 py-2.5 border border-border rounded-md bg-surface text-body text-navy"
        />
      </label>

      {error ? (
        <p role="alert" className="text-caption text-danger">
          {error}
        </p>
      ) : null}

      <button
        type="submit"
        disabled={pending}
        className="w-full inline-flex items-center justify-center gap-2 px-4 py-3 btn-primary font-medium transition-colors disabled:opacity-60"
      >
        {pending ? "Signing in…" : "Sign in"}
        <ArrowRight size={16} aria-hidden />
      </button>

      {ssoEnabled ? (
        <>
          <div className="relative py-2 text-center">
            <span className="relative z-10 bg-surface-raised px-3 text-caption text-slate">
              or
            </span>
            <span
              className="absolute inset-x-0 top-1/2 border-t border-border-light"
              aria-hidden
            />
          </div>

          <button
            type="button"
            onClick={onSso}
            disabled={ssoPending}
            className="w-full inline-flex items-center justify-center gap-2 px-4 py-3 border border-border rounded-md bg-surface text-body font-medium text-navy transition-colors hover:bg-surface-muted disabled:opacity-60"
          >
            {ssoPending
              ? "Taking you to your organization's sign-in…"
              : "Sign in with SSO"}
          </button>
          {ssoMessage ? (
            <p role="status" className="text-caption text-slate">
              {ssoMessage}
            </p>
          ) : (
            <p className="text-caption text-slate">
              Enter your work email above, then choose Sign in with SSO.
            </p>
          )}
        </>
      ) : null}
    </form>
  );
}
