/**
 * What the console says about a bank's standing on the reporting gateway.
 *
 * Pure: the labels and the decision of who may act are made here, so they can be
 * tested without a DOM.
 */

import type {
  GatewayChange,
  GatewayChangeStatus,
  GatewayConnectionState,
  GatewayRenewalCoverage,
  InspectorSession,
} from "./api";

type Tone = "ok" | "warn" | "crit" | "accent" | "neutral";

export const CONNECTION_STATE: Record<
  GatewayConnectionState,
  { label: string; tone: Tone }
> = {
  not_enrolled: { label: "Not enrolled", tone: "neutral" },
  pending: { label: "Pending · connection not tested", tone: "warn" },
  active: { label: "Active", tone: "ok" },
  suspended: { label: "Suspended", tone: "crit" },
  not_on_gateway: { label: "Not on the gateway", tone: "crit" },
  out_of_step: { label: "Needs enrolling again", tone: "crit" },
  unconfirmed: { label: "Could not check with the gateway", tone: "warn" },
};

/** Why the scheduled certificate check does or does not cover the bank. */
export const RENEWAL_COVERAGE: Record<GatewayRenewalCoverage, string> = {
  running: "Running",
  awaiting_first_check: "On · waiting for its first check",
  overdue: "Overdue · the scheduled check has not run when it should have",
  switched_off: "Switched off · renew the certificate here before it is due",
  other_gateway:
    "Not covering this bank · it was enrolled on a different gateway. Enrol it again.",
};

export const CHANGE_STATUS: Record<
  GatewayChangeStatus,
  { label: string; tone: Tone }
> = {
  pending: { label: "Waiting for approval", tone: "accent" },
  carrying_out: { label: "Being carried out", tone: "accent" },
  approved: { label: "Approved", tone: "ok" },
  declined: { label: "Declined", tone: "warn" },
  withdrawn: { label: "Withdrawn", tone: "neutral" },
  expired: { label: "Not decided in time", tone: "neutral" },
};

export const CHANGE_KIND: Record<GatewayChange["kind"], string> = {
  bank_enrolment: "Enrol bank",
  institution_enrolment: "Enrol institution",
  client_issue: "Issue API client",
  signing_key: "Register signature key",
  go_live: "Mark live",
};

/** A request someone still has to decide. */
export function isOpen(change: GatewayChange | null | undefined): boolean {
  return change?.status === "pending" || change?.status === "carrying_out";
}

/** Whether the reader holds a live session that allows changes to this bank. */
export function mayChangeBank(
  sessions: readonly InspectorSession[],
  bankId: string,
  now: number,
): boolean {
  return sessions.some(
    (session) =>
      !session.read_only &&
      session.bank_id === bankId &&
      !session.ended_at &&
      Date.parse(session.expires_at) > now,
  );
}
