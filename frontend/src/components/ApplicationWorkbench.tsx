import { useEffect, useState } from "react";
import {
  AlertTriangle,
  BellRing,
  CheckCircle2,
  Clock,
  ExternalLink,
  FilePlus2,
  FileText,
  FolderCheck,
  KeyRound,
  Kanban,
  Layers,
  MailCheck,
  RefreshCw,
  Trash2,
  Upload,
} from "lucide-react";
import {
  deleteDocumentApi,
  fetchDocumentTypesApi,
  fetchStatusTrackerConfigApi,
  getDocumentPreviewUrl,
  triggerManualStatusPollApi,
  updateStatusTrackerConfigApi,
  uploadDocumentApi,
} from "../lib/api";
import type {
  ApplicationStage,
  BYOKConfig,
  CredentialPromptContext,
  DocumentItem,
  DocumentTypeOption,
  ShortlistBoardItem,
  StatusTrackerOverviewResponse,
} from "../lib/types";
import { type DrawerTab, PIPELINE_STAGE_OPTIONS, STAGE_META } from "./ProgramPipelineDrawer";

const TIER_BADGES: Record<ShortlistBoardItem["tier"], { label: string; cls: string }> = {
  reach: { label: "冲刺 Reach", cls: "bg-rose-50 text-rose-700 border-rose-200" },
  match: { label: "主申 Match", cls: "bg-blue-50 text-blue-700 border-blue-200" },
  safe: { label: "保底 Safe", cls: "bg-emerald-50 text-emerald-700 border-emerald-200" },
  undecided: { label: "待定档", cls: "bg-slate-100 text-slate-600 border-slate-200" },
};

interface Props {
  board: ShortlistBoardItem[];
  documents: DocumentItem[];
  config?: BYOKConfig;
  refreshKey?: number;
  onRefreshDocuments: () => void;
  onBoardUpdate?: (next: ShortlistBoardItem[]) => void;
  onMutateShortlist: (payload: {
    action: "add" | "update" | "remove";
    program_id: string;
    tier?: ShortlistBoardItem["tier"];
    status?: ShortlistBoardItem["status"];
  }) => void;
  onOpenProgramDrawer: (item: ShortlistBoardItem, initialTab?: DrawerTab) => void;
  onOpenCredentialVault: () => void;
  onOpenCredentialPrompt?: (ctx: CredentialPromptContext) => void;
  onJumpToPrograms: () => void;
}

export function ApplicationWorkbench({
  board,
  documents,
  config,
  refreshKey = 0,
  onRefreshDocuments,
  onBoardUpdate,
  onMutateShortlist,
  onOpenProgramDrawer,
  onOpenCredentialVault,
  onOpenCredentialPrompt,
  onJumpToPrograms,
}: Props) {
  const [stageFilter, setStageFilter] = useState<"ALL" | ApplicationStage>("ALL");
  const [docTypes, setDocTypes] = useState<DocumentTypeOption[]>([]);
  const [selectedDocType, setSelectedDocType] = useState("transcript");
  const [versionTag, setVersionTag] = useState("v1");
  const [targetProgramId, setTargetProgramId] = useState("");
  const [customLabel, setCustomLabel] = useState("");
  const [uploading, setUploading] = useState(false);
  const [uploadMsg, setUploadMsg] = useState("");
  const [uploadErr, setUploadErr] = useState("");
  const [docFilterType, setDocFilterType] = useState("ALL");

  // Milestone 4 Status Tracker state
  const [trackerOverview, setTrackerOverview] = useState<StatusTrackerOverviewResponse | null>(null);
  const [pollingNow, setPollingNow] = useState(false);
  const [pollBannerMsg, setPollBannerMsg] = useState("");
  const [pollErr, setPollErr] = useState("");

  const reloadTrackerOverview = () => {
    fetchStatusTrackerConfigApi().then(setTrackerOverview).catch(() => {});
  };

  useEffect(() => {
    fetchDocumentTypesApi()
      .then((list) => {
        if (list.length > 0) setDocTypes(list);
      })
      .catch(() => {});
  }, []);

  useEffect(() => {
    reloadTrackerOverview();
  }, [board.length, refreshKey]);

  const handleTriggerPollNow = async () => {
    setPollingNow(true);
    setPollErr("");
    setPollBannerMsg("");
    try {
      const res = await triggerManualStatusPollApi({ config });
      setTrackerOverview(res.overview);
      onBoardUpdate?.(res.board);
      const parts = [
        `检查门户项目 ${res.checked_programs.length} 个`,
        res.imap.configured ? `只读扫描邮件 ${res.imap.scanned_messages} 封` : "未配置 IMAP",
        `新增状态变更 ${res.new_events.length} 条`,
      ];
      if (res.skipped_busy_portals.length > 0) {
        parts.push(`礼让在途窗口 ${res.skipped_busy_portals.length} 个`);
      }
      setPollBannerMsg(`已完成巡检：${parts.join(" · ")}`);
    } catch (ex) {
      setPollErr(ex instanceof Error ? ex.message : "立即巡检失败");
    } finally {
      setPollingNow(false);
    }
  };

  const handleToggleAutoTracker = async (nextEnabled: boolean) => {
    try {
      const updated = await updateStatusTrackerConfigApi({ enabled: nextEnabled });
      setTrackerOverview(updated);
    } catch (ex) {
      setPollErr(ex instanceof Error ? ex.message : "切换自动巡检失败");
    }
  };

  const normalizeStage = (st: ApplicationStage): ApplicationStage =>
    st === "interested" ? "preparing" : st;

  const filteredBoard = board.filter((it) => {
    if (stageFilter === "ALL") return true;
    return normalizeStage(it.status) === stageFilter;
  });

  const filteredDocs = documents.filter((d) =>
    docFilterType === "ALL" ? true : d.doc_type === docFilterType
  );

  const handleFileUpload = async (file: File) => {
    setUploading(true);
    setUploadErr("");
    setUploadMsg("");
    try {
      const res = await uploadDocumentApi({
        file,
        docType: selectedDocType,
        label: customLabel.trim(),
        versionTag: versionTag.trim() || "v1",
        targetProgramId,
        autoBind: true,
      });
      setCustomLabel("");
      onRefreshDocuments();
      setUploadMsg(
        `已入库：${res.document.original_filename}` +
          (res.auto_bound_items > 0 ? `（已自动绑定 ${res.auto_bound_items} 个项目清单项）` : "")
      );
    } catch (ex) {
      setUploadErr(ex instanceof Error ? ex.message : "上传 PDF 失败");
    } finally {
      setUploading(false);
    }
  };

  const handleDeleteDoc = async (docId: string) => {
    setUploadErr("");
    try {
      await deleteDocumentApi(docId);
      onRefreshDocuments();
    } catch (ex) {
      setUploadErr(ex instanceof Error ? ex.message : "删除材料失败");
    }
  };

  const docTypeLabel = (dtype: string) =>
    docTypes.find((t) => t.id === dtype)?.label || dtype;

  return (
    <div className="mx-auto max-w-7xl px-4 py-6 space-y-6">
      {/* Top Workbench Banner */}
      <div className="flex flex-wrap items-center justify-between gap-4 rounded-2xl border border-slate-200 bg-white p-5 shadow-2xs">
        <div>
          <div className="flex items-center gap-2">
            <Kanban className="h-5 w-5 text-amber-600" />
            <h1 className="text-base font-bold text-slate-900">
              留德申请一站式流水线工作台
            </h1>
            <span className="rounded bg-slate-900 px-2 py-0.5 text-[10px] font-semibold text-amber-300">
              v3 Full Pipeline
            </span>
          </div>
          <p className="mt-1 text-xs text-slate-500">
            集中管理选校看板、多版本本地 PDF 材料清单、自动填表核对以及每 12 小时门户 + IMAP 邮箱只读状态自动巡检。
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2.5">
          <button
            onClick={handleTriggerPollNow}
            disabled={pollingNow}
            className="inline-flex items-center gap-1.5 rounded-xl bg-slate-900 px-3.5 py-2 text-xs font-semibold text-amber-400 hover:bg-slate-800 disabled:opacity-50"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${pollingNow ? "animate-spin" : ""}`} />
            {pollingNow ? "正在双渠道只读巡检…" : "立即巡检已提交项目"}
          </button>
          <button
            onClick={onOpenCredentialVault}
            className="inline-flex items-center gap-1.5 rounded-xl border border-slate-300 bg-white px-3.5 py-2 text-xs font-semibold text-slate-800 hover:bg-slate-50"
          >
            <KeyRound className="h-4 w-4 text-amber-600" />
            本机安全凭证保险箱
          </button>
        </div>
      </div>

      {/* Milestone 4: Prominent Alerts for `action_required` (Missing Docs) & Final Decisions (`admitted` / `rejected`) */}
      {trackerOverview && trackerOverview.alerts.length > 0 && (
        <div className="space-y-2.5">
          {trackerOverview.alerts.map((al) => {
            const isAction = al.stage === "action_required";
            const isAdmit = al.stage === "admitted";
            const matchingItem = board.find((b) => b.program_id === al.program_id);
            return (
              <div
                key={`${al.program_id}-${al.stage}`}
                className={`flex flex-wrap items-center justify-between gap-3 rounded-2xl border-2 p-4 text-xs shadow-xs ${
                  isAction
                    ? "border-rose-400 bg-rose-50/90 text-rose-950"
                    : isAdmit
                    ? "border-emerald-400 bg-emerald-50/90 text-emerald-950"
                    : "border-slate-300 bg-slate-100 text-slate-900"
                }`}
              >
                <div className="flex items-start gap-3">
                  {isAction ? (
                    <AlertTriangle className="h-5 w-5 shrink-0 text-rose-600 mt-0.5" />
                  ) : isAdmit ? (
                    <CheckCircle2 className="h-5 w-5 shrink-0 text-emerald-600 mt-0.5" />
                  ) : (
                    <BellRing className="h-5 w-5 shrink-0 text-slate-600 mt-0.5" />
                  )}
                  <div className="space-y-1">
                    <div className="flex flex-wrap items-center gap-2 font-bold">
                      <span>
                        {isAction
                          ? `⚠️ 需尽快补交材料 / 待处理：${al.program_title}`
                          : isAdmit
                          ? `🎉 恭喜收到录取通知 (Admitted)：${al.program_title}`
                          : `📩 审核结果已更新：${al.program_title}`}
                      </span>
                      <span className="rounded bg-white/80 px-1.5 py-0.5 font-mono text-[10px] border border-current/20">
                        {al.source_channel === "portal_poll"
                          ? "🌐 门户巡检"
                          : al.source_channel === "imap_email"
                          ? "📧 IMAP 邮件"
                          : "状态记录"}
                      </span>
                      {al.detected_at && (
                        <span className="font-mono text-[10px] opacity-70">
                          {al.detected_at.replace("T", " ").slice(0, 16)}
                        </span>
                      )}
                    </div>
                    <p className="text-[11px] leading-relaxed font-medium">{al.summary}</p>
                  </div>
                </div>
                {matchingItem && (
                  <button
                    onClick={() => onOpenProgramDrawer(matchingItem, "timeline")}
                    className="shrink-0 rounded-xl bg-slate-900 px-3.5 py-2 text-[11px] font-bold text-amber-400 hover:bg-slate-800"
                  >
                    查看状态时间线 →
                  </button>
                )}
              </div>
            );
          })}
        </div>
      )}

      {/* Milestone 4: Scheduled Status Tracker Control Strip */}
      {trackerOverview && (
        <div className="rounded-2xl border border-slate-200 bg-white px-5 py-3.5 text-xs shadow-2xs space-y-2">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex flex-wrap items-center gap-3">
              <label className="inline-flex items-center gap-2 font-bold text-slate-900 cursor-pointer">
                <input
                  type="checkbox"
                  checked={trackerOverview.state.enabled}
                  onChange={(e) => handleToggleAutoTracker(e.target.checked)}
                  className="accent-slate-900"
                />
                <span>
                  后台自动状态巡检（每 {trackerOverview.state.interval_hours} 小时 + 关机逾期启动补检）
                </span>
              </label>
              <span className="rounded-full bg-slate-100 px-2.5 py-0.5 text-[11px] text-slate-600">
                在途/已提交项目：{trackerOverview.tracked_programs_count} 个
              </span>
              <span className="inline-flex items-center gap-1 text-[11px] text-slate-500">
                <Clock className="h-3.5 w-3.5" />
                上次巡检：
                {trackerOverview.state.last_poll_at
                  ? trackerOverview.state.last_poll_at.replace("T", " ").slice(0, 16)
                  : "尚未执行"}
              </span>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              {trackerOverview.imap_configured ? (
                <span className="inline-flex items-center gap-1.5 rounded-lg border border-emerald-200 bg-emerald-50 px-2.5 py-1 text-[11px] font-semibold text-emerald-900">
                  <MailCheck className="h-3.5 w-3.5 text-emerald-700" />
                  IMAP 只读监听已就绪：{trackerOverview.imap_account}
                </span>
              ) : (
                onOpenCredentialPrompt && (
                  <button
                    type="button"
                    onClick={() =>
                      onOpenCredentialPrompt({
                        portal_type: "imap_email",
                        portal_key: "imap:applicant-mail",
                        display_name: "申请专用邮箱 IMAP 只读授权码（供状态自动巡检）",
                        portal_url: "imap.qq.com:993",
                      })
                    }
                    className="inline-flex items-center gap-1 rounded-lg border border-blue-200 bg-blue-50 px-2.5 py-1 text-[11px] font-semibold text-blue-800 hover:bg-blue-100"
                  >
                    + 可选配置申请邮箱 IMAP 只读监听
                  </button>
                )
              )}
            </div>
          </div>

          {pollBannerMsg && (
            <div className="rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-1.5 text-[11px] font-medium text-emerald-900">
              ✓ {pollBannerMsg}
            </div>
          )}
          {pollErr && (
            <div className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-1.5 text-[11px] font-medium text-rose-700">
              {pollErr}
            </div>
          )}
        </div>
      )}

      <div className="grid grid-cols-1 gap-6 lg:grid-cols-12">
        {/* LEFT 7 COLS: 8-Stage Application Pipeline Board */}
        <section className="lg:col-span-7 space-y-4">
          <div className="rounded-2xl border border-slate-200 bg-white p-5 shadow-2xs space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <FolderCheck className="h-4 w-4 text-slate-900" />
                <h2 className="text-sm font-bold text-slate-900">
                  申请流水线看板 ({board.length})
                </h2>
              </div>
              <button
                onClick={onJumpToPrograms}
                className="text-xs font-semibold text-blue-700 hover:underline"
              >
                + 从 1,611+ 项目库添加项目
              </button>
            </div>

            {/* 8-Stage Filter Pills */}
            <div className="flex flex-wrap items-center gap-1.5 text-xs">
              <button
                onClick={() => setStageFilter("ALL")}
                className={`rounded-full px-3 py-1 font-semibold transition ${
                  stageFilter === "ALL"
                    ? "bg-slate-900 text-amber-300"
                    : "bg-slate-100 text-slate-600 hover:bg-slate-200"
                }`}
              >
                全部 ({board.length})
              </button>
              {PIPELINE_STAGE_OPTIONS.map((st) => {
                const cnt = board.filter((x) => normalizeStage(x.status) === st.id).length;
                return (
                  <button
                    key={st.id}
                    onClick={() => setStageFilter(st.id)}
                    className={`rounded-full px-2.5 py-1 font-medium transition ${
                      stageFilter === st.id
                        ? "bg-slate-900 text-amber-300"
                        : "bg-slate-100 text-slate-600 hover:bg-slate-200"
                    }`}
                  >
                    {st.label} ({cnt})
                  </button>
                );
              })}
            </div>

            {/* Project Cards */}
            {filteredBoard.length === 0 ? (
              <div className="rounded-2xl border border-dashed border-slate-200 p-10 text-center text-xs text-slate-400">
                当前阶段暂无候选项目。你可在「规划向导」一键导入冲刺/主申/保底组合，或在「项目库」收藏心仪项目。
              </div>
            ) : (
              <div className="space-y-3">
                {filteredBoard.map((it) => {
                  const tInfo = TIER_BADGES[it.tier || "undecided"] || TIER_BADGES.undecided;
                  const sInfo = STAGE_META[it.status] || STAGE_META.preparing;
                  const title =
                    it.label ||
                    (it.university && it.name
                      ? `${it.university} — ${it.name}`
                      : it.program_id);

                  const latestEv = trackerOverview?.latest_events_by_program?.[it.program_id];
                  const cardHighlightCls =
                    it.status === "action_required"
                      ? "border-rose-300 bg-rose-50/45 hover:border-rose-500"
                      : it.status === "admitted"
                      ? "border-emerald-300 bg-emerald-50/45 hover:border-emerald-500"
                      : "border-slate-200 bg-slate-50/60 hover:border-slate-400";

                  return (
                    <div
                      key={it.program_id}
                      className={`rounded-xl border p-4 transition hover:bg-white space-y-2.5 ${cardHighlightCls}`}
                    >
                      <div className="flex items-start justify-between gap-2">
                        <div className="space-y-1">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span
                              className={`rounded border px-2 py-0.5 text-[10px] font-semibold ${tInfo.cls}`}
                            >
                              {tInfo.label}
                            </span>
                            <span
                              className={`rounded-full border px-2 py-0.5 text-[10px] font-semibold ${sInfo.badgeCls}`}
                            >
                              {sInfo.label}
                            </span>
                            <span className="font-mono text-[10px] text-slate-400">
                              {it.program_id}
                            </span>
                          </div>
                          <h3 className="text-sm font-bold text-slate-900">{title}</h3>
                        </div>

                        <button
                          onClick={() =>
                            onMutateShortlist({
                              action: "remove",
                              program_id: it.program_id,
                            })
                          }
                          title="移出看板"
                          className="rounded-lg p-1 text-slate-400 hover:bg-rose-50 hover:text-rose-600"
                        >
                          <Trash2 className="h-4 w-4" />
                        </button>
                      </div>

                      {latestEv && (
                        <button
                          type="button"
                          onClick={() => onOpenProgramDrawer(it, "timeline")}
                          className="flex w-full items-center justify-between gap-2 rounded-lg border border-slate-200/80 bg-white/85 px-2.5 py-1.5 text-left text-[11px] hover:border-slate-400"
                        >
                          <span className="truncate font-medium text-slate-700">
                            最新动态：{latestEv.summary || STAGE_META[latestEv.stage]?.label}
                          </span>
                          <span className="shrink-0 font-mono text-[10px] text-slate-400">
                            {latestEv.source_channel === "portal_poll"
                              ? "门户巡检"
                              : latestEv.source_channel === "imap_email"
                              ? "IMAP邮件"
                              : "时间线"}{" "}
                            · {latestEv.detected_at.slice(5, 16).replace("T", " ")}
                          </span>
                        </button>
                      )}

                      {it.notes && (
                        <p className="text-xs text-slate-500 line-clamp-2">{it.notes}</p>
                      )}

                      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-200/70 pt-2.5 text-xs">
                        <div className="flex items-center gap-2">
                          <select
                            value={normalizeStage(it.status)}
                            onChange={(e) =>
                              onMutateShortlist({
                                action: "update",
                                program_id: it.program_id,
                                status: e.target.value as ApplicationStage,
                              })
                            }
                            className="rounded-lg border border-slate-300 bg-white px-2 py-1 text-[11px] font-medium"
                          >
                            {PIPELINE_STAGE_OPTIONS.map((st) => (
                              <option key={st.id} value={st.id}>
                                阶段：{st.label}
                              </option>
                            ))}
                          </select>
                          {it.url && (
                            <a
                              href={it.url}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="inline-flex items-center gap-1 text-[11px] text-slate-500 hover:text-slate-900"
                            >
                              <ExternalLink className="h-3 w-3" />
                              官网
                            </a>
                          )}
                        </div>

                        <button
                          onClick={() => onOpenProgramDrawer(it)}
                          className="inline-flex items-center gap-1.5 rounded-xl bg-slate-900 px-3.5 py-1.5 text-xs font-semibold text-amber-400 hover:bg-slate-800"
                        >
                          <Layers className="h-3.5 w-3.5" />
                          材料清单与网申预检
                        </button>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        </section>

        {/* RIGHT 5 COLS: Local Multi-Version PDF Document Library */}
        <aside className="lg:col-span-5 space-y-4">
          <div className="rounded-2xl border border-slate-200 bg-white p-5 shadow-2xs space-y-4">
            <div className="flex items-center gap-2">
              <FilePlus2 className="h-4 w-4 text-blue-600" />
              <h2 className="text-sm font-bold text-slate-900">
                本地 PDF 申请材料库 ({documents.length})
              </h2>
            </div>

            {/* Upload Form */}
            <div className="rounded-xl border border-slate-200 bg-slate-50/70 p-3.5 space-y-3 text-xs">
              <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                <div className="sm:col-span-2">
                  <label className="font-semibold text-slate-700">材料分类</label>
                  <select
                    value={selectedDocType}
                    onChange={(e) => setSelectedDocType(e.target.value)}
                    className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5"
                  >
                    {(docTypes.length > 0
                      ? docTypes
                      : [
                          { id: "passport", label: "护照个人信息页 (Passport)", default_scope: "common" },
                          { id: "aps_cert", label: "APS 审核证书 / 豁免证明", default_scope: "common" },
                          { id: "transcript", label: "官方中英文成绩单与评分说明", default_scope: "common" },
                          { id: "degree_certificate", label: "在读证明 / 毕业证学位证", default_scope: "common" },
                          { id: "cv", label: "表格式英文学术简历 (Tabular CV)", default_scope: "common" },
                          { id: "language_cert", label: "语言标化成绩单 (IELTS / TOEFL)", default_scope: "common" },
                          { id: "motivation_letter", label: "动机信 (Motivation Letter)", default_scope: "program_specific" },
                          { id: "module_handbook", label: "英文课程描述 / 模块手册", default_scope: "program_specific" },
                          { id: "vpd", label: "uni-assist VPD 预审文件", default_scope: "program_specific" },
                        ]
                    ).map((t) => (
                      <option key={t.id} value={t.id}>
                        {t.label}
                      </option>
                    ))}
                  </select>
                </div>

                <div>
                  <label className="font-semibold text-slate-700">版本标识</label>
                  <input
                    type="text"
                    value={versionTag}
                    onChange={(e) => setVersionTag(e.target.value)}
                    placeholder="如 v1 / TUD专版"
                    className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5"
                  />
                </div>

                <div>
                  <label className="font-semibold text-slate-700">适用项目范围</label>
                  <select
                    value={targetProgramId}
                    onChange={(e) => setTargetProgramId(e.target.value)}
                    className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5"
                  >
                    <option value="">通用共享（跨项目自动匹配）</option>
                    {board.map((b) => (
                      <option key={b.program_id} value={b.program_id}>
                        专属：{b.label || b.name || b.program_id}
                      </option>
                    ))}
                  </select>
                </div>

                <div className="sm:col-span-2">
                  <label className="font-semibold text-slate-700">自定义备注名称（可选）</label>
                  <input
                    type="text"
                    value={customLabel}
                    onChange={(e) => setCustomLabel(e.target.value)}
                    placeholder="留空则按材料分类与文件名自动命名"
                    className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5"
                  />
                </div>
              </div>

              <label className="flex cursor-pointer items-center justify-center gap-2 rounded-xl bg-slate-900 px-4 py-2.5 font-semibold text-amber-400 hover:bg-slate-800">
                <Upload className="h-4 w-4" />
                <span>{uploading ? "正在校验 PDF 魔数并计算 SHA-256…" : "选择本地 PDF 上传入库"}</span>
                <input
                  type="file"
                  accept="application/pdf,.pdf"
                  disabled={uploading}
                  className="hidden"
                  onChange={(e) => {
                    const f = e.target.files?.[0];
                    if (f) handleFileUpload(f);
                    e.currentTarget.value = "";
                  }}
                />
              </label>

              {uploadMsg && (
                <div className="rounded-lg bg-emerald-50 border border-emerald-200 px-2.5 py-1.5 text-[11px] font-medium text-emerald-900">
                  ✓ {uploadMsg}
                </div>
              )}
              {uploadErr && (
                <div className="rounded-lg bg-rose-50 border border-rose-200 px-2.5 py-1.5 text-[11px] font-medium text-rose-700">
                  {uploadErr}
                </div>
              )}
            </div>

            {/* Filter & Stored PDFs List */}
            <div className="space-y-2.5 text-xs">
              <div className="flex items-center justify-between">
                <span className="font-semibold text-slate-700">已归档材料列表</span>
                <select
                  value={docFilterType}
                  onChange={(e) => setDocFilterType(e.target.value)}
                  className="rounded-lg border border-slate-200 px-2 py-1 text-[11px]"
                >
                  <option value="ALL">全部分类 ({documents.length})</option>
                  {docTypes.map((t) => (
                    <option key={t.id} value={t.id}>
                      {t.label}
                    </option>
                  ))}
                </select>
              </div>

              {filteredDocs.length === 0 ? (
                <div className="rounded-xl border border-dashed border-slate-200 p-6 text-center text-slate-400">
                  <FileText className="mx-auto h-5 w-5 mb-1.5 text-slate-300" />
                  本地材料库为空，上传 PDF 后将保存在本机 <code>data/documents/</code> 下并自动关联项目清单。
                </div>
              ) : (
                <div className="space-y-2 max-h-[50vh] overflow-y-auto pr-1">
                  {filteredDocs.map((d) => (
                    <div
                      key={d.doc_id}
                      className="rounded-xl border border-slate-200 bg-white p-3 space-y-1.5"
                    >
                      <div className="flex items-start justify-between gap-2">
                        <div>
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span className="rounded bg-slate-900 px-1.5 py-0.5 text-[10px] font-semibold text-amber-300">
                              {d.version_tag}
                            </span>
                            <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-600">
                              {docTypeLabel(d.doc_type)}
                            </span>
                            {d.target_program_id && (
                              <span className="rounded bg-blue-50 px-1.5 py-0.5 text-[10px] font-medium text-blue-700">
                                专属: {d.target_program_id}
                              </span>
                            )}
                          </div>
                          <div className="mt-1 font-bold text-slate-900 line-clamp-1">
                            {d.label}
                          </div>
                        </div>

                        <button
                          onClick={() => handleDeleteDoc(d.doc_id)}
                          title="删除此材料"
                          className="rounded p-1 text-slate-400 hover:bg-rose-50 hover:text-rose-600"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      </div>

                      <div className="flex items-center justify-between text-[11px] text-slate-400">
                        <span className="font-mono">
                          {(d.size_bytes / 1024).toFixed(1)} KB · SHA256:{d.sha256.slice(0, 8)}
                        </span>
                        <a
                          href={getDocumentPreviewUrl(d.doc_id)}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="inline-flex items-center gap-1 font-semibold text-blue-700 hover:underline"
                        >
                          <ExternalLink className="h-3 w-3" />
                          在线预览
                        </a>
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>
        </aside>
      </div>
    </div>
  );
}
