import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { optionDisplayText } from "@/lib/question-options";
import type { QuizQuestion } from "@/lib/types";
import { QuestionAnswer } from "./question-answer";

describe("imported and generated answer options", () => {
  it.each(["single", "multi"])("shows one label and submits the unchanged letter for %s", (type) => {
    const question = { id: "question", type, options: ["A. 创建新 ID", "B、复用幂等结果"],
      stem: "如何重试？", difficulty: "easy", kc_ids: [] } satisfies QuizQuestion;
    const onChange = vi.fn();
    render(<QuestionAnswer question={question} value="" onChange={onChange} />);
    const choices = screen.getAllByRole(type === "single" ? "radio" : "checkbox");
    expect(choices[0].closest("label")?.textContent).toBe("A.创建新 ID");
    expect(choices[1].closest("label")?.textContent).toBe("B.复用幂等结果");
    fireEvent.click(choices[1]);
    expect(onChange).toHaveBeenCalledWith("B");
    expect(question.options).toEqual(["A. 创建新 ID", "B、复用幂等结果"]);
  });

  it("keeps mathematical content and letters that are part of the option", () => {
    expect(optionDisplayText("A.x = 1", 0)).toBe("A.x = 1");
    expect(optionDisplayText("A matrix has rank 2", 0)).toBe("A matrix has rank 2");
    expect(optionDisplayText("B. This is content in option A", 0)).toBe("B. This is content in option A");
    expect(optionDisplayText(String.raw`（A） $\operatorname{rank}(A)=2$`, 0))
      .toBe(String.raw`$\operatorname{rank}(A)=2$`);
  });

  it("uses G and H rather than numeric answers for eight-option questions", () => {
    const onChange = vi.fn();
    render(<QuestionAnswer question={{ id: "eight", type: "multi", stem: "", difficulty: "easy",
      kc_ids: [], options: Array.from({ length: 8 }, (_, i) => `选项 ${i + 1}`) }} value="A" onChange={onChange} />);
    fireEvent.click(screen.getAllByRole("checkbox")[7]);
    expect(onChange).toHaveBeenCalledWith("A,H");
  });
});
