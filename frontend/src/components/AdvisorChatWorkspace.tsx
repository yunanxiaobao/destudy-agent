import { useCallback, useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  Bookmark,
  BrainCircuit,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  ExternalLink,
  Loader2,
  MessageSquare,
  Plus,
  Send,
  ShieldCheck,
  Sparkles,
  Square,
  Trash2,
  UserCheck,
  Wrench,
} from "lucide-react";
import {
  createThreadApi,
  deleteThreadApi,
  fetchThreadDetailApi,
  fetchWorkspaceState,
  streamChat,
} from "../lib/api";
import { storage } from "../lib/storage";
import type {
  BYOKConfig,
  ChatMessage,
  CitationItem,
  ShortlistBoardItem,
  StepEvent,
  ThreadSummaryItem,
  TurnTrace,
  UserProfile,
} from "../lib/types";
import { CitationDrawer } from "./CitationDrawer";
import { RichCitationMarkdown } from "./RichCitationMarkdown";

interface Props {
  profile: UserProfile;
  onProfileUpdate: (next: UserProfile) => void;
  board: ShortlistBoardItem[];
  onBoardUpdate: (next: ShortlistBoardItem[]) => void;
  onMutateShortlist: (payload: {
    action: "add" | "update" | "remove";
    program_id: string;
    tier?: ShortlistBoardItem["tier"];
    status?: ShortlistBoardItem["status"];
  }) => void;
  config: BYOKConfig;
  hasReadyKey: boolean;
  onOpenSettings: () => void;
  incomingPrompt: string;
  incomingSeedContext: string;
  onClearIncoming: () => void;
  onOpenProgramDrawer?: (item: ShortlistBoardItem) => void;
}

const STARTER_PROMPTS = [
  "我是大陆本科计算机均分 85、雅思 6.5，帮我筛免学费无 GRE 的项目，对比 TU Dresden 和 TU Darmstadt 申请截止日，并排个 WS2027 倒推时间表。",
  "我修过高数 10 学分、线代 4、概率论 3、数据结构 4、操作系统 4，没学过自动机，申请德国 CS 硕士先修课 ECTS 有什么风险？需要准备哪些公证材料？",
  "我是 2+2 中外合办商科学生（均分 84），想申免学费英语授课经济学/管理学硕士，APS 怎么办理？12 个月自保金要准备多少欧元？",
];

const TIER_STYLES: Record<ShortlistBoardItem["tier"], { label: string; cls: string }> = {
  reach: { label: "冲刺 Reach", cls: "bg-rose-100 text-rose-800 border-rose-200" },
  match: { label: "主申 Match", cls: "bg-blue-100 text-blue-800 border-blue-200" },
  safe: { label: "保底 Safe", cls: "bg-emerald-100 text-emerald-800 border-emerald-200" },
  undecided: { label: "待定档", cls: "bg-slate-100 text-slate-700 border-slate-200" },
};

function renderGroundingBadge(status?: string, note?: string) {
  if (!status || status === "direct") return null;
  if (status === "verified") {
    return (
      <span
        title={note || "官方来源与确定性工具核验通过"}
        className="inline-flex items-center gap-1 rounded-full border border-emerald-200 bg-emerald-50 px-2.5 py-0.5 text-[11px] font-medium text-emerald-800"
      >
        <ShieldCheck className="h-3 w-3 text-emerald-600" />
        官方证据核验通过
      </span>
    );
  }
  if (status === "abstained") {
    return (
      <span
        title={note || "低置信度防幻觉拒答保护已触发"}
        className="inline-flex items-center gap-1 rounded-full border border-amber-200 bg-amber-50 px-2.5 py-0.5 text-[11px] font-medium text-amber-900"
      >
        <AlertTriangle className="h-3 w-3 text-amber-600" />
        防幻觉拒答保护
      </span>
    );
  }
  return (
    <span
      title={note || "部分内容基于通用规则或局部降级，请结合官网核实"}
      className="inline-flex items-center gap-1 rounded-full border border-slate-200 bg-slate-100 px-2.5 py-0.5 text-[11px] font-medium text-slate-700"
    >
      <CheckCircle2 className="h-3 w-3 text-slate-500" />
      {note || "局部核验（请以官网为准）"}
    </span>
  );
}

export function AdvisorChatWorkspace({
  profile,
  onProfileUpdate,
  board,
  onBoardUpdate,
  onMutateShortlist,
  config,
  hasReadyKey,
  onOpenSettings,
  incomingPrompt,
  incomingSeedContext,
  onClearIncoming,
  onOpenProgramDrawer,
}: Props) {
  const [threads, setThreads] = useState<ThreadSummaryItem[]>([]);
  const [activeThreadId, setActiveThreadId] = useState<string>(() =>
    storage.loadActiveThreadId()
  );
  const [rollingSummary, setRollingSummary] = useState<string>("");
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [input, setInput] = useState<string>("");
  const [streaming, setStreaming] = useState<boolean>(false);
  const [expandedThinking, setExpandedThinking] = useState<Record<string, boolean>>({});
  const [drawerState, setDrawerState] = useState<{
    citations: CitationItem[];
    idx: number | null;
  }>({ citations: [], idx: null });

  const abortRef = useRef<AbortController | null>(null);
  const bottomRef = useRef<HTMLDivElement | null>(null);

  const loadThread = useCallback(async (tid: string) => {
    if (!tid) {
      setMessages([]);
      setRollingSummary("");
      return;
    }
    try {
      const detail = await fetchThreadDetailApi(tid);
      setActiveThreadId(detail.thread_id);
      storage.saveActiveThreadId(detail.thread_id);
      setRollingSummary(detail.rolling_summary || "");
      setMessages(detail.messages || []);
    } catch {
      setMessages([]);
    }
  }, []);

  const refreshWorkspaceThreads = useCallback(async () => {
    try {
      const ws = await fetchWorkspaceState();
      setThreads(ws.threads || []);
      if (ws.board && ws.board.length > 0 && board.length === 0) {
        onBoardUpdate(ws.board);
      }
      if (!activeThreadId && ws.threads.length > 0) {
        await loadThread(ws.threads[0].thread_id);
      } else if (activeThreadId && ws.threads.some((t) => t.thread_id === activeThreadId)) {
        await loadThread(activeThreadId);
      }
    } catch {
      // ignore initial offline load
    }
  }, [activeThreadId, board.length, loadThread, onBoardUpdate]);

  useEffect(() => {
    refreshWorkspaceThreads();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages.length, streaming]);

  const handleNewThread = useCallback(
    async (title = "新咨询会话", seedContext?: string): Promise<string> => {
      const created = await createThreadApi(title, seedContext);
      setThreads((prev) => [created, ...prev.filter((t) => t.thread_id !== created.thread_id)]);
      setActiveThreadId(created.thread_id);
      storage.saveActiveThreadId(created.thread_id);
      setRollingSummary(created.rolling_summary || "");
      setMessages([]);
      return created.thread_id;
    },
    []
  );

  const sendMessage = useCallback(
    async (rawText?: string, forcedThreadId?: string) => {
      const text = (rawText ?? input).trim();
      if (!text || streaming) return;
      if (!hasReadyKey) {
        onOpenSettings();
        return;
      }

      let tid = forcedThreadId || activeThreadId;
      if (!tid) {
        try {
          tid = await handleNewThread(text.slice(0, 32));
        } catch {
          tid = "";
        }
      }

      setInput("");
      setStreaming(true);
      const ac = new AbortController();
      abortRef.current = ac;

      const userMsgId = `u-${Date.now()}`;
      const asstMsgId = `a-${Date.now() + 1}`;
      const prevMsgs = messages;

      const initialAsst: ChatMessage = {
        id: asstMsgId,
        role: "assistant",
        content: "",
        thinking: "",
        steps: [],
        citations: [],
      };
      setMessages((prev) => [
        ...prev,
        { id: userMsgId, role: "user", content: text },
        initialAsst,
      ]);

      let contentAcc = "";
      let thinkingAcc = "";
      let stepsAcc: StepEvent[] = [];

      const patchAssistant = (patch: Partial<ChatMessage>) => {
        setMessages((prev) =>
          prev.map((m) => (m.id === asstMsgId ? { ...m, ...patch } : m))
        );
      };

      try {
        await streamChat(
          {
            message: text,
            threadId: tid || undefined,
            history: prevMsgs,
            profile,
            board,
            engine: "langgraph",
            config,
            signal: ac.signal,
          },
          {
            onStatus: (name, statusTxt) => {
              stepsAcc = [...stepsAcc, { kind: "status", name, content: statusTxt }];
              patchAssistant({ steps: stepsAcc });
            },
            onThinking: (_name, delta) => {
              thinkingAcc += delta;
              patchAssistant({ thinking: thinkingAcc });
            },
            onSpecialistStatus: (name, info, dur) => {
              const existingIdx = stepsAcc.findIndex(
                (s) => s.kind === "specialist_status" && s.name === name
              );
              const nextEv: StepEvent = {
                kind: "specialist_status",
                name,
                content: info,
                duration_ms: dur,
              };
              if (existingIdx >= 0) {
                stepsAcc = stepsAcc.map((s, idx) => (idx === existingIdx ? nextEv : s));
              } else {
                stepsAcc = [...stepsAcc, nextEv];
              }
              patchAssistant({ steps: stepsAcc });
            },
            onToolCall: (name, args) => {
              stepsAcc = [...stepsAcc, { kind: "tool_call", name, content: args }];
              patchAssistant({ steps: stepsAcc });
            },
            onToolResult: (name, resContent, dur) => {
              stepsAcc = [
                ...stepsAcc,
                { kind: "tool_result", name, content: resContent.slice(0, 260), duration_ms: dur },
              ];
              patchAssistant({ steps: stepsAcc });
            },
            onCitations: (items) => {
              patchAssistant({ citations: items as CitationItem[] });
            },
            onProfileUpdate: (nextProf) => {
              onProfileUpdate(nextProf);
            },
            onBoardUpdate: (nextBoard) => {
              onBoardUpdate(nextBoard);
            },
            onToken: (delta) => {
              contentAcc += delta;
              patchAssistant({ content: contentAcc });
            },
            onGroundingStatus: (verdict) => {
              patchAssistant({
                grounding_status: verdict.status,
                grounding_note: verdict.note,
              });
            },
            onTrace: (tr) => {
              const typed = tr as TurnTrace;
              patchAssistant({ trace: typed, trace_id: typed.trace_id });
            },
            onThreadMeta: () => {
              fetchWorkspaceState()
                .then((ws) => setThreads(ws.threads || []))
                .catch(() => {});
            },
            onError: (code, msg) => {
              patchAssistant({ content: `⚠️ ${msg}`, isError: true });
              if (code === "MISSING_API_KEY") onOpenSettings();
            },
          }
        );
      } catch (err: unknown) {
        if ((err as Error)?.name === "AbortError") {
          patchAssistant({
            content: contentAcc
              ? `${contentAcc}\n\n*(已手动停止生成)*`
              : "*(已手动取消当前请求)*",
          });
        } else {
          patchAssistant({
            content: `⚠️ 请求中断：${(err as Error)?.message || "网络异常"}`,
            isError: true,
          });
        }
      } finally {
        setStreaming(false);
        abortRef.current = null;
      }
    },
    [
      activeThreadId,
      board,
      config,
      handleNewThread,
      hasReadyKey,
      input,
      messages,
      onBoardUpdate,
      onOpenSettings,
      onProfileUpdate,
      profile,
      streaming,
    ]
  );

  // Consume cross-tab incoming prompt (from ProgramExplorer or GuidedAdvisorWizard report)
  useEffect(() => {
    if (!incomingPrompt) return;
    const promptCopy = incomingPrompt;
    const seedCopy = incomingSeedContext;
    onClearIncoming();

    (async () => {
      if (seedCopy) {
        const tid = await handleNewThread(promptCopy.slice(0, 28) || "向导深聊推演", seedCopy);
        if (hasReadyKey) {
          await sendMessage(promptCopy, tid);
        } else {
          setInput(promptCopy);
        }
      } else if (hasReadyKey) {
        await sendMessage(promptCopy);
      } else {
        setInput(promptCopy);
      }
    })();
  }, [
    incomingPrompt,
    incomingSeedContext,
    onClearIncoming,
    handleNewThread,
    hasReadyKey,
    sendMessage,
  ]);

  const handleStop = () => {
    abortRef.current?.abort();
  };

  const handleDeleteThread = async (tid: string) => {
    await deleteThreadApi(tid);
    const remaining = threads.filter((t) => t.thread_id !== tid);
    setThreads(remaining);
    if (activeThreadId === tid) {
      if (remaining.length > 0) {
        await loadThread(remaining[0].thread_id);
      } else {
        setActiveThreadId("");
        storage.saveActiveThreadId("");
        setMessages([]);
        setRollingSummary("");
      }
    }
  };

  return (
    <div className="mx-auto max-w-7xl px-3 py-4 sm:px-4">
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
        {/* LEFT COLUMN: Multi-Session Threads */}
        <aside className="lg:col-span-3 rounded-2xl border border-slate-200 bg-white p-3.5 shadow-2xs flex flex-col max-h-[82vh]">
          <button
            onClick={() => handleNewThread()}
            className="flex w-full items-center justify-center gap-1.5 rounded-xl bg-slate-900 px-3 py-2.5 text-xs font-semibold text-white hover:bg-slate-800 transition"
          >
            <Plus className="h-4 w-4 text-amber-400" />
            新建咨询会话 (Thread)
          </button>

          <div className="mt-3 flex-1 overflow-y-auto space-y-1.5 pr-0.5">
            {threads.length === 0 ? (
              <div className="py-8 text-center text-xs text-slate-400">
                发送第一条问题自动创建持久化会话
              </div>
            ) : (
              threads.map((th) => {
                const active = th.thread_id === activeThreadId;
                return (
                  <div
                    key={th.thread_id}
                    onClick={() => !streaming && loadThread(th.thread_id)}
                    className={`group flex cursor-pointer items-center justify-between gap-2 rounded-xl border px-3 py-2.5 text-xs transition ${
                      active
                        ? "border-slate-900 bg-slate-900 text-white"
                        : "border-transparent bg-slate-50 text-slate-700 hover:border-slate-200 hover:bg-slate-100"
                    }`}
                  >
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-1.5 font-medium truncate">
                        <MessageSquare className="h-3.5 w-3.5 shrink-0 opacity-75" />
                        <span className="truncate">{th.title || "新咨询会话"}</span>
                      </div>
                      <div
                        className={`mt-0.5 text-[10px] ${
                          active ? "text-slate-300" : "text-slate-400"
                        }`}
                      >
                        {th.message_count ?? 0} 条消息
                        {th.rolling_summary ? " · 已滚动摘要" : ""}
                      </div>
                    </div>
                    <button
                      onClick={(e) => {
                        e.stopPropagation();
                        handleDeleteThread(th.thread_id);
                      }}
                      title="删除会话与快照"
                      className={`rounded p-1 opacity-0 group-hover:opacity-100 transition ${
                        active ? "hover:bg-slate-800 text-slate-300" : "hover:bg-slate-200 text-slate-500"
                      }`}
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </div>
                );
              })
            )}
          </div>

          {rollingSummary && (
            <div className="mt-3 rounded-xl border border-amber-200 bg-amber-50/70 p-2.5 text-[11px] text-amber-950">
              <div className="font-semibold">🧠 早期对话滚动摘要已激活</div>
              <p className="mt-1 line-clamp-3 text-amber-900/80">{rollingSummary}</p>
            </div>
          )}
        </aside>

        {/* CENTER COLUMN: Multi-Specialist Streaming Conversation */}
        <section className="lg:col-span-6 rounded-2xl border border-slate-200 bg-white shadow-2xs flex flex-col h-[82vh]">
          <div className="flex items-center justify-between border-b border-slate-100 px-4 py-3">
            <div className="flex items-center gap-2">
              <BrainCircuit className="h-4 w-4 text-amber-600" />
              <span className="text-sm font-bold text-slate-900">
                多专长并行留德顾问 (Supervisor + 4 Specialists)
              </span>
            </div>
            <span className="rounded-full bg-slate-100 px-2.5 py-0.5 font-mono text-[10px] text-slate-600">
              LangGraph v2.5 · CRAG
            </span>
          </div>

          {/* Messages viewport */}
          <div className="flex-1 overflow-y-auto p-4 space-y-4">
            {messages.length === 0 ? (
              <div className="py-8 space-y-5">
                <div className="text-center space-y-1.5">
                  <div className="mx-auto flex h-11 w-11 items-center justify-center rounded-2xl bg-slate-900 text-amber-400">
                    <Sparkles className="h-5 w-5" />
                  </div>
                  <h3 className="text-base font-bold text-slate-900">
                    支持跨领域并发核验的留德申请工作台
                  </h3>
                  <p className="mx-auto max-w-md text-xs text-slate-500">
                    可同时调度「政策核验 CRAG」、「1611 项目库算分匹配」、「倒推时间轴与自保金」和「ECTS 先修课与公证清单」四大专家子图，所有结论强制对齐官方证据。
                  </p>
                </div>

                <div className="space-y-2">
                  <div className="text-[11px] font-semibold text-slate-400 uppercase tracking-wider px-1">
                    试一试多专家并发提问：
                  </div>
                  {STARTER_PROMPTS.map((sp, idx) => (
                    <button
                      key={idx}
                      onClick={() => sendMessage(sp)}
                      className="block w-full rounded-xl border border-slate-200 bg-slate-50/70 p-3 text-left text-xs text-slate-700 hover:border-slate-900 hover:bg-white transition"
                    >
                      {sp}
                    </button>
                  ))}
                </div>
              </div>
            ) : (
              messages.map((msg) => {
                if (msg.role === "user") {
                  return (
                    <div key={msg.id} className="flex justify-end">
                      <div className="max-w-[85%] rounded-2xl rounded-tr-sm bg-slate-900 px-4 py-2.5 text-xs sm:text-sm text-white leading-relaxed whitespace-pre-wrap">
                        {msg.content}
                      </div>
                    </div>
                  );
                }

                const specSteps = (msg.steps || []).filter((s) => s.kind === "specialist_status");
                const toolSteps = (msg.steps || []).filter((s) => s.kind === "tool_call");
                const latestStatus = [...(msg.steps || [])]
                  .reverse()
                  .find((s) => s.kind === "status");
                const hasThinkingOrTools = Boolean(msg.thinking || toolSteps.length > 0);
                const isOpen = Boolean(expandedThinking[msg.id]);

                return (
                  <div key={msg.id} className="space-y-2">
                    <div className="rounded-2xl rounded-tl-sm border border-slate-200 bg-slate-50/60 p-4 space-y-3">
                      {/* Parallel Specialist Capsules */}
                      {specSteps.length > 0 && (
                        <div className="flex flex-wrap gap-1.5">
                          {specSteps.map((st, i) => {
                            const info = (st.content || {}) as {
                              label?: string;
                              status?: string;
                              reason?: string;
                            };
                            const running = info.status === "running";
                            const degraded = info.status === "degraded";
                            return (
                              <span
                                key={`${st.name}-${i}`}
                                title={info.reason || ""}
                                className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11px] font-medium ${
                                  running
                                    ? "border-blue-200 bg-blue-50 text-blue-800"
                                    : degraded
                                    ? "border-amber-300 bg-amber-50 text-amber-900"
                                    : "border-slate-200 bg-white text-slate-700"
                                }`}
                              >
                                {running && <Loader2 className="h-3 w-3 animate-spin text-blue-600" />}
                                <span>{info.label || st.name}</span>
                                {st.duration_ms != null && (
                                  <span className="font-mono text-[10px] text-slate-400">
                                    {(st.duration_ms / 1000).toFixed(2)}s
                                  </span>
                                )}
                              </span>
                            );
                          })}
                        </div>
                      )}

                      {/* Collapsible Thinking & Tool Trace (strictly separated from final Markdown!) */}
                      {hasThinkingOrTools && (
                        <div className="rounded-xl border border-slate-200/80 bg-white/90 text-xs">
                          <button
                            onClick={() =>
                              setExpandedThinking((prev) => ({ ...prev, [msg.id]: !isOpen }))
                            }
                            className="flex w-full items-center justify-between px-3 py-1.5 text-[11px] font-medium text-slate-500 hover:text-slate-800"
                          >
                            <span className="inline-flex items-center gap-1.5">
                              <Wrench className="h-3 w-3" />
                              专家工具轨迹与内部推理 ({toolSteps.length} 次工具调用)
                            </span>
                            {isOpen ? (
                              <ChevronDown className="h-3.5 w-3.5" />
                            ) : (
                              <ChevronRight className="h-3.5 w-3.5" />
                            )}
                          </button>
                          {isOpen && (
                            <div className="border-t border-slate-100 px-3 py-2 space-y-1.5 text-[11px] text-slate-600 max-h-48 overflow-y-auto">
                              {toolSteps.map((ts, idx) => (
                                <div key={idx} className="font-mono text-[11px] text-slate-700 truncate">
                                  🔧 {ts.name}({JSON.stringify(ts.content)})
                                </div>
                              ))}
                              {msg.thinking && (
                                <pre className="whitespace-pre-wrap font-sans text-[11px] text-slate-500 border-t border-slate-100 pt-1.5">
                                  {msg.thinking}
                                </pre>
                              )}
                            </div>
                          )}
                        </div>
                      )}

                      {/* Live status spinner before first token */}
                      {!msg.content && latestStatus && (
                        <div className="flex items-center gap-2 text-xs text-slate-500">
                          <Loader2 className="h-3.5 w-3.5 animate-spin text-amber-600" />
                          <span>{String(latestStatus.content || "正在推理…")}</span>
                        </div>
                      )}

                      {/* Final Markdown Answer (with clickable inline [1] citation pills!) */}
                      {msg.content && (
                        <div className="prose prose-slate prose-sm max-w-none text-xs sm:text-sm leading-relaxed">
                          <RichCitationMarkdown
                            content={msg.content}
                            maxCitations={msg.citations?.length || 0}
                            onSelectCitation={(idx) =>
                              setDrawerState({ citations: msg.citations || [], idx })
                            }
                          />
                        </div>
                      )}

                      {/* Citations Bar + Grounding Verdict + TTFT Metrics */}
                      {(Boolean(msg.citations?.length) || msg.grounding_status || msg.trace) && (
                        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-200/70 pt-2.5">
                          <div className="flex flex-wrap items-center gap-1.5">
                            {renderGroundingBadge(msg.grounding_status, msg.grounding_note)}
                            {msg.citations?.map((c, idx) => (
                              <button
                                key={c.chunk_id || idx}
                                onClick={() =>
                                  setDrawerState({ citations: msg.citations || [], idx })
                                }
                                className="inline-flex items-center gap-1 rounded-md border border-blue-200 bg-blue-50 px-2 py-0.5 text-[11px] font-medium text-blue-800 hover:bg-blue-100"
                              >
                                [{idx + 1}] {c.university || c.title.slice(0, 16)}
                              </button>
                            ))}
                          </div>

                          {msg.trace && (
                            <span className="font-mono text-[10px] text-slate-400">
                              {msg.trace.ttft_ms != null
                                ? `TTFT ${(msg.trace.ttft_ms / 1000).toFixed(2)}s · `
                                : ""}
                              总耗时 {(msg.trace.latency_ms / 1000).toFixed(2)}s ·{" "}
                              {msg.trace.total_tokens} tok
                            </span>
                          )}
                        </div>
                      )}
                    </div>
                  </div>
                );
              })
            )}
            <div ref={bottomRef} />
          </div>

          {/* Input Composer */}
          <div className="border-t border-slate-200 p-3">
            <div className="flex items-end gap-2">
              <textarea
                rows={2}
                value={input}
                onChange={(e) => setInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !e.shiftKey) {
                    e.preventDefault();
                    sendMessage();
                  }
                }}
                placeholder="输入选校、先修课 ECTS、APS/VPD、时间线或直接粘贴德国高校官网 URL（Enter 发送，Shift+Enter 换行）…"
                className="flex-1 resize-none rounded-xl border border-slate-300 px-3.5 py-2 text-xs sm:text-sm focus:border-slate-900 focus:outline-none"
              />
              {streaming ? (
                <button
                  onClick={handleStop}
                  className="inline-flex h-10 shrink-0 items-center gap-1.5 rounded-xl bg-rose-600 px-4 text-xs font-semibold text-white hover:bg-rose-700"
                >
                  <Square className="h-3.5 w-3.5 fill-current" />
                  停止
                </button>
              ) : (
                <button
                  onClick={() => sendMessage()}
                  disabled={!input.trim()}
                  className="inline-flex h-10 shrink-0 items-center gap-1.5 rounded-xl bg-slate-900 px-4 text-xs font-semibold text-amber-400 hover:bg-slate-800 disabled:opacity-40"
                >
                  <Send className="h-3.5 w-3.5" />
                  发送
                </button>
              )}
            </div>
          </div>
        </section>

        {/* RIGHT COLUMN: Live ApplicantProfile + ApplicationBoard Shortlist */}
        <aside className="lg:col-span-3 space-y-4 max-h-[82vh] overflow-y-auto">
          {/* Applicant Profile Card */}
          <div className="rounded-2xl border border-slate-200 bg-white p-4 shadow-2xs space-y-2.5">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-1.5 text-xs font-bold text-slate-900">
                <UserCheck className="h-4 w-4 text-emerald-600" />
                长期申请画像
              </div>
              <button
                onClick={onOpenSettings}
                className="text-[11px] font-medium text-blue-600 hover:underline"
              >
                编辑
              </button>
            </div>
            {Object.keys(profile || {}).length === 0 ? (
              <p className="text-xs text-slate-400">
                对话中提及你的专业、均分、雅思或合办背景时将自动结构化提取并同步。
              </p>
            ) : (
              <div className="space-y-1 text-xs text-slate-700">
                {profile.major && (
                  <div>
                    <span className="text-slate-400">专业：</span>
                    {String(profile.major)}
                  </div>
                )}
                {profile.gpa_score && (
                  <div>
                    <span className="text-slate-400">均分：</span>
                    {String(profile.gpa_score)}
                  </div>
                )}
                {profile.language_score && (
                  <div>
                    <span className="text-slate-400">语言：</span>
                    {String(profile.language_score)}
                  </div>
                )}
                {profile.aps_status && (
                  <div>
                    <span className="text-slate-400">APS：</span>
                    {String(profile.aps_status)}
                  </div>
                )}
                {profile.target_intake && (
                  <div>
                    <span className="text-slate-400">入学季：</span>
                    {String(profile.target_intake)}
                  </div>
                )}
                {profile.core_courses_ects && (
                  <div className="line-clamp-2">
                    <span className="text-slate-400">先修课：</span>
                    {String(profile.core_courses_ects)}
                  </div>
                )}
              </div>
            )}
          </div>

          {/* ApplicationBoard Shortlist */}
          <div className="rounded-2xl border border-slate-200 bg-white p-4 shadow-2xs space-y-3">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-1.5 text-xs font-bold text-slate-900">
                <Bookmark className="h-4 w-4 text-amber-500" />
                选校看板 ({board.length})
              </div>
              <span className="text-[10px] text-slate-400">与 Agent 双向同步</span>
            </div>

            {board.length === 0 ? (
              <p className="text-xs text-slate-400">
                在「项目库」点备选，或直接让顾问“把 KIT CS 加入我的主申候选清单”即可同步至此。
              </p>
            ) : (
              <div className="space-y-2">
                {board.map((item) => {
                  const tStyle = TIER_STYLES[item.tier || "undecided"] || TIER_STYLES.undecided;
                  const title =
                    item.label ||
                    (item.university && item.name
                      ? `${item.university} - ${item.name}`
                      : item.program_id);
                  return (
                    <div
                      key={item.program_id}
                      className="rounded-xl border border-slate-200 bg-slate-50/70 p-2.5 text-xs space-y-1.5"
                    >
                      <div className="flex items-start justify-between gap-1.5">
                        <span className="font-semibold text-slate-900 line-clamp-2">{title}</span>
                        <button
                          onClick={() =>
                            onMutateShortlist({ action: "remove", program_id: item.program_id })
                          }
                          className="text-slate-400 hover:text-rose-600 shrink-0"
                          title="移出选校看板"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      </div>

                      <div className="flex items-center justify-between gap-1">
                        <select
                          value={item.tier || "undecided"}
                          onChange={(e) =>
                            onMutateShortlist({
                              action: "update",
                              program_id: item.program_id,
                              tier: e.target.value as ShortlistBoardItem["tier"],
                            })
                          }
                          className={`rounded border px-1.5 py-0.5 text-[10px] font-semibold ${tStyle.cls}`}
                        >
                          <option value="reach">冲刺 Reach</option>
                          <option value="match">主申 Match</option>
                          <option value="safe">保底 Safe</option>
                          <option value="undecided">待定档</option>
                        </select>

                        <div className="flex items-center gap-1.5">
                          {item.url && (
                            <a
                              href={item.url}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="text-slate-400 hover:text-slate-700"
                            >
                              <ExternalLink className="h-3 w-3" />
                            </a>
                          )}
                          {onOpenProgramDrawer && (
                            <button
                              onClick={() => onOpenProgramDrawer(item)}
                              className="rounded bg-slate-900 px-1.5 py-0.5 text-[10px] font-semibold text-amber-300 hover:bg-slate-800"
                            >
                              材料清单
                            </button>
                          )}
                          <button
                            onClick={() =>
                              sendMessage(
                                `请针对我的候选项目「${title}」(id=${item.program_id}) 核查先修课 ECTS 要求并生成申请材料公证清单。`
                              )
                            }
                            className="text-[11px] font-medium text-blue-700 hover:underline"
                          >
                            AI 核查
                          </button>
                        </div>
                      </div>
                      {item.notes && (
                        <p className="text-[11px] text-slate-500 line-clamp-2">{item.notes}</p>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        </aside>
      </div>

      <CitationDrawer
        citations={drawerState.citations}
        activeIdx={drawerState.idx}
        onClose={() => setDrawerState({ citations: [], idx: null })}
        onSelectIdx={(idx) => setDrawerState((prev) => ({ ...prev, idx }))}
      />
    </div>
  );
}
