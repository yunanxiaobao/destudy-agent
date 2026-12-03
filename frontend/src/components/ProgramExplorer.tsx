import { useEffect, useState } from "react";
import {
  BookmarkPlus,
  Check,
  ChevronLeft,
  ChevronRight,
  ExternalLink,
  MessageSquarePlus,
  Search,
  Sparkles,
  X,
} from "lucide-react";
import { fetchPrograms } from "../lib/api";
import type { ProgramItem, ProgramStats } from "../lib/types";

interface Props {
  stats: ProgramStats | null;
  pinnedPrograms: { id: string; label: string }[];
  onTogglePin: (prog: ProgramItem) => void;
  onAskAdvisor: (prompt: string) => void;
}

const SOURCE_BADGES: Record<string, { label: string; cls: string }> = {
  curated_official: {
    label: "人工精校官网",
    cls: "bg-emerald-100 text-emerald-900 border-emerald-200",
  },
  llm_extracted: {
    label: "官网 AI 抽取",
    cls: "bg-blue-100 text-blue-900 border-blue-200",
  },
  daad_catalog: {
    label: "DAAD 官方目录",
    cls: "bg-slate-100 text-slate-700 border-slate-200",
  },
};

export function ProgramExplorer({ stats, pinnedPrograms, onTogglePin, onAskAdvisor }: Props) {
  const [keyword, setKeyword] = useState("");
  const [university, setUniversity] = useState("");
  const [city, setCity] = useState("");
  const [intake, setIntake] = useState("ALL");
  const [freeOnly, setFreeOnly] = useState(false);
  const [grePolicy, setGrePolicy] = useState("ALL");
  const [sourceType, setSourceType] = useState("ALL");
  const [page, setPage] = useState(0);
  const pageSize = 24;

  const [items, setItems] = useState<ProgramItem[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const [selected, setSelected] = useState<ProgramItem | null>(null);

  useEffect(() => {
    const timer = window.setTimeout(async () => {
      setLoading(true);
      try {
        const res = await fetchPrograms({
          keyword: keyword.trim() || undefined,
          university: university.trim() || undefined,
          city: city.trim() || undefined,
          intake,
          freeOnly,
          grePolicy,
          sourceType,
          limit: pageSize,
          offset: page * pageSize,
        });
        setItems(res.items);
        setTotal(res.total);
      } finally {
        setLoading(false);
      }
    }, 180);
    return () => window.clearTimeout(timer);
  }, [keyword, university, city, intake, freeOnly, grePolicy, sourceType, page]);

  const pinnedIds = new Set(pinnedPrograms.map((p) => p.id));
  const totalPages = Math.max(1, Math.ceil(total / pageSize));

  return (
    <div className="mx-auto max-w-6xl px-4 py-6 space-y-5">
      {/* Stats banner */}
      {stats && (
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
          <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-2xs">
            <div className="text-xs text-slate-500">全德英语授课硕士</div>
            <div className="mt-1 text-2xl font-bold text-slate-900">{stats.total_programs}</div>
          </div>
          <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-2xs">
            <div className="text-xs text-slate-500">覆盖德国高校</div>
            <div className="mt-1 text-2xl font-bold text-slate-900">{stats.distinct_universities}</div>
          </div>
          <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-2xs">
            <div className="text-xs text-slate-500">免非欧盟学费 (0 €)</div>
            <div className="mt-1 text-2xl font-bold text-emerald-700">{stats.tuition_free_programs}</div>
          </div>
          <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-2xs">
            <div className="text-xs text-slate-500">已加入时间线备选</div>
            <div className="mt-1 text-2xl font-bold text-amber-600">{pinnedPrograms.length}</div>
          </div>
        </div>
      )}

      {/* Filter bar */}
      <div className="rounded-2xl border border-slate-200 bg-white p-4 shadow-2xs space-y-3">
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-4">
          <div className="relative sm:col-span-2">
            <Search className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-slate-400" />
            <input
              value={keyword}
              onChange={(e) => {
                setKeyword(e.target.value);
                setPage(0);
              }}
              placeholder="搜专业方向（支持 OR，如 Computer Science OR Data Science / Mechanical / Economics）"
              className="w-full rounded-xl border border-slate-200 py-2 pl-9 pr-3 text-sm focus:border-slate-900 focus:outline-none"
            />
          </div>
          <input
            value={university}
            onChange={(e) => {
              setUniversity(e.target.value);
              setPage(0);
            }}
            placeholder="院校名称（如 TUM, KIT, Mannheim）"
            className="rounded-xl border border-slate-200 px-3 py-2 text-sm focus:border-slate-900 focus:outline-none"
          />
          <input
            value={city}
            onChange={(e) => {
              setCity(e.target.value);
              setPage(0);
            }}
            placeholder="城市（如 Munich, Berlin, Aachen）"
            className="rounded-xl border border-slate-200 px-3 py-2 text-sm focus:border-slate-900 focus:outline-none"
          />
        </div>

        <div className="flex flex-wrap items-center gap-3 text-xs">
          <select
            value={intake}
            onChange={(e) => {
              setIntake(e.target.value);
              setPage(0);
            }}
            className="rounded-lg border border-slate-200 bg-slate-50 px-3 py-1.5 text-slate-700"
          >
            <option value="ALL">入学季：全部</option>
            <option value="WS">冬季入学 (WS)</option>
            <option value="SS">夏季入学 (SS)</option>
          </select>

          <select
            value={grePolicy}
            onChange={(e) => {
              setGrePolicy(e.target.value);
              setPage(0);
            }}
            className="rounded-lg border border-slate-200 bg-slate-50 px-3 py-1.5 text-slate-700"
          >
            <option value="ALL">GRE 要求：全部</option>
            <option value="no_gre">免 GRE / 可选</option>
            <option value="mandatory">强制要求 GRE</option>
            <option value="optional">可选提交 GRE</option>
          </select>

          <select
            value={sourceType}
            onChange={(e) => {
              setSourceType(e.target.value);
              setPage(0);
            }}
            className="rounded-lg border border-slate-200 bg-slate-50 px-3 py-1.5 text-slate-700"
          >
            <option value="ALL">数据层级：全部</option>
            <option value="curated_official">人工精校官网</option>
            <option value="llm_extracted">官网 AI 结构化抽取</option>
            <option value="daad_catalog">DAAD 全德目录</option>
          </select>

          <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border border-slate-200 bg-slate-50 px-3 py-1.5 text-slate-700">
            <input
              type="checkbox"
              checked={freeOnly}
              onChange={(e) => {
                setFreeOnly(e.target.checked);
                setPage(0);
              }}
              className="rounded accent-slate-900"
            />
            仅看免非欧盟学费 (0 €/学期)
          </label>

          <span className="ml-auto text-slate-500">
            {loading ? "正在查询…" : `共匹配 ${total} 个项目`}
          </span>
        </div>
      </div>

      {/* Program cards grid */}
      <div className="grid grid-cols-1 gap-3 md:grid-cols-2 lg:grid-cols-3">
        {items.map((p) => {
          const badge = SOURCE_BADGES[p.source_type] || SOURCE_BADGES.daad_catalog;
          const isPinned = pinnedIds.has(p.id);
          return (
            <div
              key={p.id}
              className="flex flex-col justify-between rounded-2xl border border-slate-200 bg-white p-4 shadow-2xs hover:border-slate-300 transition"
            >
              <div>
                <div className="flex items-start justify-between gap-2">
                  <span className={`rounded border px-2 py-0.5 text-[11px] font-medium ${badge.cls}`}>
                    {badge.label}
                  </span>
                  <span className="text-xs font-semibold text-emerald-700">
                    {p.tuition_non_eu_eur === 0
                      ? "免学费 (0 €)"
                      : p.tuition_non_eu_eur != null
                      ? `${p.tuition_non_eu_eur} €/学期`
                      : "学费见官网"}
                  </span>
                </div>

                <h3
                  onClick={() => setSelected(p)}
                  className="mt-2 cursor-pointer text-sm font-bold text-slate-900 hover:text-blue-700 line-clamp-2"
                >
                  {p.name}
                </h3>
                <p className="mt-1 text-xs text-slate-600">
                  {p.university} {p.city ? `· ${p.city}` : ""}
                </p>

                <div className="mt-3 flex flex-wrap gap-1.5 text-[11px] text-slate-600">
                  {p.intakes.length > 0 && (
                    <span className="rounded bg-slate-100 px-2 py-0.5">
                      入学: {p.intakes.join("/")}
                    </span>
                  )}
                  {p.ielts_min != null && (
                    <span className="rounded bg-slate-100 px-2 py-0.5">雅思 ≥ {p.ielts_min}</span>
                  )}
                  {p.gre_policy !== "unknown" && (
                    <span className="rounded bg-slate-100 px-2 py-0.5">GRE: {p.gre_policy}</span>
                  )}
                </div>
              </div>

              <div className="mt-4 flex items-center justify-between gap-2 border-t border-slate-100 pt-3">
                <button
                  onClick={() =>
                    onAskAdvisor(
                      `请帮我详细分析 ${p.university} 的「${p.name}」硕士项目申请要求、截止日期与匹配建议${
                        p.url ? `（官网链接：${p.url}）` : ""
                      }`
                    )
                  }
                  className="inline-flex items-center gap-1 rounded-lg bg-slate-900 px-2.5 py-1.5 text-xs font-medium text-white hover:bg-slate-800 transition"
                >
                  <MessageSquarePlus className="h-3.5 w-3.5" />
                  问顾问
                </button>

                <div className="flex items-center gap-1.5">
                  <button
                    onClick={() => onTogglePin(p)}
                    title="加入时间线规划备选"
                    className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 text-xs font-medium transition ${
                      isPinned
                        ? "border-amber-300 bg-amber-50 text-amber-900"
                        : "border-slate-200 text-slate-600 hover:bg-slate-50"
                    }`}
                  >
                    {isPinned ? <Check className="h-3.5 w-3.5" /> : <BookmarkPlus className="h-3.5 w-3.5" />}
                    {isPinned ? "已备选" : "备选"}
                  </button>

                  <button
                    onClick={() => setSelected(p)}
                    className="rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs text-slate-600 hover:bg-slate-50"
                  >
                    详情
                  </button>
                </div>
              </div>
            </div>
          );
        })}
      </div>

      {/* Pagination */}
      {totalPages > 1 && (
        <div className="flex items-center justify-center gap-3 pt-2">
          <button
            disabled={page === 0}
            onClick={() => setPage((p) => Math.max(0, p - 1))}
            className="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 disabled:opacity-40"
          >
            <ChevronLeft className="h-4 w-4" />
            上一页
          </button>
          <span className="text-xs text-slate-600">
            第 {page + 1} / {totalPages} 页
          </span>
          <button
            disabled={page + 1 >= totalPages}
            onClick={() => setPage((p) => p + 1)}
            className="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 disabled:opacity-40"
          >
            下一页
            <ChevronRight className="h-4 w-4" />
          </button>
        </div>
      )}

      {/* Detail modal */}
      {selected && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4">
          <div className="max-h-[85vh] w-full max-w-2xl overflow-y-auto rounded-2xl bg-white p-6 shadow-2xl space-y-4">
            <div className="flex items-start justify-between gap-3">
              <div>
                <div className="text-xs font-medium text-amber-700">
                  {selected.university} · {selected.city}
                </div>
                <h3 className="mt-1 text-lg font-bold text-slate-900">
                  {selected.name.toLowerCase().startsWith("m.") || selected.name.includes("(")
                    ? selected.name
                    : `${selected.degree} ${selected.name}`}
                </h3>
              </div>
              <button
                onClick={() => setSelected(null)}
                className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-100"
              >
                <X className="h-5 w-5" />
              </button>
            </div>

            <div className="grid grid-cols-2 gap-3 rounded-xl bg-slate-50 p-4 text-xs sm:grid-cols-3">
              <div>
                <span className="text-slate-400">授课语言</span>
                <div className="mt-0.5 font-medium text-slate-800">
                  {selected.teaching_language.join(", ") || "English"}
                </div>
              </div>
              <div>
                <span className="text-slate-400">入学学期</span>
                <div className="mt-0.5 font-medium text-slate-800">
                  {selected.intakes.join(" / ") || "见说明"}
                </div>
              </div>
              <div>
                <span className="text-slate-400">非欧盟学费</span>
                <div className="mt-0.5 font-medium text-slate-800">
                  {selected.tuition_non_eu_eur != null
                    ? `${selected.tuition_non_eu_eur} EUR / 学期`
                    : "见官网"}
                </div>
              </div>
              <div>
                <span className="text-slate-400">冬季截止 (WS)</span>
                <div className="mt-0.5 font-medium text-slate-800">
                  {selected.deadline_ws || "见截止说明"}
                </div>
              </div>
              <div>
                <span className="text-slate-400">夏季截止 (SS)</span>
                <div className="mt-0.5 font-medium text-slate-800">
                  {selected.deadline_ss || "见截止说明"}
                </div>
              </div>
              <div>
                <span className="text-slate-400">GRE 政策</span>
                <div className="mt-0.5 font-medium text-slate-800">{selected.gre_policy}</div>
              </div>
            </div>

            {selected.deadline_note && (
              <div className="text-xs leading-relaxed text-slate-700">
                <strong className="text-slate-900">申请时间与门户说明：</strong>
                <p className="mt-1">{selected.deadline_note}</p>
              </div>
            )}

            {selected.language_requirement && (
              <div className="text-xs leading-relaxed text-slate-700">
                <strong className="text-slate-900">语言要求：</strong>
                <p className="mt-1">{selected.language_requirement}</p>
              </div>
            )}

            {selected.notes && (
              <div className="text-xs leading-relaxed text-slate-700">
                <strong className="text-slate-900">录取与先修课备注：</strong>
                <p className="mt-1">{selected.notes}</p>
              </div>
            )}

            <div className="flex flex-wrap items-center justify-end gap-2 border-t border-slate-100 pt-4">
              {selected.url && (
                <a
                  href={selected.url}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex items-center gap-1.5 rounded-xl border border-slate-200 px-4 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
                >
                  访问项目官网
                  <ExternalLink className="h-3.5 w-3.5" />
                </a>
              )}
              <button
                onClick={() => {
                  const p = selected;
                  setSelected(null);
                  onAskAdvisor(
                    `请实时读取并帮我评估 ${p.university} 的「${p.name}」项目申请要求与材料清单${
                      p.url ? `：${p.url}` : ""
                    }`
                  );
                }}
                className="inline-flex items-center gap-1.5 rounded-xl bg-slate-900 px-4 py-2 text-xs font-medium text-white hover:bg-slate-800"
              >
                <Sparkles className="h-3.5 w-3.5 text-amber-400" />
                让 AI 顾问实时解读官网要求
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
