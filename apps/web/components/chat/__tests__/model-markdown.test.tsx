import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { ModelMarkdown } from "@/components/chat/model-markdown";

describe("ModelMarkdown math compatibility", () => {
  it("renders parenthesized bare TeX in natural-language answers", () => {
    const { container } = render(
      <ModelMarkdown text={"如果极限是 (0/0) 或 (\\infty/\\infty) 这种未定式"} />,
    );

    expect(container.querySelectorAll(".katex")).toHaveLength(1);
    expect(container.querySelector("annotation")).toHaveTextContent("\\infty/\\infty");
    expect(container).toHaveTextContent("0/0");
  });

  it("does not rewrap existing math or interpret inline and fenced code", () => {
    const { container } = render(
      <ModelMarkdown
        text={[
          "已有 $\\infty$ 公式。",
          "",
          "`(\\infty/\\infty)`",
          "",
          "```tex",
          "(\\infty/\\infty)",
          "```",
        ].join("\n")}
      />,
    );

    expect(container.querySelectorAll(".katex")).toHaveLength(1);
    expect(container.querySelectorAll("code")).toHaveLength(2);
    expect(container.querySelectorAll("code")[0]).toHaveTextContent("(\\infty/\\infty)");
  });

  it("does not interpret TeX-like text inside links", () => {
    const { container } = render(
      <ModelMarkdown text={"[查看 (\\infty/\\infty)](https://example.com)"} />,
    );

    expect(container.querySelector(".katex")).not.toBeInTheDocument();
    expect(container.querySelector("a")).toHaveTextContent("(\\infty/\\infty)");
  });

  it("renders TeX bracket and paren delimiters instead of showing raw brackets", () => {
    const { container } = render(
      <ModelMarkdown
        text={"先看：\\[\\lim_{x \\to 0}\\frac{\\sin x}{x}\\]\n再看 \\(x \\to 0\\)。"}
      />,
    );

    expect(container.querySelectorAll(".katex")).toHaveLength(2);
    expect(container.querySelectorAll(".katex-display")).toHaveLength(1);
    expect(container.querySelector(".katex-error")).not.toBeInTheDocument();
  });

  it("recovers inline double dollars and mismatched delimiters without swallowing prose", () => {
    const { container } = render(
      <ModelMarkdown
        text={[
          "求导：$\\lim_{x \\to 0} \\frac{\\sin x}{x}$$ 这是第一个极限。",
          "另一个是 $$\\lim_{x \\to 0} \\frac{2\\sin x-\\sin 2x}{x-\\sin x}$$，代入 $x=0$。",
        ].join("\n")}
      />,
    );

    expect(container.querySelectorAll(".katex")).toHaveLength(3);
    expect(container.querySelector(".katex-error")).not.toBeInTheDocument();
    expect(container).toHaveTextContent("这是第一个极限");
    expect(container).toHaveTextContent("另一个是");
  });

  it("keeps citations clickable around multiple normalized formulas", () => {
    const { container } = render(
      <ModelMarkdown
        text={[
          "$$\\lim_{x \\to 0} \\frac{\\sin x}{x}=1$$ 这是第一个重要极限 [1]。",
          "另一个是 $$\\lim_{x \\to 0} \\frac{2\\sin x-\\sin 2x}{x-\\sin x}$$ [2]。",
          "代入 $x=0$ 后仍为 $\\frac{0}{0}$ 型 [3]。",
        ].join("\n")}
        citationIndexes={[1, 2, 3]}
        onCitationClick={() => {}}
      />,
    );

    expect(container.querySelectorAll(".katex")).toHaveLength(4);
    expect(container.querySelector(".katex-error")).not.toBeInTheDocument();
    expect(container.querySelectorAll('button[aria-label^="查看引用"]')).toHaveLength(3);
    expect(container).toHaveTextContent("这是第一个重要极限");
  });

  it("renders standalone bare formulas and common KaTeX environments", () => {
    const { container } = render(
      <ModelMarkdown
        text={[
          "希腊字母：",
          "\\alpha+\\beta=\\gamma",
          "",
          "\\begin{align}",
          "f(x)&=x^2\\\\",
          "f'(x)&=2x",
          "\\end{align}",
          "",
          "分段函数 $f(x)=\\begin{cases}x,&x>0\\\\-x,&x\\leq0\\end{cases}$。",
          "矩阵 $A=\\begin{pmatrix}1&2\\\\3&4\\end{pmatrix}$。",
        ].join("\n")}
      />,
    );

    expect(container.querySelectorAll(".katex")).toHaveLength(4);
    expect(container.querySelectorAll(".katex-display")).toHaveLength(2);
    expect(container.querySelector(".katex-error")).not.toBeInTheDocument();
  });

  it("keeps invalid TeX readable without a red error node", () => {
    const { container } = render(<ModelMarkdown text={"无效公式 $\\notARealCommand{x}$ 后文"} />);

    expect(container.querySelector(".katex-error")).not.toBeInTheDocument();
    expect(container).toHaveTextContent("\\notARealCommand{x}");
    expect(container).toHaveTextContent("后文");
  });

  it("prevalidates TeX bracket delimiters and standalone environments", () => {
    const { container } = render(
      <ModelMarkdown
        text={"无效 \\[\\notARealCommand{x}\\] 与 \\begin{align}\\bad{x}\\end{align} 后文"}
      />,
    );

    expect(container.querySelector(".katex-error")).not.toBeInTheDocument();
    expect(container.querySelector(".katex")).not.toBeInTheDocument();
    expect(container).toHaveTextContent("后文");
  });

  it("keeps currency, code, tables, and formulas distinct", () => {
    const { container } = render(
      <ModelMarkdown
        text={[
          "价格是 $5，不是公式；`$x$` 是代码。",
          "",
          "| 名称 | 表达式 |",
          "| --- | --- |",
          "| 面积 | $S=\\pi r^2$ |",
        ].join("\n")}
      />,
    );

    expect(container.querySelectorAll(".katex")).toHaveLength(1);
    expect(container.querySelector("code")).toHaveTextContent("$x$");
    expect(container.querySelector("table")).toHaveTextContent("面积");
    expect(container).toHaveTextContent("$5");
  });

  it("recovers the exact Chinese double-dollar delimiter collision", () => {
    const { container } = render(
      <ModelMarkdown
        text={[
          "$ = \\lim_{x \\to 0} \\frac{(\\sin x)'}{x'} = 1$",
          "$$ 这就是两个重要极限之一，洛必达法则给出了验证 [1]。另一个例子：$$ \\lim_{x \\to 0} \\frac{2\\sin x-\\sin 2x}{x-\\sin x}$$ 代入 $x=0$。",
        ].join("\n")}
        citationIndexes={[1]}
        onCitationClick={() => {}}
      />,
    );

    expect(container.querySelectorAll(".katex")).toHaveLength(3);
    expect(container.querySelector(".katex-error")).not.toBeInTheDocument();
    expect(container).toHaveTextContent("这就是两个重要极限之一");
    expect(container).toHaveTextContent("另一个例子");
    expect(container.querySelector('button[aria-label="查看引用 1"]')).toBeInTheDocument();
  });

  it("renders a valid formula that is still unclosed at the end of the final response", () => {
    const { container } = render(<ModelMarkdown text={"最终结果是 $\\frac{1}{2}"} />);

    expect(container.querySelectorAll(".katex")).toHaveLength(1);
    expect(container.querySelector(".katex-error")).not.toBeInTheDocument();
  });

  it("renders an unambiguous unclosed final display formula", () => {
    const { container } = render(
      <ModelMarkdown text={"最终推导：$$\\sum_{n=1}^{\\infty}\\frac{1}{n^2}"} />,
    );

    expect(container.querySelectorAll(".katex")).toHaveLength(1);
    expect(container.querySelectorAll(".katex-display")).toHaveLength(1);
    expect(container.querySelector(".katex-error")).not.toBeInTheDocument();
  });
});


it("preserves complete named mathematical operators in textbook display equations", () => {
  const expression = String.raw`\mathrm{softmax}\left(\frac{\mathbf Q \mathbf K^\top}{\sqrt{d}}\right)\mathbf V\in\mathbb{R}^{n\times v}`;
  const { container } = render(<ModelMarkdown text={`$$${expression}$$\n\n:eqlabel:\`eq_softmax_QK_V\``} />);
  expect(container.querySelectorAll(".katex")).toHaveLength(1);
  expect(container.querySelector("annotation")?.textContent?.trim()).toBe(expression);
  expect(container.querySelector(".katex-html")).toHaveTextContent("softmax");
  expect(container.querySelector(".katex-error")).not.toBeInTheDocument();
});

it("renders derivative primes in answers while preserving apostrophes in prose", () => {
  const { container } = render(<ModelMarkdown text={"求 $f'(x)$ 和 $f''(1)$。Don't change the function."} />);
  expect(container.querySelectorAll(".katex")).toHaveLength(2);
  expect(container.querySelector(".katex-error")).not.toBeInTheDocument();
  expect(container).toHaveTextContent("Don't change the function.");
});
