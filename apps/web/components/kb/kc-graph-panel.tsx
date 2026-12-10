"use client";

/**
 * 课程知识图（Learning Map full 模式）：这门课全部知识点 + 全部先修边。
 *
 * 与计划里的「知识点学习路径」分工：那边回答"下一步学什么、被什么挡着"（计划任务
 * 闭包）；这里回答"我在整门课的什么位置"（开放学习者模型意义上的全局视图）。
 *
 * 三条纪律：
 * - 掌握度数值不出境：节点只显示证据档（未观测/估计中/已观测）与定性档位词，
 *   而定性档只在证据充分时才由后端给出；
 * - 按章展示，跨章直接前置一并带出并标注，跨章依赖不被章节切割隐藏；
 * - 分层是布局、不是依赖推断；成环残留如实报出（见 lib/kc-graph-layout.ts）。
 */

import { useMemo, useState } from "react";
import Link from "next/link";

import { ErrorBanner } from "@/components/common";
import { KcExplanationPanel } from "@/components/kb/kc-explanation-panel";
import { NODE_H, NODE_W } from "@/components/plans/kc-dependency-layout";
import {
  type KbKcGraphResponse,
  layoutKbKcGraph,
  visibleKcIds,
} from "@/lib/kc-graph-layout";
import { useApiResource } from "@/lib/use-api-resource";

const STATE_BOX: Record<string, string> = {
  observed: "border-brand-300 bg-white",
  estimated: "border-line-strong bg-white",
  unobserved: "border-dashed border-line-strong bg-surface-muted/60",
};

export function KcGraphPanel({ kbId }: { kbId: string }) {
  const { data, error, loading } = useApiResource<KbKcGraphResponse>(`/api/kb/${kbId}/kc-graph`);
  const [chapter, setChapter] = useState<string | null>(null);
  const [selectedKc, setSelectedKc] = useState<string | null>(null);
  const chapters = data?.chapters ?? [];
  const activeChapter = chapters.find((item) => item.chapter === chapter)?.chapter ?? chapters[0]?.chapter ?? null;

  const layout = useMemo(() => {
    if (!data || !activeChapter) return null;
    const { ids, external } = visibleKcIds(activeChapter, data.nodes, data.edges);
    return layoutKbKcGraph(data.nodes, data.edges, ids, external);
  }, [data, activeChapter]);

  if (loading) return <p className="text-body-sm text-ink-muted">正在加载课程知识图…</p>;
  if (error) return <ErrorBanner message={error} />;
  if (!data || data.kc_count === 0) {
    return (
      <div className="space-y-2 text-body-sm text-ink-muted">
        <p>这门课还没有可学习的知识点。请到「资料」查看文档处理进度。</p>
        <Link
          href={`/courses/${kbId}`}
          className="inline-flex items-center gap-1 rounded-control border border-line-strong bg-white px-3 py-1.5 text-caption font-medium text-ink transition-colors hover:bg-surface-muted"
        >
          去「资料」查看文档状态 →
        </Link>
      </div>
    );
  }

  const renderNode = ({ node, x, y, external }: NonNullable<typeof layout>["nodes"][number], positioned: boolean) => (
    <button
      key={node.kc_id}
      type="button"
      onClick={() => setSelectedKc(node.kc_id)}
      aria-pressed={selectedKc === node.kc_id}
      style={positioned ? { left: x, top: y, width: NODE_W, height: NODE_H } : undefined}
      aria-label={`查看讲解：${node.kc_name}${external ? "，跨章先修" : ""}`}
      className={`${positioned ? "absolute" : "min-w-0"} rounded-xl border px-3 py-2 text-left transition-colors hover:border-brand-500 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-500 ${
        STATE_BOX[node.evidence_state] ?? STATE_BOX.unobserved
      }${selectedKc === node.kc_id ? " ring-2 ring-brand-500 ring-offset-1" : ""}`}
    >
      <span className="block truncate text-body-sm font-semibold text-ink" title={node.kc_name}>{node.kc_name}</span>
      <span className="mt-1 block truncate text-caption text-ink-muted">
        {external ? "跨章先修 · " : ""}{node.band ?? node.evidence_state_label}
      </span>
    </button>
  );

  return (
    <section aria-label="课程知识图" className="min-w-0">
      <h3 className="text-body-sm font-semibold text-ink">课程知识图</h3>
      <p className="mt-1 text-body-sm text-ink-muted">
        全课 {data.kc_count} 个知识点 · {data.chapter_count} 章。点选知识点可以查看 AI 讲解。
      </p>

      <label className="mt-3 flex flex-wrap items-center gap-2 text-body-sm font-medium text-ink">
        选择章节
        <select
          value={activeChapter ?? ""}
          onChange={(event) => {
            setChapter(event.target.value);
            setSelectedKc(null);
          }}
          className="min-w-0 max-w-full rounded-control border border-line-strong bg-white px-3 py-2 text-body-sm"
        >
          {chapters.map((item) => (
            <option key={item.chapter} value={item.chapter}>{item.chapter} · {item.kc_count} 个知识点</option>
          ))}
        </select>
      </label>

      {layout && layout.edges.length === 0 && (
        <div className="mt-3 grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
          {layout.nodes.map((node) => renderNode(node, false))}
        </div>
      )}
      {layout && layout.edges.length > 0 && (
        <div className="mt-3 overflow-x-auto pb-2" data-testid="kb-kc-graph-scroll">
          <div className="relative min-w-max" style={{ width: layout.width, height: layout.height }}>
            <svg
              aria-hidden="true"
              className="pointer-events-none absolute inset-0"
              width={layout.width}
              height={layout.height}
            >
              <defs>
                <marker id="kb-kc-arrow" markerWidth="7" markerHeight="7" refX="6" refY="3.5" orient="auto">
                  <path d="M 0 0 L 7 3.5 L 0 7 z" className="fill-brand-400" />
                </marker>
              </defs>
              {layout.edges.map((edge) => (
                <path
                  key={`${edge.from}->${edge.to}`}
                  d={edge.d}
                  fill="none"
                  strokeWidth="1.5"
                  className="stroke-brand-300"
                  markerEnd="url(#kb-kc-arrow)"
                />
              ))}
            </svg>
            {layout.nodes.map((node) => renderNode(node, true))}
          </div>
        </div>
      )}

      {selectedKc && layout?.nodes.some(({ node }) => node.kc_id === selectedKc) && (
        <div className="mt-4 border-t border-line pt-4">
          <KcExplanationPanel key={selectedKc} kbId={kbId} kcId={selectedKc} />
        </div>
      )}

      {layout && layout.unlayered > 0 && (
        <p className="mt-2 text-caption text-warning-700">
          有 {layout.unlayered} 个知识点的先修关系存在环，已单独排在最后一列 —— 图未替你猜测顺序。
        </p>
      )}
    </section>
  );
}
