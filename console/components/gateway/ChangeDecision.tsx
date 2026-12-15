"use client";

/**
 * One request to change who may file, and the decision on it. The person who asked
 * cannot approve it; the API refuses that too, and so does the database.
 */

import { useState } from "react";
import { Check, X } from "lucide-react";
import { ApiError, type GatewayChange } from "@/lib/api";
import { CHANGE_KIND, CHANGE_STATUS } from "@/lib/gateway-enrolment";
import { fmtTs } from "@/lib/format";
import {
  Button,
  Chip,
  CopyButton,
  ErrorPanel,
  Field,
  FieldRow,
  Input,
} from "@/components/ui";
import { ENVIRONMENT_LABEL, institutionTypeLabel } from "./labels";
import type { GatewayInstitutionType, ReportingGatewayContact } from "@/lib/api";

function text(value: unknown): string | null {
  return typeof value === "string" && value ? value : null;
}

function record(value: unknown): Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

/** What was asked for, in the terms the approver must check. */
function Content({ change }: { change: GatewayChange }) {
  const institution = record(change.payload.institution);
  const client = record(change.payload.client);
  const key = record(change.payload.signing_key);
  const software = record(client.software);
  const environment = text(change.payload.environment) ?? text(client.environment);
  const contacts = (institution.contacts ?? change.payload.contacts) as
    | ReportingGatewayContact[]
    | undefined;
  const type = text(institution.type) as GatewayInstitutionType | null;
  return (
    <>
      <FieldRow label="Institution code">
        <span className="font-mono">{change.institution_code}</span>
      </FieldRow>
      {text(institution.name) && (
        <FieldRow label="Institution">{text(institution.name)}</FieldRow>
      )}
      {type && <FieldRow label="Licence type">{institutionTypeLabel(type)}</FieldRow>}
      {(environment === "sandbox" || environment === "production") && (
        <FieldRow label="Environment">{ENVIRONMENT_LABEL[environment]}</FieldRow>
      )}
      {(contacts ?? []).map((contact) => (
        <FieldRow key={contact.email} label="Reporting contact">
          {contact.name} · {contact.email}
        </FieldRow>
      ))}
      {text(software.name) && (
        <FieldRow label="Software">
          {text(software.name)} {text(software.version)}
        </FieldRow>
      )}
      {text(key.kid) && (
        <FieldRow label="Key name">
          <span className="font-mono">{text(key.kid)}</span>
        </FieldRow>
      )}
      {change.key_thumbprint && (
        <FieldRow label="Key fingerprint">
          <span className="break-all font-mono">{change.key_thumbprint}</span>
        </FieldRow>
      )}
    </>
  );
}

/** The client id and certificate to hand to the institution; both are public. */
function Issued({ result }: { result: Record<string, unknown> }) {
  const id = text(result.client_id);
  const certificate = text(result.certificate_pem);
  const chain = text(result.certificate_chain_pem);
  if (!id || !certificate) return null;
  return (
    <>
      <FieldRow label="Client id">
        <span className="font-mono">{id}</span> <CopyButton value={id} />
      </FieldRow>
      <FieldRow label="Send to the institution">
        <CopyButton value={certificate} label="Copy certificate" />
        {chain && <CopyButton value={chain} label="Copy chain" />}
      </FieldRow>
    </>
  );
}

export function ChangeDecision({
  change,
  allowed = true,
  onApprove,
  onDecline,
}: {
  change: GatewayChange;
  /** False while the reader's session does not allow changes to this bank. */
  allowed?: boolean;
  onApprove: (note: string | null) => Promise<void>;
  onDecline: (note: string) => Promise<void>;
}) {
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState<"approve" | "decline" | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const status = CHANGE_STATUS[change.status];
  const noteValid = note.trim().length >= 3;
  const noteId = `change-note-${change.id}`;

  async function act(kind: "approve" | "decline") {
    setBusy(kind);
    setError(null);
    try {
      await (kind === "approve" ? onApprove(note.trim() || null) : onDecline(note.trim()));
      setNote("");
    } catch (err) {
      setError(
        err instanceof ApiError
          ? err
          : new ApiError("decision_failed", "The decision was not recorded.", 0),
      );
    } finally {
      setBusy(null);
    }
  }

  return (
    <div className="space-y-2 rounded-md border border-border px-3 py-2.5">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-body font-medium text-ink">{CHANGE_KIND[change.kind]}</span>
        <Chip tone={status.tone}>{status.label}</Chip>
      </div>
      <div className="space-y-1">
        <Content change={change} />
        <FieldRow label="Reason">{change.reason}</FieldRow>
        <FieldRow label="Asked for by">
          {change.requested_by} · {fmtTs(change.requested_at)}
        </FieldRow>
        {change.decided_at && change.decided_by && (
          <FieldRow label={change.status === "withdrawn" ? "Withdrawn by" : "Decided by"}>
            {change.decided_by} · {fmtTs(change.decided_at)}
            {change.decision_note ? ` · ${change.decision_note}` : ""}
          </FieldRow>
        )}
        {change.result && <Issued result={change.result} />}
      </div>
      {change.last_error && change.status === "pending" && (
        <p className="text-caption leading-relaxed text-warning" role="status">
          The last attempt did not complete: {change.last_error}
        </p>
      )}
      {change.status === "pending" && (
        <div className="space-y-2 border-t border-border-light pt-2">
          {change.can_approve ? (
            change.key_thumbprint && (
              <p className="text-caption text-slate">
                Confirm the key fingerprint with the institution by telephone before approving.
              </p>
            )
          ) : (
            <p className="text-caption text-slate">
              You asked for this, so another administrator must approve it.
            </p>
          )}
          <Field
            label="Note"
            htmlFor={noteId}
            hint={change.can_approve ? "Required to decline." : "Required to withdraw."}
          >
            <Input
              id={noteId}
              maxLength={500}
              value={note}
              onChange={(e) => setNote(e.target.value)}
              disabled={!allowed}
            />
          </Field>
          <div className="flex flex-wrap gap-2">
            {change.can_approve && (
              <Button
                size="sm"
                loading={busy === "approve"}
                disabled={!allowed || busy !== null}
                icon={<Check size={14} aria-hidden />}
                onClick={() => void act("approve")}
              >
                Approve
              </Button>
            )}
            <Button
              size="sm"
              variant="secondary"
              loading={busy === "decline"}
              disabled={!allowed || !noteValid || busy !== null}
              icon={<X size={14} aria-hidden />}
              onClick={() => void act("decline")}
            >
              {change.can_approve ? "Decline" : "Withdraw"}
            </Button>
          </div>
        </div>
      )}
      {error && <ErrorPanel error={error} context="Decision" />}
    </div>
  );
}
