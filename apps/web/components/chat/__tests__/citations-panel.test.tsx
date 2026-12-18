import { fireEvent, render } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { CitationsPanel } from "@/components/chat/citations-panel";
import type { CitationData } from "@/lib/types";

describe("citation previews preserve complete math", () => {
  it("omits a truncated formula and still opens the original authorized citation", () => {
    const citation = { idx: 1, chunk_id: "chunk", doc_name: "教材.pdf", page: 4,
      highlight: String.raw`先计算 $x^2$，再计算 $\frac{QK^\top}{\sqrt{` } as CitationData;
    const open = vi.fn();
    const { container, getByRole } = render(<CitationsPanel citations={[citation]}
      activeIdx={null} onSelect={() => {}} onOpenContext={open} />);
    expect(container.querySelectorAll(".katex")).toHaveLength(1);
    expect(container).toHaveTextContent("再计算…");
    expect(container).not.toHaveTextContent(String.raw`\frac`);
    fireEvent.click(getByRole("button"));
    expect(open).toHaveBeenCalledWith(citation);
  });

  it("keeps complete formulas and literal currency in the preview", () => {
    const citation = { idx: 1, chunk_id: "chunk", doc_name: "教材.pdf", page: 4,
      highlight: String.raw`公式 $\operatorname{rank}(A)=2$；本书价格 $30` } as CitationData;
    const { container } = render(<CitationsPanel citations={[citation]}
      activeIdx={null} onSelect={() => {}} />);
    expect(container.querySelectorAll(".katex")).toHaveLength(1);
    expect(container).toHaveTextContent("价格 $30");
  });
});
