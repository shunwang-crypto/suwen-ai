export const COURSES_CHANGED_EVENT = "eduagents:courses-changed";

export function coursesChanged() {
  window.dispatchEvent(new Event(COURSES_CHANGED_EVENT));
}

export function pinnedCoursesKey(userId: string) {
  return `suwen:pinned-courses:${userId}`;
}
