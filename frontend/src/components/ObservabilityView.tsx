import { useEffect, useState } from "react";
import { Activity, BarChart3, Layers, Lock, RefreshCw, ShieldCheck, X } from "lucide-react";
import { fetchObservability } from "../lib/api";
import type { NodeSpanItem, ToolSpanItem } from "../lib/types";

interface TraceRow {
  trace_id?: string;
  timestamp: string;
  engine: string;
  model?: string;
  latency_ms: number;
  ttft_ms?: number | null;
  total_tokens: number;
  grounding_status?: string;
  tool_names: string[];
  question: string;
  answer?: string;
  node_spans?: NodeSpanItem[];
  tool_spans?: ToolSpanItem[];
  meta?: {
    route?: string;
    specialists?: string[];
    degraded_specialists?: string[];
    grounding_note?: string;
  };
}

const SPAN_KIND_COLORS: Record<string, string> = {
  router: "bg-amber-500",
  supervisor: "bg-purple-600",
  specialist: "bg-blue-600",
  gate: "bg-teal-600",
  synthesizer: "bg-emerald-600",
  verifier: "bg-slate-800",
};

export function ObservabilityView() {
  const [data, setData] = useState<{
    workspace_id?: string;
    summary: {
      turns: number;
      p50_latency_ms: number;
      p95_latency_ms: number;
      p50_ttft_ms?: number;
      p95_ttft_ms?: number;
      avg_tokens: number;
      grounding_pass_rate?: number;
      tool_error_rate: number;
      tool_counts: Record<string, number>;
      specialist_counts?: Record<string, number>;
    };
    resilience?: {
      client_pool?: { async_llm_clients: number; sync_http_clients: number };
      caches?: Record<string, { hits: number; misses: number; hit_rate: number; size: number }>;
    };
    recent_traces: TraceRow[];
    benchmarks: {
      retrieval?: Array<{ mode: string; "recall@5"?: number; mrr?: number }> | null;
      e2e?: {
        avg_faithfulness?: number;
        avg_relevancy?: number;
        citation_rate?: number;
        refusal_rate?: number;
      } | null;
      agent?: {
        engine?: string;
        tool_accuracy?: number;
        pass_rate?: number;
        avg_latency_ms?: number;
        p50_ttft_ms?: number;
        avg_tokens?: number;
      } | null;
    };
  } | null>(null);

  const [selectedTrace, setSelectedTrace] = useState<TraceRow | null>(null);

  const reload = () => {
    fetchObservability().then(setData).catch(() => {});
  };

  useEffect(() => {
    reload();
  }, []);

  if (!data) {
    return <div className="p-8 text-center text-sm text-slate-500">加载监控数据中…</div>;
  }

  const { summary, resilience, recent_traces, benchmarks } = data;
  const maxToolCount = Math.max(1, ...Object.values(summary.tool_counts || {}));
  const maxSpecCount = Math.max(1, ...Object.values(summary.specialist_counts || {}));

  return (
    <div className="mx-auto max-w-6xl px-4 py-6 space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Activity className="h-5 w-5 text-emerald-600" />
          <h2 className="text-lg font-bold text-slate-900">
            多智能体全链路可观测性与多租户隔离面板
          </h2>
        </div>
        <button
          onClick={reload}
          className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50"
        >
          <RefreshCw className="h-3.5 w-3.5" />
          刷新指标
        </button>
      </div>

      {/* Global Redacted System KPIs */}
      <div className="grid grid-cols-2 gap-3 sm:grid-cols-6">
        <div className="rounded-xl border border-slate-200 bg-white p-4">
          <div className="text-xs text-slate-500">全局累计轮次</div>
          <div className="mt-1 text-2xl font-bold">{summary.turns}</div>
        </div>
        <div className="rounded-xl border border-slate-200 bg-white p-4">
          <div className="text-xs text-slate-500">P50 首字延迟 (TTFT)</div>
          <div className="mt-1 text-2xl font-bold text-blue-700">
            {((summary.p50_ttft_ms ?? 0) / 1000).toFixed(2)}s
          </div>
        </div>
        <div className="rounded-xl border border-slate-200 bg-white p-4">
          <div className="text-xs text-slate-500">P50 / P95 总耗时</div>
          <div className="mt-1 text-lg font-bold">
            {(summary.p50_latency_ms / 1000).toFixed(1)}s /{" "}
            {(summary.p95_latency_ms / 1000).toFixed(1)}s
          </div>
        </div>
        <div className="rounded-xl border border-slate-200 bg-white p-4">
          <div className="text-xs text-slate-500">平均 Token / 轮</div>
          <div className="mt-1 text-2xl font-bold">{summary.avg_tokens.toFixed(0)}</div>
        </div>
        <div className="rounded-xl border border-slate-200 bg-white p-4">
          <div className="text-xs text-slate-500">证据接地通过率</div>
          <div className="mt-1 text-2xl font-bold text-emerald-700">
            {((summary.grounding_pass_rate ?? 1) * 100).toFixed(1)}%
          </div>
        </div>
        <div className="rounded-xl border border-slate-200 bg-white p-4">
          <div className="text-xs text-slate-500">工具错误率</div>
          <div className="mt-1 text-2xl font-bold text-slate-900">
            {(summary.tool_error_rate * 100).toFixed(1)}%
          </div>
        </div>
      </div>

      {/* Connection Pool & TTL Cache Telemetry */}
      {resilience?.caches && (
        <div className="rounded-2xl border border-slate-200 bg-white p-4 flex flex-wrap items-center justify-between gap-3 text-xs text-slate-600">
          <div className="font-semibold text-slate-900">⚡ 连接池与多级 15m TTL 缓存状态：</div>
          <div className="flex flex-wrap gap-4 font-mono">
            <span>
              复用 LLM 连接池: {resilience.client_pool?.async_llm_clients ?? 0} · HTTP 池:{" "}
              {resilience.client_pool?.sync_http_clients ?? 0}
            </span>
            {Object.entries(resilience.caches).map(([k, st]) => (
              <span key={k}>
                {k}: {st.size} 条 (命中率 {(st.hit_rate * 100).toFixed(0)}%)
              </span>
            ))}
          </div>
        </div>
      )}

      {/* Specialist & Tool Distributions */}
      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        <div className="rounded-2xl border border-slate-200 bg-white p-5 space-y-3">
          <div className="flex items-center gap-2 text-sm font-bold text-slate-900">
            <Layers className="h-4 w-4 text-purple-600" />
            并行领域专家调度分布 (Specialists)
          </div>
          {summary.specialist_counts && Object.keys(summary.specialist_counts).length > 0 ? (
            <div className="space-y-2">
              {Object.entries(summary.specialist_counts).map(([name, cnt]) => (
                <div key={name} className="flex items-center gap-3 text-xs">
                  <span className="w-40 font-mono text-slate-700 truncate">{name}</span>
                  <div className="flex-1 h-2.5 rounded-full bg-slate-100 overflow-hidden">
                    <div
                      className="h-full rounded-full bg-purple-600"
                      style={{ width: `${(cnt / maxSpecCount) * 100}%` }}
                    />
                  </div>
                  <span className="w-8 text-right font-semibold text-slate-700">{cnt}</span>
                </div>
              ))}
            </div>
          ) : (
            <p className="text-xs text-slate-400">发起多智能体咨询后展示并发专家命中统计</p>
          )}
        </div>

        <div className="rounded-2xl border border-slate-200 bg-white p-5 space-y-3">
          <div className="flex items-center gap-2 text-sm font-bold text-slate-900">
            <BarChart3 className="h-4 w-4 text-blue-600" />
            MCP / 进程内工具调用频次分布
          </div>
          {Object.keys(summary.tool_counts || {}).length > 0 ? (
            <div className="space-y-2">
              {Object.entries(summary.tool_counts).map(([name, cnt]) => (
                <div key={name} className="flex items-center gap-3 text-xs">
                  <span className="w-44 font-mono text-slate-700 truncate">{name}</span>
                  <div className="flex-1 h-2.5 rounded-full bg-slate-100 overflow-hidden">
                    <div
                      className="h-full rounded-full bg-slate-900"
                      style={{ width: `${(cnt / maxToolCount) * 100}%` }}
                    />
                  </div>
                  <span className="w-8 text-right font-semibold text-slate-700">{cnt}</span>
                </div>
              ))}
            </div>
          ) : (
            <p className="text-xs text-slate-400">暂无工具调用记录</p>
          )}
        </div>
      </div>

      {/* Offline benchmark summary */}
      <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
        <div className="rounded-2xl border border-slate-200 bg-white p-5 space-y-2">
          <h3 className="text-sm font-bold text-slate-900">1. 跨语言检索消融 (Retrieval)</h3>
          {benchmarks.retrieval ? (
            <div className="space-y-1.5 text-xs">
              {benchmarks.retrieval.map((r) => (
                <div key={r.mode} className="flex justify-between border-b border-slate-100 py-1">
                  <span className="font-mono">{r.mode}</span>
                  <span>
                    R@5 {(r["recall@5"] ?? 0).toFixed(3)} · MRR {(r.mrr ?? 0).toFixed(3)}
                  </span>
                </div>
              ))}
            </div>
          ) : (
            <p className="text-xs text-slate-400">
              运行 <code>python -m evaluation.eval_retrieval</code> 后展示最新报告
            </p>
          )}
        </div>

        <div className="rounded-2xl border border-slate-200 bg-white p-5 space-y-2">
          <h3 className="text-sm font-bold text-slate-900">2. 端到端生成与防幻觉拒答</h3>
          {benchmarks.e2e ? (
            <div className="space-y-1 text-xs text-slate-700">
              <div>Faithfulness：{(benchmarks.e2e.avg_faithfulness ?? 0).toFixed(3)}</div>
              <div>Answer Relevancy：{(benchmarks.e2e.avg_relevancy ?? 0).toFixed(3)}</div>
              <div>强制引用率：{((benchmarks.e2e.citation_rate ?? 0) * 100).toFixed(1)}%</div>
              {benchmarks.e2e.refusal_rate != null && (
                <div>防幻觉拒答率：{(benchmarks.e2e.refusal_rate * 100).toFixed(1)}%</div>
              )}
            </div>
          ) : (
            <p className="text-xs text-slate-400">
              运行 <code>python -m evaluation.eval_e2e</code> 后展示最新报告
            </p>
          )}
        </div>

        <div className="rounded-2xl border border-slate-200 bg-white p-5 space-y-2">
          <h3 className="text-sm font-bold text-slate-900">3. Agent 复合任务轨迹评测</h3>
          {benchmarks.agent ? (
            <div className="space-y-1 text-xs text-slate-700">
              <div>评测引擎：{benchmarks.agent.engine}</div>
              <div>工具选择准确率：{((benchmarks.agent.tool_accuracy ?? 0) * 100).toFixed(1)}%</div>
              <div>任务通过率：{((benchmarks.agent.pass_rate ?? 0) * 100).toFixed(1)}%</div>
              <div>平均 Token：{(benchmarks.agent.avg_tokens ?? 0).toFixed(0)}</div>
            </div>
          ) : (
            <p className="text-xs text-slate-400">
              运行 <code>python -m evaluation.eval_agent</code> 后展示最新报告
            </p>
          )}
        </div>
      </div>

      {/* Workspace-Isolated Trace List */}
      <div className="rounded-2xl border border-slate-200 bg-white p-5 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-sm font-bold text-slate-900">
            我的当前工作区专属 Trace 明细（点击任意行展开全链路甘特瀑布图）
          </h3>
          <span className="inline-flex items-center gap-1 rounded-full bg-emerald-50 border border-emerald-200 px-2.5 py-0.5 text-[11px] text-emerald-800">
            <Lock className="h-3 w-3" />
            多租户隐私隔离: {data.workspace_id || "local"}
          </span>
        </div>

        {recent_traces.length === 0 ? (
          <p className="py-4 text-center text-xs text-slate-400">
            你当前浏览器工作区暂无对话 Trace（其他访客的提问对本工作区严格不可见）。
          </p>
        ) : (
          <div className="divide-y divide-slate-100 text-xs">
            {recent_traces.map((t, i) => (
              <div
                key={t.trace_id || i}
                onClick={() => setSelectedTrace(t)}
                className="cursor-pointer py-2.5 px-2 -mx-2 rounded-lg hover:bg-slate-50 flex flex-wrap items-center gap-2 transition"
              >
                <span className="rounded bg-slate-900 text-white px-2 py-0.5 font-mono text-[10px]">
                  {t.meta?.route || t.engine}
                </span>
                <span className="font-mono text-slate-500">
                  {t.ttft_ms != null ? `TTFT ${(t.ttft_ms / 1000).toFixed(2)}s · ` : ""}
                  {(t.latency_ms / 1000).toFixed(2)}s · {t.total_tokens} tok
                </span>
                {t.grounding_status && (
                  <span className="inline-flex items-center gap-0.5 rounded bg-emerald-50 px-1.5 py-0.5 text-[10px] font-medium text-emerald-800">
                    <ShieldCheck className="h-3 w-3" />
                    {t.grounding_status}
                  </span>
                )}
                <span className="text-slate-800 font-medium truncate max-w-md">{t.question}</span>
                {t.tool_names?.length > 0 && (
                  <span className="ml-auto font-mono text-[11px] text-blue-700">
                    [{t.tool_names.join(", ")}]
                  </span>
                )}
              </div>
            ))}
          </div>
        )}
      </div>

      {/* Trace Waterfall Gantt Inspector Drawer */}
      {selectedTrace && (
        <div className="fixed inset-0 z-50 flex justify-end bg-slate-900/40 backdrop-blur-[1px]">
          <div className="h-full w-full max-w-2xl bg-white shadow-2xl border-l border-slate-200 flex flex-col">
            <div className="flex items-center justify-between border-b border-slate-200 px-6 py-4">
              <div>
                <div className="font-mono text-xs text-slate-400">
                  Trace ID: {selectedTrace.trace_id} · {selectedTrace.model}
                </div>
                <h3 className="text-base font-bold text-slate-900">
                  全链路节点瀑布图 (Waterfall Inspector)
                </h3>
              </div>
              <button
                onClick={() => setSelectedTrace(null)}
                className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-100"
              >
                <X className="h-5 w-5" />
              </button>
            </div>

            <div className="flex-1 overflow-y-auto p-6 space-y-5 text-xs">
              <div className="grid grid-cols-3 gap-3 rounded-xl bg-slate-50 p-3.5">
                <div>
                  <div className="text-slate-400">首字响应 (TTFT)</div>
                  <div className="mt-0.5 text-base font-bold text-blue-700">
                    {selectedTrace.ttft_ms != null
                      ? `${selectedTrace.ttft_ms.toFixed(0)} ms`
                      : "—"}
                  </div>
                </div>
                <div>
                  <div className="text-slate-400">端到端总耗时</div>
                  <div className="mt-0.5 text-base font-bold text-slate-900">
                    {selectedTrace.latency_ms.toFixed(0)} ms
                  </div>
                </div>
                <div>
                  <div className="text-slate-400">Token 消耗 / 接地状态</div>
                  <div className="mt-0.5 text-sm font-bold text-emerald-700">
                    {selectedTrace.total_tokens} tok · {selectedTrace.grounding_status || "verified"}
                  </div>
                </div>
              </div>

              <div>
                <div className="font-semibold text-slate-900 mb-2">提问内容</div>
                <div className="rounded-xl border border-slate-200 bg-slate-50 p-3 text-slate-800">
                  {selectedTrace.question}
                </div>
              </div>

              {/* Gantt Timeline Bars */}
              <div className="space-y-2.5">
                <div className="font-semibold text-slate-900">
                  Graph 节点与并行专家时序瀑布 (总轴 {selectedTrace.latency_ms.toFixed(0)} ms)
                </div>
                {(selectedTrace.node_spans || []).length === 0 ? (
                  <p className="text-slate-400">无节点级 Span 数据</p>
                ) : (
                  <div className="space-y-2 rounded-xl border border-slate-200 p-3.5">
                    {(selectedTrace.node_spans || []).map((ns, idx) => {
                      const totalMs = Math.max(1, selectedTrace.latency_ms);
                      const leftPct = Math.min(96, Math.max(0, (ns.start_ms / totalMs) * 100));
                      const widthPct = Math.min(
                        100 - leftPct,
                        Math.max(2, (ns.duration_ms / totalMs) * 100)
                      );
                      const barCls =
                        ns.status === "degraded"
                          ? "bg-amber-500"
                          : SPAN_KIND_COLORS[ns.kind] || "bg-slate-700";

                      return (
                        <div key={idx} className="space-y-1">
                          <div className="flex items-center justify-between font-mono text-[11px]">
                            <span className="font-semibold text-slate-800">
                              {ns.name}{" "}
                              <span className="font-normal text-slate-400">({ns.kind})</span>
                            </span>
                            <span className="text-slate-500">
                              +{ns.start_ms.toFixed(0)}ms → {ns.duration_ms.toFixed(0)}ms
                              {ns.tokens ? ` · ${ns.tokens} tok` : ""}
                            </span>
                          </div>
                          <div className="relative h-3 w-full rounded-full bg-slate-100 overflow-hidden">
                            <div
                              className={`absolute top-0 h-full rounded-full ${barCls}`}
                              style={{ left: `${leftPct}%`, width: `${widthPct}%` }}
                            />
                          </div>
                          {ns.detail && (
                            <div className="text-[10px] text-slate-400 truncate">{ns.detail}</div>
                          )}
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>

              {/* Tool Spans Detail */}
              {(selectedTrace.tool_spans || []).length > 0 && (
                <div className="space-y-2">
                  <div className="font-semibold text-slate-900">工具调用载荷与耗时明细</div>
                  <div className="space-y-2">
                    {(selectedTrace.tool_spans || []).map((ts: ToolSpanItem, idx: number) => (
                      <div
                        key={idx}
                        className="rounded-xl border border-slate-200 p-3 space-y-1 bg-slate-50/50"
                      >
                        <div className="flex items-center justify-between font-mono">
                          <span className="font-bold text-blue-800">
                            🔧 {ts.name}
                            {ts.specialist ? ` (${ts.specialist})` : ""}
                          </span>
                          <span className={ts.is_error ? "text-rose-600" : "text-slate-500"}>
                            {ts.duration_ms} ms {ts.is_error ? "· ERROR" : ""}
                          </span>
                        </div>
                        <div className="font-mono text-[11px] text-slate-600 break-all">
                          入参: {JSON.stringify(ts.args)}
                        </div>
                        {ts.result_preview && (
                          <div className="text-[11px] text-slate-500 line-clamp-3">
                            返回预览: {ts.result_preview}
                          </div>
                        )}
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
