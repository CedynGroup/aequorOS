import type {
  MemberInvitationRead,
  MemberRead,
} from "@aequoros/risk-service-api";

/** Someone invited to sign in with SSO who has not signed in yet. */
export function canResendInvitation(member: MemberRead): boolean {
  return (
    member.lifecycleStatus === "invited" &&
    member.authenticationMethod === "sso"
  );
}

export function invitationNotice(result: MemberInvitationRead): string {
  return result.outcome === "existing_sign_in"
    ? `${result.email} already has an AequorOS sign-in, so no email was sent. They can sign in now with single sign-on. Add a grant to give them access.`
    : `Invitation sent to ${result.email}. The link asks them to verify their email, choose a password and set up an authenticator. It expires in 72 hours. Add a grant to give them access.`;
}
