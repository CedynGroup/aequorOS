import type { HandOffChain } from "@/lib/submissions/handOffNotice";
import { handOffCopy } from "@/lib/submissions/handOffNotice";

/**
 * Shown to an officer when the return is at a stage that is not theirs. While
 * the stage has approved but not yet sent the return on, it names who has to
 * press "Send to …", instead of saying there is nothing to do.
 */
export default function StageWaitingNotice({
  chain,
  currentStageTitle,
  transmitStage,
}: {
  chain: HandOffChain | null;
  currentStageTitle: string;
  transmitStage: boolean;
}) {
  // The regulator is not named on this notice; an empty name keeps it so.
  const copy = handOffCopy(chain, currentStageTitle, "");
  return (
    <div
      data-testid={transmitStage ? "with-validator" : "with-approver"}
      className="rounded-sm border border-border-light bg-surface px-3.5 py-3"
    >
      <p className="text-body font-medium text-navy">{copy.heading}</p>
      <p className="mt-1 text-caption leading-relaxed text-navy/85">
        {copy.body}
      </p>
    </div>
  );
}
