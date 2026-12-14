"use client";

/** Requests to change who may file: those waiting first, then what was decided. */

import Link from "next/link";
import { approveGatewayChange, declineGatewayChange, type GatewayChange } from "@/lib/api";
import { CHANGE_KIND, isOpen } from "@/lib/gateway-enrolment";
import { fmtTs } from "@/lib/format";
import { Chip, SectionCard } from "@/components/ui";
import { ChangeDecision } from "./ChangeDecision";

/** A bank's enrolment is decided on its tenant page, in a session for that bank. */
function BankChange({ change }: { change: GatewayChange }) {
  return (
    <div className="flex flex-wrap items-center gap-2 rounded-md border border-border px-3 py-2.5 text-caption">
      <span className="text-body font-medium text-ink">{CHANGE_KIND[change.kind]}</span>
      <Chip tone="accent">Waiting for approval</Chip>
      <span className="text-slate">
        Institution <span className="font-mono">{change.institution_code}</span> · asked for by{" "}
        {change.requested_by} · {fmtTs(change.requested_at)}
      </span>
      <Link
        href={`/tenants/${encodeURIComponent(change.organization_id ?? "")}`}
        className="ml-auto text-action hover:underline"
      >
        Review on the bank&rsquo;s page
      </Link>
    </div>
  );
}

const DECIDED_SHOWN = 10;

export function ChangeList({
  changes,
  onChanged,
}: {
  changes: GatewayChange[];
  onChanged: () => void;
}) {
  const open = changes.filter(isOpen);
  const decided = changes.filter((change) => !isOpen(change)).slice(0, DECIDED_SHOWN);
  return (
    <SectionCard
      title="Requests"
      subtitle="Anything that lets an institution file is asked for by one administrator and approved by another."
    >
      <div className="space-y-3">
        {open.length === 0 && (
          <p className="text-caption text-slate">Nothing is waiting for approval.</p>
        )}
        {[...open, ...decided].map((change) =>
          change.kind === "bank_enrolment" && isOpen(change) ? (
            <BankChange key={change.id} change={change} />
          ) : (
            <ChangeDecision
              key={change.id}
              change={change}
              onApprove={async (note) => {
                try {
                  await approveGatewayChange(change.id, note);
                } finally {
                  // A failed attempt is recorded on the request, so reload either way.
                  onChanged();
                }
              }}
              onDecline={async (note) => {
                await declineGatewayChange(change.id, note);
                onChanged();
              }}
            />
          ),
        )}
      </div>
    </SectionCard>
  );
}
