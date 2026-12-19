import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { SessionList } from "@/components/chat/session-list";
import type { SessionOut } from "@/lib/types";

const courses = [{ id: "java", name: "Java 课程" }, { id: "python", name: "Python 课程" }];
const sessions: SessionOut[] = [
  { id: "j", title: "Java 参数问题", kind: "chat", courses: [courses[0]], created_at: "2026-01-01", updated_at: "2026-01-01" },
  { id: "p", title: "Python 练习问题", kind: "tutor", courses: [courses[1]], created_at: "2026-01-01", updated_at: "2026-01-01" },
  { id: "free", title: "没有课程的交流", created_at: "2026-01-01", updated_at: "2026-01-01" },
];
function display() {
  const select = vi.fn(), newCourse = vi.fn(), newTutor = vi.fn();
  render(<SessionList sessions={sessions} courses={courses} activeId={null} loading={false}
    indicators={{}} onSelect={select} onNew={() => {}} onNewWithCourse={newCourse}
    onNewTutor={newTutor} onCollapse={() => {}} onRename={async () => {}} onDelete={async () => true} />);
  return { select, newCourse, newTutor };
}
beforeEach(() => window.localStorage.clear());
describe("session type and course navigation", () => {
  it("separates tutoring from ordinary chat without changing the selected session", () => {
    const { select } = display();
    fireEvent.click(screen.getByRole("button", { name: "辅导讲解" }));
    expect(screen.queryByRole("button", { name: "打开会话：Java 参数问题" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "课程：Python 课程" }));
    fireEvent.click(screen.getByRole("button", { name: /^打开会话：Python 练习问题/ }));
    expect(select).toHaveBeenCalledWith("p");
    fireEvent.click(screen.getByRole("button", { name: "对话" }));
    expect(screen.queryByRole("button", { name: /^打开会话：Python 练习问题/ })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "打开会话：没有课程的交流" })).toBeInTheDocument();
  });
  it("filters by authorized course and creates a new conversation in that course", () => {
    const { newCourse } = display();
    fireEvent.click(screen.getByRole("button", { name: "课程：Java 课程" }));
    expect(screen.getByRole("group", { name: "Java 课程内会话" })).toHaveTextContent("Java 参数问题");
    expect(screen.queryByRole("button", { name: /^打开会话：Python 练习问题/ })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "新聊天" }));
    expect(newCourse).toHaveBeenCalledWith("java");
  });
  it("opens matching course folders during search and keeps unassigned chats in recent", () => {
    display();
    expect(screen.getByRole("region", { name: "最近会话" })).toHaveTextContent("没有课程的交流");
    expect(screen.queryByRole("button", { name: "打开会话：Java 参数问题" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "搜索对话" }));
    fireEvent.change(screen.getByPlaceholderText(/搜索/), { target: { value: "Python" } });
    expect(screen.getByRole("group", { name: "Python 课程内会话" })).toHaveTextContent("Python 练习问题");
    fireEvent.change(screen.getByPlaceholderText(/搜索/), { target: { value: "不存在的会话" } });
    expect(screen.getByText("没有找到匹配的会话")).toBeInTheDocument();
  });
  it("uses the current category for a single clear new-session action", () => {
    const { newTutor } = display();
    fireEvent.click(screen.getByRole("button", { name: "辅导讲解" }));
    expect(screen.queryByRole("button", { name: "新聊天" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "新辅导讲解" }));
    expect(newTutor).toHaveBeenCalledOnce();
  });
  it("collapses a folder without deleting or selecting its conversation", () => {
    const { select } = display();
    const folder = screen.getByRole("button", { name: "课程：Java 课程" });
    expect(folder).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(folder);
    fireEvent.click(screen.getByRole("button", { name: "打开会话：Java 参数问题" }));
    expect(select).toHaveBeenCalledWith("j");
    fireEvent.click(folder);
    expect(screen.queryByRole("button", { name: "打开会话：Java 参数问题" })).not.toBeInTheDocument();
    expect(select).toHaveBeenCalledTimes(1);
  });
  it("moves a pinned course conversation to the pinned section without duplicating it", () => {
    display();
    fireEvent.click(screen.getByRole("button", { name: "课程：Java 课程" }));
    fireEvent.click(screen.getByRole("button", { name: "打开“Java 参数问题”的操作菜单" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "置顶" }));
    expect(screen.getByRole("region", { name: "置顶会话" })).toHaveTextContent("Java 参数问题");
    expect(screen.getAllByRole("button", { name: "打开会话：Java 参数问题" })).toHaveLength(1);
  });
});

it("creates a course directly from the sidebar and moves a chat without erasing history", async () => {
  const create = vi.fn(), move = vi.fn().mockResolvedValue(undefined);
  render(<SessionList sessions={sessions} courses={courses} userId="owner" activeId={null} loading={false}
    indicators={{}} onSelect={() => {}} onNew={() => {}} onCreateCourse={create} onMoveCourse={move}
    onCollapse={() => {}} onRename={async () => {}} onDelete={async () => true} />);
  fireEvent.click(screen.getByRole("button", { name: "新建课程" }));
  expect(create).toHaveBeenCalledOnce();
  fireEvent.click(screen.getByRole("button", { name: "打开“没有课程的交流”的操作菜单" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "移动到课程" }));
  expect(screen.getByRole("dialog")).toHaveTextContent("保留原消息与引用");
  fireEvent.change(screen.getByLabelText("目标课程"), { target: { value: "java" } });
  fireEvent.click(screen.getByRole("button", { name: "移动" }));
  expect(move).toHaveBeenCalledWith("free", "java");
});
