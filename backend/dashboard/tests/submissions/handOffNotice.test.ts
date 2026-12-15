/**
 * The approvals panel's wording while a return waits to be sent on.
 *
 * Run by `pnpm --filter @aequoros/dashboard test`.
 */

import assert from "node:assert/strict";

import {
  handOffCopy,
  handOffNotice,
  transmitStageCopy,
  waitingCopy,
  type HandOffChain,
} from "../../lib/submissions/handOffNotice";

let failures = 0;
function test(name: string, fn: () => void): void {
  try {
    fn();
  } catch (error) {
    failures += 1;
    console.error(`FAIL ${name}`);
    console.error(error);
  }
}

const chain = (over: Partial<HandOffChain> = {}): HandOffChain => ({
  awaitingHandOff: true,
  currentStageSeq: 1,
  round: 2,
  stages: [
    {
      seq: 1,
      title: "Approver",
      decisions: [
        { round: 1, decision: "approved", decidedByName: "Ama (round 1)" },
        { round: 2, decision: "returned", decidedByName: "Kofi" },
        { round: 2, decision: "approved", decidedByName: "Ama Mensah" },
      ],
    },
    { seq: 2, title: "Head of Compliance" },
  ],
  ...over,
});

test("no chain yet: nothing pending, generic next stage", () => {
  assert.deepEqual(handOffNotice(null), {
    pending: false,
    nextStageTitle: "Validator",
    approvedBy: null,
  });
});

test("names the next stage and this round's approver", () => {
  const notice = handOffNotice(chain());
  assert.equal(notice.pending, true);
  assert.equal(notice.nextStageTitle, "Head of Compliance");
  assert.equal(notice.approvedBy, "Ama Mensah");
});

test("a send-back or an earlier round is never shown as the approval", () => {
  const notice = handOffNotice(
    chain({
      stages: [
        {
          seq: 1,
          title: "Approver",
          decisions: [
            { round: 1, decision: "approved", decidedByName: "Old" },
            { round: 2, decision: "returned", decidedByName: "Kofi" },
          ],
        },
      ],
    }),
  );
  assert.equal(notice.approvedBy, null);
  assert.equal(notice.nextStageTitle, "Validator");
});

test("waiting copy names the approver and the button to press", () => {
  const copy = waitingCopy(handOffNotice(chain()), "Approver");
  assert.equal(copy.heading, "Approved, but not sent on yet.");
  assert.match(copy.body, /^Ama Mensah has approved/);
  assert.match(copy.body, /“Send to Head of Compliance”/);
});

test("waiting copy falls back to the stage when no approver is named", () => {
  const copy = waitingCopy(
    { pending: true, nextStageTitle: "Validator", approvedBy: null },
    "Approver",
  );
  assert.match(copy.body, /^Approver has approved/);
});

test("not pending: the return is with the current stage", () => {
  const copy = waitingCopy(
    handOffNotice(chain({ awaitingHandOff: false })),
    "Approver",
  );
  assert.equal(copy.heading, "This return is with Approver.");
  assert.match(copy.body, /nothing for you to do/);
});

test("transmit copy says approving does not file, and filing is final", () => {
  const regulator = "the regulator";
  assert.match(
    transmitStageCopy(
      handOffNotice(chain({ awaitingHandOff: false })),
      regulator,
    ),
    /Approving does not file the return: you transmit it to the regulator/,
  );
  assert.match(
    transmitStageCopy(handOffNotice(chain()), regulator),
    /Transmit the return to file it with the regulator\. Once filed, it cannot be recalled\./,
  );
});

test("handOffCopy combines the waiting and transmit wording", () => {
  const copy = handOffCopy(chain(), "Approver", "the regulator");
  assert.equal(copy.heading, "Approved, but not sent on yet.");
  assert.match(copy.body, /^Ama Mensah has approved/);
  assert.match(copy.transmit, /^Your approval is recorded\./);
  assert.equal(
    handOffCopy(null, "Approver", "the regulator").heading,
    "This return is with Approver.",
  );
});

if (failures > 0) {
  console.error(`${failures} test(s) failed`);
  process.exit(1);
}
console.log("handOffNotice: all tests passed");
