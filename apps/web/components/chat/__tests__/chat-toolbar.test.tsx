import { render } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { ChatToolbar } from "../chat-toolbar";

it("renders the same complete formulas in the session title as in the body", () => {
  const { container } = render(<ChatToolbar historyCollapsed={false} onExpandHistory={vi.fn()}
    onOpenSessions={vi.fn()} title={"已知 $f(x)=x^2+3x$，求 $f'(x)$ 和 $f'(1)$。"}
    citationCount={0} onOpenCitations={vi.fn()} />);
  expect(container.querySelectorAll("h1 .katex")).toHaveLength(3);
  expect(container.querySelector(".katex-error")).not.toBeInTheDocument();
  expect(container.querySelector("h1")).not.toHaveTextContent("$");
});
