"use client";

/**
 * AequorOS Reporting Gateway — enrol this tenant's bank (channel operator only).
 *
 * The gateway is AequorOS' own reporting channel, so banks never request
 * credentials or install certificates: staff enrol them here. It takes two
 * administrators: one asks, another approves, and only then is the gateway called.
 * Enrolment creates the bank's API client key and filing signature key in the
 * platform vault, has the gateway issue the client and register the key, and tests
 * the connection; the bank can file only once a test has passed. Enrolling again
 * reuses the bank's keys, so nothing is issued twice. Nothing is filed here.
 *
 * The status is the gateway's own answer when the page was read, not a stored flag.
 */

import { useState, type FormEvent } from "react";
import { PlugZap, RadioTower } from "lucide-react";
import {
  ApiError,
  approveReportingGatewayEnrolment,
  declineReportingGatewayEnrolment,
  getReportingGatewayEnrolment,
  requestReportingGatewayEnrolment,
  testReportingGatewayConnection,
  type ReportingGatewayEnrolment,
} from "@/lib/api";
import { useApi } from "@/lib/use-api";
import { useInspector } from "@/lib/inspector";
import { CONNECTION_STATE, isOpen, mayChangeBank } from "@/lib/gateway-enrolment";
import { fmtDate, fmtTs, DASH } from "@/lib/format";
import {
  Button,
  Chip,
  ErrorPanel,
  Field,
  FieldRow,
  Input,
  QueryBoundary,
  SectionCard,
  SkeletonRows,
} from "@/components/ui";
import { ChangeDecision } from "@/components/gateway/ChangeDecision";
import { GatewayCertificateRenewal } from "./GatewayCertificateRenewal";

const CODE = /^\d{4}$/;
const EMAIL = /^[^@\s]+@[^@\s]+$/;

function environmentLabel(
  value: ReportingGatewayEnrolment["environment"],
): string {
  return value === "production"
    ? "Production"
    : value === "sandbox"
      ? "Sandbox"
      : DASH;
}

function AskForm({
  enrolment,
  bankName,
  allowed,
  onAsk,
}: {
  enrolment: ReportingGatewayEnrolment;
  bankName: string;
  allowed: boolean;
  onAsk: (
    body: Parameters<typeof requestReportingGatewayEnrolment>[2],
  ) => Promise<void>;
}) {
  const [code, setCode] = useState("");
  const [contactName, setContactName] = useState("");
  const [contactEmail, setContactEmail] = useState("");
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);

  const codeInvalid = code.trim() !== "" && !CODE.test(code.trim());
  const emailInvalid =
    contactEmail.trim() !== "" && !EMAIL.test(contactEmail.trim());
  const ready =
    allowed &&
    !codeInvalid &&
    contactName.trim() !== "" &&
    EMAIL.test(contactEmail.trim()) &&
    reason.trim().length >= 3;

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!ready) return;
    setBusy(true);
    setError(null);
    try {
      await onAsk({
        institution_code: code.trim() || null,
        contacts: [
          {
            role: "Regulatory reporting contact",
            name: contactName.trim(),
            email: contactEmail.trim(),
          },
        ],
        reason: reason.trim(),
      });
    } catch (err) {
      setError(
        err instanceof ApiError
          ? err
          : new ApiError("request_failed", "The request was not sent.", 0),
      );
    } finally {
      setBusy(false);
    }
  }

  return (
    <form
      onSubmit={submit}
      className="space-y-3"
      aria-label="Ask for enrolment on the gateway"
    >
      <p className="text-caption leading-relaxed text-slate">
        {enrolment.enrolled
          ? `Enrolling ${bankName} again reuses its keys and tests the connection.`
          : `Creates ${bankName}'s secure connection and its own filing signature key, registers them on the gateway, and tests the connection. Nothing is filed.`}{" "}
        Another administrator approves the request before anything happens.
      </p>
      <Field
        label="Institution code"
        htmlFor="gateway-code"
        hint="Four digits. Leave blank to use the code in the bank's institution profile."
        error={
          codeInvalid ? "Enter the four-digit institution code." : undefined
        }
      >
        <Input
          id="gateway-code"
          inputMode="numeric"
          placeholder={enrolment.institution_code ?? "e.g. 0142"}
          value={code}
          onChange={(e) => setCode(e.target.value)}
          disabled={!allowed || enrolment.enrolled}
        />
      </Field>
      <div className="grid gap-3 sm:grid-cols-2">
        <Field
          label="Reporting contact"
          htmlFor="gateway-contact-name"
          required
        >
          <Input
            id="gateway-contact-name"
            placeholder="Name and title"
            value={contactName}
            onChange={(e) => setContactName(e.target.value)}
            disabled={!allowed}
          />
        </Field>
        <Field
          label="Contact email"
          htmlFor="gateway-contact-email"
          required
          error={emailInvalid ? "Enter an email address." : undefined}
        >
          <Input
            id="gateway-contact-email"
            type="email"
            placeholder="regreporting@bank"
            value={contactEmail}
            onChange={(e) => setContactEmail(e.target.value)}
            disabled={!allowed}
          />
        </Field>
      </div>
      <Field
        label="Reason"
        htmlFor="gateway-reason"
        required
        hint="Shown to the approver and kept in the staff log."
      >
        <Input
          id="gateway-reason"
          maxLength={500}
          value={reason}
          onChange={(e) => setReason(e.target.value)}
          disabled={!allowed}
        />
      </Field>
      <Button
        type="submit"
        loading={busy}
        disabled={!ready}
        icon={<RadioTower size={14} aria-hidden />}
      >
        {enrolment.enrolled ? "Ask to enrol again" : "Ask for enrolment"}
      </Button>
      {error && <ErrorPanel error={error} context="Enrolment request" />}
    </form>
  );
}

export function ReportingGatewaySection({
  orgId,
  bankId,
  bankName,
}: {
  orgId: string;
  bankId: string;
  bankName: string;
}) {
  const status = useApi(
    () => getReportingGatewayEnrolment(orgId, bankId),
    [orgId, bankId],
  );
  const { sessions } = useInspector();
  const allowed = mayChangeBank(sessions, bankId, Date.now());
  const [testing, setTesting] = useState(false);
  const [testError, setTestError] = useState<ApiError | null>(null);
  const [result, setResult] = useState<ReportingGatewayEnrolment | null>(null);

  const enrolment = result ?? status.data;
  const request = enrolment?.enrolment_request ?? null;
  const state = enrolment ? CONNECTION_STATE[enrolment.state] : null;

  async function test() {
    setTesting(true);
    setTestError(null);
    try {
      setResult(await testReportingGatewayConnection(orgId, bankId));
    } catch (err) {
      setTestError(
        err instanceof ApiError
          ? err
          : new ApiError("test_failed", "The test did not run.", 0),
      );
    } finally {
      setTesting(false);
    }
  }

  return (
    <SectionCard
      title="AequorOS Reporting Gateway"
      subtitle="Enrol the bank so its approved returns can be filed through the gateway. Banks have nothing to set up."
      actions={state ? <Chip tone={state.tone}>{state.label}</Chip> : undefined}
    >
      <QueryBoundary
        loading={status.loading && !status.data}
        error={status.error}
        onRetry={status.reload}
        skeleton={<SkeletonRows rows={3} />}
        context="Gateway enrolment"
      >
        {enrolment && (
          <>
            {!allowed && (
              <p
                role="status"
                className="mb-4 rounded-md border border-warning/30 bg-warning-light px-3 py-2 text-caption text-warning"
              >
                Your session is read-only. To change anything here, start a
                session that allows changes to this bank.
              </p>
            )}
            {enrolment.state_detail && (
              <p role="status" className="mb-4 text-caption text-warning">
                {enrolment.state_detail}
              </p>
            )}
            <div className="grid gap-6 lg:grid-cols-2">
              <div className="space-y-1">
                <FieldRow label="Institution code">
                  <span className="font-mono">
                    {enrolment.institution_code ?? DASH}
                  </span>
                </FieldRow>
                <FieldRow label="Environment">
                  {environmentLabel(enrolment.environment)}
                </FieldRow>
                <FieldRow label="API client">
                  <span className="font-mono">
                    {enrolment.client_id ?? DASH}
                  </span>
                </FieldRow>
                <FieldRow label="Client certificate">
                  {enrolment.certificate_not_after
                    ? `valid until ${fmtDate(enrolment.certificate_not_after)}`
                    : DASH}
                </FieldRow>
                <FieldRow label="Signature key">
                  <span className="font-mono">
                    {enrolment.signing_kid ?? DASH}
                  </span>
                </FieldRow>
                <FieldRow label="Enrolled">
                  {enrolment.enrolled_at ? (
                    <span title={fmtTs(enrolment.enrolled_at)}>
                      {fmtDate(enrolment.enrolled_at)}
                    </span>
                  ) : (
                    DASH
                  )}
                </FieldRow>
                <FieldRow label="Connection test">
                  {enrolment.last_connection_test_at
                    ? `${enrolment.last_connection_test_ok ? "passed" : "failed"} · ${fmtTs(enrolment.last_connection_test_at)}`
                    : DASH}
                </FieldRow>
                {enrolment.enrolled && (
                  <div className="pt-2">
                    <Button
                      size="sm"
                      variant="secondary"
                      loading={testing}
                      disabled={!allowed}
                      icon={<PlugZap size={14} aria-hidden />}
                      onClick={() => void test()}
                    >
                      Test connection
                    </Button>
                  </div>
                )}
                {testError && (
                  <ErrorPanel error={testError} context="Connection test" />
                )}
                {result?.message && (
                  <p
                    role="status"
                    className={`pt-2 text-caption font-medium ${result.last_connection_test_ok === false ? "text-warning" : "text-success"}`}
                  >
                    {result.message}
                  </p>
                )}
              </div>

              <div className="space-y-4">
                {request && (
                  <ChangeDecision
                    key={request.id}
                    change={request}
                    allowed={allowed}
                    onApprove={async (note) =>
                      setResult(
                        await approveReportingGatewayEnrolment(
                          orgId,
                          bankId,
                          request.id,
                          note,
                        ),
                      )
                    }
                    onDecline={async (note) =>
                      setResult(
                        await declineReportingGatewayEnrolment(
                          orgId,
                          bankId,
                          request.id,
                          note,
                        ),
                      )
                    }
                  />
                )}
                {!isOpen(request) && (
                  <AskForm
                    enrolment={enrolment}
                    bankName={bankName}
                    allowed={allowed}
                    onAsk={async (body) =>
                      setResult(
                        await requestReportingGatewayEnrolment(
                          orgId,
                          bankId,
                          body,
                        ),
                      )
                    }
                  />
                )}
              </div>
            </div>
          </>
        )}
        {enrolment?.enrolled && (
          <div className="mt-6 border-t border-border pt-5">
            <GatewayCertificateRenewal
              orgId={orgId}
              bankId={bankId}
              enrolment={enrolment}
              allowed={allowed}
              onChanged={(renewed) => {
                // The renewal panel shows its own outcome, so it is not repeated above.
                setResult({ ...renewed, message: null });
              }}
            />
          </div>
        )}
      </QueryBoundary>
    </SectionCard>
  );
}
