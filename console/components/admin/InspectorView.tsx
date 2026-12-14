"use client";

import { useEffect, useMemo, useState } from "react";
import Link from "next/link";
import { ArrowUpRight, Eye, Plus, ShieldAlert, XCircle } from "lucide-react";
import {
  endInspectorSession,
  listInspectorSessions,
  listTenants,
  startInspectorSession,
  type InspectorAccess,
  type InspectorMode,
  type InspectorSession,
} from "@/lib/api";
import { useApi, useMutation } from "@/lib/use-api";
import { useInspector } from "@/lib/inspector";
import { DASH, fmtTimestamp, fmtTs, relTime } from "@/lib/format";
import {
  Button,
  Chip,
  type Column,
  DataTable,
  Field,
  FormError,
  InfoTip,
  Input,
  KpiStat,
  MonoId,
  Modal,
  PageHeader,
  SectionCard,
  Select,
  SkeletonRows,
  StatusPill,
  Textarea,
} from "@/components/ui";
import { AdminBoundary } from "./AdminBoundary";
import { isSessionLive } from "./util";
import {
  inspectorDurationValue,
  inspectorDurationMinutes,
  type InspectorDurationUnit,
} from "@/lib/inspector-duration";
import { examinedOptionOf, splitExaminedOption } from "@/lib/inspector-bank";

interface StartForm {
  organization_id: string;
  /** The examined institution. Required: the act-as-examiner token inherits it,
   * and the tenant API serves a cited register only for that bank. */
  bank_id: string;
  reason: string;
  support_reference: string;
  mode: InspectorMode;
  access: InspectorAccess;
  ttl_minutes: number;
}

const BLANK_FORM: StartForm = {
  organization_id: "",
  bank_id: "",
  reason: "",
  support_reference: "",
  mode: "consent",
  access: "read_only",
  ttl_minutes: 30,
};

export default function InspectorView() {
  const { active, setActive, refresh } = useInspector();

  const [activeOnly, setActiveOnly] = useState(false);
  const [orgFilter, setOrgFilter] = useState("");
  const [startOpen, setStartOpen] = useState(false);
  const [durationUnit, setDurationUnit] =
    useState<InspectorDurationUnit>("hours");
  const [form, setForm] = useState<StartForm>(BLANK_FORM);
  const [formErr, setFormErr] = useState<
    Partial<Record<keyof StartForm, string>>
  >({});

  // A 1s tick so expiry countdowns and live/expired state stay current.
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, []);

  const tenants = useApi(listTenants);
  const sessions = useApi(
    () =>
      listInspectorSessions({
        active: activeOnly ? true : undefined,
        organizationId: orgFilter || undefined,
      }),
    [activeOnly, orgFilter],
  );

  const orgName = useMemo(() => {
    const map = new Map<string, string>();
    for (const t of tenants.data?.tenants ?? [])
      map.set(t.organization_id, t.organization_name);
    return map;
  }, [tenants.data]);

  const examinedOption = examinedOptionOf(form.organization_id, form.bank_id);

  const examinedBankLabel = useMemo(() => {
    const tenant = (tenants.data?.tenants ?? []).find(
      (t) =>
        t.organization_id === form.organization_id &&
        t.bank_id === form.bank_id,
    );
    return tenant?.bank_name ?? null;
  }, [tenants.data, form.organization_id, form.bank_id]);

  const startM = useMutation(startInspectorSession, {
    errorContext: "Start inspection",
    successMessage: (s) => `Inspecting ${s.organization_id}`,
    onSuccess: (s) => {
      setActive(s);
      setStartOpen(false);
      setForm(BLANK_FORM);
      setFormErr({});
      sessions.reload();
      refresh();
    },
  });

  const endM = useMutation(endInspectorSession, {
    errorContext: "End session",
    successMessage: "Inspection ended",
    onSuccess: (_result, sessionId) => {
      if (active && active.session_id === sessionId) setActive(null);
      sessions.reload();
      refresh();
    },
  });

  function openStart() {
    setForm(BLANK_FORM);
    setDurationUnit("hours");
    setFormErr({});
    startM.reset();
    setStartOpen(true);
  }

  function submitStart() {
    const errs: Partial<Record<keyof StartForm, string>> = {};
    if (!form.organization_id)
      errs.organization_id = "Choose a tenant to inspect.";
    if (!form.bank_id)
      errs.bank_id = hasTenants
        ? "This organization has no bank yet, so there is no institution to examine."
        : "Enter the institution this session examines.";
    if (!form.reason.trim())
      errs.reason = "A reason is required and is written to the audit log.";
    if (!form.support_reference.trim())
      errs.support_reference = "A support reference is required.";
    if (
      !Number.isFinite(form.ttl_minutes) ||
      form.ttl_minutes < 15 ||
      form.ttl_minutes > 60
    ) {
      errs.ttl_minutes =
        durationUnit === "hours"
          ? "Session duration must be between 0.25 and 1 hour."
          : "Session duration must be between 15 and 60 minutes.";
    }
    setFormErr(errs);
    if (Object.keys(errs).length > 0) return;
    void startM.mutate({
      organization_id: form.organization_id,
      bank_id: form.bank_id,
      reason: form.reason.trim(),
      support_reference: form.support_reference.trim(),
      mode: form.mode,
      access: form.access,
      ttl_minutes: form.ttl_minutes,
    });
  }

  const rows = sessions.data?.sessions ?? [];
  const liveCount = rows.filter((s) => isSessionLive(s.expires_at, now)).length;
  const breakGlassLive = rows.filter(
    (s) => isSessionLive(s.expires_at, now) && s.mode === "break_glass",
  ).length;

  const hasTenants = (tenants.data?.tenants.length ?? 0) > 0;

  const columns: Column<InspectorSession>[] = [
    {
      key: "org",
      header: "Organization",
      sortable: true,
      sortAccessor: (s) => orgName.get(s.organization_id) ?? s.organization_id,
      render: (s) => (
        <div className="min-w-0">
          <div className="truncate text-navy">
            {orgName.get(s.organization_id) ?? "Unknown org"}
          </div>
          <MonoId id={s.organization_id} />
        </div>
      ),
    },
    {
      key: "bank",
      header: "Examination bank",
      sortable: true,
      sortAccessor: (s) => s.bank_id ?? "",
      render: (s) =>
        s.bank_id ? (
          <MonoId id={s.bank_id} />
        ) : (
          // Opened before the binding landed: no institution, no register reads.
          <span className="text-caption text-muted">—</span>
        ),
    },
    {
      key: "mode",
      header: "Mode",
      render: (s) =>
        s.mode === "break_glass" ? (
          <StatusPill tone="breach">break-glass</StatusPill>
        ) : (
          <StatusPill tone="approaching">consent</StatusPill>
        ),
    },
    {
      key: "access",
      header: "Access",
      render: (s) =>
        s.read_only ? <Chip>read-only</Chip> : <Chip tone="warn">changes</Chip>,
    },
    {
      key: "state",
      header: "State",
      sortable: true,
      sortAccessor: (s) => (isSessionLive(s.expires_at, now) ? 1 : 0),
      render: (s) =>
        isSessionLive(s.expires_at, now) ? (
          <Chip tone="ok">active</Chip>
        ) : (
          <Chip>expired</Chip>
        ),
    },
    {
      key: "started_by",
      header: "Started by",
      sortable: true,
      sortAccessor: (s) => s.started_by,
      render: (s) => <span className="text-ink">{s.started_by}</span>,
    },
    {
      key: "started",
      header: "Started",
      sortable: true,
      sortAccessor: (s) => s.started_at,
      render: (s) => (
        <span
          className="font-mono text-caption text-slate"
          title={fmtTs(s.started_at)}
        >
          {fmtTimestamp(s.started_at)}
        </span>
      ),
    },
    {
      key: "expires",
      header: "Expires",
      sortable: true,
      sortAccessor: (s) => s.expires_at,
      render: (s) => {
        const live = isSessionLive(s.expires_at, now);
        return (
          <span
            className={live ? "text-ink" : "text-slate-light"}
            title={fmtTs(s.expires_at)}
          >
            {relTime(s.expires_at)}
          </span>
        );
      },
    },
    {
      key: "reason",
      header: "Reason",
      render: (s) => (
        <span
          className="block max-w-[16rem] truncate text-slate"
          title={s.reason}
        >
          {s.reason || DASH}
        </span>
      ),
    },
    {
      key: "actions",
      header: "",
      align: "right",
      render: (s) => (
        <div className="flex items-center justify-end gap-1.5">
          <Link
            href={`/tenants/${s.organization_id}`}
            className="inline-flex items-center gap-1 rounded-sm border border-border px-2.5 py-1 text-caption font-medium text-ink transition-colors hover:bg-surface"
          >
            View tenant
            <ArrowUpRight size={13} aria-hidden />
          </Link>
          {isSessionLive(s.expires_at, now) && (
            <Button
              size="sm"
              variant="ghost"
              icon={<XCircle size={13} aria-hidden />}
              loading={endM.loading}
              onClick={() => void endM.mutate(s.session_id)}
            >
              End
            </Button>
          )}
        </div>
      ),
    },
  ];

  return (
    <div>
      <PageHeader
        breadcrumbs={[{ label: "Admin" }, { label: "Tenant Inspector" }]}
        title="Tenant Inspector"
        subtitle="Time-boxed, audited cross-tenant inspection sessions."
        action={
          <Button icon={<Plus size={15} aria-hidden />} onClick={openStart}>
            Start session
          </Button>
        }
      />

      {/* Prominent what-this-is-not explainer */}
      <div className="mb-4 flex items-start gap-3 rounded-lg border border-action/30 bg-action-light px-4 py-3">
        <Eye size={18} className="mt-0.5 shrink-0 text-action" aria-hidden />
        <div className="text-caption text-navy">
          <p className="font-medium">
            Audited, time-boxed inspection.
          </p>
          <p className="mt-0.5 text-slate">
            A session is read-only unless it is opened to make changes, and then
            only to the one bank it names. It does <strong>not</strong> sign you in as a tenant user and
            is not act-as-user. Every session is recorded in the operator audit
            log, carries a required reason, and self-expires. While one is
            active, an un-dismissable banner shows across the console until you
            end it.
          </p>
        </div>
      </div>

      <div className="mb-4 grid grid-cols-1 gap-4 sm:grid-cols-3">
        <KpiStat
          label="Active sessions"
          value={liveCount}
          status={liveCount > 0 ? "warn" : "ok"}
        />
        <KpiStat
          label="Break-glass active"
          value={breakGlassLive}
          status={breakGlassLive > 0 ? "crit" : "ok"}
        />
        <KpiStat label="Sessions shown" value={rows.length} />
      </div>

      {active && (
        <div className="mb-4 flex items-center gap-2 rounded-md border border-warning/30 bg-warning-light px-3 py-2 text-caption text-warning">
          <ShieldAlert size={14} className="shrink-0" aria-hidden />
          You have an active inspection on{" "}
          <span className="font-mono">{active.organization_id}</span> — the
          banner above stays until you end it.
        </div>
      )}

      <SectionCard
        title={
          <span className="inline-flex items-center gap-1.5">
            Inspection sessions
            <InfoTip label="About inspection sessions" width="w-80">
              Consent sessions run with the tenant&apos;s knowledge; break-glass is emergency access
              without consent and requires the operator_admin role — the API
              returns 403 otherwise, surfaced here. Sessions expire
              automatically when their duration ends; state is derived from the
              expiry (the log is append-only).
            </InfoTip>
          </span>
        }
        actions={
          <>
            <div className="w-36">
              <Select
                aria-label="Session state filter"
                value={activeOnly ? "active" : "all"}
                onChange={(e) => setActiveOnly(e.target.value === "active")}
              >
                <option value="all">All sessions</option>
                <option value="active">Active only</option>
              </Select>
            </div>
            <div className="w-52">
              <Select
                aria-label="Organization filter"
                value={orgFilter}
                onChange={(e) => setOrgFilter(e.target.value)}
                disabled={!hasTenants}
              >
                <option value="">All organizations</option>
                {(tenants.data?.tenants ?? []).map((t) => (
                  <option key={t.organization_id} value={t.organization_id}>
                    {t.organization_name}
                  </option>
                ))}
              </Select>
            </div>
          </>
        }
        noPadding
      >
        <AdminBoundary
          loading={sessions.loading}
          error={sessions.error}
          onRetry={sessions.reload}
          surface="Tenant Inspector"
          skeleton={<SkeletonRows rows={6} />}
        >
          <DataTable
            columns={columns}
            rows={rows}
            initialSort={{ key: "started", dir: "desc" }}
            emptyMessage={
              activeOnly || orgFilter
                ? "No sessions match these filters."
                : "No inspection sessions yet. Start one to view a tenant read-only."
            }
          />
        </AdminBoundary>
      </SectionCard>

      {/* Start session */}
      <Modal
        open={startOpen}
        onClose={() => setStartOpen(false)}
        title="Start inspection session"
        size="md"
        footer={
          <>
            <Button variant="secondary" onClick={() => setStartOpen(false)}>
              Cancel
            </Button>
            <Button onClick={submitStart} loading={startM.loading}>
              Start session
            </Button>
          </>
        }
      >
        <div className="space-y-4">
          <Field
            label="Organization"
            required
            error={formErr.organization_id}
            htmlFor="insp-org"
          >
            {hasTenants ? (
              <Select
                id="insp-org"
                value={examinedOption}
                invalid={Boolean(formErr.organization_id)}
                onChange={(e) => {
                  const { organizationId, bankId } = splitExaminedOption(
                    e.target.value,
                  );
                  setForm((f) => ({
                    ...f,
                    organization_id: organizationId,
                    bank_id: bankId,
                  }));
                }}
              >
                <option value="">Select a tenant…</option>
                {(tenants.data?.tenants ?? []).map((t) => (
                  <option
                    key={examinedOptionOf(t.organization_id, t.bank_id)}
                    value={examinedOptionOf(t.organization_id, t.bank_id)}
                  >
                    {t.organization_name} · {t.organization_id}
                    {t.bank_id
                      ? ` · ${t.bank_name ?? "unnamed bank"} (${t.bank_id})`
                      : " · no bank"}
                  </option>
                ))}
              </Select>
            ) : (
              <Input
                id="insp-org"
                placeholder="OR-XXXXXXXX"
                value={form.organization_id}
                invalid={Boolean(formErr.organization_id)}
                onChange={(e) =>
                  setForm((f) => ({ ...f, organization_id: e.target.value }))
                }
              />
            )}
          </Field>

          <Field
            label="Examination bank"
            required
            error={formErr.bank_id}
            htmlFor="insp-bank"
            hint="The session is bound to ONE institution: its act-as-examiner token reads this bank's filed registers and no other institution's."
          >
            {hasTenants ? (
              <p className="text-body" id="insp-bank">
                {examinedBankLabel ?? "Select a tenant to resolve its bank"}{" "}
                <span className="font-mono text-caption text-muted">
                  {form.bank_id || "—"}
                </span>
              </p>
            ) : (
              <Input
                id="insp-bank"
                placeholder="BK-XXXXXXXX"
                value={form.bank_id}
                invalid={Boolean(formErr.bank_id)}
                onChange={(e) =>
                  setForm((f) => ({ ...f, bank_id: e.target.value }))
                }
              />
            )}
          </Field>

          <Field
            label="Reason"
            required
            error={formErr.reason}
            htmlFor="insp-reason"
          >
            <Textarea
              id="insp-reason"
              rows={2}
              placeholder="Investigating ticket #1234 — LCR figures look wrong after last ingestion."
              value={form.reason}
              invalid={Boolean(formErr.reason)}
              onChange={(e) =>
                setForm((f) => ({ ...f, reason: e.target.value }))
              }
            />
          </Field>

          <Field
            label="Support reference"
            required
            error={formErr.support_reference}
            htmlFor="insp-reference"
          >
            <Input
              id="insp-reference"
              value={form.support_reference}
              maxLength={200}
              invalid={Boolean(formErr.support_reference)}
              onChange={(e) =>
                setForm((f) => ({ ...f, support_reference: e.target.value }))
              }
              placeholder="Ticket or incident reference"
            />
          </Field>

          <Field
            label="Access"
            required
            htmlFor="insp-access"
            hint={
              form.access === "changes"
                ? "Allows staff changes to this bank only. Every change is recorded."
                : "Look only. Nothing can be changed."
            }
          >
            <Select
              id="insp-access"
              value={form.access}
              onChange={(e) =>
                setForm((f) => ({
                  ...f,
                  access: e.target.value as InspectorAccess,
                }))
              }
            >
              <option value="read_only">Read-only</option>
              <option value="changes">Make changes to this bank</option>
            </Select>
          </Field>

          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            <Field
              label="Mode"
              required
              hint={
                form.mode === "break_glass"
                  ? "Break-glass — requires operator_admin."
                  : undefined
              }
              htmlFor="insp-mode"
            >
              <Select
                id="insp-mode"
                value={form.mode}
                onChange={(e) =>
                  setForm((f) => ({
                    ...f,
                    mode: e.target.value as InspectorMode,
                  }))
                }
              >
                <option value="consent">Consent (with tenant knowledge)</option>
                <option value="break_glass">
                  Break-glass (emergency, admin)
                </option>
              </Select>
            </Field>

            <div className="grid grid-cols-2 items-start gap-2">
              <Field
                label="Session duration"
                required
                error={formErr.ttl_minutes}
                htmlFor="insp-ttl"
              >
                <Input
                  id="insp-ttl"
                  type="number"
                  min={durationUnit === "hours" ? 0.25 : 15}
                  max={durationUnit === "hours" ? 1 : 60}
                  step={durationUnit === "hours" ? 5 / 60 : 5}
                  value={String(
                    inspectorDurationValue(form.ttl_minutes, durationUnit),
                  )}
                  invalid={Boolean(formErr.ttl_minutes)}
                  onChange={(e) =>
                    setForm((f) => ({
                      ...f,
                      ttl_minutes: inspectorDurationMinutes(
                        Number(e.target.value),
                        durationUnit,
                      ),
                    }))
                  }
                />
              </Field>
              <Field label="Unit" htmlFor="insp-duration-unit">
                <Select
                  id="insp-duration-unit"
                  aria-label="Session duration unit"
                  value={durationUnit}
                  onChange={(e) =>
                    setDurationUnit(
                      e.target.value === "minutes" ? "minutes" : "hours",
                    )
                  }
                >
                  <option value="hours">Hours</option>
                  <option value="minutes">Minutes</option>
                </Select>
              </Field>
            </div>
          </div>

          {form.mode === "break_glass" && (
            <div className="flex items-start gap-2 rounded-md border border-critical/30 bg-critical-light px-3 py-2 text-caption text-critical">
              <ShieldAlert size={14} className="mt-0.5 shrink-0" aria-hidden />
              Break-glass grants emergency read access without tenant consent
              and is reserved for operator_admin. The request is refused (403)
              if your role is insufficient.
            </div>
          )}

          {startM.error && (
            <FormError>
              {startM.error.code} · {startM.error.message}
            </FormError>
          )}
        </div>
      </Modal>
    </div>
  );
}
