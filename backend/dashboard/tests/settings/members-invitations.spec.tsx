// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemberRead } from "@aequoros/risk-service-api";

const api = vi.hoisted(() => ({
  listOrganizationMembers: vi.fn(),
  listAuthorizationAccessRequests: vi.fn(),
  listOrganizationInstitutions: vi.fn(),
  inviteOrganizationMember: vi.fn(),
  resendOrganizationMemberInvitation: vi.fn(),
}));
vi.mock("@/lib/api/client", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api/client")>()),
  authorizationApi: api,
}));
vi.mock("@/components/profile/ProfileProvider", () => ({
  useUserProfile: () => ({ profile: null }),
}));
vi.mock("next-auth/react", () => ({ signOut: vi.fn() }));

const { default: MembersPanel } =
  await import("../../components/settings/MembersPanel");

function member(overrides: Partial<MemberRead>): MemberRead {
  return {
    userId: "11111111-1111-4111-8111-111111111111",
    email: "abena@bank.example",
    displayName: "Abena Mensah",
    jobTitle: null,
    lifecycleStatus: "active",
    authenticationMethod: "password",
    accessRequestState: "none",
    activeGrantCount: 0,
    grants: [],
    lastActivityAt: null,
    ...overrides,
  } as MemberRead;
}

const INVITED = member({
  userId: "22222222-2222-4222-8222-222222222222",
  email: "kofi@bank.example",
  displayName: "Kofi Owusu",
  lifecycleStatus: "invited",
  authenticationMethod: "sso",
});

function renderPanel() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MembersPanel />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  for (const fn of Object.values(api)) fn.mockReset();
  api.listOrganizationMembers.mockResolvedValue({
    members: [member({}), INVITED],
  });
  api.listAuthorizationAccessRequests.mockResolvedValue({ requests: [] });
  api.listOrganizationInstitutions.mockResolvedValue({ institutions: [] });
});

afterEach(cleanup);

describe("inviting a member", () => {
  it("sends the invitation and says what happens next", async () => {
    api.inviteOrganizationMember.mockResolvedValue({
      email: "esi@bank.example",
      outcome: "email_sent",
      userId: "33333333-3333-4333-8333-333333333333",
    });
    renderPanel();
    await userEvent.click(
      await screen.findByRole("button", { name: "Invite" }),
    );
    const send = screen.getByRole("button", { name: "Send invitation" });
    expect(send).toBeDisabled();
    await userEvent.type(
      screen.getByLabelText("Work email"),
      " esi@bank.example ",
    );
    await userEvent.type(screen.getByLabelText(/^Name/), "Esi Boateng");
    await userEvent.click(send);
    await waitFor(() =>
      expect(api.inviteOrganizationMember).toHaveBeenCalledWith({
        memberInviteRequest: {
          email: "esi@bank.example",
          displayName: "Esi Boateng",
        },
      }),
    );
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Invitation sent to esi@bank.example.",
    );
    expect(
      screen.queryByRole("button", { name: "Send invitation" }),
    ).not.toBeInTheDocument();
    await waitFor(() =>
      expect(api.listOrganizationMembers).toHaveBeenCalledTimes(2),
    );
  });

  it("tells the owner when the person can already sign in", async () => {
    api.inviteOrganizationMember.mockResolvedValue({
      email: "esi@bank.example",
      outcome: "existing_sign_in",
      userId: "33333333-3333-4333-8333-333333333333",
    });
    renderPanel();
    await userEvent.click(
      await screen.findByRole("button", { name: "Invite" }),
    );
    await userEvent.type(
      screen.getByLabelText("Work email"),
      "esi@bank.example",
    );
    await userEvent.click(
      screen.getByRole("button", { name: "Send invitation" }),
    );
    expect(await screen.findByRole("status")).toHaveTextContent(
      "already has an AequorOS sign-in, so no email was sent",
    );
    expect(api.inviteOrganizationMember).toHaveBeenCalledWith({
      memberInviteRequest: { email: "esi@bank.example", displayName: null },
    });
  });

  it("keeps the dialog open with the reason when the invitation fails", async () => {
    api.inviteOrganizationMember.mockRejectedValue(new Error("boom"));
    renderPanel();
    await userEvent.click(
      await screen.findByRole("button", { name: "Invite" }),
    );
    await userEvent.type(
      screen.getByLabelText("Work email"),
      "esi@bank.example",
    );
    await userEvent.click(
      screen.getByRole("button", { name: "Send invitation" }),
    );
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Send invitation" }),
    ).toBeInTheDocument();
  });

  it("closes without sending on Cancel", async () => {
    renderPanel();
    await userEvent.click(
      await screen.findByRole("button", { name: "Invite" }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(
      screen.queryByRole("button", { name: "Send invitation" }),
    ).not.toBeInTheDocument();
    expect(api.inviteOrganizationMember).not.toHaveBeenCalled();
  });
});

describe("resending an invitation", () => {
  it("is offered only to invited single sign-on members", async () => {
    renderPanel();
    expect(
      await screen.findAllByRole("button", { name: "Resend invitation" }),
    ).toHaveLength(1);
  });

  it("sends the link again", async () => {
    api.resendOrganizationMemberInvitation.mockResolvedValue({
      email: INVITED.email,
      outcome: "email_sent",
      userId: INVITED.userId,
    });
    renderPanel();
    await userEvent.click(
      await screen.findByRole("button", { name: "Resend invitation" }),
    );
    expect(api.resendOrganizationMemberInvitation).toHaveBeenCalledWith({
      userId: INVITED.userId,
    });
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Invitation sent to kofi@bank.example.",
    );
  });

  it("shows why a resend failed", async () => {
    api.resendOrganizationMemberInvitation.mockRejectedValue(new Error("boom"));
    renderPanel();
    await userEvent.click(
      await screen.findByRole("button", { name: "Resend invitation" }),
    );
    expect(await screen.findByRole("status")).not.toBeEmptyDOMElement();
  });
});
