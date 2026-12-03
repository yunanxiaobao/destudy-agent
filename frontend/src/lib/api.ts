import { storage } from "./storage";
import type {
  BYOKConfig,
  ChatMessage,
  EngineType,
  GroundingStatusInfo,
  HealthInfo,
  IntakeFeasibilityInfo,
  ProgramItem,
  ProgramStats,
  ProviderPreset,
  ShortlistBoardItem,
  SubjectCategory,
  ThreadSummaryItem,
  UpcomingIntakeOption,
  UserProfile,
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
