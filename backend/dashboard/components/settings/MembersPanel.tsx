"use client";

import { useEffect, useId, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ArrowRight,
  Check,
  ChevronRight,
  Clock3,
  KeyRound,
  Mail,
  OctagonAlert,
  Plus,
  ShieldCheck,
  TriangleAlert,
  X,
} from "lucide-react";
import { signOut } from "next-auth/react";
import type {
  BindingCreateResponse,
  BindingRead,
  AccessRequestRead,
  GrantReasonCategory,
  MemberInvitationRead,
  MemberRead,
  MemberListRead,
  SodDecisionRead,
} from "@aequoros/risk-service-api";
import { Card, CardBody, CardHeader } from "@/components/ui/Card";
import { SkeletonLine } from "@/components/ui/Skeleton";
import StatusPill, { type StatusTone } from "@/components/ui/StatusPill";
import { authApi, authorizationApi, normalizeApiError } from "@/lib/api/client";
import { loginUrlWithReason } from "@/lib/loginUrl";
import { useUserProfile } from "@/components/profile/ProfileProvider";
import { avatarColor, initialsFrom } from "@/lib/api/identity";
import { fmtRelative } from "@/lib/api/values";
import {
  ORGANIZATION_MEMBERS_QUERY_KEY,
  useGrantableInstitutions,
  useInstitutionBranches,
} from "@/lib/api/grantAdministration";
import {
  accessRequestApprovalRequest,
  bookCoverageAvailability,
  canAddGrantToMember,
  canRevokeFromMembers,
  draftScopeLabel,
  grantCreateRequest,
  grantPreviewFingerprint,
  grantPreviewRequest,
  grantScopeDisplay,
  grantScopeRefusal,
  grantTimestampLabel,
  MODULE_OPTIONS,
  ROLE_OPTIONS,
  roleBundleLabel,
  SENSITIVITY_OPTIONS,
  ssoApprovalRequest,
  visibleGrantFragments,
  WHOLE_INSTITUTION_BOOK,
  type GrantDataScope,
  type GrantDraft,
} from "@/lib/api/grants";
import {
  dataScopeShortfall,
  grantShortfall,
  overlappingGrantNotice,
} from "@/lib/api/grantRequirements";
import {
  conflictGrantActions,
  sodFindings,
  type SodFinding,
} from "@/lib/api/sodDecision";
import BookCoverageControl from "./BookCoverageControl";
import { canResendInvitation, invitationNotice } from "@/lib/invitations";
import {
  grantDraftStorageKey,
  readGrantDraft,
  storeGrantDraft,
} from "@/lib/api/grantDraftStorage";
import {
  GrantReasonFields,
  reasonDraftComplete,
  reasonLabel,
  toDatetimeLocalValue,
  type GrantReasonDraft,
} from "@/components/access/GrantReasonFields";

const MEMBERS_KEY = ORGANIZATION_MEMBERS_QUERY_KEY;
const REQUESTS_KEY = ["access", "sso-access-requests"];
const ROUTE_REQUESTS_KEY = ["access", "route-access-requests"];

function memberName(member: MemberRead): string {
  return member.displayName || member.email;
}

function lifecycleTone(member: MemberRead): StatusTone {
  if (member.lifecycleStatus === "active") return "success";
  return "slate";
}

function lifecycleLabel(member: MemberRead): string {
  if (member.lifecycleStatus === "invited") return "Invited";
  if (member.lifecycleStatus === "deactivated") return "Deactivated";
  return "Active";
}

function noAccessLabel(member: MemberRead): string | null {
  if (member.accessRequestState === "approval_needed") {
    return "SSO approval needed · no access yet";
  }
  if (member.lifecycleStatus === "invited")
    return "Invitation pending · no access yet";
  if (member.lifecycleStatus === "deactivated")
    return "Deactivated · no access";
  if (member.activeGrantCount === 0) return "No access grants";
  return null;
}

function formatMethod(method: MemberRead["authenticationMethod"]): string {
  if (method === "sso") return "Single sign-on";
  if (method === "service") return "Service credential";
  return "Password";
}

function grantorLabel(grant: BindingRead): string {
  if (grant.grantedByType === "system")
    return `${grant.grantedByName} · System`;
  if (grant.grantedByType === "operator")
    return `${grant.grantedByName} · AequorOS operator`;
  return `${grant.grantedByName} · Organization member`;
}

async function resolveConflictMember(
  member: MemberRead,
  findings: readonly SodFinding[],
): Promise<MemberRead> {
  const ids = new Set(member.grants.map((grant) => grant.id));
  if (
    !findings.some((finding) =>
      finding.conflictingBindingIds?.some((id) => !ids.has(id)),
    )
  )
    return member;
  try {
    const refreshed = await authorizationApi.listOrganizationMembers();
    return (
      refreshed.members.find(
        (candidate) => candidate.userId === member.userId,
      ) ?? member
    );
  } catch {
    return member;
  }
}

export default function MembersPanel() {
  const queryClient = useQueryClient();
  const membersQuery = useQuery({
    queryKey: MEMBERS_KEY,
    queryFn: () => authorizationApi.listOrganizationMembers(),
    retry: false,
  });
  // Account-plane directory, NOT the operational bank list: an Owner who reads
  // no product still needs every institution offered when scoping a grant.
  const institutionsQuery = useGrantableInstitutions();
  const accessRequestsQuery = useQuery({
    queryKey: ROUTE_REQUESTS_KEY,
    queryFn: () => authorizationApi.listAuthorizationAccessRequests(),
    retry: false,
  });
  const { profile } = useUserProfile();
  const [selected, setSelected] = useState<MemberRead | null>(null);
  // The grant a composer's notice linked to, opened in the member's detail.
  const [focusGrantId, setFocusGrantId] = useState<string | null>(null);
  const [granting, setGranting] = useState<MemberRead | null>(null);
  // While the Owner reviews a conflicting grant, the composer stays mounted
  // and hidden so the unfinished draft survives the trip.
  const [draftParked, setDraftParked] = useState(false);
  const [revoking, setRevoking] = useState<BindingRead | null>(null);
  const [requestedGrant, setRequestedGrant] =
    useState<AccessRequestRead | null>(null);
  const [rejecting, setRejecting] = useState<AccessRequestRead | null>(null);
  const [inviting, setInviting] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const resend = useMutation({
    mutationFn: (member: MemberRead) =>
      authorizationApi.resendOrganizationMemberInvitation({
        userId: member.userId,
      }),
    onSuccess: (result) => setNotice(invitationNotice(result)),
    onError: async (failure) =>
      setNotice((await normalizeApiError(failure)).message),
  });

  const members = membersQuery.data?.members ?? [];
  useEffect(() => {
    if (granting || !profile || !membersQuery.data || !institutionsQuery.data)
      return;
    for (const member of membersQuery.data.members) {
      const stored = readGrantDraft(
        grantDraftStorageKey(
          profile.organizationId,
          profile.userId,
          member.userId,
        ),
      );
      if (!stored || !canAddGrantToMember(member)) continue;
      const request = stored.accessRequestId
        ? accessRequestsQuery.data?.requests.find(
            (candidate) => candidate.id === stored.accessRequestId,
          )
        : undefined;
      if (stored.accessRequestId && !request) continue;
      setRequestedGrant(request ?? null);
      setGranting(member);
      break;
    }
  }, [
    granting,
    profile,
    membersQuery.data,
    institutionsQuery.data,
    accessRequestsQuery.data,
  ]);
  const currentSelected = selected
    ? (members.find((member) => member.userId === selected.userId) ?? selected)
    : null;
  const currentGranting = granting
    ? (members.find((member) => member.userId === granting.userId) ?? granting)
    : null;
  const backToDraft = () => {
    setSelected(null);
    setFocusGrantId(null);
    setDraftParked(false);
  };

  if (membersQuery.error) return null;

  return (
    <Card className="lg:col-span-2">
      <div id="members" className="scroll-mt-24" />
      <CardHeader
        title="Members"
        action={
          membersQuery.data ? (
            <span className="flex items-center gap-3">
              <span className="text-caption text-slate">
                {members.length} {members.length === 1 ? "member" : "members"}
              </span>
              <button
                type="button"
                onClick={() => {
                  setNotice(null);
                  setInviting(true);
                }}
                className="inline-flex items-center gap-1.5 rounded-md border border-border px-3 py-1.5 text-caption font-medium text-navy hover:bg-surface-muted"
              >
                <Mail size={14} aria-hidden />
                Invite
              </button>
            </span>
          ) : undefined
        }
      />
      <CardBody className="p-0">
        {notice && (
          <p
            role="status"
            className="border-b border-border-light bg-surface px-5 py-3 text-caption text-navy"
          >
            {notice}
          </p>
        )}
        {(accessRequestsQuery.data?.requests.length ?? 0) > 0 && (
          <div className="border-b border-border-light bg-warning-light/35 p-5">
            <p className="text-body font-medium text-navy">Requested access</p>
            <ul className="mt-2 space-y-2">
              {accessRequestsQuery.data!.requests.map((request) => (
                <li
                  key={request.id}
                  className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-warning/25 bg-surface-raised px-4 py-3"
                >
                  <div>
                    <p className="text-body text-navy">
                      {request.requesterName} · {request.pageTitle}
                    </p>
                    <p className="text-caption text-slate">
                      {request.institutionName ?? "Every institution"} ·{" "}
                      {request.moduleScope} · {request.sensitivityScope} ·{" "}
                      {request.permission}
                    </p>
                  </div>
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={() => setRejecting(request)}
                      className="rounded-md border border-border px-3 py-2 text-caption font-medium text-navy hover:bg-surface-muted"
                    >
                      Reject
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        const member = members.find(
                          (candidate) =>
                            candidate.userId === request.requesterUserId,
                        );
                        if (member) {
                          setRequestedGrant(request);
                          setGranting(member);
                        }
                      }}
                      className="btn-primary px-3 py-2 text-caption font-medium"
                    >
                      Review request
                    </button>
                  </div>
                </li>
              ))}
            </ul>
          </div>
        )}
        {membersQuery.isLoading ? (
          <div className="space-y-4 p-5">
            <SkeletonLine width="42%" />
            <SkeletonLine width="76%" />
            <SkeletonLine width="61%" />
          </div>
        ) : members.length === 0 ? (
          <p className="p-5 text-body text-slate">
            No organization members yet.
          </p>
        ) : (
          <ul className="divide-y divide-border-light">
            {members.map((member) => (
              <MemberRow
                key={member.userId}
                member={member}
                onOpen={() => setSelected(member)}
                onGrant={() => setGranting(member)}
                onResend={
                  canResendInvitation(member)
                    ? () => {
                        setNotice(null);
                        resend.mutate(member);
                      }
                    : undefined
                }
                resending={
                  resend.isPending && resend.variables?.userId === member.userId
                }
              />
            ))}
          </ul>
        )}
      </CardBody>

      {currentSelected && (
        <MemberDetail
          member={currentSelected}
          focusGrantId={focusGrantId}
          onBackToDraft={draftParked ? backToDraft : undefined}
          onClose={draftParked ? backToDraft : () => setSelected(null)}
          onGrant={() => {
            setSelected(null);
            setGranting(currentSelected);
          }}
          onRevoke={(grant) => {
            setSelected(null);
            setRevoking(grant);
          }}
        />
      )}
      {currentGranting && (
        <GrantComposer
          key={`${profile?.organizationId}:${profile?.userId}:${currentGranting.userId}:${requestedGrant?.id ?? ""}`}
          member={currentGranting}
          storageKey={
            profile
              ? grantDraftStorageKey(
                  profile.organizationId,
                  profile.userId,
                  currentGranting.userId,
                )
              : undefined
          }
          accessRequest={requestedGrant ?? undefined}
          banks={institutionsQuery.data?.institutions ?? []}
          selfUserId={profile?.userId}
          hidden={draftParked}
          // The members list and the revoke route share one server gate, so a
          // loaded list proves this viewer may revoke what the notice names.
          canAdministerGrants={membersQuery.isSuccess}
          onViewGrant={(grant, conflictMember) => {
            queryClient.setQueryData<MemberListRead>(MEMBERS_KEY, (current) =>
              current
                ? {
                    ...current,
                    members: current.members.map((candidate) =>
                      candidate.userId === conflictMember.userId
                        ? conflictMember
                        : candidate,
                    ),
                  }
                : current,
            );
            setDraftParked(true);
            setFocusGrantId(grant.id);
            setSelected(conflictMember);
          }}
          onClose={() => {
            setGranting(null);
            setDraftParked(false);
            setRequestedGrant(null);
          }}
          onSaved={() => {
            void queryClient.invalidateQueries({ queryKey: MEMBERS_KEY });
            void queryClient.invalidateQueries({ queryKey: REQUESTS_KEY });
            void queryClient.invalidateQueries({
              queryKey: ROUTE_REQUESTS_KEY,
            });
          }}
        />
      )}
      {revoking && (
        <RevokeDialog
          grant={revoking}
          onClose={() => {
            setRevoking(null);
            // Cancelling from a parked draft returns to the grant under review.
            if (draftParked && currentGranting) setSelected(currentGranting);
          }}
          onRevoked={() => {
            setRevoking(null);
            void queryClient.invalidateQueries({ queryKey: MEMBERS_KEY });
            // The conflict is gone; the unfinished grant is next.
            if (draftParked) backToDraft();
          }}
        />
      )}
      {inviting && (
        <InviteDialog
          onClose={() => setInviting(false)}
          onInvited={(result) => {
            setInviting(false);
            setNotice(invitationNotice(result));
            void queryClient.invalidateQueries({ queryKey: MEMBERS_KEY });
          }}
        />
      )}
      {rejecting && (
        <RejectRequestDialog
          request={rejecting}
          onClose={() => setRejecting(null)}
          onRejected={() => {
            setRejecting(null);
            void queryClient.invalidateQueries({
              queryKey: ROUTE_REQUESTS_KEY,
            });
          }}
        />
      )}
    </Card>
  );
}

function MemberRow({
  member,
  onOpen,
  onGrant,
  onResend,
  resending = false,
}: {
  member: MemberRead;
  onOpen: () => void;
  onGrant: () => void;
  onResend?: () => void;
  resending?: boolean;
}) {
  const name = memberName(member);
  const authority = visibleGrantFragments(member.grants);
  const noAccess = noAccessLabel(member);
  return (
    <li className="px-5 py-4 flex flex-col gap-3 sm:flex-row sm:items-center">
      <button
        type="button"
        onClick={onOpen}
        className="min-w-0 flex flex-1 items-center gap-3 text-left"
        aria-label={`View ${name}`}
      >
        <span
          className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-full text-caption font-semibold text-white"
          style={{ backgroundColor: avatarColor(member.userId) }}
        >
          {initialsFrom(name)}
        </span>
        <span className="min-w-0 flex-1">
          <span className="flex flex-wrap items-center gap-2">
            <span className="truncate text-body font-medium text-navy">
              {name}
            </span>
            <StatusPill tone={lifecycleTone(member)}>
              {lifecycleLabel(member)}
            </StatusPill>
          </span>
          <span className="block truncate text-caption text-slate">
            {member.email}
          </span>
          {noAccess ? (
            <span className="mt-1 block text-caption font-medium text-slate">
              {noAccess}
            </span>
          ) : (
            <span className="mt-1 flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-caption text-slate">
              <strong className="font-medium text-navy">
                {member.activeGrantCount}{" "}
                {member.activeGrantCount === 1 ? "grant" : "grants"}
              </strong>
              {authority.fragments.map((fragment) => (
                <span key={fragment} className="truncate">
                  · {fragment}
                </span>
              ))}
              {authority.remaining > 0 && (
                <span>+{authority.remaining} more</span>
              )}
            </span>
          )}
        </span>
        <ChevronRight className="shrink-0 text-slate" size={17} aria-hidden />
      </button>
      {onResend && (
        <button
          type="button"
          onClick={onResend}
          disabled={resending}
          className="inline-flex shrink-0 items-center justify-center gap-1.5 rounded-md border border-border px-3 py-2 text-caption font-medium text-navy hover:bg-surface-muted disabled:opacity-50"
        >
          <Mail size={14} aria-hidden />
          {resending ? "Sending…" : "Resend invitation"}
        </button>
      )}
      <button
        type="button"
        onClick={onGrant}
        disabled={!canAddGrantToMember(member)}
        className="inline-flex shrink-0 items-center justify-center gap-1.5 rounded-md border border-border px-3 py-2 text-caption font-medium text-navy hover:bg-surface-muted disabled:cursor-not-allowed disabled:opacity-50"
      >
        <Plus size={14} aria-hidden />
        {member.accessRequestState === "approval_needed"
          ? "Complete access"
          : "Add grant"}
      </button>
    </li>
  );
}

function DialogFrame({
  title,
  children,
  onClose,
  wide = false,
  hidden = false,
}: {
  title: string;
  children: React.ReactNode;
  onClose: () => void;
  wide?: boolean;
  /** Kept mounted but out of sight and out of the keyboard's reach. */
  hidden?: boolean;
}) {
  const headingRef = useRef<HTMLHeadingElement>(null);
  const titleId = useId();
  // The latest close handler, read at key time. Depending on `onClose` itself
  // re-ran the focus below on every render that passed a fresh function,
  // pulling focus out of the field being typed in after one keystroke.
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  useEffect(() => {
    if (hidden) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") onCloseRef.current();
    };
    window.addEventListener("keydown", onKey);
    headingRef.current?.focus();
    return () => window.removeEventListener("keydown", onKey);
  }, [hidden]);
  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby={titleId}
      hidden={hidden}
      className={`fixed inset-0 z-50 ${hidden ? "hidden" : "flex"} items-center justify-center bg-navy/45 p-4 backdrop-blur-xs`}
    >
      <div
        className={`max-h-[90vh] w-full overflow-y-auto rounded-lg border border-border bg-surface-raised shadow-overlay ${wide ? "max-w-3xl" : "max-w-xl"}`}
      >
        <div className="sticky top-0 z-10 flex items-center justify-between gap-4 border-b border-border-light bg-surface-raised px-5 py-4">
          <h2
            id={titleId}
            ref={headingRef}
            tabIndex={-1}
            className="text-h3 text-navy outline-hidden"
          >
            {title}
          </h2>
          <button
            type="button"
            onClick={onClose}
            className="rounded-sm p-1.5 text-slate hover:bg-surface-muted hover:text-navy"
            aria-label="Close"
          >
            <X size={18} aria-hidden />
          </button>
        </div>
        {children}
      </div>
    </div>
  );
}

function MemberDetail({
  member,
  focusGrantId,
  onBackToDraft,
  onClose,
  onGrant,
  onRevoke,
}: {
  member: MemberRead;
  /** A grant opened from a composer's notice: scrolled to and outlined. */
  focusGrantId?: string | null;
  /** Present while an unfinished grant for this member is waiting. */
  onBackToDraft?: () => void;
  onClose: () => void;
  onGrant: () => void;
  onRevoke: (grant: BindingRead) => void;
}) {
  const name = memberName(member);
  const focusedRef = useRef<HTMLLIElement>(null);
  useEffect(() => {
    focusedRef.current?.scrollIntoView({ block: "center" });
  }, [focusGrantId]);
  return (
    <DialogFrame title={name} onClose={onClose} wide>
      <div className="space-y-5 p-5">
        {onBackToDraft && (
          <button
            type="button"
            onClick={onBackToDraft}
            className="inline-flex items-center gap-1.5 text-body font-medium text-action hover:underline"
          >
            <ChevronRight size={15} className="rotate-180" aria-hidden /> Back
            to your draft grant
          </button>
        )}
        <div className="grid grid-cols-2 gap-4 rounded-md border border-border-light bg-surface p-4 text-caption sm:grid-cols-4">
          <DetailFact label="Status" value={lifecycleLabel(member)} />
          <DetailFact
            label="Authentication"
            value={formatMethod(member.authenticationMethod)}
          />
          <DetailFact
            label="Last activity"
            value={
              member.lastActivityAt
                ? fmtRelative(member.lastActivityAt)
                : "Never"
            }
          />
          <DetailFact
            label="Active access"
            value={`${member.activeGrantCount} ${member.activeGrantCount === 1 ? "grant" : "grants"}`}
          />
        </div>
        {noAccessLabel(member) && (
          <div className="rounded-md border border-warning/25 bg-warning-light/50 px-4 py-3 text-body text-navy">
            {noAccessLabel(member)}
          </div>
        )}
        <div className="flex items-center justify-between gap-4">
          <h3 className="text-body font-medium text-navy">Grant history</h3>
          {/* One unfinished grant at a time: while a draft waits, the way back
              to it is the button above. */}
          {!onBackToDraft && (
            <button
              type="button"
              onClick={onGrant}
              disabled={!canAddGrantToMember(member)}
              className="inline-flex items-center gap-1.5 px-3 py-2 btn-primary text-caption font-medium disabled:opacity-50"
            >
              <Plus size={14} aria-hidden /> Add grant
            </button>
          )}
        </div>
        {member.grants.length === 0 ? (
          <p className="rounded-md border border-dashed border-border p-5 text-center text-body text-slate">
            No grants have been recorded for this member.
          </p>
        ) : (
          <ul className="space-y-3">
            {member.grants.map((grant) => (
              <li
                key={grant.id}
                ref={grant.id === focusGrantId ? focusedRef : undefined}
                data-testid={
                  grant.id === focusGrantId ? "focused-grant" : undefined
                }
                className={`rounded-md border p-4 ${
                  grant.id === focusGrantId
                    ? "border-action ring-2 ring-action/30"
                    : "border-border-light"
                }`}
              >
                <div className="flex items-start justify-between gap-3">
                  <p className="text-body font-medium leading-relaxed text-navy">
                    {grant.authoritySentence}
                  </p>
                  <StatusPill tone={grant.effective ? "success" : "slate"}>
                    {grant.effective ? "Active" : grant.status}
                  </StatusPill>
                </div>
                <dl className="mt-3 grid gap-3 text-caption text-slate sm:grid-cols-2">
                  {/* Always shown, for every grant. A grant displayed without
                      its coverage reads as the whole institution when it may
                      be two branches. */}
                  <DetailFact
                    label="Book coverage"
                    value={grantScopeDisplay(grant).label}
                  />
                  <DetailFact label="Granted by" value={grantorLabel(grant)} />
                  <DetailFact
                    label="Granted"
                    value={grantTimestampLabel(grant.grantedAt)}
                  />
                  <DetailFact
                    label="Valid from"
                    value={grantTimestampLabel(grant.validFrom)}
                  />
                  <DetailFact
                    label="Expires"
                    value={
                      grant.validUntil
                        ? grantTimestampLabel(grant.validUntil)
                        : "No expiry"
                    }
                  />
                  <DetailFact label="Reason" value={grant.grantReason} />
                  <div>
                    <dt className="text-micro font-medium uppercase tracking-wider text-slate">
                      Reason category
                    </dt>
                    <dd className="mt-1">
                      <StatusPill tone="slate">
                        {reasonLabel(grant.grantReasonCategory)}
                      </StatusPill>
                    </dd>
                  </div>
                  {grant.grantReference && (
                    <DetailFact
                      label="Reference"
                      value={grant.grantReference}
                    />
                  )}
                  <DetailFact
                    label="Permissions"
                    value={grant.effectivePermissions.join(", ")}
                  />
                  {grant.revokedAt && (
                    <DetailFact
                      label="Revoked"
                      value={grantTimestampLabel(grant.revokedAt)}
                    />
                  )}
                  {grant.revokedByName && (
                    <DetailFact
                      label="Revoked by"
                      value={grant.revokedByName}
                    />
                  )}
                  {grant.revokedReason && (
                    <DetailFact
                      label="Revocation reason"
                      value={grant.revokedReason}
                    />
                  )}
                </dl>
                {canRevokeFromMembers(grant) && (
                  <button
                    type="button"
                    onClick={() => onRevoke(grant)}
                    className="mt-4 text-caption font-medium text-danger hover:underline"
                  >
                    Revoke this access
                  </button>
                )}
              </li>
            ))}
          </ul>
        )}
      </div>
    </DialogFrame>
  );
}

function DetailFact({ label, value }: { label: string; value: string }) {
  return (
    <div className="min-w-0">
      <dt className="text-micro font-medium uppercase tracking-wider text-slate">
        {label}
      </dt>
      <dd className="mt-1 wrap-break-word text-caption text-navy">{value}</dd>
    </div>
  );
}

function initialDraft(
  banks: readonly { id: string; name: string }[],
  accessRequest?: AccessRequestRead,
): GrantDraft {
  if (accessRequest) {
    return {
      roleBundle: "viewer",
      institutionScope: accessRequest.institutionScope,
      institutionId: accessRequest.institutionId ?? undefined,
      moduleScope: accessRequest.moduleScope,
      sensitivityScope: accessRequest.sensitivityScope,
      dataScope: WHOLE_INSTITUTION_BOOK,
      reasonCategory: accessRequest.reasonCategory,
      reasonDetail: accessRequest.reasonDetail,
      reference: accessRequest.reference ?? "",
      validUntil: accessRequest.validUntil
        ? toDatetimeLocalValue(new Date(accessRequest.validUntil))
        : "",
    };
  }
  const bank = banks[0];
  return {
    roleBundle: "analyst",
    institutionScope: bank ? "institution" : "organization",
    institutionId: bank?.id,
    moduleScope: "liq",
    sensitivityScope: "confidential",
    // The widest coverage, which is what every grant meant before Phase 4.
    // Narrowing is always an explicit act.
    dataScope: WHOLE_INSTITUTION_BOOK,
    reasonCategory: "new_joiner",
    reasonDetail: "",
    reference: "",
    validUntil: "",
  };
}

function GrantComposer({
  member,
  storageKey,
  accessRequest: initialAccessRequest,
  banks,
  selfUserId,
  canAdministerGrants,
  onViewGrant,
  hidden = false,
  onClose,
  onSaved,
}: {
  member: MemberRead;
  storageKey?: string;
  accessRequest?: AccessRequestRead;
  banks: readonly { id: string; name: string }[];
  /** The acting user's id: a grant to oneself ends the very session composing it. */
  selfUserId?: string;
  /** Whether this viewer may open and revoke the grants a notice names. */
  canAdministerGrants: boolean;
  /** Open a conflicting grant; the composer is kept, hidden, meanwhile. */
  onViewGrant: (grant: BindingRead, conflictMember: MemberRead) => void;
  hidden?: boolean;
  onClose: () => void;
  onSaved: () => void;
}) {
  const [accessRequest, setAccessRequest] = useState(initialAccessRequest);
  const isSelfGrant = Boolean(selfUserId) && member.userId === selfUserId;
  const [step, setStep] = useState<"define" | "review" | "done">("define");
  const [draft, setDraft] = useState<GrantDraft>(() => {
    const stored = readGrantDraft(storageKey);
    return stored && stored.accessRequestId === accessRequest?.id
      ? stored.draft
      : initialDraft(banks, accessRequest);
  });
  const [saved, setSaved] = useState<BindingCreateResponse | null>(null);
  const [previewResult, setPreviewResult] = useState<{
    key: string;
    sentence: string;
    sodDecision: NoticeDecision;
    conflictMember: MemberRead;
  } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const previewKeyRef = useRef("");
  const name = memberName(member);
  const isPendingApproval = member.accessRequestState === "approval_needed";
  useEffect(() => {
    if (step !== "done")
      storeGrantDraft(storageKey, {
        draft,
        accessRequestId: accessRequest?.id,
      });
  }, [storageKey, draft, accessRequest, step]);
  const closeComposer = () => {
    storeGrantDraft(storageKey, null);
    onClose();
  };

  // One institution's branch register. Scoped per organization, actor,
  // authorization generation and institution — `institutionBranchesKey`.
  const branchQuery = useInstitutionBranches(
    draft.institutionScope === "institution" && draft.moduleScope === "credit"
      ? (draft.institutionId ?? null)
      : null,
  );
  const coverage = bookCoverageAvailability({
    institutionScope: draft.institutionScope,
    moduleScope: draft.moduleScope,
    directory: branchQuery.data ?? null,
    failed: branchQuery.isError,
    // The FIRST load only. A background refetch must not blank the picker the
    // Owner is in the middle of using; if that refetch fails, `isError` takes
    // over and the control closes down with a reason.
    loading: branchQuery.isLoading,
  });
  const scopeRefusal = grantScopeRefusal(draft);

  // The member's live grants are part of the key: revoking a conflicting grant
  // while the draft waits must produce a fresh decision, not the stale one.
  const previewKey = `${grantPreviewFingerprint(draft, member.userId)}|${member.grants
    .filter((grant) => grant.effective)
    .map((grant) => grant.id)
    .join(",")}`;
  previewKeyRef.current = previewKey;
  const previewSentence =
    previewResult?.key === previewKey ? previewResult.sentence : null;
  const previewDecision =
    previewResult?.key === previewKey ? previewResult.sodDecision : null;
  // A block is final: the create call would refuse it, so say so at Define and
  // keep Review out of reach instead of walking the Owner to a 409.
  const previewBlocked = previewDecision?.outcome === "block";
  // One short client-side line about the scope itself; the policy findings
  // come from the server. Scopes are matched exactly, so "Approver ·
  // Confidential" reads complete and authorises nothing — said here, at the
  // moment of the choice, never as a block.
  const scopeNote =
    grantShortfall(draft) ??
    dataScopeShortfall(draft) ??
    overlappingGrantNotice(draft, member.grants);
  const { mutate: previewAuthority } = useMutation({
    mutationFn: () =>
      authorizationApi.previewAuthorizationBinding({
        bindingPreviewRequest: grantPreviewRequest(draft, member.userId),
      }),
  });

  useEffect(() => {
    if (step !== "define") return;
    setError(null);
    // An incomplete coverage is refused by the server (its own validator, and
    // the CHECK behind it, forbid a narrowing kind with no values), so asking
    // would answer with an error about the shape rather than a sentence. The
    // refusal is already on screen; leaving the sentence absent is what keeps
    // Review unreachable.
    if (scopeRefusal) return;
    const requestedKey = previewKey;
    const timeout = window.setTimeout(() => {
      previewAuthority(undefined, {
        onSuccess: async (result) => {
          const conflictMember = await resolveConflictMember(
            member,
            result.sodDecision.findings,
          );
          if (previewKeyRef.current === requestedKey) {
            setPreviewResult({
              key: requestedKey,
              sentence: result.authoritySentence,
              sodDecision: result.sodDecision,
              conflictMember,
            });
          }
        },
        onError: async (failure) => {
          if (previewKeyRef.current === requestedKey) {
            setError((await normalizeApiError(failure)).message);
          }
        },
      });
    }, 250);
    return () => window.clearTimeout(timeout);
  }, [member, previewAuthority, previewKey, scopeRefusal, step]);

  const submit = useMutation({
    onMutate: () => previewResult,
    mutationFn: async () => {
      if (accessRequest) {
        return authorizationApi.approveAuthorizationAccessRequest({
          requestId: accessRequest.id,
          accessRequestApprove: accessRequestApprovalRequest(
            draft,
            previewSentence!,
          ),
        });
      }
      if (isPendingApproval) {
        return authApi.authApproveSsoAccessRequest({
          userId: member.userId,
          ssoAccessRequestApprove: ssoApprovalRequest(draft, previewSentence!),
        });
      }
      return authorizationApi.createAuthorizationBinding({
        bindingCreateRequest: grantCreateRequest(
          draft,
          member.userId,
          previewSentence!,
        ),
      });
    },
    onSuccess: (result) => {
      storeGrantDraft(storageKey, null);
      setSaved(result);
      setStep("done");
      onSaved();
    },
    onError: async (failure, _variables, submittedPreview) => {
      const normalized = await normalizeApiError(failure);
      const findings = sodFindings(normalized.details);
      const conflictMember = await resolveConflictMember(member, findings);
      if (!submittedPreview || submittedPreview.key !== previewKeyRef.current)
        return;
      setError(findings.length > 0 ? null : normalized.message);
      if (findings.length > 0) {
        setPreviewResult((current) =>
          current === submittedPreview
            ? {
                ...submittedPreview,
                sodDecision: { outcome: "block", findings },
                conflictMember,
              }
            : current,
        );
      }
    },
  });

  // A decision the member's grants have since overtaken is no longer Review's
  // to show: back to Define, which asks the server again.
  useEffect(() => {
    if (step === "review" && !previewSentence) setStep("define");
  }, [previewSentence, step]);

  // The draft returns to Define: the revocation it may lead to changes the
  // decision, and only Define re-asks the server.
  const viewGrant = (grant: BindingRead) => {
    setStep("define");
    onViewGrant(grant, previewResult?.conflictMember ?? member);
  };

  const updateRole = (roleBundle: GrantDraft["roleBundle"]) => {
    setError(null);
    if (roleBundle === "account_admin") {
      setDraft({
        ...draft,
        roleBundle,
        institutionScope: "organization",
        institutionId: undefined,
        moduleScope: "account",
        sensitivityScope: "all",
        // Organization-wide coverage cannot name branches, so the chosen
        // codes are dropped rather than carried silently into a sentence that
        // cannot express them.
        dataScope: WHOLE_INSTITUTION_BOOK,
      });
      return;
    }
    setDraft({ ...draft, roleBundle });
  };

  const resetForAnother = () => {
    setAccessRequest(undefined);
    setDraft(initialDraft(banks));
    setSaved(null);
    setPreviewResult(null);
    setError(null);
    setStep("define");
  };

  return (
    <DialogFrame
      title={
        isPendingApproval
          ? `Complete access for ${name}`
          : `Add grant for ${name}`
      }
      onClose={closeComposer}
      wide
      hidden={hidden}
    >
      <div className="border-b border-border-light px-5 py-3">
        <ol
          className="flex items-center gap-2 text-caption font-medium"
          aria-label="Grant steps"
        >
          {(["Define", "Review", "Done"] as const).map((label, index) => {
            const current = ["define", "review", "done"].indexOf(step);
            return (
              <li
                key={label}
                className={`flex items-center gap-2 ${index <= current ? "text-action" : "text-slate"}`}
              >
                <span className="inline-flex h-5 w-5 items-center justify-center rounded-full border border-current text-micro">
                  {index < current ? (
                    <Check size={12} aria-hidden />
                  ) : (
                    index + 1
                  )}
                </span>
                {label}
                {index < 2 && (
                  <ChevronRight size={14} className="text-slate" aria-hidden />
                )}
              </li>
            );
          })}
        </ol>
      </div>

      {step === "define" && (
        <form
          className="space-y-5 p-5"
          onSubmit={(event) => {
            event.preventDefault();
            if (
              reasonDraftComplete(draft) &&
              previewSentence &&
              !previewBlocked &&
              !scopeRefusal
            ) {
              setError(null);
              setStep("review");
            }
          }}
        >
          {isPendingApproval && (
            <div className="rounded-md border border-warning/25 bg-warning-light/50 px-4 py-3 text-caption leading-relaxed text-navy">
              Single sign-on verified this identity, but it has no access.
              Approval creates the one scoped grant defined below.
            </div>
          )}
          <p className="text-caption text-slate">
            Member <strong className="font-medium text-navy">{name}</strong> is
            fixed for this grant.
          </p>
          <GrantNotice
            decision={previewDecision}
            scopeNote={scopeNote}
            memberName={name}
            grants={previewResult?.conflictMember.grants ?? member.grants}
            canAdministerGrants={canAdministerGrants}
            onViewGrant={viewGrant}
          />
          <div className="grid gap-4 sm:grid-cols-2">
            <GrantSelect
              label="Role bundle"
              value={draft.roleBundle}
              options={ROLE_OPTIONS}
              onChange={(value) =>
                updateRole(value as GrantDraft["roleBundle"])
              }
            />
            <GrantSelect
              label="Institution coverage"
              value={
                draft.institutionScope === "organization"
                  ? "organization"
                  : (draft.institutionId ?? "")
              }
              disabled={draft.roleBundle === "account_admin"}
              options={[
                ["organization", "Every institution in the organization"],
                ...banks.map((bank) => [bank.id, bank.name] as const),
              ]}
              onChange={(value) => {
                const bank = banks.find((candidate) => candidate.id === value);
                setDraft({
                  ...draft,
                  institutionScope: bank ? "institution" : "organization",
                  institutionId: bank?.id,
                  // A branch code belongs to one institution's register. Moving
                  // the grant to a sibling bank must not carry the codes with
                  // it: they would name nothing there, and the server would
                  // store a scope that resolves to no rows.
                  dataScope: WHOLE_INSTITUTION_BOOK,
                });
              }}
            />
            <GrantSelect
              label="Module"
              value={draft.moduleScope}
              disabled={draft.roleBundle === "account_admin"}
              options={MODULE_OPTIONS}
              onChange={(value) =>
                setDraft({
                  ...draft,
                  moduleScope: value as GrantDraft["moduleScope"],
                  dataScope:
                    value === "credit"
                      ? draft.dataScope
                      : WHOLE_INSTITUTION_BOOK,
                })
              }
            />
            <GrantSelect
              label="Sensitivity"
              value={draft.sensitivityScope}
              disabled={draft.roleBundle === "account_admin"}
              options={SENSITIVITY_OPTIONS}
              onChange={(value) =>
                setDraft({
                  ...draft,
                  sensitivityScope: value as GrantDraft["sensitivityScope"],
                })
              }
            />
          </div>
          <BookCoverageControl
            availability={coverage}
            scope={draft.dataScope}
            refusal={scopeRefusal}
            disabled={draft.roleBundle === "account_admin"}
            onChange={(dataScope: GrantDataScope) =>
              setDraft({ ...draft, dataScope })
            }
            onRetry={() => void branchQuery.refetch()}
          />
          <GrantReasonFields
            value={draft}
            onChange={(reason) => setDraft({ ...draft, ...reason })}
          />
          {error && (
            <p
              role="alert"
              className="rounded-md bg-critical-light px-4 py-3 text-caption text-critical"
            >
              {error}
            </p>
          )}
          {previewSentence && <SentencePreview sentence={previewSentence} />}
          <div className="flex justify-end gap-3">
            <button
              type="button"
              onClick={closeComposer}
              className="rounded-md border border-border px-4 py-2.5 text-body font-medium text-navy hover:bg-surface-muted"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={
                !previewSentence ||
                previewBlocked ||
                !reasonDraftComplete(draft) ||
                Boolean(scopeRefusal)
              }
              className="px-4 py-2.5 btn-primary text-body font-medium disabled:opacity-50"
            >
              {previewBlocked
                ? "Cannot be granted"
                : previewSentence
                  ? "Review grant"
                  : "Preparing review…"}
            </button>
          </div>
        </form>
      )}

      {step === "review" && previewSentence && (
        <div className="space-y-5 p-5">
          <p className="text-body text-slate">
            Review the exact authority before granting it.
          </p>
          <GrantNotice
            decision={previewDecision}
            scopeNote={scopeNote}
            memberName={name}
            grants={previewResult?.conflictMember.grants ?? member.grants}
            canAdministerGrants={canAdministerGrants}
            onViewGrant={viewGrant}
          />
          <SentencePreview sentence={previewSentence} />
          {/* The sentence above is the server's and is the authority. This is
              the coverage chosen, shown as a field rather than prose so it is
              visible even where the sentence words it differently. */}
          <div className="rounded-md border border-border-light p-4">
            <p className="text-micro font-medium uppercase tracking-wider text-slate">
              Book coverage
            </p>
            <p className="mt-1 text-body text-navy">{draftScopeLabel(draft)}</p>
          </div>
          <div className="rounded-md border border-border-light p-4">
            <p className="text-micro font-medium uppercase tracking-wider text-slate">
              Reason
            </p>
            <p className="mt-1 text-body font-medium text-navy">
              {reasonLabel(draft.reasonCategory)}
            </p>
            {draft.reasonDetail && (
              <p className="mt-1 text-body text-navy">{draft.reasonDetail}</p>
            )}
            {draft.reference && (
              <p className="mt-1 text-caption text-slate">
                Reference: {draft.reference}
              </p>
            )}
          </div>
          {/* A policy refusal is shown in the notice above, in the server's
              own findings; this is only for refusals that carry none. */}
          {error && (
            <p
              role="alert"
              className="rounded-md bg-critical-light px-4 py-3 text-caption text-critical"
            >
              {error}
            </p>
          )}
          <div className="flex justify-end gap-3">
            <button
              type="button"
              onClick={() => {
                setStep("define");
              }}
              className="rounded-md border border-border px-4 py-2.5 text-body font-medium text-navy hover:bg-surface-muted"
            >
              Back
            </button>
            <button
              type="button"
              onClick={() => submit.mutate()}
              disabled={submit.isPending || previewBlocked}
              className="inline-flex items-center gap-2 px-4 py-2.5 btn-primary text-body font-medium disabled:opacity-50"
            >
              <ShieldCheck size={15} aria-hidden />{" "}
              {submit.isPending
                ? "Granting…"
                : isPendingApproval
                  ? "Approve and grant"
                  : "Grant access"}
            </button>
          </div>
        </div>
      )}

      {step === "done" && saved && (
        <div className="space-y-5 p-5">
          <div className="flex items-center gap-3 text-success">
            <span className="inline-flex h-9 w-9 items-center justify-center rounded-full bg-success-light">
              <Check size={19} aria-hidden />
            </span>
            <p className="text-h3 text-navy">Grant created</p>
          </div>
          <SentencePreview sentence={saved.binding.authoritySentence} />
          {saved.sodDecision.outcome === "warn" && (
            <div className="rounded-md border border-warning/25 bg-warning-light/50 px-4 py-3 text-caption text-navy">
              {saved.sodDecision.findings
                .map((finding) => finding.message)
                .join(" ")}
            </div>
          )}
          {isSelfGrant && (
            <p
              role="status"
              className="rounded-md border border-warning/25 bg-warning-light/50 px-4 py-3 text-caption leading-relaxed text-navy"
            >
              You changed your own access. Saving a grant ends the member&apos;s
              current sessions, and that includes this one, so sign in again to
              continue with the new access.
            </p>
          )}
          <div className="flex flex-wrap justify-end gap-3">
            {isSelfGrant ? (
              <button
                type="button"
                onClick={() =>
                  void signOut({
                    redirectTo: loginUrlWithReason(
                      "access_changed",
                      window.location.origin,
                    ),
                  })
                }
                className="inline-flex items-center gap-2 px-4 py-2.5 btn-primary text-body font-medium"
              >
                Sign in again <ArrowRight size={15} aria-hidden />
              </button>
            ) : (
              <>
                <button
                  type="button"
                  onClick={closeComposer}
                  className="rounded-md border border-border px-4 py-2.5 text-body font-medium text-navy hover:bg-surface-muted"
                >
                  Done
                </button>
                {!isPendingApproval && (
                  <button
                    type="button"
                    onClick={resetForAnother}
                    className="inline-flex items-center gap-2 px-4 py-2.5 btn-primary text-body font-medium"
                  >
                    <Plus size={15} aria-hidden /> Add another grant
                  </button>
                )}
              </>
            )}
          </div>
        </div>
      )}
    </DialogFrame>
  );
}

function GrantSelect({
  label,
  value,
  options,
  onChange,
  disabled = false,
}: {
  label: string;
  value: string;
  options: readonly (readonly [string, string])[];
  onChange: (value: string) => void;
  disabled?: boolean;
}) {
  return (
    <label className="block">
      <span className="mb-1.5 block text-caption font-medium text-navy">
        {label}
      </span>
      <select
        value={value}
        disabled={disabled}
        onChange={(event) => onChange(event.target.value)}
        className="w-full rounded-md border border-border bg-surface px-3 py-2.5 text-body text-navy disabled:opacity-65"
      >
        {options.map(([optionValue, optionLabel]) => (
          <option key={optionValue} value={optionValue}>
            {optionLabel}
          </option>
        ))}
      </select>
    </label>
  );
}

/**
 * Everything worth checking before a grant, in one notice at the top of the
 * step, styled by its strongest finding.
 *
 * A block or warning carries the server's assignment-time separation-of-duties
 * findings verbatim — each names the member's conflicting grant and, for a
 * block, what to change — so nothing here can contradict the rule that fired.
 * The one-line scope note is added only when the grant can still be given;
 * on a block it would be advice about a grant that cannot exist.
 */
type NoticeDecision = Readonly<{
  outcome: SodDecisionRead["outcome"];
  findings: readonly SodFinding[];
}>;

function GrantNotice({
  decision,
  scopeNote,
  memberName,
  grants,
  canAdministerGrants,
  onViewGrant,
}: {
  decision: NoticeDecision | null;
  scopeNote: string | null;
  memberName: string;
  grants: readonly BindingRead[];
  canAdministerGrants: boolean;
  onViewGrant: (grant: BindingRead) => void;
}) {
  const blocked = decision?.outcome === "block";
  const findings =
    decision && decision.outcome !== "allow" ? decision.findings : [];
  const note = blocked ? null : scopeNote;
  const { reviewable, askAdministrator } = conflictGrantActions(
    findings,
    grants,
    canAdministerGrants,
  );
  if (findings.length === 0 && !note) return null;
  const Icon = blocked ? OctagonAlert : TriangleAlert;
  return (
    <div
      role={blocked ? "alert" : "status"}
      data-testid="grant-notice"
      className={`flex items-start gap-3 rounded-md border px-4 py-3 text-body leading-relaxed text-navy ${
        blocked
          ? "border-critical/25 bg-critical-light"
          : "border-warning/30 bg-warning-light/50"
      }`}
    >
      <Icon
        size={18}
        className={`mt-0.5 shrink-0 ${blocked ? "text-critical" : "text-warning"}`}
        aria-hidden
      />
      <div className="min-w-0">
        <p className="font-semibold">
          {blocked ? "This grant can't be given" : "Check before granting"}
        </p>
        <div className="mt-1 space-y-1">
          {findings.map((finding) => (
            <p key={finding.code || finding.message}>{finding.message}</p>
          ))}
          {note && <p>{note}</p>}
        </div>
        {/* Review, never revoke, from here: the grant opens in the member's
          detail, where Revoke keeps its confirmation, reason and audit. */}
        {reviewable.map((grant) => (
          <button
            key={grant.id}
            type="button"
            onClick={() => onViewGrant(grant)}
            className="mt-2 inline-flex items-center gap-1 font-medium text-action hover:underline"
          >
            View {memberName}&apos;s {roleBundleLabel(grant.roleBundle)} grant
            <ArrowRight size={15} aria-hidden />
          </button>
        ))}
        {askAdministrator && (
          <p className="mt-2 font-medium">Ask an account administrator.</p>
        )}
      </div>
    </div>
  );
}

function SentencePreview({ sentence }: { sentence: string }) {
  return (
    <blockquote className="rounded-md border-l-4 border-action bg-action-light/45 px-4 py-3 text-body font-medium leading-relaxed text-navy">
      {sentence}
    </blockquote>
  );
}

function RevokeDialog({
  grant,
  onClose,
  onRevoked,
}: {
  grant: BindingRead;
  onClose: () => void;
  onRevoked: () => void;
}) {
  const [reason, setReason] = useState("");
  const [error, setError] = useState<string | null>(null);
  const revoke = useMutation({
    mutationFn: () =>
      authorizationApi.revokeAuthorizationBinding({
        bindingId: grant.id,
        bindingRevokeRequest: { reason: reason.trim() },
      }),
    onSuccess: onRevoked,
    onError: async (failure) =>
      setError((await normalizeApiError(failure)).message),
  });
  return (
    <DialogFrame title="Revoke access" onClose={onClose}>
      <form
        className="space-y-4 p-5"
        onSubmit={(event) => {
          event.preventDefault();
          if (reason.trim()) revoke.mutate();
        }}
      >
        <SentencePreview sentence={grant.authoritySentence} />
        <div className="rounded-md border border-warning/25 bg-warning-light/50 px-4 py-3 text-caption leading-relaxed text-navy">
          <p className="flex items-start gap-2">
            <KeyRound
              className="mt-0.5 shrink-0 text-warning"
              size={16}
              aria-hidden
            />{" "}
            This person loses this access immediately. Their current AequorOS
            sign-ins end and they will be asked to sign in again. Their other
            grants stay active.
          </p>
        </div>
        <label className="block">
          <span className="mb-1.5 block text-caption font-medium text-navy">
            Reason
          </span>
          <textarea
            required
            minLength={3}
            rows={3}
            value={reason}
            onChange={(event) => setReason(event.target.value)}
            className="w-full rounded-md border border-border bg-surface px-3 py-2 text-body text-navy"
            placeholder="Why this access is being revoked"
          />
        </label>
        {error && (
          <p role="alert" className="text-caption text-critical">
            {error}
          </p>
        )}
        <div className="flex justify-end gap-3">
          <button
            type="button"
            onClick={onClose}
            className="rounded-md border border-border px-4 py-2.5 text-body font-medium text-navy hover:bg-surface-muted"
          >
            Cancel
          </button>
          <button
            type="submit"
            disabled={!reason.trim() || revoke.isPending}
            className="inline-flex items-center gap-2 rounded-md bg-danger px-4 py-2.5 text-body font-medium text-white hover:opacity-90 disabled:opacity-50"
          >
            <Clock3 size={15} aria-hidden />{" "}
            {revoke.isPending ? "Revoking…" : "Revoke access"}
          </button>
        </div>
      </form>
    </DialogFrame>
  );
}

function RejectRequestDialog({
  request,
  onClose,
  onRejected,
}: {
  request: AccessRequestRead;
  onClose: () => void;
  onRejected: () => void;
}) {
  const [reason, setReason] = useState<GrantReasonDraft>({
    reasonCategory: "other" satisfies GrantReasonCategory,
    reasonDetail: "",
    reference: "",
    validUntil: "",
  });
  const [error, setError] = useState<string | null>(null);
  const reject = useMutation({
    mutationFn: () =>
      authorizationApi.rejectAuthorizationAccessRequest({
        requestId: request.id,
        accessRequestReject: {
          reasonCategory: reason.reasonCategory,
          reasonDetail: reason.reasonDetail.trim(),
          reference: reason.reference.trim() || null,
        },
      }),
    onSuccess: onRejected,
    onError: async (failure) =>
      setError((await normalizeApiError(failure)).message),
  });
  const complete = reasonDraftComplete(reason, { expiry: false });
  return (
    <DialogFrame title="Reject access request" onClose={onClose}>
      <form
        className="space-y-4 p-5"
        onSubmit={(event) => {
          event.preventDefault();
          if (complete) reject.mutate();
        }}
      >
        <p className="text-body text-navy">
          {request.requesterName} asked for {request.pageTitle}
          {request.institutionName ? ` at ${request.institutionName}` : ""}.
          Nothing is granted; they can ask again later, and your decision is
          recorded in the audit trail.
        </p>
        <GrantReasonFields value={reason} onChange={setReason} expiry={false} />
        {error && (
          <p role="alert" className="text-caption text-critical">
            {error}
          </p>
        )}
        <div className="flex justify-end gap-3">
          <button
            type="button"
            onClick={onClose}
            className="rounded-md border border-border px-4 py-2.5 text-body font-medium text-navy hover:bg-surface-muted"
          >
            Cancel
          </button>
          <button
            type="submit"
            disabled={!complete || reject.isPending}
            className="inline-flex items-center gap-2 rounded-md bg-danger px-4 py-2.5 text-body font-medium text-white hover:opacity-90 disabled:opacity-50"
          >
            <X size={15} aria-hidden />{" "}
            {reject.isPending ? "Rejecting…" : "Reject request"}
          </button>
        </div>
      </form>
    </DialogFrame>
  );
}

function InviteDialog({
  onClose,
  onInvited,
}: {
  onClose: () => void;
  onInvited: (result: MemberInvitationRead) => void;
}) {
  const [email, setEmail] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [error, setError] = useState<string | null>(null);
  const invite = useMutation({
    mutationFn: () =>
      authorizationApi.inviteOrganizationMember({
        memberInviteRequest: {
          email: email.trim(),
          displayName: displayName.trim() || null,
        },
      }),
    onSuccess: onInvited,
    onError: async (failure) =>
      setError((await normalizeApiError(failure)).message),
  });
  const complete = email.trim().includes("@");
  return (
    <DialogFrame title="Invite a member" onClose={onClose}>
      <form
        className="space-y-4 p-5"
        onSubmit={(event) => {
          event.preventDefault();
          setError(null);
          if (complete) invite.mutate();
        }}
      >
        <p className="text-body text-slate">
          They get an email to verify their address, choose a password and set
          up an authenticator. After that they sign in with single sign-on.
          Inviting someone gives them no access: add a grant once they appear
          below.
        </p>
        <label className="block">
          <span className="mb-1.5 block text-caption font-medium text-navy">
            Work email
          </span>
          <input
            type="email"
            required
            autoComplete="off"
            value={email}
            onChange={(event) => setEmail(event.target.value)}
            className="w-full rounded-md border border-border bg-surface px-3 py-2.5 text-body text-navy"
          />
        </label>
        <label className="block">
          <span className="mb-1.5 block text-caption font-medium text-navy">
            Name <span className="font-normal text-slate">(optional)</span>
          </span>
          <input
            type="text"
            autoComplete="off"
            value={displayName}
            onChange={(event) => setDisplayName(event.target.value)}
            className="w-full rounded-md border border-border bg-surface px-3 py-2.5 text-body text-navy"
          />
        </label>
        {error && (
          <p role="alert" className="text-caption text-critical">
            {error}
          </p>
        )}
        <div className="flex justify-end gap-3">
          <button
            type="button"
            onClick={onClose}
            className="rounded-md border border-border px-4 py-2.5 text-body font-medium text-navy hover:bg-surface-muted"
          >
            Cancel
          </button>
          <button
            type="submit"
            disabled={!complete || invite.isPending}
            className="inline-flex items-center gap-2 rounded-md btn-primary px-4 py-2.5 text-body font-medium disabled:opacity-50"
          >
            <Mail size={15} aria-hidden />
            {invite.isPending ? "Sending…" : "Send invitation"}
          </button>
        </div>
      </form>
    </DialogFrame>
  );
}
