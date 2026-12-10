/** 只接受站内绝对路径。反斜杠及控制字符可能被浏览器归一化。 */
export function safeInternalPath(
  value: string | null | undefined,
  fallback = "/practice",
): string {
  if (!value) return fallback;
  if (!value.startsWith("/") || value.startsWith("//")) return fallback;
  if (value.includes("\\") || /[\t\n\r]/.test(value) || value.trimEnd() !== value) return fallback;
  return value;
}

export function returnLabel(path: string): string {
  const [pathname, query] = path.split("?");
  if (pathname === "/plans") return "返回学习计划";
  if (pathname.startsWith("/courses/")) {
    return new URLSearchParams(query).get("tab") === "plan" ? "返回课程计划" : "返回课程";
  }
  if (pathname === "/today") return "返回今日";
  if (pathname === "/practice") return "返回练习";
  return "返回来源页";
}
