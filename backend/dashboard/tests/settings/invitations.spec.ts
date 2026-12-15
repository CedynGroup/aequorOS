import { describe, expect, it } from "vitest";
import type { MemberRead } from "@aequoros/risk-service-api";
import { canResendInvitation, invitationNotice } from "../../lib/invitations";

function member(overrides: Partial<MemberRead>): MemberRead {
  return {
    userId: "u-1",
    email: "ama@bank.example",
    displayName: "Ama Mensah",
    jobTitle: null,
    lifecycleStatus: "invited",
    accessRequestState: "none",
    lastActivityAt: null,
    authenticationMethod: "sso",
    activeGrantCount: 0,
    grants: [],
    ...overrides,
  } as MemberRead;
}

describe("invitations", () => {
  it("offers Resend only to someone invited to SSO who has not signed in", () => {
    expect(canResendInvitation(member({}))).toBe(true);
    expect(canResendInvitation(member({ lifecycleStatus: "active" }))).toBe(
      false,
    );
    expect(
      canResendInvitation(member({ authenticationMethod: "password" })),
    ).toBe(false);
  });

  it("says plainly what happened and that access needs a grant", () => {
    const sent = invitationNotice({
      userId: "u-1",
      email: "ama@bank.example",
      outcome: "email_sent",
    });
    expect(sent).toContain("Invitation sent to ama@bank.example");
    expect(sent).toContain("Add a grant");
    const existing = invitationNotice({
      userId: "u-1",
      email: "ama@bank.example",
      outcome: "existing_sign_in",
    });
    expect(existing).toContain("no email was sent");
  });
});
