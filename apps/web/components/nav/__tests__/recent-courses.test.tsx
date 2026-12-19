import { act, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import { RecentCourses } from "@/components/nav/recent-courses";
import { apiJson } from "@/lib/api";
import { COURSES_CHANGED_EVENT } from "@/lib/course-workspaces";
vi.mock("@/lib/api", async (original) => ({ ...await original<typeof import("@/lib/api")>(), apiJson: vi.fn() }));
beforeEach(() => { vi.clearAllMocks(); localStorage.clear(); });
it("updates names after editing and never renders another account's cache", async () => {
  localStorage.setItem("suwen:recent-courses:one", '["course"]');
  vi.mocked(apiJson).mockResolvedValue([{ id: "course", name: "原名称" }]);
  const view = render(<RecentCourses userId="one" pathname="/chat" />);
  await screen.findByRole("link", { name: "原名称" });
  vi.mocked(apiJson).mockResolvedValue([{ id: "course", name: "新名称" }]);
  act(() => window.dispatchEvent(new Event(COURSES_CHANGED_EVENT)));
  await screen.findByRole("link", { name: "新名称" });
  vi.mocked(apiJson).mockImplementation(() => new Promise(() => {}));
  view.rerender(<RecentCourses userId="two" pathname="/chat" />);
  await waitFor(() => expect(screen.queryByRole("link", { name: "新名称" })).not.toBeInTheDocument());
});
