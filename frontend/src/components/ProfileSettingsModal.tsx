import { useEffect, useState } from "react";
import { CheckCircle2, KeyRound, Shield, UserCheck, X } from "lucide-react";
import type { BYOKConfig, ProviderPreset, UserProfile } from "../lib/types";

interface Props {
  open: boolean;
  initialTab?: "api" | "profile";
  onClose: () => void;
  presets: ProviderPreset[];
  serverHasDefaultKey: boolean;
  config: BYOKConfig;
  onSaveConfig: (c: BYOKConfig) => void;
  profile: UserProfile;
  onSaveProfile: (p: UserProfile) => void;
}

export function ProfileSettingsModal({
  open,
  initialTab,
  onClose,
  presets,
  serverHasDefaultKey,
  config,
  onSaveConfig,
  profile,
  onSaveProfile,
}: Props) {
  const [tab, setTab] = useState<"api" | "profile">("api");
  const [draftCfg, setDraftCfg] = useState<BYOKConfig>(config);
  const [draftProf, setDraftProf] = useState<UserProfile>(profile);
  const [savedToast, setSavedToast] = useState(false);

  // Sync fresh props every time modal opens so Wizard/Agent updates are never overwritten!
  useEffect(() => {
    if (open) {
      setDraftCfg(config);
      setDraftProf(profile);
      if (initialTab) {
        setTab(initialTab);
      }
    }
  }, [open, initialTab, config, profile]);

  if (!open) return null;

  const applyPreset = (p: ProviderPreset) => {
    setDraftCfg((prev) => ({
      ...prev,
      preset_id: p.id,
      llm_base_url: p.llm_base_url,
      llm_model: p.llm_model,
      fast_llm_model: p.fast_llm_model || "",
      rag_base_url: p.rag_base_url,
      embed_model: p.embed_model,
      rerank_model: p.rerank_model,
      rag_provider: p.supports_rag_api ? "api" : prev.rag_provider || "auto",
    }));
  };

  const handleSave = () => {
    onSaveConfig(draftCfg);
    onSaveProfile(draftProf);
    setSavedToast(true);
    window.setTimeout(() => {
      setSavedToast(false);
      onClose();
    }, 500);
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/45 p-4 backdrop-blur-[1px]">
      <div className="w-full max-w-2xl rounded-2xl bg-white shadow-2xl border border-slate-200 overflow-hidden">
        <div className="flex items-center justify-between border-b border-slate-200 px-6 py-4">
          <div className="flex items-center gap-3">
            <button
              onClick={() => setTab("api")}
              className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-semibold transition ${
                tab === "api" ? "bg-slate-900 text-white" : "text-slate-600 hover:bg-slate-100"
              }`}
            >
              <KeyRound className="h-3.5 w-3.5" />
              大模型与检索 API (BYOK)
            </button>
            <button
              onClick={() => setTab("profile")}
              className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-semibold transition ${
                tab === "profile" ? "bg-slate-900 text-white" : "text-slate-600 hover:bg-slate-100"
              }`}
            >
              <UserCheck className="h-3.5 w-3.5" />
              我的个人申请档案
            </button>
          </div>
          <button
            onClick={onClose}
            className="rounded-lg p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700"
          >
            <X className="h-5 w-5" />
          </button>
        </div>

        <div className="max-h-[72vh] overflow-y-auto p-6 space-y-4">
          {tab === "api" ? (
            <>
              <div className="flex items-start gap-2.5 rounded-xl border border-emerald-200 bg-emerald-50/70 p-3.5 text-xs text-emerald-950">
                <Shield className="h-4 w-4 shrink-0 text-emerald-700 mt-0.5" />
                <div>
                  <strong>隐私安全承诺：</strong>你在此处填写的 API Key 仅保存在你当前浏览器的{" "}
                  <code>localStorage</code> 中，随单次请求加密传输，服务端绝不落盘或写入日志。
                  {serverHasDefaultKey && (
                    <span className="mt-1 block font-medium text-emerald-800">
                      ✓ 当前后端 `.env` 已配置默认公共 Key，留空亦可直接对话。
                    </span>
                  )}
                </div>
              </div>

              <div>
                <label className="block text-xs font-semibold text-slate-700 mb-2">
                  1. 一键选择主流服务商预设
                </label>
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                  {presets.map((p) => (
                    <button
                      key={p.id}
                      onClick={() => applyPreset(p)}
                      className={`rounded-xl border p-2.5 text-left text-xs transition ${
                        draftCfg.preset_id === p.id
                          ? "border-slate-900 bg-slate-900 text-white"
                          : "border-slate-200 hover:border-slate-400 text-slate-700"
                      }`}
                    >
                      <div className="font-semibold">{p.name}</div>
                      <div
                        className={`mt-0.5 truncate text-[11px] ${
                          draftCfg.preset_id === p.id ? "text-slate-300" : "text-slate-400"
                        }`}
                      >
                        {p.llm_model}
                      </div>
                    </button>
                  ))}
                </div>
              </div>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 text-xs">
                <div className="sm:col-span-2">
                  <label className="font-medium text-slate-700">LLM API Key</label>
                  <input
                    type="password"
                    value={draftCfg.llm_api_key || ""}
                    onChange={(e) => setDraftCfg({ ...draftCfg, llm_api_key: e.target.value })}
                    placeholder={
                      serverHasDefaultKey
                        ? "留空则使用服务端 .env 默认 Key"
                        : "sk-...（粘贴 SiliconFlow / DeepSeek / OpenAI Key）"
                    }
                    className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm font-mono"
                  />
                </div>

                <div>
                  <label className="font-medium text-slate-700">LLM Base URL</label>
                  <input
                    value={draftCfg.llm_base_url || ""}
                    onChange={(e) => setDraftCfg({ ...draftCfg, llm_base_url: e.target.value })}
                    placeholder="https://api.siliconflow.cn/v1"
                    className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-xs font-mono"
                  />
                </div>

                <div>
                  <label className="font-medium text-slate-700">主模型名称 (Main Model)</label>
                  <input
                    value={draftCfg.llm_model || ""}
                    onChange={(e) => setDraftCfg({ ...draftCfg, llm_model: e.target.value })}
                    placeholder="deepseek-ai/DeepSeek-V3"
                    className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-xs font-mono"
                  />
                </div>

                <div className="sm:col-span-2">
                  <label className="font-medium text-slate-700">
                    轻量快模型 (Fast Model，可选：用于路由/改写/滚动摘要提速，留空自动复用主模型)
                  </label>
                  <input
                    value={draftCfg.fast_llm_model || ""}
                    onChange={(e) => setDraftCfg({ ...draftCfg, fast_llm_model: e.target.value })}
                    placeholder="可选，如 Qwen/Qwen2.5-7B-Instruct 或 gpt-4.1-nano"
                    className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-xs font-mono"
                  />
                </div>

                <div>
                  <label className="font-medium text-slate-700">知识库检索与重排模式</label>
                  <select
                    value={draftCfg.rag_provider || "auto"}
                    onChange={(e) =>
                      setDraftCfg({
                        ...draftCfg,
                        rag_provider: e.target.value as BYOKConfig["rag_provider"],
                      })
                    }
                    className="mt-1 w-full rounded-xl border border-slate-200 bg-white px-3 py-2 text-xs"
                  >
                    <option value="auto">智能自动（优先云端 API → 已缓存本地模型 → 极速 BM25）</option>
                    <option value="api">云端 Embedding + Rerank API（0MB 本地下载）</option>
                    <option value="bm25">极速纯词法 BM25 + 结构化库（零额外延迟）</option>
                    <option value="local">本地 PyTorch bge-m3 模型（需已下载权重）</option>
                  </select>
                </div>

                <div>
                  <label className="font-medium text-slate-700">
                    检索 API Key（如用 SiliconFlow 可留空自动复用）
                  </label>
                  <input
                    type="password"
                    value={draftCfg.rag_api_key || ""}
                    onChange={(e) => setDraftCfg({ ...draftCfg, rag_api_key: e.target.value })}
                    placeholder="可选：单独指定 SiliconFlow / Jina Key"
                    className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-xs font-mono"
                  />
                </div>
              </div>
            </>
          ) : (
            <div className="space-y-3 text-xs">
              <p className="text-slate-500">
                你的申请背景保存在本地浏览器中，对话时 AI 顾问会自动结合该背景为你评估匹配度，并在聊天中自动补充更新。
              </p>
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div>
                  <label className="font-medium text-slate-700">
                    护照拼音名 (Given Name / Vorname)
                  </label>
                  <input
                    value={String(draftProf.given_name || "")}
                    onChange={(e) =>
                      setDraftProf({ ...draftProf, given_name: e.target.value })
                    }
                    placeholder="如：Xiaoming（HISinOne 首次自助注册必填）"
                    className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm"
                  />
                </div>
                <div>
                  <label className="font-medium text-slate-700">
                    护照拼音姓 (Family Name / Nachname)
                  </label>
                  <input
                    value={String(draftProf.family_name || "")}
                    onChange={(e) =>
                      setDraftProf({ ...draftProf, family_name: e.target.value })
                    }
                    placeholder="如：Zhang（与护照一致，高校注册后通常锁定）"
                    className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm"
                  />
                </div>
                <div>
                  <label className="font-medium text-slate-700">本科院校 / 专业</label>
                  <input
                    value={String(draftProf.major || "")}
                    onChange={(e) => setDraftProf({ ...draftProf, major: e.target.value })}
                    placeholder="如：双非 / 211 计算机科学与技术"
                    className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm"
                  />
                </div>
                <div>
                  <label className="font-medium text-slate-700">当前均分 / GPA</label>
                  <input
                    value={String(draftProf.gpa_score || "")}
                    onChange={(e) => setDraftProf({ ...draftProf, gpa_score: e.target.value })}
                    placeholder="如：85.5 / 100（最低及格 60）"
                    className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm"
                  />
                </div>
                <div>
                  <label className="font-medium text-slate-700">英语 / 德语成绩</label>
                  <input
                    value={String(draftProf.language_score || "")}
                    onChange={(e) =>
                      setDraftProf({ ...draftProf, language_score: e.target.value })
                    }
                    placeholder="如：雅思 7.0（小分6.0）/ 暂无"
                    className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm"
                  />
                </div>
                <div>
                  <label className="font-medium text-slate-700">APS 审核状态</label>
                  <input
                    value={String(draftProf.aps_status || "")}
                    onChange={(e) => setDraftProf({ ...draftProf, aps_status: e.target.value })}
                    placeholder="如：未报名 / 排队中 / 已通过"
                    className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm"
                  />
                </div>
                <div>
                  <label className="font-medium text-slate-700">目标入学学期</label>
                  <input
                    value={String(draftProf.target_intake || "")}
                    onChange={(e) =>
                      setDraftProf({ ...draftProf, target_intake: e.target.value })
                    }
                    placeholder="如：WS2027"
                    className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm"
                  />
                </div>
                <div>
                  <label className="font-medium text-slate-700">预算与偏好备注</label>
                  <input
                    value={String(draftProf.budget_note || "")}
                    onChange={(e) => setDraftProf({ ...draftProf, budget_note: e.target.value })}
                    placeholder="如：优先免学费州、不考 GRE"
                    className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm"
                  />
                </div>
                <div className="sm:col-span-2">
                  <label className="font-medium text-slate-700">
                    已修核心先修课与学分摘要（供先修课专家评估 ECTS 对齐度）
                  </label>
                  <input
                    value={String(draftProf.core_courses_ects || "")}
                    onChange={(e) =>
                      setDraftProf({ ...draftProf, core_courses_ects: e.target.value })
                    }
                    placeholder="如：高数10学分、线代4、概率论3、离散数学4、自动机与形式语言3、操作系统4"
                    className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm"
                  />
                </div>
              </div>

              <div className="pt-2">
                <button
                  onClick={() => setDraftProf({})}
                  className="text-xs text-rose-600 hover:underline"
                >
                  清空全部个人档案字段
                </button>
              </div>
            </div>
          )}
        </div>

        <div className="flex items-center justify-end gap-3 border-t border-slate-200 bg-slate-50 px-6 py-3.5">
          {savedToast && (
            <span className="inline-flex items-center gap-1 text-xs font-medium text-emerald-700">
              <CheckCircle2 className="h-4 w-4" />
              已保存生效
            </span>
          )}
          <button
            onClick={onClose}
            className="rounded-xl border border-slate-200 bg-white px-4 py-2 text-xs font-medium text-slate-600 hover:bg-slate-100"
          >
            取消
          </button>
          <button
            onClick={handleSave}
            className="rounded-xl bg-slate-900 px-5 py-2 text-xs font-semibold text-white hover:bg-slate-800"
          >
            保存配置
          </button>
        </div>
      </div>
    </div>
  );
}
