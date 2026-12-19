import { createRef, type ComponentProps } from "react";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { Composer } from "../composer";
import type { KbOut } from "@/lib/types";

const props = (): ComponentProps<typeof Composer> => ({
  input: "", setInput: vi.fn(), send: vi.fn(), stop: vi.fn(), streaming: false,
  attachments: [], uploadingAttachment: false, uploadChatAttachments: vi.fn(),
  removeAttachment: vi.fn(), attachmentCapabilities: null,
  chatAttachmentInputRef: createRef<HTMLInputElement>(), textareaRef: createRef<HTMLTextAreaElement>(),
  composerMultiline: false, setComposerMultiline: vi.fn(), composerPanel: null,
  setComposerPanel: vi.fn(), kbIds: [], setKbIds: vi.fn(), kbs: [], chatMode: "fast",
  setChatMode: vi.fn(), setBanner: vi.fn(), selectedKbLabel: "1 个知识库",
  selectedModeLabel: "极速", handleComposerKey: vi.fn(), handleComposerPaste: vi.fn(),
});

describe("course entry while metadata is loading", () => {
  it("retains the selected scope before the course response arrives", () => {
    const value = props();
    const { rerender } = render(<Composer {...value} kbIds={["ai"]} />);
    expect(screen.getByText("已选择 1 个课程范围 · 等待资料状态")).toBeInTheDocument();
    expect(screen.queryByText("通用回答 · 未绑定课程资料")).not.toBeInTheDocument();
    const course = { id: "ai", name: "AI Agent", summary: { source_ready: 11 } } as KbOut;
    rerender(<Composer {...value} kbIds={["ai"]} kbs={[course]} />);
    expect(screen.getByText("基于：AI Agent · 11 份资料就绪")).toBeInTheDocument();
  });
  it("describes an empty scope and web mode accurately", () => {
    const value = props();
    const { rerender } = render(<Composer {...value} />);
    expect(screen.getByText("通用回答 · 未绑定课程资料")).toBeInTheDocument();
    rerender(<Composer {...value} kbIds={["ai"]} chatMode="web" />);
    expect(screen.getByText("网页搜索 · 不使用课程资料")).toBeInTheDocument();
  });
});
