/**
 * Node tests for enrolling a bank on the reporting gateway from the console.
 *
 * What is being protected: the console once showed a bank as enrolled when the
 * gateway held no record of it. Only an active connection may look healthy, staff
 * must be told why a scheduled renewal does not cover a bank, and the change
 * controls must open only in a session for that bank that allows changes.
 *
 * Run by `pnpm --filter @aequoros/console test`.
 */

import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import {
  approveReportingGatewayEnrolment,
  requestReportingGatewayEnrolment,
  type GatewayChange,
  type InspectorSession,
} from "../../lib/api";
import {
  CONNECTION_STATE,
  RENEWAL_COVERAGE,
  isOpen,
  mayChangeBank,
} from "../../lib/gateway-enrolment";

const NOW = Date.parse("2026-12-14T12:00:00Z");
const realFetch = globalThis.fetch;

afterEach(() => {
  globalThis.fetch = realFetch;
});

function session(overrides: Partial<InspectorSession> = {}): InspectorSession {
  return {
    session_id: "s-1",
    organization_id: "OR-TEST0001",
    bank_id: "BK-TEST0001",
    mode: "consent",
    read_only: false,
    started_by: "staff@example.test",
    started_at: "2026-12-14T11:50:00Z",
    expires_at: "2026-12-14T12:20:00Z",
    reason: "Enrolment",
    ended_at: null,
    ended_by: null,
    ...overrides,
  };
}

test("only an active connection is shown as healthy", () => {
  const healthy = Object.entries(CONNECTION_STATE)
    .filter(([, shown]) => shown.tone === "ok")
    .map(([state]) => state);
  assert.deepEqual(healthy, ["active"]);
});

test("each reason a renewal is not covering a bank reads differently", () => {
  const texts = Object.values(RENEWAL_COVERAGE);
  assert.equal(new Set(texts).size, texts.length);
  assert.match(RENEWAL_COVERAGE.other_gateway, /different gateway/);
});

test("changes open only in a live session for this bank that allows them", () => {
  const may = (s: InspectorSession) => mayChangeBank([s], "BK-TEST0001", NOW);
  assert.equal(may(session()), true);
  assert.equal(may(session({ read_only: true })), false);
  assert.equal(may(session({ bank_id: "BK-OTHER001" })), false);
  assert.equal(may(session({ expires_at: "2026-12-14T11:59:00Z" })), false);
  assert.equal(may(session({ ended_at: "2026-12-14T11:55:00Z" })), false);
  assert.equal(mayChangeBank([], "BK-TEST0001", NOW), false);
});

test("a request stays open until it is decided", () => {
  const change = (status: GatewayChange["status"]) =>
    ({ status }) as GatewayChange;
  assert.equal(isOpen(change("pending")), true);
  assert.equal(isOpen(change("carrying_out")), true);
  for (const status of ["approved", "declined", "withdrawn", "expired"] as const)
    assert.equal(isOpen(change(status)), false);
  assert.equal(isOpen(null), false);
});

test("asking and approving are separate calls to the staff API", async () => {
  const calls: { url: string; body: unknown }[] = [];
  globalThis.fetch = (async (url: string | URL | Request, init?: RequestInit) => {
    calls.push({ url: String(url), body: JSON.parse(String(init?.body)) });
    return new Response("{}", {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  }) as typeof fetch;
  const contacts = [{ role: "Compliance", name: "Ama", email: "a@b.test" }];
  await requestReportingGatewayEnrolment("OR-1", "BK-1", {
    institution_code: null,
    contacts,
    reason: "Onboarding",
  });
  await approveReportingGatewayEnrolment("OR-1", "BK-1", "req-1", null);
  assert.match(calls[0].url, /\/reporting-gateway\/enrolment-requests$/);
  assert.deepEqual(calls[0].body, {
    institution_code: null,
    contacts,
    reason: "Onboarding",
  });
  assert.match(calls[1].url, /\/enrolment-requests\/req-1\/approve$/);
});
