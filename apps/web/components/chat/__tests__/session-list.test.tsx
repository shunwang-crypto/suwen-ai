import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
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
describe("session type and course navigation", () => {
  it("separates tutoring from ordinary chat without changing the selected session", () => {
    const { select } = display();
    fireEvent.click(screen.getByRole("button", { name: "辅导讲解" }));
    expect(screen.queryByRole("button", { name: "打开会话：Java 参数问题" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /^打开会话：Python 练习问题/ }));
    expect(select).toHaveBeenCalledWith("p");
    fireEvent.click(screen.getByRole("button", { name: "对话" }));
    expect(screen.queryByRole("button", { name: /^打开会话：Python 练习问题/ })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "打开会话：没有课程的交流" })).toBeInTheDocument();
  });
  it("filters by authorized course and creates a new conversation in that course", () => {
    const { newCourse } = display();
    fireEvent.click(screen.getByRole("button", { name: /Java 课程 1/ }));
    expect(screen.queryByRole("button", { name: /^打开会话：Python 练习问题/ })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "开启新对话" }));
    expect(newCourse).toHaveBeenCalledWith("java");
  });
  it("combines search with a category and shows unassigned conversations", () => {
    display();
    fireEvent.click(screen.getByRole("button", { name: /未关联课程 1/ }));
    expect(screen.queryByRole("button", { name: "打开会话：Java 参数问题" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "搜索对话" }));
    fireEvent.change(screen.getByPlaceholderText(/搜索/), { target: { value: "Python" } });
    expect(screen.getByText("没有找到匹配的会话")).toBeInTheDocument();
  });
  it("uses the current category for a single clear new-session action", () => {
    const { newTutor } = display();
    fireEvent.click(screen.getByRole("button", { name: "辅导讲解" }));
    expect(screen.queryByRole("button", { name: "开启新对话" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "开启辅导讲解" }));
    expect(newTutor).toHaveBeenCalledOnce();
  });
});
