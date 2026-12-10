"use client";

import { useCallback, useState } from "react";

import { ModelMarkdown } from "@/components/chat/model-markdown";
import { ErrorBanner } from "@/components/common";
import { apiJson } from "@/lib/api";
import { MathText } from "@/lib/katex";
import { useApiResource } from "@/lib/use-api-resource";

interface ExplanationBlock {
  type: "concept" | "worked_example" | "misconception" | "diagram" | string;
  title: string;
  content: string;
  source_refs: string[];
  data?: { nodes?: Array<{ id: string; label: string }>; edges?: Array<{ source: string; target: string }> };
}

interface ExplanationSource {
  id: string;
  document: string;
  heading_path: string;
  page_start: number | null;
  text: string;
}

interface ExplanationResponse {
  available: boolean;
  kc_id: string;
  kc_name: string;
  band: string;
  blocks?: ExplanationBlock[];
  sources?: ExplanationSource[];
  stale?: boolean;
  stale_reason?: string | null;
  source_count?: number;
}

const BAND_LABELS: Record<string, string> = {
  weak: "基础讲解",
  reinforce: "巩固讲解",
  near: "接近掌握",
  mastered: "已掌握",
};

const STALE_LABELS: Record<string, string> = {
  teaching_contract_changed: "这是之前生成的讲解，可以生成新版。",
  material_changed: "教材已更新，可以按最新教材重新生成。",
};

function sourceLabel(source: ExplanationSource): string {
  const parts = [`《${source.document}》`];
  if (source.heading_path) parts.push(source.heading_path);
  if (source.page_start) parts.push(`第 ${source.page_start} 页`);
  return parts.join(" · ");
}

function SourceList({ sources }: { sources: ExplanationSource[] }) {
  if (sources.length === 0) return null;
  return (
    <footer className="border-t border-line pt-4">
      <h5 className="text-body-sm font-semibold text-ink">教材出处</h5>
      <ul className="mt-2 space-y-2">
        {sources.map((source) => (
          <li key={source.id} className="text-body-sm text-ink-secondary">
            <details>
              <summary className="cursor-pointer break-words text-brand-700 hover:underline">{sourceLabel(source)}</summary>
              <blockquote className="mt-2 whitespace-pre-wrap border-l-2 border-line pl-3 leading-6">
                <MathText text={source.text} />
              </blockquote>
            </details>
          </li>
        ))}
      </ul>
    </footer>
  );
}

function DiagramBlock({ data }: { data: NonNullable<ExplanationBlock["data"]> }) {
  const nodes = data.nodes ?? [];
  const edges = data.edges ?? [];
  const labelById = new Map(nodes.map((node) => [node.id, node.label]));
  return (
    <div className="mt-2 space-y-1">
      <ul className="flex flex-wrap gap-2">
        {nodes.map((node) => (
          <li
            key={node.id}
            className="rounded-control border border-line bg-white px-2 py-1 text-caption text-ink"
          >
            {node.label}
          </li>
        ))}
      </ul>
      <ul className="space-y-0.5">
        {edges.map((edge) => (
          <li key={`${edge.source}->${edge.target}`} className="text-caption text-ink-secondary">
            {labelById.get(edge.source) ?? edge.source} → {labelById.get(edge.target) ?? edge.target}
          </li>
        ))}
      </ul>
    </div>
  );
}

export function KcExplanationPanel({ kbId, kcId }: { kbId: string; kcId: string }) {
  const path = `/api/kb/${kbId}/kc/${kcId}/explanation`;
  // 读走仓内统一的 useApiResource（自带 request-epoch 过期防护，迟到响应不写状态）；
  // 生成（POST）的结果作为覆盖值，避免在 effect 里直接 setState。
  const resource = useApiResource<ExplanationResponse>(path, {
    errorMessage: "讲解暂不可用，请稍后重试",
  });
  const [generated, setGenerated] = useState<{ path: string; body: ExplanationResponse } | null>(
    null,
  );
  const [generateError, setGenerateError] = useState<string | null>(null);
  const [generating, setGenerating] = useState(false);

  const data = generated?.path === path ? generated.body : resource.data;
  const error = generateError ?? resource.error;

  const generate = useCallback(async () => {
    setGenerating(true);
    setGenerateError(null);
    try {
      const body = await apiJson<ExplanationResponse>(path, { method: "POST" });
      setGenerated({ path, body });
    } catch {
      // 生成失败不动已有内容：只提示暂不可用，绝不展示伪造讲解
      setGenerateError("这次没能生成可用的讲解，暂不可用；已保留原有内容");
    } finally {
      setGenerating(false);
    }
  }, [path]);

  if (resource.loading && !data) {
    return <p className="text-body-sm text-ink-muted">正在读取讲解…</p>;
  }

  const blocks = data?.blocks ?? [];
  const citedIds = new Set(blocks.flatMap((block) => block.source_refs));
  const sources = data?.sources?.filter((source) => citedIds.has(source.id)) ?? [];
  const bandLabel = BAND_LABELS[data?.band ?? ""];
  const missingSource = !data?.available && data?.source_count === 0;

  return (
    <section aria-label="知识点讲解" className="mx-auto w-full min-w-0 max-w-[780px]">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <h4 className="text-lg font-semibold text-ink">{data?.kc_name ?? "知识点"} · 讲解</h4>
          <p className="mt-1 text-body-sm text-ink-muted">
            AI 根据课程资料讲解{bandLabel ? ` · ${bandLabel}` : ""}
          </p>
        </div>
        {!missingSource && (
          <button
            type="button"
            onClick={generate}
            disabled={generating}
            className="rounded-control border border-line bg-white px-3 py-1.5 text-body-sm font-medium text-ink-secondary transition-colors hover:bg-surface-muted disabled:opacity-60"
          >
            {generating ? "生成中…" : data?.available ? "重新生成" : "生成讲解"}
          </button>
        )}
      </div>

      {error && (
        <div className="mt-2">
          <ErrorBanner message={error} />
        </div>
      )}

      {data?.stale && (
        <p className="mt-2 rounded-control border border-warning-200 bg-warning-50 px-3 py-2 text-caption text-warning-700">
          {STALE_LABELS[data.stale_reason ?? ""] ?? "可以按当前教材重新生成。"}
        </p>
      )}

      {!data?.available && !error && (
        <p className="mt-2 text-body-sm text-ink-muted">
          还没有这个知识点的讲解。
          {missingSource ? "在资料里没有对应片段，关联教材后可以生成。" : "点「生成讲解」查看原理和实例。"}
        </p>
      )}

      {blocks.length > 0 && (
        <article className="mt-4 space-y-6 rounded-xl border border-line bg-white p-4 sm:p-6">
          {blocks.map((block) => (
            <section key={`${block.type}-${block.title}`}>
              <h5 className="text-base font-semibold text-ink">{block.title}</h5>
              {block.content && (
                <div className="mt-2 text-body-sm leading-7 text-ink-secondary">
                  <ModelMarkdown text={block.content} />
                </div>
              )}
              {block.type === "diagram" && block.data && <DiagramBlock data={block.data} />}
            </section>
          ))}
          <SourceList sources={sources} />
        </article>
      )}
    </section>
  );
}
