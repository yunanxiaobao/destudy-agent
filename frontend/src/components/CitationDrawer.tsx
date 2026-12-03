import { ExternalLink, FileText, ShieldCheck, X } from "lucide-react";
import type { CitationItem } from "../lib/types";

interface Props {
  citations: CitationItem[];
  activeIdx: number | null;
  onClose: () => void;
  onSelectIdx: (idx: number) => void;
}

export function CitationDrawer({ citations, activeIdx, onClose, onSelectIdx }: Props) {
  if (!citations.length || activeIdx === null) return null;
  const active = citations[activeIdx] || citations[0];

  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-slate-900/30 backdrop-blur-[1px]">
      <div className="flex h-full w-full max-w-lg flex-col bg-white shadow-2xl border-l border-slate-200">
        <div className="flex items-center justify-between border-b border-slate-200 px-5 py-4">
          <div className="flex items-center gap-2">
            <ShieldCheck className="h-5 w-5 text-emerald-600" />
            <h3 className="font-semibold text-slate-900">官方引用来源核查</h3>
          </div>
          <button
            onClick={onClose}
            className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-100 hover:text-slate-700"
          >
            <X className="h-5 w-5" />
          </button>
        </div>

        {/* Source pill tabs */}
        <div className="flex flex-wrap gap-1.5 border-b border-slate-100 bg-slate-50 px-5 py-3">
          {citations.map((c, i) => (
            <button
              key={c.chunk_id || i}
              onClick={() => onSelectIdx(i)}
              className={`rounded-md px-2.5 py-1 text-xs font-medium transition ${
                i === activeIdx
                  ? "bg-slate-900 text-white shadow-xs"
                  : "bg-white text-slate-600 border border-slate-200 hover:bg-slate-100"
              }`}
            >
              [{i + 1}] {c.university || "官方指南"}
            </button>
          ))}
        </div>

        <div className="flex-1 overflow-y-auto p-5 space-y-4">
          <div className="space-y-1.5">
            <div className="flex items-center gap-2 text-xs text-slate-500">
              <span className="rounded bg-amber-100 px-2 py-0.5 font-medium text-amber-900">
                {active.university || "General Official"}
              </span>
              {active.crawled_at && <span>核验日期：{active.crawled_at.slice(0, 10)}</span>}
              <span className="ml-auto font-mono text-emerald-700">
                相关度 {(active.score * 100).toFixed(0)}%
              </span>
            </div>
            <h4 className="text-base font-semibold text-slate-900 leading-snug">{active.title}</h4>
            {active.section && (
              <p className="text-xs text-slate-500 flex items-center gap-1">
                <FileText className="h-3.5 w-3.5" />
                章节：{active.section}
              </p>
            )}
          </div>

          <div className="rounded-xl border border-slate-200 bg-slate-50/80 p-4 text-sm leading-relaxed text-slate-700 whitespace-pre-wrap">
            {active.text}
          </div>

          {active.url && (
            <a
              href={active.url}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-4 py-2 text-xs font-medium text-white hover:bg-blue-700 transition"
            >
              打开学校 / 机构官网原文
              <ExternalLink className="h-3.5 w-3.5" />
            </a>
          )}
        </div>
      </div>
    </div>
  );
}
