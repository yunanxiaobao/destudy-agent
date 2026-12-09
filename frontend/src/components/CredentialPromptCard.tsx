import { useEffect, useState } from "react";
import { CheckCircle2, KeyRound, Lock, ShieldCheck, X } from "lucide-react";
import { upsertCredentialApi } from "../lib/api";
import type {
  AutomationRunItem,
  CredentialMetaItem,
  CredentialPromptContext,
} from "../lib/types";

interface Props {
  promptCtx: CredentialPromptContext | null;
  onClose: () => void;
  onSaved: (res: {
    credential: CredentialMetaItem;
    resumed_run: AutomationRunItem | null;
  }) => void;
}

export function CredentialPromptCard({ promptCtx, onClose, onSaved }: Props) {
  const [account, setAccount] = useState("");
  const [secret, setSecret] = useState("");
  const [portalUrl, setPortalUrl] = useState("");
  const [saving, setSaving] = useState(false);
  const [err, setErr] = useState("");

  useEffect(() => {
    if (promptCtx) {
      setAccount(promptCtx.default_account || "");
      setPortalUrl(promptCtx.portal_url || "");
      setSecret("");
      setErr("");
    }
  }, [promptCtx]);

  if (!promptCtx) return null;

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!account.trim() || !secret.trim()) {
      setErr("请完整填写登录账号与密码/授权码");
      return;
    }
    setSaving(true);
    setErr("");
    try {
      const res = await upsertCredentialApi({
        portal_type: promptCtx.portal_type,
        portal_key: promptCtx.portal_key,
        display_name: promptCtx.display_name,
        portal_url: portalUrl.trim(),
        login_account: account.trim(),
        secret,
        resume_run_id: promptCtx.resume_run_id,
        auto_launch_resumed: Boolean(promptCtx.auto_launch_resumed),
      });
      setSecret("");
      onSaved({ credential: res.credential, resumed_run: res.resumed_run });
    } catch (ex) {
      setErr(ex instanceof Error ? ex.message : "凭证保存失败");
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="fixed inset-0 z-60 flex items-center justify-center bg-slate-950/55 p-4 backdrop-blur-[2px]">
      <div className="w-full max-w-md rounded-2xl border border-slate-200 bg-white shadow-2xl overflow-hidden">
        {/* Header */}
        <div className="flex items-center justify-between border-b border-slate-100 bg-slate-900 px-5 py-4 text-white">
          <div className="flex items-center gap-2.5">
            <div className="flex h-8 w-8 items-center justify-center rounded-xl bg-amber-400/20 text-amber-300">
              <KeyRound className="h-4 w-4" />
            </div>
            <div>
              <div className="text-xs font-bold tracking-tight">
                安全凭证录入卡片
              </div>
              <div className="text-[11px] text-slate-300 truncate max-w-[260px]">
                {promptCtx.display_name}
              </div>
            </div>
          </div>
          <button
            onClick={onClose}
            className="rounded-lg p-1 text-slate-400 hover:bg-slate-800 hover:text-white"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <form onSubmit={handleSubmit} className="p-5 space-y-4 text-xs">
          {/* Zero-LLM Security Pledge */}
          <div className="flex items-start gap-2.5 rounded-xl border border-emerald-200 bg-emerald-50/80 p-3 text-emerald-950">
            <ShieldCheck className="h-4 w-4 shrink-0 text-emerald-700 mt-0.5" />
            <div className="leading-relaxed">
              <strong>凭证与大模型零接触隔离：</strong>
              密码直连本机系统钥匙串（无钥匙串时自动采用本地{" "}
              <code>AES-256-GCM</code> 加密存储），严禁写入 SQLite、日志或发送给任何外部 LLM。
            </div>
          </div>

          {promptCtx.program_title && (
            <div className="rounded-xl bg-slate-50 border border-slate-200 px-3 py-2 text-slate-700">
              <span className="text-slate-400">关联申请项目：</span>
              <span className="font-semibold text-slate-900">{promptCtx.program_title}</span>
              {promptCtx.resume_run_id && (
                <span className="ml-2 rounded bg-amber-100 px-1.5 py-0.5 text-[10px] font-semibold text-amber-900">
                  录入后自动恢复挂起任务
                </span>
              )}
            </div>
          )}

          <div>
            <label className="block font-semibold text-slate-700 mb-1">
              {promptCtx.portal_type === "imap_email"
                ? "申请专用邮箱地址 (IMAP 登录账号)"
                : "门户登录账号 / 用户名 / 邮箱"}
            </label>
            <input
              type="text"
              autoFocus
              value={account}
              onChange={(e) => setAccount(e.target.value)}
              placeholder={
                promptCtx.portal_type === "imap_email"
                  ? "如 applicant@qq.com 或 applicant@gmail.com"
                  : "如 applicant@example.com 或 uni-assist 账号"
              }
              className="w-full rounded-xl border border-slate-300 px-3 py-2 text-sm focus:border-slate-900 focus:outline-none"
            />
          </div>

          <div>
            <label className="block font-semibold text-slate-700 mb-1">
              {promptCtx.portal_type === "imap_email"
                ? "邮箱 IMAP 专用授权码 / App Password（只读拉取，不标已读）"
                : "登录密码 / 门户凭证密钥"}
            </label>
            <div className="relative">
              <input
                type="password"
                value={secret}
                onChange={(e) => setSecret(e.target.value)}
                placeholder="仅加密落入本地保险箱，保存后永不明文回显"
                className="w-full rounded-xl border border-slate-300 pl-3 pr-9 py-2 text-sm font-mono focus:border-slate-900 focus:outline-none"
              />
              <Lock className="absolute right-3 top-2.5 h-4 w-4 text-slate-400" />
            </div>
          </div>

          <div>
            <label className="block font-medium text-slate-600 mb-1">
              {promptCtx.portal_type === "imap_email"
                ? "IMAP SSL 服务器地址（支持 imap.qq.com / imap.qq.com:993 / imaps://...）"
                : "门户登录地址（可选）"}
            </label>
            <input
              type="text"
              value={portalUrl}
              onChange={(e) => setPortalUrl(e.target.value)}
              placeholder={
                promptCtx.portal_type === "imap_email"
                  ? "imap.qq.com:993 或 imap.gmail.com:993（默认 SSL 993 端口）"
                  : "https://my.uni-assist.de"
              }
              className="w-full rounded-xl border border-slate-200 px-3 py-1.5 text-xs font-mono text-slate-600 focus:border-slate-900 focus:outline-none"
            />
          </div>

          {err && (
            <div className="rounded-xl border border-rose-200 bg-rose-50 px-3 py-2 text-rose-700">
              {err}
            </div>
          )}

          <div className="flex items-center justify-end gap-2.5 pt-1">
            <button
              type="button"
              onClick={onClose}
              className="rounded-xl border border-slate-200 px-4 py-2 font-medium text-slate-600 hover:bg-slate-50"
            >
              稍后录入
            </button>
            <button
              type="submit"
              disabled={saving}
              className="inline-flex items-center gap-1.5 rounded-xl bg-slate-900 px-4 py-2 font-semibold text-amber-400 hover:bg-slate-800 disabled:opacity-50"
            >
              <CheckCircle2 className="h-3.5 w-3.5" />
              {saving ? "本地加密写入中…" : "加密保存至本机"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
