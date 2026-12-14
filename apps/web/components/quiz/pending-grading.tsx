"use client";

export function PendingGrading({ count = 1, retryAvailable, inProgress = false, error, busy, onRetry }: {
  count?: number;
  retryAvailable: boolean;
  inProgress?: boolean;
  error?: string;
  busy: boolean;
  onRetry: () => void;
}) {
  return (
    <div role="status" className="mt-4 rounded-control border border-line-strong bg-surface-muted px-4 py-3 text-body-sm text-ink-secondary">
      <p className="font-semibold text-ink">{count} 题待评分</p>
      <p className="mt-1">作答已保存；这些题暂不计入正确率，不更新掌握度、错题或复习进度。</p>
      {error && <p className="mt-2">题目或复习资料已发生变化，原作答已保留，请重新打开练习核对。</p>}
      {retryAvailable || inProgress ? (
        <button type="button" disabled={busy} onClick={onRetry} className="mt-3 rounded-control border border-line-strong bg-white px-3 py-1.5 font-medium text-ink disabled:opacity-50">
          {busy ? "处理中…" : inProgress ? "查看评分进度" : "重新评分已保存的答案"}
        </button>
      ) : <p className="mt-2">自动评分暂未成功，已保存答案供后续复核。</p>}
    </div>
  );
}
