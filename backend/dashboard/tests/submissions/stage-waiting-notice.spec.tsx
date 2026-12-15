// @vitest-environment jsdom
/**
 * The notice an officer sees when the return is at someone else's stage.
 *
 * The live defect (2026-12-14): an Approver approved but did not press "Send to
 * Validator", and the Validator was told "There is nothing for you to do here",
 * so nobody acted. The notice must name the officer and the button.
 */
import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import StageWaitingNotice from "../../components/submissions/StageWaitingNotice";
import type { HandOffChain } from "../../lib/submissions/handOffNotice";

afterEach(() => cleanup());

const chain = (awaitingHandOff: boolean): HandOffChain => ({
  awaitingHandOff,
  currentStageSeq: 1,
  round: 1,
  stages: [
    {
      seq: 1,
      title: "Approver",
      decisions: [
        { round: 1, decision: "approved", decidedByName: "Ama Mensah" },
      ],
    },
    { seq: 2, title: "Validator" },
  ],
});

it("names the approver and the button while the return waits to be sent on", () => {
  render(
    <StageWaitingNotice
      chain={chain(true)}
      currentStageTitle="Approver"
      transmitStage={false}
    />,
  );
  const notice = screen.getByTestId("with-approver");
  expect(notice).toHaveTextContent("Approved, but not sent on yet.");
  expect(notice).toHaveTextContent(
    "Ama Mensah has approved this return but has not sent it on.",
  );
  expect(notice).toHaveTextContent("“Send to Validator”");
});

it("says the stage holds the return when nothing is waiting", () => {
  render(
    <StageWaitingNotice
      chain={chain(false)}
      currentStageTitle="Validator"
      transmitStage
    />,
  );
  const notice = screen.getByTestId("with-validator");
  expect(notice).toHaveTextContent("This return is with Validator.");
  expect(notice).toHaveTextContent("There is nothing for you to do here.");
});
