import { storage } from "./storage";
import type {
  AdapterId,
  ApplicationStage,
  AutomationPreflightResponse,
  AutomationRunItem,
  BYOKConfig,
  ChatMessage,
  CredentialMetaItem,
  DocumentItem,
  DocumentTypeOption,
  EngineType,
  GroundingStatusInfo,
  HealthInfo,
  IntakeFeasibilityInfo,
  PortalType,
  ProgramChecklistResponse,
  ProgramItem,
  ProgramStats,
  ProviderPreset,
  ShortlistBoardItem,
  StatusEventItem,
  StatusPollResultResponse,
  StatusTrackerOverviewResponse,
  SubjectCategory,
  ThreadSummaryItem,
  UpcomingIntakeOption,
  UserProfile,
  VaultStatusInfo,
  WizardAnswers,
  WizardDiagnosis,
} from "./types";

function wsHeaders(extra?: Record<string, string>): Record<string, string> {
  return {
    "X-Workspace-Id": storage.getWorkspaceId(),
    ...extra,
  };
}

export interface StreamCallbacks {
  onStatus?: (name: string, text: string) => void;
  onThinking?: (name: string, delta: string) => void;
  onSpecialistStatus?: (
    name: string,
    info: { label?: string; status?: string; reason?: string },
    durationMs?: number | null
  ) => void;
  onToolCall?: (name: string, args: unknown) => void;
  onToolResult?: (name: string, content: string, durationMs?: number | null) => void;
  onCitations?: (items: unknown[]) => void;
  onProfileUpdate?: (profile: UserProfile) => void;
  onBoardUpdate?: (board: ShortlistBoardItem[]) => void;
  onToken?: (delta: string) => void;
  onGroundingStatus?: (verdict: GroundingStatusInfo) => void;
  onThreadMeta?: (meta: { thread_id: string; total_seq?: number }) => void;
  onTrace?: (trace: unknown) => void;
  onError?: (code: string, message: string) => void;
}

export async function streamChat(
  params: {
    message: string;
    threadId?: string;
    history: ChatMessage[];
    profile: UserProfile;
    board?: ShortlistBoardItem[];
    engine: EngineType;
    config: BYOKConfig;
    signal?: AbortSignal;
  },
  cb: StreamCallbacks
): Promise<void> {
  const cleanHistory = params.history
    .filter((m) => !m.isError && m.content.trim().length > 0)
    .slice(-16)
    .map((m) => ({ role: m.role, content: m.content }));

  const wsId = storage.getWorkspaceId();
  const res = await fetch("/api/chat/stream", {
    method: "POST",
    headers: wsHeaders({ "Content-Type": "application/json" }),
    signal: params.signal,
    body: JSON.stringify({
      message: params.message,
      workspace_id: wsId,
      thread_id: params.threadId || undefined,
      history: cleanHistory,
      profile: params.profile,
      board: params.board || [],
      engine: params.engine,
      config: {
        llm_api_key: params.config.llm_api_key || undefined,
        llm_base_url: params.config.llm_base_url || undefined,
        llm_model: params.config.llm_model || undefined,
        fast_llm_model: params.config.fast_llm_model || undefined,
        rag_provider: params.config.rag_provider || "auto",
        rag_api_key: params.config.rag_api_key || undefined,
        rag_base_url: params.config.rag_base_url || undefined,
        embed_model: params.config.embed_model || undefined,
        rerank_model: params.config.rerank_model || undefined,
      },
    }),
  });

  if (!res.ok || !res.body) {
    throw new Error(`请求失败 (${res.status})`);
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const parts = buffer.split("\n\n");
    buffer = parts.pop() || "";

    for (const block of parts) {
      const line = block.split("\n").find((l) => l.startsWith("data: "));
      if (!line) continue;
      try {
        const ev = JSON.parse(line.slice(6));
        switch (ev.kind) {
          case "status":
            cb.onStatus?.(ev.name || "", String(ev.content || ""));
            break;
          case "thinking":
            cb.onThinking?.(ev.name || "", String(ev.content || ""));
            break;
          case "specialist_status":
            if (ev.content && typeof ev.content === "object") {
              cb.onSpecialistStatus?.(ev.name || "", ev.content, ev.duration_ms);
            }
            break;
          case "tool_call":
            cb.onToolCall?.(ev.name || "", ev.content);
            break;
          case "tool_result":
            cb.onToolResult?.(ev.name || "", String(ev.content || ""), ev.duration_ms);
            break;
          case "citations":
            if (Array.isArray(ev.content)) cb.onCitations?.(ev.content);
            break;
          case "profile_update":
            if (ev.content && typeof ev.content === "object") {
              cb.onProfileUpdate?.(ev.content as UserProfile);
            }
            break;
          case "board_update":
            if (Array.isArray(ev.content)) {
              cb.onBoardUpdate?.(ev.content as ShortlistBoardItem[]);
            }
            break;
          case "token":
            cb.onToken?.(String(ev.content || ""));
            break;
          case "grounding_status":
            if (ev.content && typeof ev.content === "object") {
              cb.onGroundingStatus?.(ev.content as GroundingStatusInfo);
            }
            break;
          case "thread_meta":
            if (ev.content && typeof ev.content === "object") {
              cb.onThreadMeta?.(ev.content);
            }
            break;
          case "trace":
            cb.onTrace?.(ev.content);
            break;
          case "error":
            cb.onError?.(ev.code || "ERROR", String(ev.content || "未知错误"));
            break;
        }
      } catch {
        // skip malformed SSE chunk
      }
    }
  }
}

export async function fetchWorkspaceState(): Promise<{
  workspace_id: string;
  profile: UserProfile;
  board: ShortlistBoardItem[];
  threads: ThreadSummaryItem[];
}> {
  const r = await fetch("/api/workspace", { headers: wsHeaders() });
  if (!r.ok) throw new Error("Failed to load workspace");
  return r.json();
}

export async function syncWorkspaceState(profile: UserProfile, board: ShortlistBoardItem[]) {
  const r = await fetch("/api/workspace", {
    method: "PUT",
    headers: wsHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify({ profile, board }),
  });
  if (!r.ok) throw new Error("Failed to sync workspace");
  return r.json();
}

export async function mutateShortlistApi(payload: {
  action: "add" | "update" | "remove";
  program_id: string;
  university?: string;
  name?: string;
  tier?: ShortlistBoardItem["tier"];
  status?: ShortlistBoardItem["status"];
  notes?: string;
  url?: string;
}): Promise<{ ok: boolean; board: ShortlistBoardItem[] }> {
  const r = await fetch("/api/workspace/shortlist", {
    method: "POST",
    headers: wsHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify(payload),
  });
  if (!r.ok) throw new Error("Failed to mutate shortlist");
  return r.json();
}

export async function createThreadApi(
  title = "新咨询会话",
  seedContext?: string
): Promise<ThreadSummaryItem> {
  const r = await fetch("/api/threads", {
    method: "POST",
    headers: wsHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify({ title, seed_context: seedContext || undefined }),
  });
  if (!r.ok) throw new Error("Failed to create thread");
  return r.json();
}

export async function fetchThreadDetailApi(threadId: string): Promise<{
  thread_id: string;
  title: string;
  rolling_summary: string;
  messages: ChatMessage[];
}> {
  const r = await fetch(`/api/threads/${encodeURIComponent(threadId)}`, {
    headers: wsHeaders(),
  });
  if (!r.ok) throw new Error("Failed to load thread");
  return r.json();
}

export async function deleteThreadApi(threadId: string): Promise<void> {
  await fetch(`/api/threads/${encodeURIComponent(threadId)}`, {
    method: "DELETE",
    headers: wsHeaders(),
  });
}

export async function fetchHealth(): Promise<HealthInfo> {
  const r = await fetch("/api/health");
  if (!r.ok) throw new Error("Failed to load health");
  return r.json();
}

export async function fetchPresets(): Promise<{
  server_has_default_key: boolean;
  defaults: { llm_model: string; fast_llm_model?: string; embed_model: string; rerank_model: string };
  presets: ProviderPreset[];
}> {
  const r = await fetch("/api/presets");
  if (!r.ok) throw new Error("Failed to load presets");
  return r.json();
}

export async function fetchProgramStats(): Promise<ProgramStats> {
  const r = await fetch("/api/programs/stats");
  if (!r.ok) throw new Error("Failed to load stats");
  return r.json();
}

export async function fetchPrograms(filters: {
  keyword?: string;
  university?: string;
  city?: string;
  intake?: string;
  freeOnly?: boolean;
  maxIelts?: number | null;
  grePolicy?: string;
  sourceType?: string;
  limit?: number;
  offset?: number;
}): Promise<{ items: ProgramItem[]; total: number; limit: number; offset: number }> {
  const qs = new URLSearchParams();
  if (filters.keyword) qs.set("keyword", filters.keyword);
  if (filters.university) qs.set("university", filters.university);
  if (filters.city) qs.set("city", filters.city);
  if (filters.intake && filters.intake !== "ALL") qs.set("intake", filters.intake);
  if (filters.freeOnly) qs.set("max_tuition_eur", "0");
  if (filters.maxIelts != null) qs.set("max_ielts", String(filters.maxIelts));
  if (filters.grePolicy && filters.grePolicy !== "ALL") qs.set("gre_policy", filters.grePolicy);
  if (filters.sourceType && filters.sourceType !== "ALL") qs.set("source_type", filters.sourceType);
  qs.set("limit", String(filters.limit ?? 24));
  qs.set("offset", String(filters.offset ?? 0));

  const r = await fetch(`/api/programs?${qs.toString()}`);
  if (!r.ok) throw new Error("Failed to query programs");
  return r.json();
}

export async function convertGradeApi(score: number, maxScore: number, minPass: number) {
  const r = await fetch("/api/toolkit/grade", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ score, max_score: maxScore, min_pass: minPass }),
  });
  if (!r.ok) {
    const err = await r.json().catch(() => ({}));
    throw new Error(err.detail || "换算失败");
  }
  return r.json();
}

export async function calcBlockedAccountApi(months: number) {
  const r = await fetch("/api/toolkit/blocked-account", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ months }),
  });
  return r.json();
}

export async function buildTimelineApi(params: {
  intake: string;
  program_ids: string[];
  has_aps: boolean;
  has_language_score: boolean;
}) {
  const r = await fetch("/api/toolkit/timeline", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(params),
  });
  return r.json();
}

export async function fetchObservability() {
  const r = await fetch("/api/observability", { headers: wsHeaders() });
  if (!r.ok) throw new Error("Failed to load observability");
  return r.json();
}

export async function fetchWizardMeta(): Promise<{
  categories: SubjectCategory[];
  upcoming_intakes: UpcomingIntakeOption[];
}> {
  const r = await fetch("/api/wizard/categories");
  if (!r.ok) throw new Error("Failed to load categories");
  const d = await r.json();
  return {
    categories: d.categories || [],
    upcoming_intakes: d.upcoming_intakes || [],
  };
}

export async function previewWizardPoolApi(answers: WizardAnswers): Promise<{
  matched_count: number;
  relaxed_subject_count: number;
  german_grade: { german_grade: number; label: string; formula: string } | null;
  intake_feasibility?: IntakeFeasibilityInfo;
  sample_universities: string[];
}> {
  const r = await fetch("/api/wizard/preview", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(answers),
  });
  if (!r.ok) throw new Error("Preview failed");
  return r.json();
}

export async function streamWizardEvaluate(
  params: {
    answers: WizardAnswers;
    config: BYOKConfig;
    signal?: AbortSignal;
  },
  cb: {
    onDiagnosis?: (det: WizardDiagnosis) => void;
    onProfileUpdate?: (prof: UserProfile) => void;
    onStatus?: (text: string) => void;
    onCitations?: (items: unknown[]) => void;
    onToken?: (delta: string) => void;
    onTrace?: (tr: unknown) => void;
    onError?: (code: string, message: string) => void;
  }
): Promise<void> {
  const wsId = storage.getWorkspaceId();
  const res = await fetch("/api/wizard/evaluate", {
    method: "POST",
    headers: wsHeaders({ "Content-Type": "application/json" }),
    signal: params.signal,
    body: JSON.stringify({
      answers: params.answers,
      workspace_id: wsId,
      config: {
        llm_api_key: params.config.llm_api_key || undefined,
        llm_base_url: params.config.llm_base_url || undefined,
        llm_model: params.config.llm_model || undefined,
        fast_llm_model: params.config.fast_llm_model || undefined,
        rag_provider: params.config.rag_provider || "auto",
        rag_api_key: params.config.rag_api_key || undefined,
        rag_base_url: params.config.rag_base_url || undefined,
        embed_model: params.config.embed_model || undefined,
        rerank_model: params.config.rerank_model || undefined,
      },
    }),
  });
  if (!res.ok || !res.body) {
    throw new Error(`评估请求失败 (${res.status})`);
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const parts = buffer.split("\n\n");
    buffer = parts.pop() || "";

    for (const block of parts) {
      const line = block.split("\n").find((l) => l.startsWith("data: "));
      if (!line) continue;
      try {
        const ev = JSON.parse(line.slice(6));
        switch (ev.kind) {
          case "diagnosis":
            cb.onDiagnosis?.(ev.content as WizardDiagnosis);
            break;
          case "profile_update":
            if (ev.content) cb.onProfileUpdate?.(ev.content as UserProfile);
            break;
          case "status":
            cb.onStatus?.(String(ev.content || ""));
            break;
          case "citations":
            if (Array.isArray(ev.content)) cb.onCitations?.(ev.content);
            break;
          case "token":
            cb.onToken?.(String(ev.content || ""));
            break;
          case "trace":
            cb.onTrace?.(ev.content);
            break;
          case "error":
            cb.onError?.(ev.code || "ERROR", String(ev.content || ""));
            break;
        }
      } catch {
        // ignore partial chunk
      }
    }
  }
}

// ---------------------------------------------------------------- DeStudy v3 Milestone 1 APIs
async function extractApiError(r: Response, fallback: string): Promise<string> {
  try {
    const body = await r.json();
    if (typeof body?.detail === "string") return body.detail;
    if (body?.detail && typeof body.detail.message === "string") return body.detail.message;
  } catch {
    // ignore parse error
  }
  return `${fallback} (${r.status})`;
}

export async function fetchDocumentTypesApi(): Promise<DocumentTypeOption[]> {
  const r = await fetch("/api/documents/types", { headers: wsHeaders() });
  if (!r.ok) throw new Error(await extractApiError(r, "加载材料分类失败"));
  const d = await r.json();
  return d.types || [];
}

export async function fetchDocumentsApi(params?: {
  docType?: string;
  targetProgramId?: string;
}): Promise<DocumentItem[]> {
  const qs = new URLSearchParams();
  if (params?.docType) qs.set("doc_type", params.docType);
  if (params?.targetProgramId) qs.set("target_program_id", params.targetProgramId);
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  const r = await fetch(`/api/documents${suffix}`, { headers: wsHeaders() });
  if (!r.ok) throw new Error(await extractApiError(r, "加载本地材料库失败"));
  const d = await r.json();
  return d.items || [];
}

export async function uploadDocumentApi(params: {
  file: File;
  docType: string;
  label?: string;
  versionTag?: string;
  targetProgramId?: string;
  autoBind?: boolean;
}): Promise<{ document: DocumentItem; auto_bound_items: number }> {
  const fd = new FormData();
  fd.append("file", params.file);
  fd.append("doc_type", params.docType);
  fd.append("label", params.label || "");
  fd.append("version_tag", params.versionTag || "v1");
  fd.append("target_program_id", params.targetProgramId || "");
  fd.append("auto_bind", String(params.autoBind ?? true));

  const r = await fetch("/api/documents", {
    method: "POST",
    headers: wsHeaders(),
    body: fd,
  });
  if (!r.ok) throw new Error(await extractApiError(r, "上传 PDF 失败"));
  return r.json();
}

export async function deleteDocumentApi(docId: string): Promise<void> {
  const r = await fetch(`/api/documents/${encodeURIComponent(docId)}`, {
    method: "DELETE",
    headers: wsHeaders(),
  });
  if (!r.ok) throw new Error(await extractApiError(r, "删除材料失败"));
}

export function getDocumentPreviewUrl(docId: string): string {
  const wsId = encodeURIComponent(storage.getWorkspaceId());
  return `/api/documents/${encodeURIComponent(docId)}/file?workspace_id=${wsId}`;
}

export async function fetchProgramChecklistApi(
  programId: string
): Promise<ProgramChecklistResponse> {
  const r = await fetch(`/api/checklists/${encodeURIComponent(programId)}`, {
    headers: wsHeaders(),
  });
  if (!r.ok) throw new Error(await extractApiError(r, "加载项目材料清单失败"));
  return r.json();
}

export async function generateProgramChecklistApi(
  programId: string,
  forceReset = false
): Promise<ProgramChecklistResponse> {
  const r = await fetch(`/api/checklists/${encodeURIComponent(programId)}/generate`, {
    method: "POST",
    headers: wsHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify({ force_reset: forceReset }),
  });
  if (!r.ok) throw new Error(await extractApiError(r, "同步材料清单失败"));
  return r.json();
}

export async function bindChecklistItemApi(
  programId: string,
  itemId: string,
  payload: { doc_id: string | null; waived?: boolean }
): Promise<ProgramChecklistResponse> {
  const r = await fetch(
    `/api/checklists/${encodeURIComponent(programId)}/items/${encodeURIComponent(itemId)}/bind`,
    {
      method: "PUT",
      headers: wsHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify(payload),
    }
  );
  if (!r.ok) throw new Error(await extractApiError(r, "绑定材料失败"));
  return r.json();
}

export async function addCustomChecklistItemApi(
  programId: string,
  payload: {
    title: string;
    doc_type?: string;
    scope?: "common" | "program_specific";
    requirement_note?: string;
    required?: boolean;
    max_size_mb?: number;
  }
): Promise<ProgramChecklistResponse> {
  const r = await fetch(`/api/checklists/${encodeURIComponent(programId)}/items`, {
    method: "POST",
    headers: wsHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify(payload),
  });
  if (!r.ok) throw new Error(await extractApiError(r, "新增清单项失败"));
  return r.json();
}

export async function fetchCredentialsApi(): Promise<{
  workspace_id: string;
  vault_backend: "keyring" | "aes256gcm_file";
  vault: VaultStatusInfo;
  items: CredentialMetaItem[];
}> {
  const r = await fetch("/api/credentials", { headers: wsHeaders() });
  if (!r.ok) throw new Error(await extractApiError(r, "加载安全凭证元数据失败"));
  return r.json();
}

export async function upsertCredentialApi(payload: {
  portal_type: PortalType;
  portal_key: string;
  display_name?: string;
  portal_url?: string;
  login_account: string;
  secret: string;
  resume_run_id?: string;
  auto_launch_resumed?: boolean;
}): Promise<{
  ok: boolean;
  operation: "created" | "updated";
  credential: CredentialMetaItem;
  resumed_run: AutomationRunItem | null;
}> {
  const r = await fetch("/api/credentials", {
    method: "POST",
    headers: wsHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify(payload),
  });
  if (!r.ok) throw new Error(await extractApiError(r, "保存加密凭证失败"));
  return r.json();
}

export async function deleteCredentialApi(credentialId: string): Promise<void> {
  const r = await fetch(`/api/credentials/${encodeURIComponent(credentialId)}`, {
    method: "DELETE",
    headers: wsHeaders(),
  });
  if (!r.ok) throw new Error(await extractApiError(r, "销毁凭证失败"));
}

export async function fetchAutomationPreflightApi(
  programId: string
): Promise<AutomationPreflightResponse> {
  const r = await fetch(`/api/automation/preflight/${encodeURIComponent(programId)}`, {
    headers: wsHeaders(),
  });
  if (!r.ok) throw new Error(await extractApiError(r, "执行网申预检失败"));
  return r.json();
}

export async function createAutomationRunApi(params: {
  program_id: string;
  adapter_id?: AdapterId;
  headless?: boolean;
  config?: BYOKConfig;
}): Promise<{
  run: AutomationRunItem;
  required_credential_prompt: AutomationPreflightResponse["detected_portal"] | null;
  safety_gate: string;
}> {
  const bodyPayload: Record<string, unknown> = {
    program_id: params.program_id,
    adapter_id: params.adapter_id,
    headless: params.headless,
  };
  if (params.config) {
    bodyPayload.config = {
      llm_api_key: params.config.llm_api_key || undefined,
      llm_base_url: params.config.llm_base_url || undefined,
      llm_model: params.config.llm_model || undefined,
      fast_llm_model: params.config.fast_llm_model || undefined,
    };
  }
  const r = await fetch("/api/automation/runs", {
    method: "POST",
    headers: wsHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify(bodyPayload),
  });
  if (!r.ok) throw new Error(await extractApiError(r, "启动网申任务失败"));
  return r.json();
}

export async function fetchAutomationRunDetailApi(
  runId: string
): Promise<AutomationRunItem> {
  const r = await fetch(`/api/automation/runs/${encodeURIComponent(runId)}`, {
    headers: wsHeaders(),
  });
  if (!r.ok) throw new Error(await extractApiError(r, "加载运行详情失败"));
  return r.json();
}

export async function resumeAutomationRunApi(
  runId: string,
  params?: { note?: string; headless?: boolean; config?: BYOKConfig }
): Promise<{ ok: boolean; run: AutomationRunItem }> {
  const bodyPayload: Record<string, unknown> = {
    note: params?.note || "",
    headless: params?.headless,
  };
  if (params?.config) {
    bodyPayload.config = {
      llm_api_key: params.config.llm_api_key || undefined,
      llm_base_url: params.config.llm_base_url || undefined,
      llm_model: params.config.llm_model || undefined,
      fast_llm_model: params.config.fast_llm_model || undefined,
    };
  }
  const r = await fetch(`/api/automation/runs/${encodeURIComponent(runId)}/resume`, {
    method: "POST",
    headers: wsHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify(bodyPayload),
  });
  if (!r.ok) throw new Error(await extractApiError(r, "恢复自动化运行失败"));
  return r.json();
}

export async function cancelAutomationRunApi(
  runId: string,
  reason = "用户主动终止了本次自动化运行"
): Promise<{ ok: boolean; run: AutomationRunItem }> {
  const r = await fetch(`/api/automation/runs/${encodeURIComponent(runId)}/cancel`, {
    method: "POST",
    headers: wsHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify({ reason }),
  });
  if (!r.ok) throw new Error(await extractApiError(r, "取消自动化运行失败"));
  return r.json();
}

export function getAutomationScreenshotUrl(runId: string, bustCache = ""): string {
  const wsId = encodeURIComponent(storage.getWorkspaceId());
  const v = bustCache ? `&t=${encodeURIComponent(bustCache)}` : "";
  return `/api/automation/runs/${encodeURIComponent(runId)}/screenshot?workspace_id=${wsId}${v}`;
}

export async function streamAutomationRunEvents(
  runId: string,
  cb: {
    onRunStatus?: (run: AutomationRunItem) => void;
    onStepProgress?: (step: string, message: string) => void;
    onInterrupt?: (
      reason: "need_credential" | "need_captcha" | "need_payment" | "ready_for_user_submit",
      content: Record<string, unknown>
    ) => void;
    onError?: (message: string) => void;
  },
  signal?: AbortSignal
): Promise<void> {
  const r = await fetch(
    `/api/automation/runs/${encodeURIComponent(runId)}/events?follow=true`,
    {
      headers: wsHeaders(),
      signal,
    }
  );
  if (!r.ok || !r.body) {
    throw new Error(await extractApiError(r, "订阅自动化实时状态流失败"));
  }

  const reader = r.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const parts = buffer.split("\n\n");
    buffer = parts.pop() || "";

    for (const block of parts) {
      const line = block.split("\n").find((l) => l.startsWith("data: "));
      if (!line) continue;
      try {
        const ev = JSON.parse(line.slice(6));
        if (ev.kind === "run_status" && ev.content) {
          cb.onRunStatus?.(ev.content as AutomationRunItem);
        } else if (ev.kind === "step_progress" && ev.content) {
          cb.onStepProgress?.(
            String(ev.content.step || ""),
            String(ev.content.message || "")
          );
        } else if (
          ev.kind === "need_credential" ||
          ev.kind === "need_captcha" ||
          ev.kind === "need_payment" ||
          ev.kind === "ready_for_user_submit"
        ) {
          cb.onInterrupt?.(ev.kind, (ev.content || {}) as Record<string, unknown>);
        } else if (ev.kind === "error") {
          cb.onError?.(String(ev.content || "运行异常"));
        }
      } catch {
        // ignore malformed frame
      }
    }
  }
}

export async function fetchAutomationRunsApi(
  programId?: string
): Promise<AutomationRunItem[]> {
  const qs = programId ? `?program_id=${encodeURIComponent(programId)}` : "";
  const r = await fetch(`/api/automation/runs${qs}`, { headers: wsHeaders() });
  if (!r.ok) throw new Error(await extractApiError(r, "加载运行记录失败"));
  const d = await r.json();
  return d.items || [];
}

export async function confirmHumanSubmittedApi(
  runId: string,
  note = ""
): Promise<{
  ok: boolean;
  run: AutomationRunItem;
  board: ShortlistBoardItem[];
  status_event: StatusEventItem;
}> {
  const r = await fetch(`/api/automation/runs/${encodeURIComponent(runId)}/confirm-submitted`, {
    method: "POST",
    headers: wsHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify({ confirmed_by_human: true, note }),
  });
  if (!r.ok) throw new Error(await extractApiError(r, "确认提交失败"));
  return r.json();
}

export async function fetchStatusEventsApi(
  programId: string
): Promise<StatusEventItem[]> {
  const r = await fetch(`/api/status-events/${encodeURIComponent(programId)}`, {
    headers: wsHeaders(),
  });
  if (!r.ok) throw new Error(await extractApiError(r, "加载状态时间线失败"));
  const d = await r.json();
  return d.items || [];
}

export async function createStatusEventApi(
  programId: string,
  payload: {
    stage: ApplicationStage;
    summary?: string;
    source_channel?: "manual" | "automation_gate" | "portal_poll" | "imap_email";
  }
): Promise<{ event: StatusEventItem; board: ShortlistBoardItem[] }> {
  const r = await fetch(`/api/status-events/${encodeURIComponent(programId)}`, {
    method: "POST",
    headers: wsHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify(payload),
  });
  if (!r.ok) throw new Error(await extractApiError(r, "记录状态事件失败"));
  return r.json();
}

export async function fetchStatusTrackerConfigApi(): Promise<StatusTrackerOverviewResponse> {
  const r = await fetch("/api/status-tracker/config", { headers: wsHeaders() });
  if (!r.ok) throw new Error(await extractApiError(r, "加载状态巡检配置失败"));
  return r.json();
}

export async function updateStatusTrackerConfigApi(payload: {
  enabled?: boolean;
  interval_hours?: number;
  portal_polling_enabled?: boolean;
  imap_polling_enabled?: boolean;
}): Promise<StatusTrackerOverviewResponse> {
  const r = await fetch("/api/status-tracker/config", {
    method: "PUT",
    headers: wsHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify(payload),
  });
  if (!r.ok) throw new Error(await extractApiError(r, "更新巡检设置失败"));
  return r.json();
}

export async function triggerManualStatusPollApi(payload?: {
  program_id?: string;
  include_portal?: boolean;
  include_imap?: boolean;
  config?: BYOKConfig;
}): Promise<StatusPollResultResponse> {
  const r = await fetch("/api/status-tracker/poll", {
    method: "POST",
    headers: wsHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify({
      program_id: payload?.program_id || undefined,
      include_portal: payload?.include_portal,
      include_imap: payload?.include_imap,
      config: payload?.config
        ? {
            llm_api_key: payload.config.llm_api_key || undefined,
            llm_base_url: payload.config.llm_base_url || undefined,
            llm_model: payload.config.llm_model || undefined,
            fast_llm_model: payload.config.fast_llm_model || undefined,
          }
        : undefined,
    }),
  });
  if (!r.ok) throw new Error(await extractApiError(r, "执行状态巡检失败"));
  return r.json();
}
