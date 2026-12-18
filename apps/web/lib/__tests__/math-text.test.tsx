import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { MathText } from "@/lib/katex";

describe("MathText formula rendering across non-Markdown screens", () => {
  it("does not let Chinese double-dollar noise consume the real formula", () => {
    const source = "$$ 就是两个重要极限之一。例子：$$ \\lim_{x \\to 0} \\frac{\\sin x}{x}$$ 代入";
    const { container } = render(<MathText text={source} />);

    expect(container.querySelectorAll(".katex")).toHaveLength(1);
    expect(container.querySelector(".katex-error")).not.toBeInTheDocument();
    expect(container.textContent).toContain("就是两个重要极限之一。例子：");
    expect(container.textContent).toContain("代入");
    expect(container.textContent).not.toContain("$$");
    // KaTeX 的无障碍 MathML annotation 会保留 TeX 源码，但可见 HTML 不会显示源码。
    expect(container.querySelector(".katex-html")?.textContent).not.toContain("\\lim");
  });

  it("renders bare mixed TeX and keeps malformed content readable", () => {
    const { container } = render(
      <MathText text={"当 (\\infty/\\infty) 时使用极限；无效 $\\notARealCommand{x}$"} />,
    );

    expect(container.querySelectorAll(".katex")).toHaveLength(1);
    expect(container.querySelector(".katex-error")).not.toBeInTheDocument();
    expect(container.textContent).toContain("无效 $\\notARealCommand{x}$");
  });

  it("wraps long inline formulas in a local horizontal scroller", () => {
    const { container } = render(<MathText text={"结果 $\\frac{a_1+a_2+a_3}{b_1+b_2+b_3}$"} />);
    const formulaWrapper = container.querySelector(".katex")?.parentElement;

    expect(formulaWrapper).toHaveClass("max-w-full", "overflow-x-auto");
  });

  it("never clips the vertical axis of inline formulas", () => {
    // overflow-x:auto 会让浏览器把同元素上的 overflow-y:hidden 也按 auto 处理,
    // 形成裁剪盒并从顶部切掉上标 (x² 的 2 曾因此消失)。纵轴必须保持 visible。
    const { container } = render(<MathText text={"求 $x^2$ 的导数"} />);
    const formulaWrapper = container.querySelector(".katex")?.parentElement;

    expect(formulaWrapper).toHaveClass("overflow-y-visible");
    expect(formulaWrapper?.className).not.toContain("overflow-y-hidden");
  });

  it("renders a bare TeX suffix after a Chinese label", () => {
    const { container } = render(
      <MathText text={"选项：\\sum_{n=1}^{\\infty} \\frac{1}{n^2}"} />,
    );

    expect(container.querySelectorAll(".katex")).toHaveLength(1);
    expect(container.querySelector(".katex-error")).not.toBeInTheDocument();
    expect(container.querySelector(".katex-html")?.textContent).not.toContain("\\sum");
  });
});


describe("textbook attention formula", () => {
  it("renders the operator, fraction and matrices as one complete formula", () => {
    const expression = String.raw`\mathrm{softmax}\left(\frac{\mathbf Q \mathbf K^\top}{\sqrt{d}}\right)\mathbf V\in\mathbb{R}^{n\times v}`;
    const { container } = render(<MathText text={`$$${expression}$$\n\n:eqlabel:\`eq_softmax_QK_V\``} />);
    expect(container.querySelectorAll(".katex")).toHaveLength(1);
    expect(container.querySelector("annotation")?.textContent?.trim()).toBe(expression);
    expect(container.querySelector(".katex-html")).toHaveTextContent("softmax");
    expect(container.querySelector(".katex-error")).not.toBeInTheDocument();
    expect(container).toHaveTextContent("eq_softmax_QK_V");
    expect(container).not.toHaveTextContent(":eqlabel:");
  });
});


describe("general TeX rendering in shared material and exercise views", () => {
  it.each([
    String.raw`\mathrm{logsumexp}(x)=\log\sum_i e^{x_i}`,
    String.raw`\mathsf{LayerNorm}(x)=\frac{x-\mu}{\sigma}`,
    String.raw`\texttt{likelihood}(x)=\prod_i p(x_i)`,
    String.raw`\mathbf{Embedding}(x)\in\mathbb{R}^{n\times d}`,
    String.raw`\frac{\text{已经{嵌套}的说明}}{n}`,
    String.raw`\underbrace{x+y}_{\text{总和}}`,
    String.raw`\begin{pmatrix}1&0\\0&\mathrm{activation}(x)\end{pmatrix}`,
    String.raw`P(\mathrm{Evidence}\mid H)=\frac{P(H\mid\mathrm{Evidence})P(\mathrm{Evidence})}{P(H)}`,
  ])("preserves the entire expression %s", (expression) => {
    const { container } = render(<MathText text={`$$${expression}$$`} />);
    expect(container.querySelectorAll(".katex")).toHaveLength(1);
    expect(container.querySelector("annotation")?.textContent?.trim()).toBe(expression);
    expect(container.querySelector(".katex-error")).not.toBeInTheDocument();
  });

  it("renders a valid long aligned derivation without discarding its delimiters", () => {
    const rows = Array.from({ length: 130 }, (_, i) => String.raw`x_{${i}} &= \frac{a_{${i}}+b_{${i}}}{\sqrt{d}}`);
    const expression = String.raw`\begin{aligned}` + rows.join(String.raw`\\`) + String.raw`\end{aligned}`;
    expect(expression.length).toBeGreaterThan(4000);
    const { container } = render(<MathText text={`$$${expression}$$`} />);
    expect(container.querySelectorAll(".katex")).toHaveLength(1);
    expect(container.querySelector("annotation")?.textContent?.trim()).toBe(expression);
    expect(container.querySelector(".katex-error")).not.toBeInTheDocument();
  });
});


it.each(["label", "eqref", "numref", "ref", "cite"])("renders textbook role %s without exposing its source syntax", (role) => {
  const { container } = render(<MathText text={`:${role}:\`textbook_identifier\``} />);
  expect(container).toHaveTextContent("textbook_identifier");
  expect(container).not.toHaveTextContent(`:${role}:`);
});
