import type { ErrorEventData, GraphDoneData, QuizQuestion } from "@/lib/types";

type PersistedQuizResult = {
  quiz_id: string;
  questions: QuizQuestion[];
  [key: string]: unknown;
};

export function quizOutcomeMessage(outcome: GraphDoneData["outcome"]): string {
  switch (outcome) {
    case "generation_failed":
      return "没有生成出可用题目";
    case "validation_failed":
      return "题目质量检查未通过";
    case "cancelled_by_user":
      return "已取消本次出题";
    default:
      return "服务暂时不可用";
  }
}

export function quizSseErrorMessage(error: ErrorEventData): string {
  if (error.code === "QUIZ_BLUEPRINT_KC_INVALID") {
    return "蓝图中有知识点不属于本课程或本次练习范围。请选择已有知识点后重新确认。";
  }
  if (error.code === "HARNESS_INTERRUPTED") {
    return "上次执行已中断，请重试；已确认并保存的结果会继续保留。";
  }
  if (error.code === "QUIZ_KC_REQUIRED") {
    return "题目知识点未能匹配课程资料。请使用课程知识图中的知识点重新出题（错误码：QUIZ_KC_REQUIRED）。";
  }
  return `服务暂时不可用（错误码：${error.code || "GRAPH_FAILED"}）`;
}

export function hasPersistedQuizResult(
  done: GraphDoneData,
): done is GraphDoneData & {
  outcome: "succeeded";
  result: PersistedQuizResult;
} {
  const questions = done.result?.questions;
  return (
    done.outcome === "succeeded" &&
    Boolean(done.result?.quiz_id) &&
    Array.isArray(questions) &&
    questions.length > 0
  );
}
