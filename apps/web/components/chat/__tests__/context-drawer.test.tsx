import { render } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ContextDrawer } from "@/components/chat/context-drawer";
import type { CitationData } from "@/lib/types";
const fixture = vi.hoisted(() => ({ text: "" }));
vi.mock("@/lib/use-api-resource", () => ({
  useApiResource: () => ({
    data: { chunk: { id: "chunk", text: fixture.text, heading_path: "教材", page_start: 4 },
      prev: [], next: [], parent_text: null, doc_name: "教材.pdf" },
    loading: false, error: null, reload: vi.fn(),
  }),
}));
function display(quote: string) {
  const citation = { idx: 1, chunk_id: "chunk", highlight: quote, doc_name: "教材.pdf" } as CitationData;
  return render(<ContextDrawer kbId="kb" citation={citation} onClose={() => {}} />);
}
describe("source highlights preserve mathematical boundaries", () => {
  it("renders a complete formula when the citation excerpt ends inside its TeX", () => {
    const expression = String.raw`\frac{QK^\top}{\sqrt{d}}`;
    fixture.text = `缩放评分为 $${expression}$，随后应用 softmax。`;
    const { container } = display(String.raw`缩放评分为 $\frac{QK^\top}{\sqrt{`);
    expect(container.querySelectorAll(".katex")).toHaveLength(1);
    expect(container.querySelector("annotation")?.textContent?.trim()).toBe(expression);
    expect(container.querySelector(".katex-error")).not.toBeInTheDocument();
  });
  it("keeps a precise quote highlight in ordinary prose", () => {
    fixture.text = "前面的说明，命中的原文，后面的说明。";
    const { container } = display("命中的原文");
    expect(container.querySelector("mark")).toHaveTextContent("命中的原文");
    expect(container.querySelector("mark")).not.toHaveTextContent("前面的说明");
  });
  it("keeps fenced code literal when a quote ends within the fence", () => {
    fixture.text = "```text\nlabel $x+y$\n```";
    const { container } = display("```text\nlabel ");
    expect(container.querySelector(".katex")).not.toBeInTheDocument();
    expect(container).toHaveTextContent("$x+y$");
  });
});
