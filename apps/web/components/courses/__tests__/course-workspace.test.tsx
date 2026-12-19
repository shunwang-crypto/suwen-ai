import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import { CourseEditor } from "@/components/courses/course-editor";
import { CourseActions } from "@/components/courses/course-actions";
import { CourseChatsTab } from "@/components/courses/course-chats-tab";
import { apiJson } from "@/lib/api";
import { COURSES_CHANGED_EVENT, pinnedCoursesKey } from "@/lib/course-workspaces";

vi.mock("@/lib/api", async (original) => ({ ...await original<typeof import("@/lib/api")>(), apiJson: vi.fn() }));
const course = { id: "math", name: "数学", subject: "math", writable: true };
beforeEach(() => { vi.clearAllMocks(); localStorage.clear(); });

it("creates a course, trims input, and notifies other navigation surfaces", async () => {
  vi.mocked(apiJson).mockResolvedValue(course);
  const saved = vi.fn(), changed = vi.fn(); window.addEventListener(COURSES_CHANGED_EVENT, changed);
  render(<CourseEditor onClose={() => {}} onSaved={saved} />);
  const input = screen.getByLabelText("课程名称"); expect(input).toHaveFocus();
  fireEvent.change(input, { target: { value: " 数学 " } });
  fireEvent.click(screen.getByRole("button", { name: "创建课程" }));
  await waitFor(() => expect(saved).toHaveBeenCalledWith(course));
  expect(apiJson).toHaveBeenCalledWith("/api/kb", { method: "POST", body: { name: "数学", subject: "general" } });
  expect(changed).toHaveBeenCalledOnce(); window.removeEventListener(COURSES_CHANGED_EVENT, changed);
});

it("keeps an edited course form and typed name on save failure", async () => {
  vi.mocked(apiJson).mockRejectedValue(new Error("offline"));
  const saved = vi.fn(); render(<CourseEditor course={course} onClose={() => {}} onSaved={saved} />);
  fireEvent.change(screen.getByLabelText("课程名称"), { target: { value: "高等数学" } });
  fireEvent.click(screen.getByRole("button", { name: "保存修改" }));
  await screen.findByText("保存课程失败，请重试");
  expect(screen.getByLabelText("课程名称")).toHaveValue("高等数学"); expect(saved).not.toHaveBeenCalled();
});

it("pins courses per account, and exposes metadata edit only to writers", () => {
  const view = render(<CourseActions course={course} userId="a" />);
  fireEvent.click(screen.getByRole("button", { name: "管理课程：数学" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "置顶课程" }));
  expect(JSON.parse(localStorage.getItem(pinnedCoursesKey("a"))!)).toEqual(["math"]);
  expect(localStorage.getItem(pinnedCoursesKey("b"))).toBeNull();
  view.rerender(<CourseActions course={{ ...course, writable: false }} userId="a" />);
  fireEvent.click(screen.getByRole("button", { name: "管理课程：数学" }));
  expect(screen.queryByRole("menuitem", { name: "编辑课程" })).not.toBeInTheDocument();
  expect(screen.queryByRole("menuitem", { name: "删除课程" })).not.toBeInTheDocument();
  expect(screen.getByRole("menuitem", { name: "打开课程工作区" })).toHaveAttribute("href", "/courses/math?tab=chats");
});

it("does not delete until the learner explicitly confirms", async () => {
  vi.mocked(apiJson).mockResolvedValue(undefined);
  render(<CourseActions course={course} userId="a" />);
  fireEvent.click(screen.getByRole("button", { name: "管理课程：数学" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "删除课程" }));
  expect(apiJson).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "取消" }));
  expect(apiJson).not.toHaveBeenCalled();
});

it("shows only this course's chat and tutoring records", async () => {
  vi.mocked(apiJson).mockResolvedValue([
    { id: "a", title: "数学讨论", courses: [{ id: "math", name: "数学" }], updated_at: "2026-01-01" },
    { id: "b", title: "Java 讨论", courses: [{ id: "java", name: "Java" }], updated_at: "2026-01-01" },
  ]);
  render(<CourseChatsTab kbId="math" />);
  expect(await screen.findByRole("link", { name: /数学讨论/ })).toHaveAttribute("href", "/chat?session=a");
  expect(screen.queryByText("Java 讨论")).not.toBeInTheDocument();
  expect(screen.getByRole("link", { name: "新对话" })).toHaveAttribute("href", "/chat?new=1&kb=math");
});

it("loads older course conversations using the last visible cursor", async () => {
  const rows = Array.from({ length: 51 }, (_, index) => ({ id: `session-${index}`, title: `对话 ${index}`, courses: [{ id: "math", name: "数学" }], updated_at: "2026-01-01T00:00:00Z" }));
  vi.mocked(apiJson).mockResolvedValueOnce(rows).mockResolvedValueOnce([rows[50]]);
  render(<CourseChatsTab kbId="math" />);
  const more = await screen.findByRole("button", { name: "加载更多对话" });
  expect(screen.queryByRole("link", { name: /对话 50/ })).not.toBeInTheDocument();
  fireEvent.click(more);
  await screen.findByRole("link", { name: /对话 50/ });
  expect(apiJson).toHaveBeenCalledWith(expect.stringContaining("before_id=session-49"));
  expect(screen.queryByRole("button", { name: "加载更多对话" })).not.toBeInTheDocument();
});
