"use client";

// 数学渲染工具：行内 $..$ 与块级 $$..$$ -> katex.renderToString。
// 无效表达式原样输出不崩；流式场景按契约 §5.7 「完整公式才渲染，半截公式缓冲」。

import katex from "katex";
import { Fragment, type ReactNode } from "react";

export type MathSegment =
  | { type: "text"; content: string }
  | { type: "math"; content: string; display: boolean }
  /** 流式未闭合的公式尾巴（含起始定界符），等待后续 token 补全 */
  | { type: "pending"; content: string };

const TEX_COMMAND_RE = /\\[A-Za-z]+\*?/;
const CJK_RE = /[\u3400-\u9fff]/;
const PROTECTED_MARKDOWN_TOKEN_RE = /\u0000MATH-PROTECTED-(\d+)\u0000/g;
const PROTECTED_MATH_TEXT_TOKEN_RE = /\u0000MATH-TEXT-PROTECTED-(\d+)\u0000/g;
const TRAILING_PROSE_PUNCTUATION_RE = /[，。！？；、,.!?;]+$/u;

/** Classify prose outside balanced TeX command arguments; never rewrite the source. */
function proseOutsideTexArguments(value: string): string {
  const text = value.replace(/(?<!\\)%[^\n]*/g, "");
  const characters = text.split("");
  const commands = /\\[A-Za-z]+\*?/g;
  for (let command = commands.exec(text); command; command = commands.exec(text)) {
    let cursor = command.index + command[0].length;
    while (cursor < text.length) {
      while (/\s/.test(text[cursor] ?? "")) cursor += 1;
      if (text[cursor] !== "{") break;
      const start = cursor;
      let depth = 1;
      cursor += 1;
      while (cursor < text.length && depth > 0) {
        if (text[cursor] === "\\") { cursor += 2; continue; }
        if (text[cursor] === "{") depth += 1;
        else if (text[cursor] === "}") depth -= 1;
        cursor += 1;
      }
      if (depth !== 0) break;
      for (let index = start + 1; index < cursor - 1; index += 1) characters[index] = " ";
    }
    commands.lastIndex = Math.max(commands.lastIndex, cursor);
  }
  return characters.join("");
}

export type BareInlineMathSegment =
  | { type: "text"; content: string }
  | { type: "math"; content: string; display?: boolean };

function isBareInlineMathCandidate(value: string): boolean {
  const candidate = value.trim();
  const withoutText = proseOutsideTexArguments(candidate);
  if (
    !candidate
    || candidate.includes("\n")
    || candidate.includes("$")
    || candidate.includes("`")
    || CJK_RE.test(withoutText)
    || !TEX_COMMAND_RE.test(candidate)
  ) {
    return false;
  }

  // 去掉 TeX 命令后若仍有较长英文单词，通常是自然语言说明，不自动转公式。
  const withoutCommands = withoutText.replace(/\\[A-Za-z]+/g, "");
  if (/[A-Za-z]{4,}/.test(withoutCommands)) return false;
  return tryRenderKatex(candidate, /\\begin\{(?:align|equation|gather|multline)\*?\}/.test(candidate)) !== null;
}

function looksLikeDelimitedMath(value: string): boolean {
  const candidate = value.trim();
  if (!candidate) return false;
  const withoutText = proseOutsideTexArguments(candidate);
  if (CJK_RE.test(withoutText)) return false;
  const withoutCommands = withoutText
    .replace(/\\(?:begin|end)\{[^{}]+\}/g, "")
    .replace(/\\operatorname\*?\{[^{}]*\}/g, "")
    .replace(/\\[A-Za-z]+\*?/g, "");
  // Explicit delimiters express the author's math intent. English operator and
  // variable names are valid TeX; only clear prose/currency without math syntax
  // should be excluded before KaTeX validation.
  if (!TEX_COMMAND_RE.test(candidate) && !/[=^_{}<>+*/]/.test(candidate)
    && /\b[A-Za-z]{2,}['’][A-Za-z]+/.test(candidate)) return false;
  const mathIntent = TEX_COMMAND_RE.test(candidate) || /[=^_{}<>+*/]/.test(candidate)
    || /[A-Za-z)\]}]['′″]+/.test(candidate);
  if (!mathIntent && /['′″]/.test(candidate)) return false;
  if (!mathIntent && /[A-Za-z]{2,}/.test(withoutCommands) && /\s/.test(withoutCommands.trim())) return false;
  if (
    !mathIntent
    && !/^[\dA-Za-z.,()[\]|!?:;\s+-]+$/.test(candidate)
  ) {
    return false;
  }
  return tryRenderKatex(candidate, true) !== null || tryRenderKatex(candidate, false) !== null;
}

function isExplicitTexSource(value: string): boolean {
  // Unsupported commands still belong to the author's complete expression.
  // Preserve that boundary for literal fallback instead of rendering a suffix
  // as though it were the full equation. Prose noise must not consume a later
  // real delimiter.
  return TEX_COMMAND_RE.test(value) && !CJK_RE.test(proseOutsideTexArguments(value));
}

function unescapedDoubleDollarPositions(text: string): number[] {
  const positions: number[] = [];
  for (let i = 0; i < text.length - 1; i += 1) {
    if (text[i] !== "$" || text[i + 1] !== "$" || text[i - 1] === "\\") continue;
    if (text[i - 1] === "$" || text[i + 2] === "$") continue;
    positions.push(i);
    i += 1;
  }
  return positions;
}

/**
 * 逐个判断 `$$` 边界，不让无效的 `$$中文$$` 消耗后面真公式的起始边界。
 * 无法组成有效公式的孤立 `$$` 视为模型格式噪声并移除。
 */
function normalizeDoubleDollarDelimiters(text: string): string {
  const positions = unescapedDoubleDollarPositions(text);
  if (positions.length === 0) return text;
  const pairs = new Map<number, number>();
  const orphans = new Set<number>();
  let appendBlockClosingAtEnd = false;
  let token = 0;
  while (token < positions.length) {
    if (token + 1 < positions.length) {
      const expr = text.slice(positions[token] + 2, positions[token + 1]);
      if (looksLikeDelimitedMath(expr) || isExplicitTexSource(expr)) {
        pairs.set(token, token + 1);
        token += 2;
        continue;
      }
    } else if (positions.length === 1) {
      const tail = text.slice(positions[token] + 2);
      if (looksLikeDelimitedMath(tail)) {
        appendBlockClosingAtEnd = true;
        break;
      }
    }
    orphans.add(token);
    token += 1;
  }

  let result = "";
  let cursor = 0;
  for (let index = 0; index < positions.length; index += 1) {
    const start = positions[index];
    const closingIndex = pairs.get(index);
    if (closingIndex !== undefined) {
      const end = positions[closingIndex];
      const rawExpr = text.slice(start + 2, end);
      const expr = rawExpr.trim();
      const lineStart = text.lastIndexOf("\n", start - 1) + 1;
      const nextLineBreak = text.indexOf("\n", end + 2);
      const lineEnd = nextLineBreak === -1 ? text.length : nextLineBreak;
      const before = text.slice(lineStart, start);
      const after = text.slice(end + 2, lineEnd);
      result += text.slice(cursor, start);
      if (rawExpr.includes("\n")) {
        result += before.trim() || after.trim()
          ? `\n\n$$\n${expr}\n$$\n\n`
          : `$$\n${expr}\n$$`;
      } else {
        result += before.trim() || after.trim()
          ? `${/^\s/.test(rawExpr) && !/\s$/.test(before) ? " " : ""}$${expr}$`
          : `$$\n${expr}\n$$`;
      }
      cursor = end + 2;
      index = closingIndex;
    } else if (appendBlockClosingAtEnd && index === positions.length - 1) {
      const expr = text.slice(start + 2).trim();
      result += text.slice(cursor, start);
      result += `\n\n$$\n${expr}\n$$\n`;
      cursor = text.length;
    } else if (orphans.has(index)) {
      result += text.slice(cursor, start);
      cursor = start + 2;
    }
  }
  return result + text.slice(cursor);
}

function normalizeSingleDollarLine(line: string): string {
  const positions: number[] = [];
  for (let i = 0; i < line.length; i += 1) {
    if (line[i] !== "$" || line[i - 1] === "\\" || line[i - 1] === "$" || line[i + 1] === "$") {
      continue;
    }
    positions.push(i);
  }
  if (positions.length === 0) return line;

  const pairs = new Map<number, number>();
  const orphans = new Set<number>();
  let appendClosingAtEnd = false;
  let token = 0;
  while (token < positions.length) {
    if (token + 1 < positions.length) {
      const expr = line.slice(positions[token] + 1, positions[token + 1]);
      if (looksLikeDelimitedMath(expr)) {
        pairs.set(token, token + 1);
        token += 2;
        continue;
      }
      if (/^\s*[A-Za-z]{2,}['’][A-Za-z]+\s*$/.test(expr)) {
        // Keep both literal boundaries; do not pair their closing dollar with
        // the next opening dollar and turn intervening prose into a formula.
        orphans.add(token);
        orphans.add(token + 1);
        token += 2;
        continue;
      }
    } else {
      const tail = line.slice(positions[token] + 1);
      if (looksLikeDelimitedMath(tail) && !/^\s*\d+(?:\.\d+)?\s*$/.test(tail)) {
        appendClosingAtEnd = true;
        break;
      }
    }
    orphans.add(token);
    token += 1;
  }

  let result = "";
  let cursor = 0;
  for (let index = 0; index < positions.length; index += 1) {
    const start = positions[index];
    const closingIndex = pairs.get(index);
    result += line.slice(cursor, start);
    if (closingIndex !== undefined) {
      const end = positions[closingIndex];
      result += `$${line.slice(start + 1, end).trim()}$`;
      cursor = end + 1;
      index = closingIndex;
    } else if (appendClosingAtEnd && index === positions.length - 1) {
      result += `$${line.slice(start + 1).trim()}$`;
      cursor = line.length;
    } else if (orphans.has(index)) {
      result += "\\$";
      cursor = start + 1;
    }
  }
  return result + line.slice(cursor);
}

function normalizeSingleDollarDelimiters(text: string): string {
  return text.split("\n").map(normalizeSingleDollarLine).join("\n");
}

function normalizeStandaloneMathEnvironments(text: string): string {
  return text.replace(
    /(^|\n)([ \t]*)(\\begin\{(equation\*?|align\*?|gather\*?|multline\*?|aligned|gathered|split|cases|array|matrix|smallmatrix|pmatrix|bmatrix|Bmatrix|vmatrix|Vmatrix)\}[\s\S]*?\\end\{\4\})(?=[ \t]*(?:\n|$))/g,
    (match, lineStart: string, indent: string, expr: string, _environment: string, offset: number, whole: string) => {
      const delimitersBefore = whole.slice(0, offset).match(/(?<!\$)\$\$(?!\$)/g)?.length ?? 0;
      if (delimitersBefore % 2 === 1) return match;
      if (!looksLikeDelimitedMath(expr)) return match;
      return `${lineStart}${indent}$$\n${expr.trim()}\n$$`;
    },
  );
}

function protectMarkdownSyntax(text: string): { text: string; protectedParts: string[] } {
  const protectedParts: string[] = [];
  const save = (value: string) => {
    const token = `\u0000MATH-PROTECTED-${protectedParts.length}\u0000`;
    protectedParts.push(value);
    return token;
  };

  // 公式兼容只处理普通正文。代码块、行内代码和链接整体保持原始 Markdown。
  let protectedText = text.replace(
    /^( {0,3})(`{3,}|~{3,})[^\n]*(?:\n[\s\S]*?^\1\2[ \t]*(?=\n|$)|$)/gm,
    (match) => save(match),
  );
  protectedText = protectedText.replace(/(`+)([^`]*?)\1/g, (match) => save(match));
  protectedText = protectedText.replace(
    /!?\[(?:\\.|[^\]\\\n])*\]\((?:\\.|[^)\\\n])*\)/g,
    (match) => save(match),
  );
  return { text: protectedText, protectedParts };
}

/**
 * 在 Markdown 解析前修正常见的模型公式定界符漂移。
 * 只改变展示字符串，不回写消息；受保护的代码和链接不会被改写。
 */
export function normalizeMarkdownMath(text: string): string {
  const source = String(text ?? "");
  const protectedSyntax = protectMarkdownSyntax(source);
  // These are source identifiers, not part of the equation. Keep the ID and
  // present a textbook role as metadata; protected code examples stay intact.
  const displaySource = protectedSyntax.text.replace(
    /:(eqlabel|label|eqref|numref|ref|cite):(\u0000MATH-(?:TEXT-)?PROTECTED-\d+\u0000)/g,
    (_match, role: string, identifier: string) => {
      const names: Record<string, string> = {
        eqlabel: "公式标识", label: "来源标识", eqref: "公式引用",
        numref: "参见", ref: "参见", cite: "文献引用",
      };
      return `${names[role]}：${identifier}`;
    },
  );
  let normalized = normalizeStandaloneMathEnvironments(displaySource)
    // CommonMark 会先吃掉反斜杠，因此必须在 Markdown parse 之前转换 TeX 定界符。
    .replace(/\\\[([\s\S]*?)\\\]/g, (match, expr: string) => (
      looksLikeDelimitedMath(expr) ? `\n\n$$\n${expr.trim()}\n$$\n\n` : match
    ))
    .replace(/\\\(([^\n]*?)\\\)/g, (match, expr: string) => (
      looksLikeDelimitedMath(expr) ? `$${expr.trim()}$` : match
    ));

  // 修复模型偶发的 `$公式$$` / `$$公式$`，避免后面的中文被吞进一个红色 KaTeX error。
  normalized = normalized
    .replace(/(?<!\$)\$([^$\n]+?)\$\$(?!\$)/g, (match, expr: string) => (
      looksLikeDelimitedMath(expr) ? `$${expr.trim()}$` : match
    ))
    .replace(/(?<!\$)\$\$([^$\n]+?)\$(?!\$)/g, (match, expr: string) => (
      looksLikeDelimitedMath(expr) ? `$${expr.trim()}$` : match
    ));

  // 金额不是公式；保留 `$5$` 这类明确闭合的数学表达式，只转义普通货币写法。
  normalized = normalized.replace(
    /(?<![\\$])\$(\d+(?:\.\d{1,2})?)(?!\$)(?=\s|[，。,.!?；;：:]|$)/g,
    (_match, amount: string) => `\\$${amount}`,
  );
  normalized = normalizeDoubleDollarDelimiters(normalized);
  normalized = normalizeSingleDollarDelimiters(normalized);

  return normalized.replace(PROTECTED_MARKDOWN_TOKEN_RE, (_match, index: string) => (
    protectedSyntax.protectedParts[Number(index)] ?? ""
  ));
}

/**
 * 识别 Markdown 普通文本节点里括号包裹、但漏写 `$` 定界符的 TeX。
 * 调用方应只把普通 text 节点传入；代码、链接和已解析公式由 Markdown AST 跳过。
 */
export function splitBareInlineMath(text: string): BareInlineMathSegment[] {
  const segments: BareInlineMathSegment[] = [];
  let plainStart = 0;
  let i = 0;
  let mathDelimiter: 0 | 1 | 2 = 0;

  while (i < text.length) {
    if (text[i] === "$" && text[i - 1] !== "\\") {
      const delimiter = text[i + 1] === "$" ? 2 : 1;
      if (mathDelimiter === 0) mathDelimiter = delimiter;
      else if (mathDelimiter === delimiter) mathDelimiter = 0;
      i += delimiter;
      continue;
    }
    const opening = text[i];
    if (mathDelimiter !== 0 || (opening !== "(" && opening !== "（")) {
      i += 1;
      continue;
    }
    const closing = opening === "(" ? ")" : "）";
    let depth = 1;
    let end = i + 1;
    while (end < text.length && text[end] !== "\n") {
      if (text[end] === opening) depth += 1;
      if (text[end] === closing) {
        depth -= 1;
        if (depth === 0) break;
      }
      end += 1;
    }
    if (depth !== 0) {
      i += 1;
      continue;
    }

    const candidate = text.slice(i + 1, end);
    if (!isBareInlineMathCandidate(candidate)) {
      i += 1;
      continue;
    }
    if (i + 1 > plainStart) {
      segments.push({ type: "text", content: text.slice(plainStart, i + 1) });
    }
    segments.push({ type: "math", content: candidate.trim() });
    plainStart = end;
    i = end + 1;
  }

  if (plainStart < text.length) {
    segments.push({ type: "text", content: text.slice(plainStart) });
  }
  const parenthesized = segments.length > 0 ? segments : [{ type: "text" as const, content: text }];
  const expanded: BareInlineMathSegment[] = [];
  const appendText = (content: string) => {
    if (!content) return;
    const previous = expanded[expanded.length - 1];
    if (previous?.type === "text") previous.content += content;
    else expanded.push({ type: "text", content });
  };
  const appendLineWithBareMathTail = (line: string): boolean => {
    const commands = line.matchAll(/\\[A-Za-z]+\*?/g);
    for (const command of commands) {
      const start = command.index;
      if (start === undefined) continue;
      if (start > 0 && /[A-Za-z0-9_\\/]/.test(line[start - 1])) continue;
      // Do not turn a Windows drive path such as C:\\alpha into a formula even
      // when the path component happens to be a valid TeX command.
      if (start >= 2 && line[start - 1] === ":" && /[A-Za-z]/.test(line[start - 2])) continue;

      const rawTail = line.slice(start).trimEnd();
      const punctuation = rawTail.match(TRAILING_PROSE_PUNCTUATION_RE)?.[0] ?? "";
      const candidate = punctuation ? rawTail.slice(0, -punctuation.length).trimEnd() : rawTail;
      if (!isBareInlineMathCandidate(candidate)) continue;

      const candidateEnd = start + candidate.length;
      appendText(line.slice(0, start));
      expanded.push({ type: "math", content: candidate });
      appendText(line.slice(candidateEnd));
      return true;
    }
    return false;
  };
  for (const segment of parenthesized) {
    if (segment.type === "math") {
      expanded.push(segment);
      continue;
    }
    let cursor = 0;
    while (cursor < segment.content.length) {
      const newline = segment.content.indexOf("\n", cursor);
      const end = newline === -1 ? segment.content.length : newline;
      const line = segment.content.slice(cursor, end);
      const trimmed = line.trim();
      if (isBareInlineMathCandidate(trimmed)) {
        const leading = line.slice(0, line.indexOf(trimmed));
        const trailing = line.slice(line.indexOf(trimmed) + trimmed.length);
        appendText(leading);
        expanded.push({ type: "math", content: trimmed, display: true });
        appendText(trailing);
      } else if (!appendLineWithBareMathTail(line)) {
        appendText(line);
      }
      if (newline !== -1) appendText("\n");
      cursor = newline === -1 ? segment.content.length : newline + 1;
    }
  }
  return expanded.length > 0 ? expanded : [{ type: "text", content: text }];
}

/**
 * 仅用于展示的兼容层：把常见的 TeX 定界符统一成 MathText 能识别的形式，
 * 并对明显是单个公式、但历史数据漏掉定界符的字段做保守的块级包装。
 * 这里绝不改写 API payload 或数据库字段。
 */
export function normalizeMathDisplayText(text: string): string {
  // MathText 与 ModelMarkdown 必须共用同一套定界符纠错。否则 remark 链路
  // 已修复的 `$$中文$$ 真公式$$` 在题库、测验、错题等纯文本界面仍会错配。
  const delimited = normalizeMarkdownMath(String(text ?? ""));
  const trimmed = delimited.trim();
  if (!trimmed || /\$\$|(?<!\\)\$/.test(trimmed) || !TEX_COMMAND_RE.test(trimmed)) {
    return delimited;
  }
  // 中文题干、自然语言句子和说明文字不能整体包成公式。
  if (CJK_RE.test(trimmed) || /\b(?:the|this|find|calculate|solve|answer|where|let)\b/i.test(trimmed)) {
    return delimited;
  }
  // 要求字段从 TeX/数学 token 开始，避免把“说明文字 + 公式”误判为单一公式。
  if (!/^(?:\\[a-zA-Z]+|[A-Za-z0-9=({[|+\-])/.test(trimmed)) return delimited;
  if (tryRenderKatex(trimmed, true) === null && tryRenderKatex(trimmed, false) === null) {
    return delimited;
  }
  return `$$${trimmed}$$`;
}

/**
 * 把文本切成 文本/公式/未闭合尾巴 三类片段。
 * - `$$...$$` 块级；`$...$` 行内（内部不允许换行，视作普通美元符）。
 * - `\$` 转义为普通字符。
 * - 末尾未闭合的定界符 -> pending（流式缓冲；终态当纯文本）。
 */
export function tokenizeMath(text: string): MathSegment[] {
  const segments: MathSegment[] = [];
  let plain = "";
  let i = 0;

  const flushPlain = () => {
    if (plain) {
      segments.push({ type: "text", content: plain });
      plain = "";
    }
  };

  while (i < text.length) {
    const ch = text[i];
    if (ch === "\\" && text[i + 1] === "$") {
      plain += "$";
      i += 2;
      continue;
    }
    if (ch !== "$") {
      plain += ch;
      i += 1;
      continue;
    }
    // 块级 $$...$$
    if (text.startsWith("$$", i)) {
      const close = text.indexOf("$$", i + 2);
      if (close === -1) {
        flushPlain();
        segments.push({ type: "pending", content: text.slice(i) });
        return segments;
      }
      const expr = text.slice(i + 2, close);
      flushPlain();
      segments.push({ type: "math", content: expr, display: true });
      i = close + 2;
      continue;
    }
    // 行内 $...$
    let close = -1;
    for (let j = i + 1; j < text.length; j += 1) {
      if (text[j] === "$" && text[j - 1] !== "\\") {
        close = j;
        break;
      }
      if (text[j] === "\n") break; // 行内公式不跨行
    }
    if (close === -1) {
      const rest = text.slice(i);
      // 尾部含换行说明只是普通 $（如价格），不当作待补全公式
      if (rest.includes("\n")) {
        plain += "$";
        i += 1;
        continue;
      }
      flushPlain();
      segments.push({ type: "pending", content: rest });
      return segments;
    }
    const expr = text.slice(i + 1, close);
    if (!expr.trim()) {
      plain += text.slice(i, close + 1); // 空表达式原样输出
      i = close + 1;
      continue;
    }
    flushPlain();
    segments.push({ type: "math", content: expr, display: false });
    i = close + 1;
  }
  flushPlain();
  return segments;
}

function protectMathTextSyntax(text: string): { text: string; protectedParts: string[] } {
  const protectedParts: string[] = [];
  const save = (value: string) => {
    const token = `\u0000MATH-TEXT-PROTECTED-${protectedParts.length}\u0000`;
    protectedParts.push(value);
    return token;
  };

  // MathText 不解析 Markdown，但界面里仍可能展示 Markdown 源码。代码与链接中的
  // 美元符必须保持字面量，不能参与正文公式的定界符配对。
  let protectedText = text.replace(
    /^( {0,3})(`{3,}|~{3,})[^\n]*(?:\n[\s\S]*?^\1\2[ \t]*(?=\n|$)|$)/gm,
    (match) => save(match),
  );
  protectedText = protectedText.replace(/(`+)([^`]*?)\1/g, (match) => save(match));
  protectedText = protectedText.replace(
    /!?\[(?:\\.|[^\]\\\n])*\]\((?:\\.|[^)\\\n])*\)/g,
    (match) => save(match),
  );
  return { text: protectedText, protectedParts };
}

function restoreMathTextSyntax(content: string, protectedParts: string[]): string {
  return content.replace(PROTECTED_MATH_TEXT_TOKEN_RE, (_match, index: string) => (
    protectedParts[Number(index)] ?? ""
  ));
}

/**
 * 所有非 Markdown 教学内容的唯一展示分词入口。
 * 先复用 Markdown 的定界符纠错，再补全历史数据中的裸 TeX；代码和链接保持字面量。
 */
export function tokenizeMathDisplay(text: string): MathSegment[] {
  const source = protectMathTextSyntax(String(text ?? ""));
  const delimited = tokenizeMath(normalizeMathDisplayText(source.text));
  const expanded: MathSegment[] = [];

  for (const segment of delimited) {
    if (segment.type !== "text") {
      expanded.push({
        ...segment,
        content: restoreMathTextSyntax(segment.content, source.protectedParts),
      });
      continue;
    }
    for (const bare of splitBareInlineMath(segment.content)) {
      expanded.push(bare.type === "math"
        ? { type: "math", content: bare.content, display: Boolean(bare.display) }
        : {
            type: "text",
            content: restoreMathTextSyntax(bare.content, source.protectedParts),
          });
    }
  }

  return expanded;
}

/** A citation preview is a prefix, so never auto-complete its cut-off equation. */
export function completeMathExcerpt(text: string): string {
  const source = protectMathTextSyntax(String(text ?? ""));
  const delimited = source.text
    .replace(/\\\[/g, () => "$$").replace(/\\\]/g, () => "$$")
    .replace(/\\\(/g, () => "$").replace(/\\\)/g, () => "$");
  const pending = tokenizeMath(delimited).find((segment) => segment.type === "pending");
  if (!pending || !(
    pending.content.startsWith("$$")
    || TEX_COMMAND_RE.test(pending.content)
    || /[=^_{}]/.test(pending.content)
    || /^\$[A-Za-z]*$/.test(pending.content)
  )) return text;
  const prefix = delimited.slice(0, delimited.length - pending.content.length).trimEnd();
  return restoreMathTextSyntax(prefix, source.protectedParts) + "…";
}

/** 渲染单个公式为 HTML；解析失败返回 null（调用方原样输出）。 */
function tryRenderKatex(
  expr: string,
  display: boolean,
  output: "htmlAndMathml" | "mathml" = "htmlAndMathml",
): string | null {
  try {
    return katex.renderToString(expr.replace(/′/g, "'").replace(/″/g, "''"), {
      displayMode: display,
      output,
      throwOnError: true,
      strict: false,
    });
  } catch {
    return null;
  }
}

function escapeHtml(s: string): string {
  return s
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

/**
 * 工具函数：整段文本 -> HTML 字符串（文本部分已转义）。
 * 无效公式带定界符原样输出，绝不抛异常。
 */
export function renderMathInText(
  text: string,
  { output = "htmlAndMathml" }: { output?: "htmlAndMathml" | "mathml" } = {},
): string {
  return tokenizeMathDisplay(text)
    .map((seg) => {
      if (seg.type === "text" || seg.type === "pending") {
        return escapeHtml(seg.content);
      }
      const html = tryRenderKatex(seg.content, seg.display, output);
      if (html === null) {
        const delim = seg.display ? "$$" : "$";
        return escapeHtml(`${delim}${seg.content}${delim}`);
      }
      return seg.display
        ? `<div class="overflow-x-auto py-1">${html}</div>`
        : html;
    })
    .join("");
}

const CITATION_RE = /\[(\d{1,3})\]/g;

/** 文本片段内渲染 [N] 引用标记（可点击、可高亮）。 */
function renderTextWithCitations(
  content: string,
  keyPrefix: string,
  onCitationClick?: (idx: number) => void,
  activeCitation?: number | null,
): ReactNode {
  if (!onCitationClick) return content;
  const nodes: ReactNode[] = [];
  let last = 0;
  let m: RegExpExecArray | null;
  CITATION_RE.lastIndex = 0;
  while ((m = CITATION_RE.exec(content)) !== null) {
    if (m.index > last) nodes.push(content.slice(last, m.index));
    const idx = Number(m[1]);
    const active = activeCitation === idx;
    nodes.push(
      <button
        key={`${keyPrefix}-c${m.index}`}
        type="button"
        onClick={() => onCitationClick(idx)}
        className={`mx-0.5 inline-flex h-4.5 min-w-4.5 items-center justify-center rounded px-1 align-text-top text-xs font-semibold transition-colors ${
          active
            ? "bg-indigo-600 text-white"
            : "bg-indigo-100 text-indigo-700 hover:bg-indigo-200"
        }`}
        aria-label={`查看引用 ${idx}`}
      >
        {idx}
      </button>,
    );
    last = m.index + m[0].length;
  }
  if (nodes.length === 0) return content;
  if (last < content.length) nodes.push(content.slice(last));
  return nodes;
}

export interface MathTextProps {
  text: string;
  /** 流式中：未闭合公式以「缓冲中」弱化样式显示原文，完整后才渲染 */
  streaming?: boolean;
  /** 提供后，文本中的 [N] 渲染为可点击引用标记 */
  onCitationClick?: (idx: number) => void;
  activeCitation?: number | null;
  /** 标题、列表项等单行容器中保留省略号行为，避免默认的 pre-wrap 破坏布局。 */
  singleLine?: boolean;
  className?: string;
}

/** 含数学公式的文本渲染组件（whitespace-pre-wrap 保留换行）。 */
export function MathText({
  text,
  streaming = false,
  onCitationClick,
  activeCitation,
  singleLine = false,
  className,
}: MathTextProps) {
  const segments = tokenizeMathDisplay(text);
  return (
    <span className={`max-w-full ${singleLine ? "inline-block overflow-hidden text-ellipsis whitespace-nowrap align-bottom" : "whitespace-pre-wrap break-words"} ${className ?? ""}`}>
      {segments.map((seg, i) => {
        const key = `s${i}`;
        if (seg.type === "text") {
          return (
            <Fragment key={key}>
              {renderTextWithCitations(
                seg.content,
                key,
                onCitationClick,
                activeCitation,
              )}
            </Fragment>
          );
        }
        if (seg.type === "pending") {
          // 半截公式：流式时弱化显示等待补全；终态按原文输出
          return (
            <span key={key} className={streaming ? "text-slate-400" : undefined}>
              {seg.content}
            </span>
          );
        }
        const html = tryRenderKatex(seg.content, seg.display);
        if (html === null) {
          const delim = seg.display ? "$$" : "$";
          return <span key={key}>{`${delim}${seg.content}${delim}`}</span>;
        }
        return seg.display ? (
          <span
            key={key}
            className="block overflow-x-auto py-1.5"
            dangerouslySetInnerHTML={{ __html: html }}
          />
        ) : (
          // 不能加 overflow-y-hidden: overflow-x:auto 会让浏览器把另一轴的 hidden
          // 也按 auto 处理 (两轴不允许一个 visible 一个 scroll), 形成裁剪盒, 把上标
          // 撑出行框的部分 (如 x² 的 2) 从顶部切掉。留 visible + py 给 ascender 让位。
          <span
            key={key}
            className="inline-block max-w-full overflow-x-auto overflow-y-visible py-0.5 align-middle"
            dangerouslySetInnerHTML={{ __html: html }}
          />
        );
      })}
    </span>
  );
}
