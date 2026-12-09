import { useEffect, useState } from "react";
import {
  HardDrive,
  KeyRound,
  Plus,
  RefreshCw,
  ShieldCheck,
  Trash2,
  X,
} from "lucide-react";
import { deleteCredentialApi, fetchCredentialsApi } from "../lib/api";
import type {
  CredentialMetaItem,
  CredentialPromptContext,
  PortalType,
  VaultStatusInfo,
} from "../lib/types";

interface Props {
  open: boolean;
  onClose: () => void;
  onOpenPromptCard: (ctx: CredentialPromptContext) => void;
  refreshTrigger?: number;
}

const PORTAL_PRESETS: {
  portal_type: PortalType;
  portal_key: string;
  display_name: string;
  portal_url: string;
  badge: string;
}[] = [
  {
    portal_type: "uni-assist",
    portal_key: "uni-assist",
    display_name: "uni-assist (My assist 申请门户)",
    portal_url: "https://my.uni-assist.de",
    badge: "高频统申",
  },
  {
    portal_type: "hisinone",
    portal_key: "hisinone:uni-freiburg",
    display_name: "University of Freiburg · HISinOne 门户",
    portal_url: "https://campus.uni-freiburg.de",
    badge: "HISinOne",
  },
  {
    portal_type: "university_portal",
    portal_key: "portal:custom-uni",
    display_name: "德国高校自建网申门户 (TUMonline / RWTHonline / KIT 等)",
    portal_url: "",
    badge: "高校门户",
  },
  {
    portal_type: "imap_email",
    portal_key: "imap:applicant-mail",
    display_name: "申请专用邮箱 IMAP 只读授权码（供状态巡检）",
    portal_url: "imap.example.com:993",
    badge: "IMAP 邮箱",
  },
];

export function CredentialVaultModal({
  open,
  onClose,
  onOpenPromptCard,
  refreshTrigger = 0,
}: Props) {
  const [vaultInfo, setVaultInfo] = useState<VaultStatusInfo | null>(null);
  const [items, setItems] = useState<CredentialMetaItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState("");
  const [customSchoolSlug, setCustomSchoolSlug] = useState("");

  const reload = async () => {
    setLoading(true);
    setErr("");
    try {
      const res = await fetchCredentialsApi();
      setVaultInfo(res.vault);
      setItems(res.items);
    } catch (ex) {
      setErr(ex instanceof Error ? ex.message : "加载凭证元数据失败");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (open) {
      reload();
    }
  }, [open, refreshTrigger]);

  if (!open) return null;

  const handleDelete = async (cred: CredentialMetaItem) => {
    try {
      await deleteCredentialApi(cred.credential_id);
      await reload();
    } catch (ex) {
      setErr(ex instanceof Error ? ex.message : "删除失败");
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-slate-950/45 backdrop-blur-[1px]">
      <div className="flex h-full w-full max-w-xl flex-col bg-white shadow-2xl border-l border-slate-200">
        {/* Drawer Header */}
        <div className="flex items-center justify-between border-b border-slate-200 px-6 py-4">
          <div className="flex items-center gap-2.5">
            <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-slate-900 text-amber-400">
              <KeyRound className="h-4 w-4" />
            </div>
            <div>
              <h2 className="text-sm font-bold text-slate-900">本机安全凭证保险箱</h2>
              <p className="text-[11px] text-slate-500">
                仅展示账号元数据 · 明文密码与 LLM 100% 物理隔离
              </p>
            </div>
          </div>
          <div className="flex items-center gap-1.5">
            <button
              onClick={reload}
              title="刷新列表"
              className="rounded-lg p-1.5 text-slate-500 hover:bg-slate-100 hover:text-slate-800"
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

        {/* Drawer Body */}
        <div className="flex-1 overflow-y-auto p-6 space-y-5 text-xs">
          {/* Active Encryption Engine Status */}
          <div className="rounded-2xl border border-emerald-200 bg-emerald-50/70 p-4 space-y-1.5">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2 font-bold text-emerald-950">
                <ShieldCheck className="h-4 w-4 text-emerald-700" />
                <span>
                  当前加密存储引擎：
                  {vaultInfo?.active_backend === "keyring"
                    ? "操作系统原生钥匙串 (OS Keychain)"
                    : "本地 AES-256-GCM 加密保险箱"}
                </span>
              </div>
              <span className="rounded-full bg-emerald-200/70 px-2 py-0.5 text-[10px] font-semibold text-emerald-950">
                {vaultInfo?.active_backend || "probing"}
              </span>
            </div>
            <p className="text-[11px] leading-relaxed text-emerald-900/85">
              SQLite 仅保存 <code>credential_id</code> 与登录账号名；密码仅在本地执行器填表瞬间按{" "}
              <code>credential_id</code> 注入密码框，任何 API 响应、日志和 Agent Prompt 均不可见。
            </p>
          </div>

          {/* Quick Add Presets */}
          <div className="space-y-2.5">
            <div className="flex items-center justify-between">
              <h3 className="font-bold text-slate-900">新增 / 更新门户凭证（幂等加密保存）</h3>
            </div>
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              {PORTAL_PRESETS.map((p) => (
                <button
                  key={p.portal_key}
                  onClick={() =>
                    onOpenPromptCard({
                      portal_type: p.portal_type,
                      portal_key:
                        p.portal_key === "portal:custom-uni" && customSchoolSlug.trim()
                          ? `portal:${customSchoolSlug.trim().toLowerCase().replace(/[^a-z0-9-]+/g, "-")}`
                          : p.portal_key,
                      display_name:
                        p.portal_key === "portal:custom-uni" && customSchoolSlug.trim()
                          ? `${customSchoolSlug.trim()} · 官方网申门户`
                          : p.display_name,
                      portal_url: p.portal_url,
                    })
                  }
                  className="flex items-start justify-between gap-2 rounded-xl border border-slate-200 bg-slate-50/70 p-3 text-left transition hover:border-slate-900 hover:bg-white"
                >
                  <div>
                    <div className="flex items-center gap-1.5">
                      <span className="rounded bg-slate-900 px-1.5 py-0.5 text-[10px] font-semibold text-amber-300">
                        {p.badge}
                      </span>
                    </div>
                    <div className="mt-1.5 font-semibold text-slate-900 line-clamp-1">
                      {p.display_name}
                    </div>
                  </div>
                  <Plus className="h-4 w-4 shrink-0 text-slate-500 mt-0.5" />
                </button>
              ))}
            </div>
            <div className="flex items-center gap-2 pt-1">
              <input
                type="text"
                value={customSchoolSlug}
                onChange={(e) => setCustomSchoolSlug(e.target.value)}
                placeholder="可选：自定义院校标识（如 tum / rwth / kit），点击上方「高校门户」即可按校归档"
                className="flex-1 rounded-xl border border-slate-200 px-3 py-1.5 text-xs focus:border-slate-900 focus:outline-none"
              />
            </div>
          </div>

          {err && (
            <div className="rounded-xl border border-rose-200 bg-rose-50 p-3 text-rose-700">
              {err}
            </div>
          )}

          {/* Saved Credentials List */}
          <div className="space-y-2.5">
            <h3 className="font-bold text-slate-900">
              已托管的本地凭证 ({items.length})
            </h3>
            {items.length === 0 ? (
              <div className="rounded-2xl border border-dashed border-slate-300 p-8 text-center text-slate-400">
                <HardDrive className="mx-auto h-6 w-6 mb-2 text-slate-300" />
                暂未保存任何门户凭证。你可在此提前录入，或在启动项目网申预检时按弹窗提示录入。
              </div>
            ) : (
              <div className="space-y-2.5">
                {items.map((cred) => (
                  <div
                    key={cred.credential_id}
                    className="rounded-xl border border-slate-200 bg-white p-3.5 shadow-2xs space-y-2"
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div>
                        <div className="flex items-center gap-2">
                          <span className="font-bold text-slate-900">{cred.display_name}</span>
                          <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-600">
                            {cred.vault_backend}
                          </span>
                        </div>
                        <div className="mt-1 text-slate-600">
                          账号：<span className="font-mono font-medium text-slate-900">{cred.login_account}</span>
                        </div>
                      </div>
                      <div className="flex items-center gap-1.5">
                        <button
                          onClick={() =>
                            onOpenPromptCard({
                              portal_type: cred.portal_type,
                              portal_key: cred.portal_key,
                              display_name: cred.display_name,
                              portal_url: cred.portal_url,
                              default_account: cred.login_account,
                            })
                          }
                          className="rounded-lg border border-slate-200 px-2.5 py-1 text-[11px] font-medium text-slate-700 hover:bg-slate-50"
                        >
                          轮换密码
                        </button>
                        <button
                          onClick={() => handleDelete(cred)}
                          title="从钥匙串/保险箱彻底销毁"
                          className="rounded-lg border border-rose-200 p-1.5 text-rose-600 hover:bg-rose-50"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      </div>
                    </div>
                    <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 pt-1.5 text-[11px] text-slate-400">
                      <span className="font-mono">ID: {cred.credential_id}</span>
                      <span>更新于 {cred.updated_at.replace("T", " ").slice(0, 19)}</span>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
