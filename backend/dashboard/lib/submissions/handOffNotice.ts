/**
 * What the approvals panel says while a return waits to be sent on.
 *
 * Approving a stage and sending the return on to the next stage are two acts.
 * Between them the return still sits with the officer who approved it, and the
 * officer who is next sees a return that is "with" a stage that has already
 * decided. Without this notice they read it as stuck.
 *
 * Pure, so the copy is tested without a browser. The regulator's name arrives
 * from the caller: no jurisdiction is written here.
 */

/** The parts of the filing chain this notice reads. */
export interface HandOffChain {
  awaitingHandOff?: boolean | null;
  currentStageSeq?: number | null;
  round?: number | null;
  stages: readonly {
    seq: number;
    title: string;
    decisions?: readonly {
      round?: number | null;
      decision: string;
      decidedByName?: string | null;
    }[];
  }[];
}

export interface HandOffNotice {
  /** True when the current stage has approved but not yet sent the return on. */
  pending: boolean;
  /** The stage the return goes to next. */
  nextStageTitle: string;
  /** Who approved in this round, when the chain names them. */
  approvedBy: string | null;
}

const NEXT_STAGE_FALLBACK = "Validator";

export function handOffNotice(chain: HandOffChain | null): HandOffNotice {
  if (chain === null) {
    return {
      pending: false,
      nextStageTitle: NEXT_STAGE_FALLBACK,
      approvedBy: null,
    };
  }
  const seq = chain.currentStageSeq ?? 0;
  const current = chain.stages.find((stage) => stage.seq === seq);
  const next = chain.stages.find((stage) => stage.seq === seq + 1);
  // The latest approval in this round. A send-back is not an approval, and a
  // decision from an earlier round belongs to a cycle that was voided.
  const approval = [...(current?.decisions ?? [])]
    .reverse()
    .find((row) => row.round === chain.round && row.decision !== "returned");
  return {
    pending: chain.awaitingHandOff === true,
    nextStageTitle: next?.title ?? NEXT_STAGE_FALLBACK,
    approvedBy: approval?.decidedByName ?? null,
  };
}

/** Heading and body for an officer whose stage this is not. */
export function waitingCopy(
  notice: HandOffNotice,
  currentStageTitle: string,
): { heading: string; body: string } {
  if (notice.pending) {
    return {
      heading: "Approved, but not sent on yet.",
      body: `${notice.approvedBy ?? currentStageTitle} has approved this return but has not sent it on. Ask them to open it here and press “Send to ${notice.nextStageTitle}”.`,
    };
  }
  return {
    heading: `This return is with ${currentStageTitle}.`,
    body: "Another officer is responsible for this stage’s decision. There is nothing for you to do here.",
  };
}

/** The Validator's instruction at the transmit stage. */
export function transmitStageCopy(
  notice: HandOffNotice,
  regulator: string,
): string {
  return notice.pending
    ? `Your approval is recorded. Transmit the return to file it with ${regulator}. Once filed, it cannot be recalled.`
    : `Read the figures below, then approve. Approving does not file the return: you transmit it to ${regulator} as a separate step.`;
}

/** Everything the approvals panel says about the hand-off, in one call. */
export function handOffCopy(
  chain: HandOffChain | null,
  currentStageTitle: string,
  regulator: string,
): { heading: string; body: string; transmit: string } {
  const notice = handOffNotice(chain);
  return {
    ...waitingCopy(notice, currentStageTitle),
    transmit: transmitStageCopy(notice, regulator),
  };
}
