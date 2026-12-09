import { useEffect, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Clock,
  ExternalLink,
  FileCheck2,
  FileText,
  KeyRound,
  Play,
  Plus,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  Upload,
  X,
} from "lucide-react";
import {
  addCustomChecklistItemApi,
  bindChecklistItemApi,
  confirmHumanSubmittedApi,
  createAutomationRunApi,
  createStatusEventApi,
  fetchAutomationPreflightApi,
  fetchAutomationRunsApi,
  fetchProgramChecklistApi,
  fetchStatusEventsApi,
  generateProgramChecklistApi,
  getDocumentPreviewUrl,
  triggerManualStatusPollApi,
  uploadDocumentApi,
} from "../lib/api";
import type {
  ApplicationStage,
  AutomationPreflightResponse,
  AutomationRunItem,
  BYOKConfig,
  ChecklistItem,
  CredentialPromptContext,
  DocumentItem,
  ProgramChecklistResponse,
  ShortlistBoardItem,
  StatusEventItem,
  UserProfile,
} from "../lib/types";

export const STAGE_META: Record<
  ApplicationStage,
  { label: string; badgeCls: string }
> = {
  interested: {
    label: "待准备 (已收藏)",
    badgeCls: "bg-slate-100 text-slate-700 border-slate-200",
  },
  preparing: {
    label: "待准备",
    badgeCls: "bg-slate-100 text-slate-700 border-slate-200",
  },
  docs_ready: {
    label: "材料齐备",
    badgeCls: "bg-blue-50 text-blue-800 border-blue-200",
  },
  ready_for_submit: {
    label: "待提交核对",
    badgeCls: "bg-amber-50 text-amber-900 border-amber-300",
  },
  submitted: {
    label: "已提交",
    badgeCls: "bg-indigo-50 text-indigo-800 border-indigo-200",
  },
  under_review: {
    label: "审核中",
    badgeCls: "bg-purple-50 text-purple-800 border-purple-200",
  },
  action_required: {
    label: "需补材 / 待处理",
    badgeCls: "bg-rose-50 text-rose-800 border-rose-300",
  },
  admitted: {
    label: "录取 🎉",
    badgeCls: "bg-emerald-50 text-emerald-800 border-emerald-300",
  },
  rejected: {
    label: "拒信",
    badgeCls: "bg-slate-200 text-slate-600 border-slate-300",
  },
};

export const PIPELINE_STAGE_OPTIONS: { id: ApplicationStage; label: string }[] = [
  { id: "preparing", label: "待准备" },
  { id: "docs_ready", label: "材料齐备" },
  { id: "ready_for_submit", label: "待提交核对" },
  { id: "submitted", label: "已提交" },
  { id: "under_review", label: "审核中" },
  { id: "action_required", label: "需补材 / 待处理" },
  { id: "admitted", label: "录取" },
  { id: "rejected", label: "拒信" },
];

export type DrawerTab = "match" | "checklist" | "automation" | "timeline";

const SOURCE_CHANNEL_LABELS: Record<StatusEventItem["source_channel"], { label: string; cls: string }> = {
  portal_poll: { label: "🌐 门户自动巡检", cls: "bg-indigo-50 text-indigo-800 border-indigo-200" },
  imap_email: { label: "📧 IMAP 邮件提炼", cls: "bg-blue-50 text-blue-800 border-blue-200" },
  automation_gate: { label: "🛡️ 安全闸门确认", cls: "bg-emerald-50 text-emerald-800 border-emerald-200" },
  manual: { label: "✍️ 手动记录", cls: "bg-slate-100 text-slate-700 border-slate-200" },
};

interface Props {
  item: ShortlistBoardItem | null;
  initialTab?: DrawerTab;
  profile: UserProfile;
  documents: DocumentItem[];
  onClose: () => void;
  onDocumentsChanged: () => void;
  onBoardUpdate: (next: ShortlistBoardItem[]) => void;
  onMutateShortlist: (payload: {
    action: "add" | "update" | "remove";
    program_id: string;
    tier?: ShortlistBoardItem["tier"];
    status?: ShortlistBoardItem["status"];
    notes?: string;
  }) => void;
  onOpenCredentialPrompt: (ctx: CredentialPromptContext) => void;
  onOpenProfileSettings?: (targetTab?: "api" | "profile") => void;
  onOpenRunMonitor: (runId: string) => void;
  onAskAdvisor: (prompt: string) => void;
  config?: BYOKConfig;
  hasReadyLlmKey?: boolean;
  credentialRefreshKey?: number;
}

export function ProgramPipelineDrawer({
  item,
  initialTab,
  profile,
  documents,
  onClose,
  onDocumentsChanged,
  onBoardUpdate,
  onMutateShortlist,
  onOpenCredentialPrompt,
  onOpenProfileSettings,
  onOpenRunMonitor,
  onAskAdvisor,
  config,
  hasReadyLlmKey = true,
  credentialRefreshKey = 0,
}: Props) {
  const [activeTab, setActiveTab] = useState<DrawerTab>("checklist");
  const [ackGenericFallback, setAckGenericFallback] = useState(false);
  const [pollingSingle, setPollingSingle] = useState(false);
  const [checklistData, setChecklistData] = useState<ProgramChecklistResponse | null>(null);
  const [preflight, setPreflight] = useState<AutomationPreflightResponse | null>(null);
  const [runs, setRuns] = useState<AutomationRunItem[]>([]);
  const [events, setEvents] = useState<StatusEventItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState("");
  const [toast, setToast] = useState("");

  // Custom checklist item state
  const [customTitle, setCustomTitle] = useState("");
  const [customReq, setCustomReq] = useState(true);

  // Manual status event state
  const [newStage, setNewStage] = useState<ApplicationStage>("submitted");
  const [newStageNote, setNewStageNote] = useState("");

  const programId = item?.program_id || "";
  const displayTitle =
    item?.label ||
    (item?.university && item?.name
      ? `${item.university} — ${item.name}`
      : programId);

  const reloadAll = async (pid: string) => {
    if (!pid) return;
    setLoading(true);
    setErr("");
    try {
      const [chk, pf, rList, eList] = await Promise.all([
        fetchProgramChecklistApi(pid),
        fetchAutomationPreflightApi(pid),
        fetchAutomationRunsApi(pid),
        fetchStatusEventsApi(pid),
      ]);
      setChecklistData(chk);
      setPreflight(pf);
      setRuns(rList);
      setEvents(eList);
    } catch (ex) {
      setErr(ex instanceof Error ? ex.message : "加载项目流水线详情失败");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (programId && initialTab) {
      setActiveTab(initialTab);
    }
  }, [programId, initialTab]);

  useEffect(() => {
    setAckGenericFallback(false);
    if (programId) {
      reloadAll(programId);
    }
  }, [programId, credentialRefreshKey, documents.length]);

  if (!item) return null;

  const flashToast = (msg: string) => {
    setToast(msg);
    window.setTimeout(() => setToast(""), 3200);
  };

  const handleBindChange = async (chkItem: ChecklistItem, value: string) => {
    setErr("");
    try {
      let updated: ProgramChecklistResponse;
      if (value === "__WAIVED__") {
        updated = await bindChecklistItemApi(programId, chkItem.item_id, {
          doc_id: null,
          waived: true,
        });
      } else if (value === "") {
        updated = await bindChecklistItemApi(programId, chkItem.item_id, {
          doc_id: null,
          waived: false,
        });
      } else {
        updated = await bindChecklistItemApi(programId, chkItem.item_id, {
          doc_id: value,
          waived: false,
        });
      }
      setChecklistData(updated);
      const pf = await fetchAutomationPreflightApi(programId);
      setPreflight(pf);
    } catch (ex) {
      setErr(ex instanceof Error ? ex.message : "更新材料绑定失败");
    }
  };

  const handleQuickItemUpload = async (chkItem: ChecklistItem, file: File) => {
    setErr("");
    try {
      const uploaded = await uploadDocumentApi({
        file,
        docType: chkItem.doc_type,
        label: `${chkItem.title.slice(0, 36)}`,
        versionTag: chkItem.scope === "program_specific" ? `专版-${programId.slice(0, 12)}` : "v1",
        targetProgramId: chkItem.scope === "program_specific" ? programId : "",
        autoBind: false,
      });
      const updated = await bindChecklistItemApi(programId, chkItem.item_id, {
        doc_id: uploaded.document.doc_id,
      });
      setChecklistData(updated);
      onDocumentsChanged();
      const pf = await fetchAutomationPreflightApi(programId);
      setPreflight(pf);
      flashToast(`已上传并绑定：${uploaded.document.original_filename}`);
    } catch (ex) {
      setErr(ex instanceof Error ? ex.message : "上传绑定失败");
    }
  };

  const handleAddCustomItem = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!customTitle.trim()) return;
    setErr("");
    try {
      const updated = await addCustomChecklistItemApi(programId, {
        title: customTitle.trim(),
        scope: "program_specific",
        required: customReq,
      });
      setChecklistData(updated);
      setCustomTitle("");
      const pf = await fetchAutomationPreflightApi(programId);
      setPreflight(pf);
    } catch (ex) {
      setErr(ex instanceof Error ? ex.message : "新增自定义材料项失败");
    }
  };

  const handleLaunchPreflightRun = async () => {
    setErr("");
    try {
      const res = await createAutomationRunApi({ program_id: programId, config });
      const [pf, rList] = await Promise.all([
        fetchAutomationPreflightApi(programId),
        fetchAutomationRunsApi(programId),
      ]);
      setPreflight(pf);
      setRuns(rList);

      if (res.run.suspend_reason === "need_credential" && res.required_credential_prompt) {
        onOpenCredentialPrompt({
          portal_type: res.required_credential_prompt.portal_type,
          portal_key: res.required_credential_prompt.portal_key,
          display_name: res.required_credential_prompt.display_name,
          portal_url: res.required_credential_prompt.portal_url,
          resume_run_id: res.run.run_id,
          auto_launch_resumed: true,
          program_title: displayTitle,
        });
      } else {
        onOpenRunMonitor(res.run.run_id);
      }
    } catch (ex) {
      setErr(ex instanceof Error ? ex.message : "启动自动网申未通过");
    }
  };

  const handleConfirmSubmitted = async (runId: string) => {
    setErr("");
    try {
      const res = await confirmHumanSubmittedApi(runId);
      onBoardUpdate(res.board);
      await reloadAll(programId);
      flashToast("已标记为本人手动提交，并写入状态时间线！");
    } catch (ex) {
      setErr(ex instanceof Error ? ex.message : "确认提交失败");
    }
  };

  const handleAddManualStatusEvent = async (e: React.FormEvent) => {
    e.preventDefault();
    setErr("");
    try {
      const res = await createStatusEventApi(programId, {
        stage: newStage,
        summary: newStageNote.trim() || `手动更新申请阶段为「${STAGE_META[newStage].label}」`,
        source_channel: "manual",
      });
      onBoardUpdate(res.board);
      setNewStageNote("");
      const eList = await fetchStatusEventsApi(programId);
      setEvents(eList);
      flashToast("状态变更已记录到时间线");
    } catch (ex) {
      setErr(ex instanceof Error ? ex.message : "记录状态失败");
    }
  };

  const commonItems = (checklistData?.items || []).filter((x) => x.scope === "common");
  const specificItems = (checklistData?.items || []).filter((x) => x.scope !== "common");
  const readiness = checklistData?.readiness;
  const stageInfo = STAGE_META[item.status] || STAGE_META.preparing;

  const renderChecklistSection = (title: string, subtitle: string, list: ChecklistItem[]) => (
    <div className="space-y-2.5">
      <div>
        <h4 className="text-xs font-bold text-slate-900">{title}</h4>
        <p className="text-[11px] text-slate-500">{subtitle}</p>
      </div>
      <div className="space-y-2.5">
        {list.map((it) => {
          const matchingDocs = documents.filter((d) => d.doc_type === it.doc_type);
          const otherDocs = documents.filter((d) => d.doc_type !== it.doc_type);
          const selectVal =
            it.verify_status === "waived" ? "__WAIVED__" : it.bound_doc_id || "";

          return (
            <div
              key={it.item_id}
              className={`rounded-xl border p-3.5 text-xs space-y-2 transition ${
                it.verify_status === "bound_valid"
                  ? "border-emerald-200 bg-emerald-50/35"
                  : it.verify_status === "oversize" || it.verify_status === "invalid_format"
                  ? "border-rose-300 bg-rose-50/50"
                  : it.verify_status === "waived"
                  ? "border-slate-200 bg-slate-50/70"
                  : "border-slate-200 bg-white"
              }`}
            >
              <div className="flex items-start justify-between gap-2">
                <div className="space-y-0.5">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] font-medium text-slate-600">
                      {it.category || (it.scope === "common" ? "通用材料" : "项目专属")}
                    </span>
                    <span
                      className={`rounded px-1.5 py-0.5 text-[10px] font-semibold ${
                        it.required
                          ? "bg-slate-900 text-amber-300"
                          : "bg-slate-100 text-slate-500"
                      }`}
                    >
                      {it.required ? "必备" : "可选/条件"}
                    </span>
                    <span className="text-[10px] text-slate-400">
                      PDF ≤ {it.max_size_mb} MB
                    </span>
                  </div>
                  <div className="font-bold text-slate-900 pt-0.5">{it.title}</div>
                  {it.requirement_note && (
                    <p className="text-[11px] leading-relaxed text-slate-500">
                      {it.requirement_note}
                    </p>
                  )}
                </div>

                {/* Verify Status Badge */}
                <span
                  className={`shrink-0 rounded-full px-2 py-0.5 text-[10px] font-semibold ${
                    it.verify_status === "bound_valid"
                      ? "bg-emerald-100 text-emerald-800"
                      : it.verify_status === "waived"
                      ? "bg-slate-200 text-slate-700"
                      : it.verify_status === "oversize" || it.verify_status === "invalid_format"
                      ? "bg-rose-100 text-rose-800"
                      : "bg-amber-100 text-amber-900"
                  }`}
                >
                  {it.verify_status === "bound_valid"
                    ? "✓ 已就绪"
                    : it.verify_status === "waived"
                    ? "已免交"
                    : it.verify_status === "oversize"
                    ? "体积超限"
                    : it.verify_status === "invalid_format"
                    ? "格式异常"
                    : "待绑定"}
                </span>
              </div>

              {it.verify_note && it.verify_status !== "bound_valid" && (
                <div className="text-[11px] font-medium text-rose-700">{it.verify_note}</div>
              )}

              {/* Document Version Binding & Quick Upload Controls */}
              <div className="flex flex-wrap items-center gap-2 pt-1">
                <select
                  value={selectVal}
                  onChange={(e) => handleBindChange(it, e.target.value)}
                  className="flex-1 min-w-[200px] rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs focus:border-slate-900 focus:outline-none"
                >
                  <option value="">— 选择本地材料库中的 PDF 版本 —</option>
                  {matchingDocs.length > 0 && (
                    <optgroup label="同类型推荐材料">
                      {matchingDocs.map((d) => (
                        <option key={d.doc_id} value={d.doc_id}>
                          [{d.version_tag}] {d.label} ({(d.size_bytes / 1024).toFixed(0)} KB)
                        </option>
                      ))}
                    </optgroup>
                  )}
                  {otherDocs.length > 0 && (
                    <optgroup label="材料库其他文件">
                      {otherDocs.map((d) => (
                        <option key={d.doc_id} value={d.doc_id}>
                          [{d.version_tag}] {d.label} ({(d.size_bytes / 1024).toFixed(0)} KB)
                        </option>
                      ))}
                    </optgroup>
                  )}
                  <option value="__WAIVED__">标记该项免交 / 本人背景豁免</option>
                </select>

                <label className="inline-flex cursor-pointer items-center gap-1 rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-[11px] font-medium text-slate-700 hover:bg-slate-50">
                  <Upload className="h-3.5 w-3.5" />
                  <span>直传绑定</span>
                  <input
                    type="file"
                    accept="application/pdf,.pdf"
                    className="hidden"
                    onChange={(e) => {
                      const f = e.target.files?.[0];
                      if (f) handleQuickItemUpload(it, f);
                      e.currentTarget.value = "";
                    }}
                  />
                </label>

                {it.bound_doc_id && (
                  <a
                    href={getDocumentPreviewUrl(it.bound_doc_id)}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="inline-flex items-center gap-1 rounded-lg border border-slate-200 px-2.5 py-1.5 text-[11px] font-medium text-blue-700 hover:bg-blue-50"
                  >
                    <ExternalLink className="h-3 w-3" />
                    预览
                  </a>
                )}
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );

  return (
    <div className="fixed inset-0 z-40 flex justify-end bg-slate-950/45 backdrop-blur-[1px]">
      <div className="flex h-full w-full max-w-2xl flex-col bg-white shadow-2xl border-l border-slate-200">
        {/* Header */}
        <div className="border-b border-slate-200 px-6 py-4 space-y-2.5">
          <div className="flex items-start justify-between gap-3">
            <div>
              <div className="flex flex-wrap items-center gap-2">
                <span className={`rounded-full border px-2.5 py-0.5 text-[11px] font-semibold ${stageInfo.badgeCls}`}>
                  {stageInfo.label}
                </span>
                {checklistData?.detected_portal && (
                  <span className="rounded bg-slate-900 px-2 py-0.5 text-[10px] font-semibold text-amber-300">
                    门户: {checklistData.detected_portal.adapter_id}
                  </span>
                )}
              </div>
              <h2 className="mt-1.5 text-base font-bold text-slate-900">{displayTitle}</h2>
            </div>

            <div className="flex items-center gap-1.5">
              <button
                onClick={() => reloadAll(programId)}
                title="重新校验"
                className="rounded-lg p-1.5 text-slate-500 hover:bg-slate-100"
              >
                <RefreshCw className={`h-4 w-4 ${loading ? "animate-spin" : ""}`} />
              </button>
              <button
                onClick={onClose}
                className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-100 hover:text-slate-700"
              >
                <X className="h-5 w-5" />
              </button>
            </div>
          </div>

          {/* 4 Pipeline Tabs */}
          <div className="flex items-center gap-1 rounded-xl bg-slate-100 p-1 text-xs font-semibold">
            {(
              [
                { id: "match", label: "1. 背景匹配" },
                {
                  id: "checklist",
                  label: `2. 材料清单 (${readiness?.verified_required ?? 0}/${readiness?.required_total ?? 0})`,
                },
                { id: "automation", label: "3. 自动网申与核对" },
                { id: "timeline", label: `4. 状态时间线 (${events.length})` },
              ] as { id: DrawerTab; label: string }[]
            ).map((t) => (
              <button
                key={t.id}
                onClick={() => setActiveTab(t.id)}
                className={`flex-1 rounded-lg px-2 py-1.5 transition ${
                  activeTab === t.id
                    ? "bg-white text-slate-900 shadow-2xs"
                    : "text-slate-600 hover:text-slate-900"
                }`}
              >
                {t.label}
              </button>
            ))}
          </div>
        </div>

        {/* Body */}
        <div className="flex-1 overflow-y-auto p-6 space-y-5 text-xs">
          {toast && (
            <div className="rounded-xl border border-emerald-200 bg-emerald-50 px-3.5 py-2.5 font-medium text-emerald-900">
              ✓ {toast}
            </div>
          )}
          {err && (
            <div className="rounded-xl border border-rose-200 bg-rose-50 px-3.5 py-2.5 font-medium text-rose-700">
              {err}
            </div>
          )}

          {/* TAB 1: Background Match & Stage Config */}
          {activeTab === "match" && (
            <div className="space-y-4">
              <div className="rounded-2xl border border-slate-200 bg-slate-50/70 p-4 space-y-3">
                <div className="font-bold text-slate-900">项目看板档位与当前阶段</div>
                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <div>
                    <label className="text-slate-500">选校梯队定位</label>
                    <select
                      value={item.tier}
                      onChange={(e) =>
                        onMutateShortlist({
                          action: "update",
                          program_id: programId,
                          tier: e.target.value as ShortlistBoardItem["tier"],
                        })
                      }
                      className="mt-1 w-full rounded-xl border border-slate-300 bg-white px-3 py-2 font-medium"
                    >
                      <option value="reach">冲刺 Reach</option>
                      <option value="match">主申 Match</option>
                      <option value="safe">保底 Safe</option>
                      <option value="undecided">待定档</option>
                    </select>
                  </div>
                  <div>
                    <label className="text-slate-500">申请流水线阶段</label>
                    <select
                      value={item.status === "interested" ? "preparing" : item.status}
                      onChange={(e) =>
                        onMutateShortlist({
                          action: "update",
                          program_id: programId,
                          status: e.target.value as ApplicationStage,
                        })
                      }
                      className="mt-1 w-full rounded-xl border border-slate-300 bg-white px-3 py-2 font-medium"
                    >
                      {PIPELINE_STAGE_OPTIONS.map((st) => (
                        <option key={st.id} value={st.id}>
                          {st.label}
                        </option>
                      ))}
                    </select>
                  </div>
                </div>
                {item.url && (
                  <a
                    href={item.url}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="inline-flex items-center gap-1.5 font-medium text-blue-700 hover:underline"
                  >
                    <ExternalLink className="h-3.5 w-3.5" />
                    打开高校官方项目主页核对原文
                  </a>
                )}
              </div>

              <div className="rounded-2xl border border-slate-200 bg-white p-4 space-y-2.5">
                <div className="font-bold text-slate-900">当前本地个人学术档案快照</div>
                <div className="grid grid-cols-2 gap-2 text-slate-700">
                  <div>
                    <span className="text-slate-400">护照拼音姓名：</span>
                    {profile.given_name && profile.family_name
                      ? `${String(profile.given_name)} ${String(profile.family_name)}`
                      : "未填写"}
                  </div>
                  <div>
                    <span className="text-slate-400">本科专业：</span>
                    {String(profile.major || "未填写")}
                  </div>
                  <div>
                    <span className="text-slate-400">均分 / GPA：</span>
                    {String(profile.gpa_score || "未填写")}
                  </div>
                  <div>
                    <span className="text-slate-400">语言标化：</span>
                    {String(profile.language_score || "未填写")}
                  </div>
                  <div>
                    <span className="text-slate-400">APS 状态：</span>
                    {String(profile.aps_status || "未填写")}
                  </div>
                </div>
                {profile.core_courses_ects && (
                  <div className="pt-1 text-slate-600">
                    <span className="text-slate-400">已修核心课程：</span>
                    {String(profile.core_courses_ects)}
                  </div>
                )}

                <div className="pt-2">
                  <button
                    onClick={() => {
                      onClose();
                      onAskAdvisor(
                        `请结合我的背景档案，深度评估我申请「${displayTitle}」(id=${programId}) 的先修课 ECTS 匹配缺口、录取概率与动机信切入重点。`
                      );
                    }}
                    className="inline-flex items-center gap-1.5 rounded-xl bg-slate-900 px-3.5 py-2 font-semibold text-amber-400 hover:bg-slate-800"
                  >
                    <Sparkles className="h-3.5 w-3.5" />
                    调用多专长 AI 顾问做 ECTS 先修课深度核查
                  </button>
                </div>
              </div>
            </div>
          )}

          {/* TAB 2: Dynamic Checklist & Multi-Version Document Binding */}
          {activeTab === "checklist" && (
            <div className="space-y-5">
              {/* Readiness Gate Summary Banner */}
              {readiness && (
                <div
                  className={`flex items-start justify-between gap-3 rounded-2xl border p-4 ${
                    readiness.ready
                      ? "border-emerald-200 bg-emerald-50/80 text-emerald-950"
                      : "border-amber-300 bg-amber-50/80 text-amber-950"
                  }`}
                >
                  <div className="flex items-start gap-2.5">
                    {readiness.ready ? (
                      <FileCheck2 className="h-5 w-5 shrink-0 text-emerald-700 mt-0.5" />
                    ) : (
                      <AlertTriangle className="h-5 w-5 shrink-0 text-amber-700 mt-0.5" />
                    )}
                    <div>
                      <div className="font-bold">
                        {readiness.ready
                          ? `材料核验全部通过 (${readiness.verified_required}/${readiness.required_total} 项必备材料已就绪)`
                          : `网申前置拦截：${readiness.blocking_reason}`}
                      </div>
                      <div className="mt-0.5 text-[11px] opacity-85">
                        {readiness.ready
                          ? "所有绑定 PDF 均通过魔数格式校验且未超出门户大小上限，可进入「自动网申与核对」页签。"
                          : "工作台已自动阻止在缺材料或文件超限时白跑网申流程，请上传或绑定对应版本 PDF。"}
                      </div>
                    </div>
                  </div>
                  <button
                    onClick={async () => {
                      const refreshed = await generateProgramChecklistApi(programId, false);
                      setChecklistData(refreshed);
                      flashToast("已按最新个人背景重新同步清单并自动匹配材料库");
                    }}
                    className="shrink-0 rounded-lg border border-current/25 px-2.5 py-1 text-[11px] font-semibold hover:bg-white/60"
                  >
                    重新自动匹配
                  </button>
                </div>
              )}

              {renderChecklistSection(
                "一、通用基础材料 (Common Materials)",
                "跨校复用的身份、学历公证、语言与 APS 证明，上传一次即可自动绑定至所有候选项目。",
                commonItems
              )}

              {renderChecklistSection(
                "二、项目专属材料 (Program-Specific Materials)",
                "针对该校定制的动机信版本、模块手册与 VPD 预审文件，支持在下拉框切换不同版本。",
                specificItems
              )}

              {/* Add Custom Requirement Item */}
              <form
                onSubmit={handleAddCustomItem}
                className="rounded-xl border border-dashed border-slate-300 bg-slate-50/60 p-3.5 space-y-2"
              >
                <div className="font-semibold text-slate-700">补充院校特殊附加材料项</div>
                <div className="flex flex-wrap items-center gap-2">
                  <input
                    type="text"
                    value={customTitle}
                    onChange={(e) => setCustomTitle(e.target.value)}
                    placeholder="如：KIT 课程学分自评表 (Curricular Analysis Form)"
                    className="flex-1 min-w-[220px] rounded-lg border border-slate-300 bg-white px-3 py-1.5"
                  />
                  <label className="inline-flex items-center gap-1 text-slate-600">
                    <input
                      type="checkbox"
                      checked={customReq}
                      onChange={(e) => setCustomReq(e.target.checked)}
                      className="accent-slate-900"
                    />
                    设为必备
                  </label>
                  <button
                    type="submit"
                    className="inline-flex items-center gap-1 rounded-lg bg-slate-900 px-3 py-1.5 font-semibold text-white hover:bg-slate-800"
                  >
                    <Plus className="h-3.5 w-3.5" />
                    添加条目
                  </button>
                </div>
              </form>
            </div>
          )}

          {/* TAB 3: Automated Application Preflight & Hard Safety Gate */}
          {activeTab === "automation" && (
            <div className="space-y-4">
              {/* Hard Safety Gate Notice */}
              <div className="flex items-start gap-2.5 rounded-2xl border border-slate-900 bg-slate-900 p-4 text-white">
                <ShieldCheck className="h-5 w-5 shrink-0 text-amber-400 mt-0.5" />
                <div className="space-y-1">
                  <div className="font-bold text-amber-300">
                    硬性安全闸门已锁定：永不自动点击最终提交按钮 (ready_for_user_submit)
                  </div>
                  <p className="text-[11px] leading-relaxed text-slate-300">
                    无论是 <code>uni-assist</code>、<code>HISinOne</code> 确定性适配器还是通用浏览器兜底引擎，在填完表单并上传完本地绑定 PDF 后均会<strong>强制暂停</strong>，产出《提交前核对报告》并保留浏览器窗口由你本人核对点击提交。
                  </p>
                </div>
              </div>

              {/* Preflight Diagnostic Card */}
              {preflight && (
                <div className="rounded-2xl border border-slate-200 bg-white p-4 space-y-3.5">
                  <div className="flex items-center justify-between">
                    <span className="font-bold text-slate-900">网申启动前双项预检 (Preflight)</span>
                    <span className="rounded bg-slate-100 px-2 py-0.5 font-mono text-[11px] text-slate-700">
                      执行器: {preflight.detected_portal.adapter_id}
                    </span>
                  </div>

                  {preflight.detected_portal.adapter_id === "generic_llm" ? (
                    <div className="rounded-xl border border-amber-300 bg-amber-50/90 p-3.5 space-y-2 text-[11px] text-amber-950">
                      <div className="flex items-center justify-between font-bold">
                        <span>⚠️ 通用 LLM 浏览器 Agent 兜底模式（消耗你的 BYOK API Token）</span>
                        <span className="rounded bg-amber-200/80 px-1.5 py-0.5 font-mono text-[10px]">
                          上限: 18 步 / 24k Tokens
                        </span>
                      </div>
                      <p className="leading-relaxed">
                        {preflight.detected_portal.fallback_notice ||
                          "该校采用高校自建网申门户，将使用你配置的 BYOK 模型在脱敏语义快照上执行受控填表与上传（明文密码与本地非绑定文件物理隔离，且连续 3 步无进展自动熔断，永不代点最终提交）。"}
                      </p>
                      {!hasReadyLlmKey && (
                        <div className="flex items-center justify-between rounded-lg border border-rose-200 bg-rose-50 px-2.5 py-1.5 text-rose-800">
                          <span>尚未检测到有效的 BYOK API Key（启动将被 422 安全拦截）</span>
                          {onOpenProfileSettings && (
                            <button
                              type="button"
                              onClick={() => onOpenProfileSettings("api")}
                              className="font-bold underline"
                            >
                              前往配置 API Key
                            </button>
                          )}
                        </div>
                      )}
                      <label className="flex items-center gap-2 pt-0.5 font-semibold cursor-pointer">
                        <input
                          type="checkbox"
                          checked={ackGenericFallback}
                          onChange={(e) => setAckGenericFallback(e.target.checked)}
                          className="accent-slate-900"
                        />
                        <span>我已知晓将调用 BYOK 大模型执行通用兜底填表，并在提交前逐行核对报告</span>
                      </label>
                    </div>
                  ) : (
                    preflight.detected_portal.fallback_notice && (
                      <div className="rounded-xl border border-amber-200 bg-amber-50/70 p-2.5 text-[11px] text-amber-950">
                        {preflight.detected_portal.fallback_notice}
                      </div>
                    )
                  )}

                  {preflight.detected_portal.adapter_id === "hisinone" &&
                    preflight.profile_legal_name_ready === false && (
                      <div className="flex items-center justify-between gap-2 rounded-xl border border-blue-200 bg-blue-50/70 p-2.5 text-[11px] text-blue-950">
                        <span>
                          提示：若你尚未在该校 HISinOne 注册过账号，首次自助注册需使用真实护照拼音名/姓（严禁用邮箱前缀占位）。
                        </span>
                        {onOpenProfileSettings && (
                          <button
                            type="button"
                            onClick={() => onOpenProfileSettings("profile")}
                            className="shrink-0 font-bold text-blue-700 underline"
                          >
                            补齐拼音姓名
                          </button>
                        )}
                      </div>
                    )}

                  <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                    {/* Gate 1: Checklist Readiness */}
                    <div className="rounded-xl border border-slate-200 p-3 space-y-1">
                      <div className="flex items-center justify-between">
                        <span className="font-semibold text-slate-700">1. 必备材料齐备性</span>
                        {preflight.checklist_readiness.ready ? (
                          <CheckCircle2 className="h-4 w-4 text-emerald-600" />
                        ) : (
                          <ShieldAlert className="h-4 w-4 text-rose-600" />
                        )}
                      </div>
                      <div className="text-[11px] text-slate-500">
                        {preflight.checklist_readiness.ready
                          ? `全部就绪 (${preflight.checklist_readiness.verified_required}/${preflight.checklist_readiness.required_total})`
                          : preflight.checklist_readiness.blocking_reason}
                      </div>
                    </div>

                    {/* Gate 2: Portal Encrypted Credential */}
                    <div className="rounded-xl border border-slate-200 p-3 space-y-1">
                      <div className="flex items-center justify-between">
                        <span className="font-semibold text-slate-700">2. 门户本地加密凭证</span>
                        {preflight.credential_ready ? (
                          <CheckCircle2 className="h-4 w-4 text-emerald-600" />
                        ) : (
                          <KeyRound className="h-4 w-4 text-amber-600" />
                        )}
                      </div>
                      <div className="flex items-center justify-between gap-2 text-[11px] text-slate-500">
                        <span className="truncate">
                          {preflight.credential_ready
                            ? `已就绪：${preflight.credential_account}`
                            : `尚未录入 ${preflight.detected_portal.display_name}`}
                        </span>
                        <button
                          onClick={() =>
                            onOpenCredentialPrompt({
                              portal_type: preflight.detected_portal.portal_type,
                              portal_key: preflight.detected_portal.portal_key,
                              display_name: preflight.detected_portal.display_name,
                              portal_url: preflight.detected_portal.portal_url,
                              default_account: preflight.credential_account || "",
                              program_title: displayTitle,
                            })
                          }
                          className="shrink-0 font-semibold text-blue-700 hover:underline"
                        >
                          {preflight.credential_ready ? "更新" : "立即录入"}
                        </button>
                      </div>
                    </div>
                  </div>

                  {preflight.milestone_note && (
                    <div className="rounded-xl border border-slate-300 bg-slate-100 p-2.5 text-[11px] font-medium text-slate-700">
                      阶段说明：{preflight.milestone_note}
                    </div>
                  )}

                  {preflight.portal_busy_run_id && (
                    <div className="flex items-center justify-between rounded-xl border border-amber-300 bg-amber-50 p-2.5 text-[11px] text-amber-950">
                      <span>当前门户已有打开的活跃窗口 ({preflight.portal_busy_run_id})</span>
                      <button
                        onClick={() => onOpenRunMonitor(preflight.portal_busy_run_id!)}
                        className="font-bold underline"
                      >
                        打开监控浮层
                      </button>
                    </div>
                  )}

                  <div className="pt-1">
                    <button
                      onClick={handleLaunchPreflightRun}
                      disabled={
                        !preflight.checklist_readiness.ready ||
                        preflight.adapter_enabled === false ||
                        Boolean(preflight.portal_busy_run_id) ||
                        (preflight.detected_portal.adapter_id === "generic_llm" &&
                          (!ackGenericFallback || !hasReadyLlmKey))
                      }
                      className="inline-flex w-full items-center justify-center gap-2 rounded-xl bg-slate-900 px-4 py-2.5 font-semibold text-amber-400 hover:bg-slate-800 disabled:cursor-not-allowed disabled:bg-slate-200 disabled:text-slate-500"
                    >
                      <Play className="h-4 w-4" />
                      {!preflight.checklist_readiness.ready
                        ? "材料未齐备，已锁定网申启动（请先在页签 2 补齐绑定）"
                        : preflight.adapter_enabled === false
                        ? `执行器 (${preflight.detected_portal.adapter_id}) 当前未启用`
                        : preflight.portal_busy_run_id
                        ? "该门户已有活跃会话运行中，请先在监控浮层处理"
                        : preflight.detected_portal.adapter_id === "generic_llm" && !hasReadyLlmKey
                        ? "请先在设置中配置 BYOK API Key 后启用 AI 兜底模式"
                        : preflight.detected_portal.adapter_id === "generic_llm" && !ackGenericFallback
                        ? "请先勾选上方通用 AI 兜底模式知情确认框"
                        : preflight.credential_ready
                        ? `一键启动 ${preflight.detected_portal.adapter_id} 自动填表与材料上传`
                        : "启动自动网申并弹出门户安全凭证录入卡片"}
                    </button>
                  </div>
                </div>
              )}

              {/* Runs History & Pre-Submit Review Slot */}
              <div className="space-y-2">
                <div className="font-bold text-slate-900">自动化运行与核对记录 ({runs.length})</div>
                {runs.length === 0 ? (
                  <p className="rounded-xl border border-dashed border-slate-200 p-5 text-center text-slate-400">
                    暂无运行记录。完成材料绑定后可上方触发预检验证。
                  </p>
                ) : (
                  runs.map((r) => (
                    <div
                      key={r.run_id}
                      className="rounded-xl border border-slate-200 bg-slate-50/70 p-3.5 space-y-2"
                    >
                      <div className="flex items-center justify-between">
                        <div className="flex items-center gap-2">
                          <span className="font-mono font-bold text-slate-900">{r.run_id}</span>
                          <span className="rounded bg-slate-900 px-1.5 py-0.5 text-[10px] font-semibold text-amber-300">
                            {r.adapter_id}
                          </span>
                        </div>
                        <span className="rounded-full bg-white border border-slate-200 px-2.5 py-0.5 text-[10px] font-semibold text-slate-800">
                          {r.status}
                          {r.suspend_reason ? ` · ${r.suspend_reason}` : ""}
                        </span>
                      </div>
                      <p className="text-[11px] text-slate-600">{r.current_step}</p>

                      <div className="flex flex-wrap items-center gap-2 pt-0.5">
                        <button
                          onClick={() => onOpenRunMonitor(r.run_id)}
                          className="inline-flex items-center gap-1 rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-[11px] font-semibold text-slate-800 hover:bg-slate-100"
                        >
                          查看实时监控 / 核对报告
                        </button>

                        {r.suspend_reason === "need_credential" && preflight && (
                          <button
                            onClick={() =>
                              onOpenCredentialPrompt({
                                portal_type: preflight.detected_portal.portal_type,
                                portal_key: preflight.detected_portal.portal_key,
                                display_name: preflight.detected_portal.display_name,
                                portal_url: preflight.detected_portal.portal_url,
                                resume_run_id: r.run_id,
                                auto_launch_resumed: true,
                                program_title: displayTitle,
                              })
                            }
                            className="inline-flex items-center gap-1.5 rounded-lg bg-amber-500 px-3 py-1 text-[11px] font-bold text-slate-950 hover:bg-amber-400"
                          >
                            <KeyRound className="h-3.5 w-3.5" />
                            录入凭证并恢复执行
                          </button>
                        )}

                        {r.status === "ready_for_user_submit" && (
                          <button
                            onClick={() => handleConfirmSubmitted(r.run_id)}
                            className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-600 px-3 py-1 text-[11px] font-bold text-white hover:bg-emerald-700"
                          >
                            <CheckCircle2 className="h-3.5 w-3.5" />
                            我已亲自点击提交，标记为「已提交」
                          </button>
                        )}
                      </div>
                    </div>
                  ))
                )}
              </div>
            </div>
          )}

          {/* TAB 4: Status Timeline */}
          {activeTab === "timeline" && (
            <div className="space-y-4">
              {/* Single-Program On-Demand Poll Banner */}
              <div className="flex flex-wrap items-center justify-between gap-2.5 rounded-2xl border border-indigo-200 bg-indigo-50/70 p-3.5">
                <div className="space-y-0.5">
                  <div className="font-bold text-indigo-950">
                    双渠道只读状态追踪（Playwright 门户只读巡检 + 可选 IMAP 邮件提炼）
                  </div>
                  <p className="text-[11px] text-indigo-900/80">
                    系统默认每 12 小时自动后台巡检已提交项目（关机错过窗口启动自动补检），你也可随时手动立即检查该项目最新状态。
                  </p>
                </div>
                <button
                  type="button"
                  disabled={pollingSingle}
                  onClick={async () => {
                    setPollingSingle(true);
                    setErr("");
                    try {
                      const res = await triggerManualStatusPollApi({
                        program_id: programId,
                        config,
                      });
                      onBoardUpdate(res.board);
                      const eList = await fetchStatusEventsApi(programId);
                      setEvents(eList);
                      flashToast(
                        res.new_events.length > 0
                          ? `发现 ${res.new_events.length} 条新状态变更并已同步至看板！`
                          : "已完成只读巡检：当前暂无新状态变化（已幂等去重）"
                      );
                    } catch (ex) {
                      setErr(ex instanceof Error ? ex.message : "单项目状态巡检失败");
                    } finally {
                      setPollingSingle(false);
                    }
                  }}
                  className="inline-flex shrink-0 items-center gap-1.5 rounded-xl bg-slate-900 px-3.5 py-2 font-semibold text-amber-400 hover:bg-slate-800 disabled:opacity-50"
                >
                  <RefreshCw className={`h-3.5 w-3.5 ${pollingSingle ? "animate-spin" : ""}`} />
                  {pollingSingle ? "正在只读巡检…" : "立即巡检该项目状态"}
                </button>
              </div>

              <form
                onSubmit={handleAddManualStatusEvent}
                className="rounded-2xl border border-slate-200 bg-slate-50/70 p-4 space-y-2.5"
              >
                <div className="font-bold text-slate-900">手动补录状态节点（同步更新看板阶段）</div>
                <div className="flex flex-wrap items-center gap-2">
                  <select
                    value={newStage}
                    onChange={(e) => setNewStage(e.target.value as ApplicationStage)}
                    className="rounded-xl border border-slate-300 bg-white px-3 py-1.5 font-medium"
                  >
                    {PIPELINE_STAGE_OPTIONS.map((st) => (
                      <option key={st.id} value={st.id}>
                        {st.label}
                      </option>
                    ))}
                  </select>
                  <input
                    type="text"
                    value={newStageNote}
                    onChange={(e) => setNewStageNote(e.target.value)}
                    placeholder="备注摘要（如：uni-assist 已收件并进入 VPD 初审 / 收到补交课程描述通知）"
                    className="flex-1 min-w-[200px] rounded-xl border border-slate-300 bg-white px-3 py-1.5"
                  />
                  <button
                    type="submit"
                    className="rounded-xl bg-slate-900 px-3.5 py-1.5 font-semibold text-amber-400 hover:bg-slate-800"
                  >
                    写入时间线
                  </button>
                </div>
              </form>

              {events.length === 0 ? (
                <div className="rounded-2xl border border-dashed border-slate-200 p-8 text-center text-slate-400">
                  <Clock className="mx-auto h-6 w-6 mb-2 text-slate-300" />
                  暂无状态变更记录。项目标记为「已提交」后将自动纳入每 12 小时门户与 IMAP 邮件只读巡检队列。
                </div>
              ) : (
                <div className="relative ml-2 border-l-2 border-slate-200 pl-5 space-y-3.5">
                  {events.map((ev) => {
                    const st = STAGE_META[ev.stage] || STAGE_META.preparing;
                    const ch = SOURCE_CHANNEL_LABELS[ev.source_channel] || SOURCE_CHANNEL_LABELS.manual;
                    const dotCls =
                      ev.stage === "action_required"
                        ? "bg-rose-600"
                        : ev.stage === "admitted"
                        ? "bg-emerald-600"
                        : ev.stage === "under_review"
                        ? "bg-purple-600"
                        : "bg-slate-900";
                    return (
                      <div
                        key={ev.event_id}
                        className={`relative rounded-xl border p-3 ${
                          ev.stage === "action_required"
                            ? "border-rose-300 bg-rose-50/40"
                            : ev.stage === "admitted"
                            ? "border-emerald-300 bg-emerald-50/40"
                            : "border-slate-200 bg-white"
                        }`}
                      >
                        <span
                          className={`absolute -left-[27px] top-3.5 h-3 w-3 rounded-full border-2 border-white ${dotCls}`}
                        />
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span className={`rounded-full border px-2 py-0.5 text-[10px] font-semibold ${st.badgeCls}`}>
                              {st.label}
                            </span>
                            <span className={`rounded border px-1.5 py-0.5 text-[10px] font-medium ${ch.cls}`}>
                              {ch.label}
                            </span>
                          </div>
                          <span className="font-mono text-[11px] text-slate-400">
                            {ev.detected_at.replace("T", " ").slice(0, 19)}
                          </span>
                        </div>
                        {ev.summary && (
                          <p className="mt-1.5 text-slate-800 font-medium leading-relaxed">{ev.summary}</p>
                        )}
                        {ev.raw_excerpt && (
                          <details className="mt-1.5 text-[11px] text-slate-500">
                            <summary className="cursor-pointer font-medium hover:text-slate-700">
                              查看门户 / 邮件脱敏原文摘录
                            </summary>
                            <pre className="mt-1 whitespace-pre-wrap rounded-lg bg-slate-50 p-2 font-mono text-[10px] text-slate-600 border border-slate-200">
                              {ev.raw_excerpt}
                            </pre>
                          </details>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          )}
        </div>

        {/* Footer quick helper */}
        <div className="flex items-center justify-between border-t border-slate-200 bg-slate-50 px-6 py-3 text-[11px] text-slate-500">
          <span className="inline-flex items-center gap-1">
            <FileText className="h-3.5 w-3.5" />
            本地材料总数：{documents.length} 份 PDF
          </span>
          <button
            onClick={onClose}
            className="rounded-lg border border-slate-300 bg-white px-3.5 py-1.5 font-semibold text-slate-700 hover:bg-slate-100"
          >
            关闭抽屉
          </button>
        </div>
      </div>
    </div>
  );
}
