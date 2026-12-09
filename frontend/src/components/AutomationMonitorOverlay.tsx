import { useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  CreditCard,
  ExternalLink,
  FileCheck2,
  Image as ImageIcon,
  KeyRound,
  Loader2,
  Maximize2,
  Minimize2,
  Play,
  ShieldAlert,
  ShieldCheck,
  Square,
  UserCheck,
  X,
} from "lucide-react";
import {
  cancelAutomationRunApi,
  confirmHumanSubmittedApi,
  fetchAutomationPreflightApi,
  fetchAutomationRunDetailApi,
  getAutomationScreenshotUrl,
  resumeAutomationRunApi,
  streamAutomationRunEvents,
} from "../lib/api";
import type {
  AutomationRunItem,
  BYOKConfig,
  CredentialPromptContext,
  DetectedPortalInfo,
  ShortlistBoardItem,
} from "../lib/types";

interface Props {
  runId: string | null;
  config: BYOKConfig;
  onClose: () => void;
  onOpenCredentialPrompt: (ctx: CredentialPromptContext) => void;
  onOpenProfileSettings?: () => void;
  onBoardUpdate: (board: ShortlistBoardItem[]) => void;
  onRunMutated?: () => void;
}

export function AutomationMonitorOverlay({
  runId,
  config,
  onClose,
  onOpenCredentialPrompt,
  onOpenProfileSettings,
  onBoardUpdate,
  onRunMutated,
}: Props) {
  const [run, setRun] = useState<AutomationRunItem | null>(null);
  const [portalMeta, setPortalMeta] = useState<DetectedPortalInfo | null>(null);
  const [stepLogs, setStepLogs] = useState<{ ts: string; step: string; msg: string }[]>([]);
  const [minimized, setMinimized] = useState(false);
  const [busyAction, setBusyAction] = useState(false);
  const [err, setErr] = useState("");
  const promptedCredRef = useRef<string>("");

  useEffect(() => {
    if (!runId) {
      setRun(null);
      setStepLogs([]);
      setErr("");
      return;
    }

    setMinimized(false);
    setErr("");
    setStepLogs([]);

    const ac = new AbortController();

    fetchAutomationRunDetailApi(runId)
      .then((initial) => {
        setRun(initial);
        fetchAutomationPreflightApi(initial.program_id)
          .then((pf) => setPortalMeta(pf.detected_portal))
          .catch(() => {});
      })
      .catch(() => {});

    streamAutomationRunEvents(
      runId,
      {
        onRunStatus: (updated) => {
          setRun(updated);
          onRunMutated?.();
        },
        onStepProgress: (step, message) => {
          const ts = new Date().toTimeString().slice(0, 8);
          setStepLogs((prev) => [...prev.slice(-30), { ts, step, msg: message }]);
        },
        onInterrupt: (reason, content) => {
          const dp = (content.detected_portal as DetectedPortalInfo | undefined) || null;
          if (dp) {
            setPortalMeta(dp);
          }
          if (reason === "need_credential" && promptedCredRef.current !== runId) {
            promptedCredRef.current = runId;
            onOpenCredentialPrompt({
              portal_type: dp?.portal_type || "university_portal",
              portal_key: dp?.portal_key || `portal:${String(content.program_id || "custom")}`,
              display_name: dp?.display_name || "申请门户登录凭证",
              portal_url: dp?.portal_url || "",
              resume_run_id: runId,
              auto_launch_resumed: true,
              program_title: String(content.program_id || ""),
            });
          }
        },
        onError: (message) => setErr(message),
      },
      ac.signal
    ).catch((ex) => {
      if (!ac.signal.aborted) {
        setErr(ex instanceof Error ? ex.message : "实时状态连接断开");
      }
    });

    return () => {
      ac.abort();
    };
  }, [runId]);

  if (!runId || !run) return null;

  const handleResume = async () => {
    setBusyAction(true);
    setErr("");
    try {
      const res = await resumeAutomationRunApi(run.run_id, { config });
      setRun(res.run);
      onRunMutated?.();
    } catch (ex) {
      setErr(ex instanceof Error ? ex.message : "恢复执行失败");
    } finally {
      setBusyAction(false);
    }
  };

  const handleCancel = async () => {
    setBusyAction(true);
    setErr("");
    try {
      const res = await cancelAutomationRunApi(run.run_id);
      setRun(res.run);
      onRunMutated?.();
    } catch (ex) {
      setErr(ex instanceof Error ? ex.message : "取消失败");
    } finally {
      setBusyAction(false);
    }
  };

  const handleConfirmHumanSubmitted = async () => {
    setBusyAction(true);
    setErr("");
    try {
      const res = await confirmHumanSubmittedApi(
        run.run_id,
        "本人已核对《提交前核对报告》与浏览器页面，亲自点击提交完毕。"
      );
      setRun(res.run);
      onBoardUpdate(res.board);
      onRunMutated?.();
    } catch (ex) {
      setErr(ex instanceof Error ? ex.message : "确认提交失败");
    } finally {
      setBusyAction(false);
    }
  };

  const isRunning = run.status === "running" || run.status === "queued";
  const isReadyReview = run.status === "ready_for_user_submit";
  const report = run.review_report || {};
  const filledEntries = Object.entries(
    (report.filled_fields && Object.keys(report.filled_fields).length > 0
      ? report.filled_fields
      : run.filled_fields) || {}
  );
  const uploadedFiles =
    (report.uploaded_files && report.uploaded_files.length > 0
      ? report.uploaded_files
      : run.uploaded_files) || [];
  const reportWarnings = report.warnings || [];

  // Minimized Floating Pill
  if (minimized) {
    return (
      <div className="fixed bottom-5 right-5 z-50 flex items-center gap-3 rounded-2xl border border-slate-800 bg-slate-900 px-4 py-3 text-xs text-white shadow-2xl">
        {isRunning ? (
          <Loader2 className="h-4 w-4 animate-spin text-amber-400" />
        ) : isReadyReview ? (
          <ShieldCheck className="h-4 w-4 text-emerald-400" />
        ) : (
          <AlertTriangle className="h-4 w-4 text-amber-400" />
        )}
        <div className="max-w-[260px]">
          <div className="font-bold text-amber-300">
            自动网申监控 · {run.program_id} ({run.status})
          </div>
          <div className="truncate text-[11px] text-slate-300">{run.current_step}</div>
        </div>
        <button
          onClick={() => setMinimized(false)}
          className="rounded-lg bg-slate-800 p-1.5 text-slate-200 hover:bg-slate-700"
          title="展开监控与核对报告"
        >
          <Maximize2 className="h-3.5 w-3.5" />
        </button>
      </div>
    );
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/55 p-4 backdrop-blur-[2px]">
      <div className="flex max-h-[88vh] w-full max-w-3xl flex-col overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-2xl">
        {/* Header */}
        <div className="flex items-center justify-between border-b border-slate-800 bg-slate-900 px-5 py-3.5 text-white">
          <div className="flex items-center gap-2.5">
            {isRunning ? (
              <Loader2 className="h-4 w-4 animate-spin text-amber-400" />
            ) : (
              <ShieldCheck className="h-4 w-4 text-amber-400" />
            )}
            <div>
              <div className="flex items-center gap-2 text-xs font-bold">
                <span>本地浏览器自动化实时监控</span>
                <span className="rounded bg-amber-400/20 px-1.5 py-0.5 font-mono text-[10px] text-amber-300">
                  {run.adapter_id} · {run.run_id}
                </span>
                <span className="rounded-full bg-white/15 px-2 py-0.5 text-[10px]">
                  {run.status}
                  {run.suspend_reason ? ` (${run.suspend_reason})` : ""}
                </span>
              </div>
              <div className="text-[11px] text-slate-300">
                目标项目：{run.program_id}
              </div>
            </div>
          </div>

          <div className="flex items-center gap-1.5">
            <button
              onClick={() => setMinimized(true)}
              title="最小化浮层"
              className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-800 hover:text-white"
            >
              <Minimize2 className="h-4 w-4" />
            </button>
            <button
              onClick={onClose}
              title="关闭监控窗口（后台状态保留）"
              className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-800 hover:text-white"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>

        {/* Scrollable Body */}
        <div className="flex-1 overflow-y-auto p-5 space-y-4 text-xs">
          {/* Current Step Status Bar */}
          <div className="rounded-xl border border-slate-200 bg-slate-50 p-3.5 flex items-start justify-between gap-3">
            <div className="space-y-1">
              <div className="text-[11px] font-semibold text-slate-500">当前执行阶段</div>
              <div className="font-bold text-slate-900 leading-relaxed">{run.current_step}</div>
            </div>
            {(isRunning || run.status === "paused" || run.status === "failed") && (
              <button
                onClick={handleCancel}
                disabled={busyAction}
                className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-rose-200 bg-rose-50 px-2.5 py-1.5 text-[11px] font-semibold text-rose-700 hover:bg-rose-100"
              >
                <Square className="h-3 w-3 fill-current" />
                {run.status === "failed" ? "关闭保留窗口 / 释放锁" : "终止运行"}
              </button>
            )}
          </div>

          {run.adapter_id === "generic_llm" && (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-200 bg-amber-50/80 px-3.5 py-2 text-[11px] text-amber-950">
              <span className="font-semibold">
                🤖 通用 LLM 浏览器 Agent 兜底模式（明文密码已剥离 · 最终提交闸门已锁定）
              </span>
              {report.agent_metrics && (
                <span className="rounded bg-amber-200/70 px-2 py-0.5 font-mono text-[10px] font-bold">
                  步数 {report.agent_metrics.steps_used ?? 0}/{report.agent_metrics.max_steps ?? 18} · Tokens{" "}
                  {report.agent_metrics.total_tokens ?? 0}/{report.agent_metrics.max_tokens ?? 24000}
                </span>
              )}
            </div>
          )}

          {err && (
            <div className="rounded-xl border border-rose-200 bg-rose-50 p-3 font-medium text-rose-700">
              {err}
            </div>
          )}

          {/* Handoff Card 1: Need Credential */}
          {run.status === "paused" && run.suspend_reason === "need_credential" && (
            <div className="rounded-2xl border border-amber-300 bg-amber-50 p-4 space-y-2.5 text-amber-950">
              <div className="flex items-center gap-2 font-bold">
                <KeyRound className="h-4 w-4 text-amber-700" />
                <span>需要录入本地加密门户凭证 (need_credential)</span>
              </div>
              <p className="text-[11px] leading-relaxed">
                当前缺少 <code>{run.adapter_id}</code> 登录账密。点击下方按钮通过安全凭证卡片录入后将加密保存在本机并自动从断点续跑。
              </p>
              <button
                onClick={() =>
                  onOpenCredentialPrompt({
                    portal_type:
                      portalMeta?.portal_type ||
                      (run.adapter_id === "uni-assist"
                        ? "uni-assist"
                        : run.adapter_id === "hisinone"
                        ? "hisinone"
                        : "university_portal"),
                    portal_key:
                      portalMeta?.portal_key ||
                      (run.adapter_id === "uni-assist" ? "uni-assist" : `${run.adapter_id}:${run.program_id}`),
                    display_name: portalMeta?.display_name || `${run.program_id} 网申门户`,
                    portal_url: portalMeta?.portal_url || "",
                    resume_run_id: run.run_id,
                    auto_launch_resumed: true,
                    program_title: run.program_id,
                  })
                }
                className="inline-flex items-center gap-1.5 rounded-xl bg-slate-900 px-3.5 py-2 font-semibold text-amber-400 hover:bg-slate-800"
              >
                <KeyRound className="h-3.5 w-3.5" />
                打开安全凭证录入卡片
              </button>
            </div>
          )}

          {/* Handoff Card 1b: Need Real Legal Name for HISinOne First-Time Self-Registration */}
          {run.status === "paused" && run.suspend_reason === "need_profile_name" && (
            <div className="rounded-2xl border border-amber-300 bg-amber-50 p-4 space-y-3 text-amber-950">
              <div className="flex items-center gap-2 font-bold">
                <UserCheck className="h-4 w-4 text-amber-700" />
                <span>HISinOne 首次自助注册需补齐真实护照拼音姓名 (need_profile_name)</span>
              </div>
              <p className="text-[11px] leading-relaxed">
                德国高校 <code>HISinOne</code> 自助注册会将姓名（Vorname / Nachname）永久锁定在申请人账号中，系统严禁用邮箱前缀占位注册。请先在个人档案中填入与护照一致的拼音名和姓，保存后点击继续注册。
              </p>
              <div className="flex flex-wrap items-center gap-2.5">
                {onOpenProfileSettings && (
                  <button
                    onClick={onOpenProfileSettings}
                    className="inline-flex items-center gap-1.5 rounded-xl border border-slate-900 bg-white px-3.5 py-2 font-semibold text-slate-900 hover:bg-slate-100"
                  >
                    <UserCheck className="h-3.5 w-3.5" />
                    打开个人档案补齐护照拼音名/姓
                  </button>
                )}
                <button
                  onClick={handleResume}
                  disabled={busyAction}
                  className="inline-flex items-center gap-1.5 rounded-xl bg-slate-900 px-4 py-2 font-semibold text-amber-400 hover:bg-slate-800 disabled:opacity-50"
                >
                  <Play className="h-3.5 w-3.5" />
                  {busyAction ? "正在恢复注册…" : "我已补齐保存，继续执行注册"}
                </button>
              </div>
            </div>
          )}

          {/* Handoff Card 2: Need CAPTCHA / 2FA Human Takeover */}
          {run.status === "paused" && run.suspend_reason === "need_captcha" && (
            <div className="rounded-2xl border border-amber-300 bg-amber-50 p-4 space-y-3 text-amber-950">
              <div className="flex items-center gap-2 font-bold">
                <ShieldAlert className="h-4 w-4 text-amber-700" />
                <span>请接管浏览器完成人机验证 / 双因素认证 (need_captcha)</span>
              </div>
              <p className="text-[11px] leading-relaxed">
                系统严格遵守不破解、不绕过验证码的安全规范，已暂停自动化并保留当前打开的本地浏览器窗口。请直接在浏览器窗口完成验证后，点击下方按钮从当前断点无缝续跑。
              </p>
              <div className="flex items-center gap-2.5">
                <button
                  onClick={handleResume}
                  disabled={busyAction}
                  className="inline-flex items-center gap-1.5 rounded-xl bg-slate-900 px-4 py-2 font-semibold text-amber-400 hover:bg-slate-800 disabled:opacity-50"
                >
                  <Play className="h-3.5 w-3.5" />
                  {busyAction ? "正在恢复执行…" : "我已在浏览器完成验证，继续执行"}
                </button>
              </div>
            </div>
          )}

          {/* Handoff Card 3: Need Payment Human Takeover */}
          {run.status === "paused" && run.suspend_reason === "need_payment" && (
            <div className="rounded-2xl border border-indigo-200 bg-indigo-50/90 p-4 space-y-3 text-indigo-950">
              <div className="flex items-center gap-2 font-bold">
                <CreditCard className="h-4 w-4 text-indigo-700" />
                <span>请接管浏览器处理 uni-assist 申请费结算 (need_payment)</span>
              </div>
              <p className="text-[11px] leading-relaxed">
                系统严禁自动触发任何银行卡/支付扣款动作。请在已打开的本地浏览器窗口自行完成申请费支付或余额抵扣确认，完成后点击下方按钮生成最终《提交前核对报告》。
              </p>
              <div className="flex items-center gap-2.5">
                <button
                  onClick={handleResume}
                  disabled={busyAction}
                  className="inline-flex items-center gap-1.5 rounded-xl bg-slate-900 px-4 py-2 font-semibold text-amber-400 hover:bg-slate-800 disabled:opacity-50"
                >
                  <Play className="h-3.5 w-3.5" />
                  {busyAction ? "正在恢复执行…" : "费用步骤已处理完毕，继续生成核对报告"}
                </button>
              </div>
            </div>
          )}

          {/* Terminal Safety Gate: Pre-Submit Verification Report */}
          {(isReadyReview || run.status === "user_submitted") && (
            <div className="rounded-2xl border-2 border-emerald-500/70 bg-emerald-50/40 p-4 space-y-4">
              <div className="flex items-start justify-between gap-3">
                <div className="flex items-start gap-2.5">
                  <ShieldCheck className="h-5 w-5 shrink-0 text-emerald-700 mt-0.5" />
                  <div>
                    <h3 className="text-sm font-bold text-slate-900">
                      《提交前核对报告》（强制安全中断：ready_for_user_submit）
                    </h3>
                    <p className="mt-0.5 text-[11px] leading-relaxed text-slate-600">
                      {report.safety_notice ||
                        "自动化已在最终提交按钮前强制停止，绝对不会代点最终提交。请逐项核实以下已填内容、已上传附件及页面快照，确认无误后在打开的浏览器窗口亲自点击提交。"}
                    </p>
                  </div>
                </div>
              </div>

              {reportWarnings.length > 0 && (
                <div className="rounded-xl border border-amber-300 bg-amber-50 p-3 space-y-1 text-amber-950">
                  <div className="font-bold">⚠️ 提交前请重点核实以下提示项：</div>
                  <ul className="list-disc pl-4 space-y-0.5 text-[11px]">
                    {reportWarnings.map((w, idx) => (
                      <li key={idx}>{w}</li>
                    ))}
                  </ul>
                </div>
              )}

              {/* 1. Filled Form Fields Table */}
              <div className="space-y-1.5">
                <div className="font-bold text-slate-900">
                  一、已自动填写的表单字段 ({filledEntries.length} 项)
                </div>
                {filledEntries.length === 0 ? (
                  <p className="text-slate-400">无字段记录</p>
                ) : (
                  <div className="overflow-hidden rounded-xl border border-slate-200 bg-white">
                    <table className="w-full text-left text-xs">
                      <thead className="bg-slate-50 text-[11px] text-slate-500">
                        <tr>
                          <th className="px-3 py-2 font-semibold">表单字段</th>
                          <th className="px-3 py-2 font-semibold">已填入内容</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-slate-100">
                        {filledEntries.map(([k, v]) => (
                          <tr key={k}>
                            <td className="px-3 py-2 font-medium text-slate-700">{k}</td>
                            <td className="px-3 py-2 font-mono text-slate-900">{String(v)}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>

              {/* 2. Uploaded PDF Files List */}
              <div className="space-y-1.5">
                <div className="font-bold text-slate-900">
                  二、已自动上传的本地 PDF 附件 ({uploadedFiles.length} 份)
                </div>
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                  {uploadedFiles.map((f, idx) => (
                    <div
                      key={`${f.doc_id}-${idx}`}
                      className="flex items-center gap-2 rounded-xl border border-slate-200 bg-white px-3 py-2"
                    >
                      <FileCheck2 className="h-4 w-4 shrink-0 text-emerald-600" />
                      <div className="min-w-0 flex-1">
                        <div className="truncate font-semibold text-slate-900">{f.filename}</div>
                        <div className="font-mono text-[10px] text-slate-400">
                          槽位: {f.req_key}
                          {f.sha256 ? ` · SHA:${f.sha256.slice(0, 8)}` : ""}
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
              </div>

              {/* 3. Full-Page Snapshot Preview */}
              {run.screenshot_path && (
                <div className="space-y-1.5">
                  <div className="flex items-center justify-between">
                    <span className="inline-flex items-center gap-1.5 font-bold text-slate-900">
                      <ImageIcon className="h-4 w-4 text-blue-600" />
                      三、提交前门户表单快照
                    </span>
                    <a
                      href={getAutomationScreenshotUrl(run.run_id, run.updated_at)}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex items-center gap-1 text-[11px] font-semibold text-blue-700 hover:underline"
                    >
                      <ExternalLink className="h-3 w-3" />
                      新标签页查看高清原图
                    </a>
                  </div>
                  <div className="max-h-64 overflow-y-auto rounded-xl border border-slate-200 bg-slate-100 p-2">
                    <img
                      src={getAutomationScreenshotUrl(run.run_id, run.updated_at)}
                      alt="Pre-submit review snapshot"
                      className="w-full rounded-lg border border-slate-200 bg-white"
                    />
                  </div>
                </div>
              )}

              {/* Human Final Confirmation Action */}
              {isReadyReview ? (
                <div className="flex flex-wrap items-center justify-between gap-2.5 border-t border-emerald-200 pt-3">
                  <button
                    onClick={handleCancel}
                    disabled={busyAction}
                    className="rounded-xl border border-slate-300 bg-white px-3.5 py-2 font-medium text-slate-700 hover:bg-slate-100"
                  >
                    放弃本次提交并关闭浏览器会话
                  </button>
                  <button
                    onClick={handleConfirmHumanSubmitted}
                    disabled={busyAction}
                    className="inline-flex items-center gap-1.5 rounded-xl bg-emerald-600 px-4 py-2.5 font-bold text-white shadow-xs hover:bg-emerald-700 disabled:opacity-50"
                  >
                    <CheckCircle2 className="h-4 w-4" />
                    我已在浏览器核实无误并亲自点击最终提交 → 标记为「已提交」
                  </button>
                </div>
              ) : (
                <div className="rounded-xl bg-emerald-100/80 px-3.5 py-2.5 font-bold text-emerald-900">
                  ✓ 你已确认手动完成最终提交，该项目看板已同步至「已提交」阶段并记入状态时间线。
                </div>
              )}
            </div>
          )}

          {/* Step Execution Log Stream */}
          {stepLogs.length > 0 && (
            <div className="space-y-1.5">
              <div className="text-[11px] font-semibold text-slate-500">实时执行步骤轨迹</div>
              <div className="max-h-36 overflow-y-auto rounded-xl bg-slate-950 p-3 font-mono text-[11px] text-slate-300 space-y-1">
                {stepLogs.map((l, i) => (
                  <div key={i} className="flex gap-2">
                    <span className="text-slate-500">[{l.ts}]</span>
                    <span className="text-amber-300">{l.step}:</span>
                    <span className="text-slate-200">{l.msg}</span>
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
