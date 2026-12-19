import { fireEvent, render } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { MessageList } from "@/components/chat/message-list";
import { SAMPLE_QUESTIONS } from "@/components/chat/chat-msg";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));

it("renders suggested question formulas and sends the unchanged question", () => {
  const send = vi.fn();
  const { container } = render(<MessageList messages={[]} streaming={false}
    scrollRef={{ current: null }} ratingPick={null} setRatingPick={() => {}}
    submitRating={() => {}} send={send} retryFrom={() => {}}
    handleCitationClick={() => {}} openMessageCitations={() => {}}
    citedMsgId={null} activeCitation={null} />);
  expect(container.querySelectorAll(".katex")).toHaveLength(2);
  const formula = container.querySelector("annotation")!;
  expect(formula.textContent).toBe("e^x");
  fireEvent.click(formula.closest("button")!);
  expect(send).toHaveBeenCalledWith(SAMPLE_QUESTIONS[0]);
  expect(container.querySelector(".katex-error")).not.toBeInTheDocument();
});
