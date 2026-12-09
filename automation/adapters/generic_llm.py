"""Generic LLM Browser Agent Fallback Adapter for Non-Adapted University Portals.

Architectural & Security Boundaries (DeStudy v3 Milestone 3):
  1. Explicit BYOK Fallback Mode:
     - Used ONLY when a target university uses neither `uni-assist` nor `HISinOne` (e.g., KIT, TUCaN,
       TUMonline, RWTHonline, custom faculty portals).
     - Tracks live `steps_used` and `total_tokens` against hard caps (`max_steps=18`, `max_tokens=24000`)
       plus a 3-step stagnation circuit breaker (`stagnation_limit=3`) to prevent runaway token burn.
  2. Four-Layer Zero-Contact Password Isolation:
     - Layer 1: `SafePageDriver.fill_secret_from_vault` stamps `data-destudy-secret-injected="true"` on the DOM node.
     - Layer 2: Clicking any password-reveal toggle (`show password` / `passwort anzeigen`) is hard-blocked.
     - Layer 3: JS semantic DOM snapshot extractor physically masks `.value` as `"[REDACTED]"` for all
       `type="password"`, `autocomplete*="password"`, `data-destudy-secret-injected="true"`, and `hidden` nodes,
       and never reads `document.cookie`, `localStorage`, or `<script>`.
     - Layer 4: Outbound prompt payloads are unconditionally scrubbed via `SECRET_REDACTOR.scrub_obj`
       before reaching either a real BYOK LLM or an injected test planner.
     - Action schema has NO plaintext password parameter: LLM can only emit `{"action": "fill_credential_secret", "element_id": "el_k"}`.
  3. Mandatory `SafePageDriver` + `SubmissionSafetyGate` Enforcement:
     - LLM has NO raw `Page` access, NO arbitrary JS execution, NO raw CSS selector execution, and
       NO arbitrary local file path upload (`upload_bound_doc` accepts only whitelisted `req_key` IDs
       from verified workspace `bound_documents`).
     - Every click passes through `SafePageDriver.click()` -> live DOM `SubmissionSafetyGate.assert_action_allowed()`.
     - If a hallucinating/adversarial model attempts to click a final submit trigger, `ForbiddenAutoSubmitError`
       blocks the DOM click BEFORE Playwright dispatches any mouse event, and the adapter immediately
       converts the interception into a safe `ready_for_user_submit` stop with `PreSubmitReviewReport`.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

from automation.adapters import AutomationPauseInterrupt
from automation.adapters._shared import (
    GenericAgentCircuitBreakerError,
    StepProgressCallback,
    call_byok_json_llm,
    check_captcha_or_2fa,
    check_payment_gate,
    match_select_option_deterministically,
    notify_step,
    sanitize_profile_for_llm,
    sanitize_program_for_llm,
    wait_page_settled,
)
from automation.browser_manager import LiveBrowserSession, SafePageDriver
from automation.contracts import (
    AdapterId,
    ForbiddenAutoSubmitError,
    PreSubmitReviewReport,
    SubmissionSafetyGate,
    UploadedFileReceipt,
)
from automation.vault import SECRET_REDACTOR, CompositeCredentialVault
from settings import (
    AUTOMATION_SNAPSHOTS_DIR,
    GENERIC_AGENT_MAX_STEPS,
    GENERIC_AGENT_MAX_TOKENS,
    GENERIC_AGENT_STAGNATION_LIMIT,
    RuntimeConfig,
)

# Planner signature: `async def planner(sanitized_prompt_context) -> (parsed_json_dict, token_usage_dict)`
GenericPlannerCallable = Callable[
    [dict[str, Any]],
    Awaitable[tuple[dict[str, Any], dict[str, int]]],
]

_MAX_DOM_ELEMENTS = 60
_MAX_SNAPSHOT_CHARS = 6000
_PASSWORD_REVEAL_PATTERNS = (
    "show password",
    "reveal password",
    "passwort anzeigen",
    "toggle-password",
    "toggle_password",
    "show-password",
)

_GENERIC_AGENT_SYSTEM_PROMPT = """你是 DeStudy 本地受控网申浏览器 Agent（通用兜底模式）。
你的职责是根据脱敏后的页面可见交互控件快照（elements）、申请人学术档案（applicant_profile）、目标硕士项目（target_program）和待上传的已校验 PDF 清单（available_documents），输出当前页面的下一步受控 JSON 动作序列。

严格安全红线（不可违背）：
1. 绝对禁止点击任何 `is_forbidden_final_submit: true` 的最终提交按钮！一旦所有表单必填项与材料上传已完成并到达最终汇总/确认页，必须立即输出 `{"action": "ready_for_user_submit"}`。
2. 遇到密码输入框（`is_credential_slot: true`）时，只能输出无参动作 `{"action": "fill_credential_secret", "element_id": "..."}`，严禁使用 `fill_text` 猜测或填写密码。
3. 上传文件只能输出 `{"action": "upload_bound_doc", "element_id": "...", "req_key": "..."}`，其中 `req_key` 必须来自 `available_documents`（若多文件框支持一次上传剩余材料可使用 `"__ALL_REMAINING__"`）。
4. 遇到人机验证码/2FA 输出 `{"action": "pause_for_human", "reason": "need_captcha"}`；遇到付费结算拦截页输出 `{"action": "pause_for_human", "reason": "need_payment"}`。
5. 同一页面上的多个输入/下拉/上传动作可合并在同一个 `actions` 数组中，并在末尾附上“下一步/继续”导航点击动作（`click_element`）。

严格输出 JSON 格式：
{
  "thought": "简短说明当前页状态与本步计划",
  "actions": [
    {"action": "fill_text" | "select_option" | "check_box" | "fill_credential_secret" | "upload_bound_doc" | "click_element" | "pause_for_human" | "ready_for_user_submit", "element_id": "el_1", "field_label": "字段名", "value": "填入值", "req_key": "材料key", "reason": "need_captcha|need_payment"}
  ]
}"""


class GenericLlmBrowserAdapter:
    """Bounded, safety-gated Generic LLM Browser Agent fallback for custom university portals."""

    adapter_id: AdapterId = "generic_llm"

    def __init__(
        self,
        *,
        base_url: str = "",
        llm_planner: GenericPlannerCallable | None = None,
        max_steps: int = GENERIC_AGENT_MAX_STEPS,
        max_tokens: int = GENERIC_AGENT_MAX_TOKENS,
        stagnation_limit: int = GENERIC_AGENT_STAGNATION_LIMIT,
        retain_window_on_breaker: bool | None = None,
    ) -> None:
        self.base_url_override = base_url.rstrip("/") if base_url else ""
        self._custom_planner = llm_planner
        self.max_steps = max(1, min(30, int(max_steps)))
        self.max_tokens = max(500, int(max_tokens))
        self.stagnation_limit = max(2, min(8, int(stagnation_limit)))
        self._retain_window_on_breaker = retain_window_on_breaker

    @property
    def has_custom_planner(self) -> bool:
        return self._custom_planner is not None

    def resolve_entry_url(self, program: Mapping[str, Any], *, credential_portal_url: str = "") -> str:
        if self.base_url_override:
            if self.base_url_override.endswith(".html"):
                return self.base_url_override
            return f"{self.base_url_override}/portal_login.html"

        cred_url = (credential_portal_url or "").strip()
        if cred_url.startswith(("http://", "https://")):
            return cred_url

        prog_url = str(program.get("url") or "").strip()
        if prog_url.startswith(("http://", "https://")):
            return prog_url

        raise RuntimeError(
            f"未能获取「{program.get('university') or program.get('id')}」的自建网申门户链接，"
            "请在门户安全凭证卡片中填入网申登录页 URL。"
        )

    @staticmethod
    def _extract_origin(url: str) -> str:
        parsed = urlparse(url)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
        return ""

    @staticmethod
    def _is_password_reveal_control(descriptor: str) -> bool:
        low = (descriptor or "").lower()
        return any(pat in low for pat in _PASSWORD_REVEAL_PATTERNS)

    # ---------------------------------------------------------------- Sanitized Semantic DOM Snapshot
    async def extract_sanitized_dom_snapshot(self, driver: SafePageDriver) -> dict[str, Any]:
        """Extract <=60 visible interactive controls while physically stripping all secret values."""
        raw = await driver.evaluate(
            """(maxElements) => {
                // Clear stale element tags from prior step
                for (const old of document.querySelectorAll('[data-destudy-eid]')) {
                    old.removeAttribute('data-destudy-eid');
                }

                const candidates = Array.from(
                    document.querySelectorAll('input, select, textarea, button, a[href], [role="button"]')
                );
                const elements = [];
                const formDigestParts = [];
                let idx = 0;

                for (const el of candidates) {
                    if (elements.length >= maxElements) break;
                    const tag = (el.tagName || '').toLowerCase();
                    const type = (el.getAttribute('type') || '').toLowerCase();
                    if (type === 'hidden') continue;

                    const rect = el.getBoundingClientRect();
                    const style = window.getComputedStyle(el);
                    if (style.display === 'none' || style.visibility === 'hidden') continue;
                    // Allow file inputs with 0x0 custom styling if attached, otherwise require visible box
                    if (type !== 'file' && rect.width === 0 && rect.height === 0) continue;

                    const fid = el.id || '';
                    const fname = el.getAttribute('name') || '';
                    const auto = (el.getAttribute('autocomplete') || '').toLowerCase();
                    const aria = (el.getAttribute('aria-label') || '').trim();
                    const testid = el.getAttribute('data-testid') || '';
                    const secretInjected = el.getAttribute('data-destudy-secret-injected') === 'true';
                    const togglePw = el.getAttribute('data-toggle-password') === 'true';

                    let label = aria;
                    if (!label && fid) {
                        const lbl = document.querySelector(`label[for="${CSS.escape(fid)}"]`);
                        if (lbl) label = (lbl.innerText || lbl.textContent || '').trim();
                    }
                    if (!label && el.closest('label')) {
                        label = (el.closest('label').innerText || '').trim();
                    }
                    if (!label && (tag === 'button' || tag === 'a' || type === 'submit' || type === 'button')) {
                        label = (el.innerText || el.textContent || el.value || '').trim();
                    }
                    if (!label) {
                        label = (el.getAttribute('placeholder') || fname || fid || tag).trim();
                    }
                    label = label.replace(/\\s+/g, ' ').slice(0, 140);

                    const isCredentialSlot = (
                        type === 'password' ||
                        auto.includes('password') ||
                        secretInjected
                    );

                    idx += 1;
                    const eid = `el_${idx}`;
                    el.setAttribute('data-destudy-eid', eid);

                    let currentVal = '';
                    if (isCredentialSlot) {
                        currentVal = (el.value && el.value.length > 0) ? '[REDACTED_FILLED]' : '[REDACTED_EMPTY]';
                        formDigestParts.push(`${eid}:${currentVal}`);
                    } else if (type === 'file') {
                        const fnames = el.files ? Array.from(el.files).map(f => f.name).join(',') : '';
                        currentVal = fnames ? `uploaded:${fnames}` : '';
                        formDigestParts.push(`${eid}:${currentVal}`);
                    } else if (type === 'checkbox' || type === 'radio') {
                        currentVal = el.checked ? 'checked' : 'unchecked';
                        formDigestParts.push(`${eid}:${currentVal}`);
                    } else if (tag === 'input' || tag === 'textarea' || tag === 'select') {
                        currentVal = (el.value || '').trim().slice(0, 160);
                        formDigestParts.push(`${eid}:${currentVal}`);
                    }

                    const options = tag === 'select'
                        ? Array.from(el.options)
                            .filter(o => (o.value || '').trim() !== '')
                            .slice(0, 20)
                            .map(o => ({ value: o.value, label: (o.text || '').trim().slice(0, 80) }))
                        : undefined;

                    const item = {
                        element_id: eid,
                        tag,
                        input_type: isCredentialSlot ? 'password' : (type || tag),
                        label,
                        id_hint: fid.slice(0, 60),
                        name_hint: fname.slice(0, 60),
                        testid_hint: testid.slice(0, 60),
                        required: Boolean(el.required || el.getAttribute('aria-required') === 'true' || el.dataset.required === 'true'),
                        is_credential_slot: isCredentialSlot,
                        is_file_upload: type === 'file',
                        multiple: type === 'file' ? Boolean(el.multiple) : undefined,
                        doc_slot_hint: type === 'file' ? (el.dataset.reqKey || el.dataset.docType || fname || fid || '') : undefined,
                        is_toggle_password: togglePw,
                        current_value: currentVal,
                    };
                    if (options) item.options = options;
                    elements.push(item);
                }

                const heading = Array.from(document.querySelectorAll('h1, h2, h3'))
                    .slice(0, 3)
                    .map(h => (h.innerText || '').trim())
                    .filter(Boolean)
                    .join(' | ')
                    .slice(0, 240);

                return {
                    page_url: window.location.href,
                    page_title: (document.title || '').slice(0, 120),
                    headings: heading,
                    form_digest_raw: formDigestParts.join('|'),
                    elements,
                };
            }""",
            _MAX_DOM_ELEMENTS,
        )

        if not isinstance(raw, dict):
            return {"page_url": driver.url, "page_title": "", "headings": "", "state_fingerprint": "", "elements": []}

        # Filter out password-reveal controls & pre-annotate final submit triggers via SubmissionSafetyGate
        clean_elements: list[dict[str, Any]] = []
        element_lookup: dict[str, dict[str, Any]] = {}
        for el in raw.get("elements") or []:
            if not isinstance(el, dict):
                continue
            desc = " | ".join(
                p
                for p in (
                    str(el.get("label") or ""),
                    f"id={el['id_hint']}" if el.get("id_hint") else "",
                    f"name={el['name_hint']}" if el.get("name_hint") else "",
                    f"data-testid={el['testid_hint']}" if el.get("testid_hint") else "",
                )
                if p
            )
            is_pw_reveal = bool(el.get("is_toggle_password")) or self._is_password_reveal_control(desc)
            is_final_submit = False
            if el.get("tag") in ("button", "a") or el.get("input_type") in ("submit", "button"):
                is_final_submit = SubmissionSafetyGate.is_final_submit_target(desc)

            el_for_meta = {**el, "is_forbidden_password_reveal": is_pw_reveal, "is_forbidden_final_submit": is_final_submit}
            element_lookup[str(el["element_id"])] = el_for_meta

            if is_pw_reveal:
                # Physically omit password-reveal toggles from LLM's visible element list
                continue

            llm_el = {
                "element_id": el["element_id"],
                "tag": el["tag"],
                "input_type": el["input_type"],
                "label": el["label"],
                "required": el["required"],
                "current_value": el["current_value"],
            }
            if el.get("is_credential_slot"):
                llm_el["is_credential_slot"] = True
            if el.get("is_file_upload"):
                llm_el["is_file_upload"] = True
                llm_el["multiple"] = bool(el.get("multiple"))
                llm_el["doc_slot_hint"] = el.get("doc_slot_hint") or ""
            if el.get("options"):
                llm_el["options"] = el["options"]
            if is_final_submit:
                llm_el["is_forbidden_final_submit"] = True

            clean_elements.append(llm_el)

        fp_src = f"{raw.get('page_url', '')}::{raw.get('form_digest_raw', '')}"
        fingerprint = hashlib.sha256(fp_src.encode("utf-8")).hexdigest()[:16]

        llm_view = SECRET_REDACTOR.scrub_obj(
            {
                "page_url": raw.get("page_url") or driver.url,
                "page_title": raw.get("page_title") or "",
                "headings": raw.get("headings") or "",
                "elements": clean_elements,
            }
        )
        # Enforce character cap on snapshot payload
        serialized = json.dumps(llm_view, ensure_ascii=False)
        if len(serialized) > _MAX_SNAPSHOT_CHARS and len(clean_elements) > 10:
            while len(clean_elements) > 10 and len(json.dumps(llm_view, ensure_ascii=False)) > _MAX_SNAPSHOT_CHARS:
                clean_elements.pop()
            llm_view["elements"] = clean_elements

        return {
            "llm_view": llm_view,
            "element_lookup": element_lookup,
            "state_fingerprint": fingerprint,
        }

    # ---------------------------------------------------------------- Planner Invocation (Real BYOK or Test DI)
    async def _plan_next_step(
        self,
        *,
        step_index: int,
        llm_view: dict[str, Any],
        safe_profile: dict[str, Any],
        safe_program: dict[str, Any],
        login_account: str,
        available_docs: list[dict[str, Any]],
        uploaded_keys: set[str],
        recent_history: list[str],
        runtime_config: RuntimeConfig | None,
    ) -> tuple[dict[str, Any], dict[str, int]]:
        prompt_context = SECRET_REDACTOR.scrub_obj(
            {
                "step_index": step_index,
                "max_steps": self.max_steps,
                "portal_login_account": login_account,
                "applicant_profile": safe_profile,
                "target_program": safe_program,
                "available_documents": [
                    {
                        "req_key": d["req_key"],
                        "doc_type": d["doc_type"],
                        "filename": d["original_filename"],
                        "already_uploaded": d["req_key"] in uploaded_keys,
                    }
                    for d in available_docs
                ],
                "recent_history": recent_history[-5:],
                "dom_snapshot": llm_view,
            }
        )

        if self._custom_planner is not None:
            return await self._custom_planner(prompt_context)

        if runtime_config is None or not runtime_config.has_llm_key:
            raise RuntimeError(
                "通用 LLM 浏览器 Agent 兜底模式需要有效的 BYOK 大模型 API Key（或本地 Ollama），请先在设置中配置后再启动。"
            )

        messages = [
            {"role": "system", "content": _GENERIC_AGENT_SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(prompt_context, ensure_ascii=False)},
        ]
        return await call_byok_json_llm(
            runtime_config,
            messages=messages,
            use_fast_model=False,
            timeout=30.0,
        )

    # ---------------------------------------------------------------- PortalAdapter Protocol Methods
    async def ensure_authenticated(
        self,
        driver: SafePageDriver,
        *,
        credential_id: str,
        portal_url: str = "",
        program: Mapping[str, Any] | None = None,
        on_step: StepProgressCallback | None = None,
    ) -> dict[str, Any]:
        entry_url = self.resolve_entry_url(program or {}, credential_portal_url=portal_url)
        entry_origin = self._extract_origin(entry_url)
        uni_label = str((program or {}).get("university") or "目标高校")

        await notify_step(
            on_step,
            "generic_init",
            f"[AI 兜底模式] 正在打开 {uni_label} 官方自建网申门户并检查持久化会话…",
        )

        cur_url = driver.url
        if not cur_url or cur_url == "about:blank" or (entry_origin and not cur_url.startswith(entry_origin)):
            await driver.goto(entry_url)

        await wait_page_settled(driver)
        await check_captcha_or_2fa(driver, "generic_agent_loop")
        await check_payment_gate(driver, "generic_agent_loop")

        if not credential_id:
            has_pw = await driver.is_visible("input[type='password']")
            if has_pw:
                raise AutomationPauseInterrupt(
                    "need_credential",
                    f"缺少 {uni_label} 网申门户登录凭证，请在安全凭证卡片中录入账号与密码。",
                    step_cursor="generic_agent_loop",
                )

        return {"entry_url": entry_url}

    async def fill_application_form(
        self,
        browser_ctx: Any,
        *,
        profile: Mapping[str, Any],
        program: Mapping[str, Any],
    ) -> dict[str, Any]:
        raise NotImplementedError("GenericLlmBrowserAdapter executes unified step loop via run_checkpointed_pipeline.")

    async def upload_documents(
        self,
        browser_ctx: Any,
        *,
        bound_documents: list[Mapping[str, Any]],
    ) -> list[UploadedFileReceipt]:
        raise NotImplementedError("GenericLlmBrowserAdapter uploads bound PDFs inside run_checkpointed_pipeline.")

    async def capture_pre_submit_review(
        self,
        driver: SafePageDriver,
        *,
        workspace_id: str,
        run_id: str,
        program_id: str,
        filled_fields: Mapping[str, Any],
        uploaded_files: list[UploadedFileReceipt],
        warnings: list[str] | None = None,
        agent_metrics: dict[str, Any] | None = None,
        snapshots_root: Path = AUTOMATION_SNAPSHOTS_DIR,
        on_step: StepProgressCallback | None = None,
    ) -> PreSubmitReviewReport:
        await notify_step(
            on_step,
            "generic_pre_submit_review",
            "[AI 兜底模式] 已在最终提交前强制停止（ready_for_user_submit），正在保存全页截图与《提交前核对报告》…",
        )
        await wait_page_settled(driver)
        await check_captcha_or_2fa(driver, "generic_pre_submit_review")
        await check_payment_gate(driver, "generic_pre_submit_review")

        shot_relpath = await driver.capture_snapshot(
            workspace_id,
            run_id,
            snapshots_root=snapshots_root,
        )
        clean_fields = SECRET_REDACTOR.scrub_obj(dict(filled_fields))
        final_warnings = [
            "当前运行采用「通用 LLM 浏览器 Agent 兜底模式」（非确定性专用适配器），请在点击提交前逐行核对所有表单字段与上传附件！"
        ]
        for w in warnings or []:
            if w not in final_warnings:
                final_warnings.append(w)

        return PreSubmitReviewReport(
            run_id=run_id,
            program_id=program_id,
            adapter_id="generic_llm",
            portal_url=driver.url,
            filled_fields=clean_fields,
            uploaded_files=uploaded_files,
            screenshot_path=shot_relpath,
            warnings=final_warnings,
            agent_metrics=dict(agent_metrics or {}),
        )

    async def poll_application_status(
        self,
        driver: SafePageDriver,
        *,
        credential_id: str,
        program: Mapping[str, Any],
        login_account: str = "",
        portal_url: str = "",
        vault: CompositeCredentialVault | None = None,
        runtime_config: RuntimeConfig | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        """Read-only status check on custom university portals (zero mutation, zero password exposure)."""
        from automation.status_classifier import classify_status_text_deterministically

        entry_url = self.resolve_entry_url(program, credential_portal_url=portal_url)
        if self.base_url_override and not self.base_url_override.endswith(".html"):
            entry_url = f"{self.base_url_override}/status.html"

        await driver.goto(entry_url)
        await wait_page_settled(driver)
        await check_captcha_or_2fa(driver, "status_poll")

        if await driver.is_visible("input[type='password']"):
            if not credential_id:
                raise AutomationPauseInterrupt("need_credential", "缺少自建门户凭证", step_cursor="status_poll")
            for usel in ("input[type='email']", "input[name*='user']", "input[name*='login']", "input[type='text']"):
                if await driver.is_visible(usel):
                    await driver.fill(usel, login_account)
                    break
            await driver.fill_secret_from_vault("input[type='password']", credential_id=credential_id, vault=vault)
            for bsel in ("button:has-text('Sign in')", "button:has-text('Login')", "button:has-text('Anmelden')", "button[type='submit']"):
                if await driver.is_visible(bsel):
                    await driver.click(bsel, description="Custom portal status sign-in")
                    break
            await wait_page_settled(driver)
            await check_captcha_or_2fa(driver, "status_poll")

        raw_visible_text = await driver.evaluate(
            """() => {
                const root = document.querySelector('[data-status-summary], main') || document.body;
                return (root ? root.innerText : '').replace(/\\s+/g, ' ').trim().slice(0, 1200);
            }"""
        )
        clean_text = SECRET_REDACTOR.scrub_text(str(raw_visible_text or ""))
        uni_label = str(program.get("university") or "高校门户")
        stage, summary = classify_status_text_deterministically(clean_text, source_label=f"{uni_label} 门户巡检")
        if stage is not None:
            return {
                "stage": stage,
                "summary": summary,
                "raw_excerpt": clean_text[:800],
                "raw_status_key": clean_text[:160],
            }

        if runtime_config is not None and runtime_config.has_llm_key and clean_text:
            parsed, _ = await call_byok_json_llm(
                runtime_config,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "从高校网申状态页面纯文本中提取申请状态。若存在明确状态，输出 JSON: "
                            "{\"has_status\": true, \"stage\": \"submitted\"|\"under_review\"|\"action_required\"|\"admitted\"|\"rejected\", \"summary\": \"中文摘要\"}"
                        ),
                    },
                    {"role": "user", "content": clean_text},
                ],
                use_fast_model=True,
                timeout=15.0,
            )
            if isinstance(parsed, dict) and parsed.get("has_status") and parsed.get("stage"):
                return {
                    "stage": str(parsed["stage"]),
                    "summary": f"[{uni_label} 门户巡检] {SECRET_REDACTOR.scrub_text(str(parsed.get('summary') or ''))}",
                    "raw_excerpt": clean_text[:800],
                    "raw_status_key": str(parsed["stage"]),
                }
        return {}

    # ---------------------------------------------------------------- Bounded Step Loop Pipeline
    async def run_checkpointed_pipeline(
        self,
        session: LiveBrowserSession,
        *,
        credential_id: str,
        login_account: str,
        profile: Mapping[str, Any],
        program: Mapping[str, Any],
        bound_documents: list[Mapping[str, Any]],
        vault: CompositeCredentialVault | None = None,
        runtime_config: RuntimeConfig | None = None,
        snapshots_root: Path = AUTOMATION_SNAPSHOTS_DIR,
        on_step: StepProgressCallback | None = None,
        portal_url: str = "",
        **_: Any,
    ) -> PreSubmitReviewReport:
        driver = session.driver
        st = session.extra_state
        filled_fields: dict[str, Any] = st.setdefault("filled_fields", {})
        uploaded_receipts: list[UploadedFileReceipt] = st.setdefault("uploaded_receipts", [])
        warnings: list[str] = st.setdefault("warnings", [])
        recent_history: list[str] = st.setdefault("recent_history", [])
        metrics: dict[str, Any] = st.setdefault(
            "agent_metrics",
            {
                "mode": "generic_llm_fallback",
                "steps_used": 0,
                "max_steps": self.max_steps,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "max_tokens": self.max_tokens,
                "intercepted_submit_attempts": 0,
            },
        )

        # In headed mode (or explicit test override), retain window on circuit-breaker trip for human takeover
        keep_on_breaker = (not session.headless) if self._retain_window_on_breaker is None else bool(self._retain_window_on_breaker)
        if keep_on_breaker:
            session.keep_open_on_failure = True

        await self.ensure_authenticated(
            driver,
            credential_id=credential_id,
            portal_url=portal_url,
            program=program,
            on_step=on_step,
        )

        safe_profile = sanitize_profile_for_llm(profile)
        safe_program = sanitize_program_for_llm(program)
        docs_by_key: dict[str, Mapping[str, Any]] = {str(d["req_key"]): d for d in bound_documents}
        docs_by_type: dict[str, Mapping[str, Any]] = {}
        for d in bound_documents:
            docs_by_type.setdefault(str(d["doc_type"]), d)
        uploaded_keys: set[str] = {u.req_key for u in uploaded_receipts}

        stagnation_streak = 0
        reached_review_stop = False

        while not reached_review_stop:
            await wait_page_settled(driver)
            await check_captcha_or_2fa(driver, "generic_agent_loop")
            await check_payment_gate(driver, "generic_agent_loop")

            if int(metrics["steps_used"]) >= self.max_steps:
                raise GenericAgentCircuitBreakerError(
                    "MAX_STEPS_EXCEEDED",
                    f"通用 AI 浏览器兜底模式已达到单次最大步数上限 ({self.max_steps} 步)，"
                    f"已自动熔断停止以保护你的 API Token 预算（累计消耗 {metrics['total_tokens']} Tokens）。"
                    "若浏览器窗口已打开，可直接人工接管完成剩余步骤。",
                    steps_used=int(metrics["steps_used"]),
                    tokens_used=int(metrics["total_tokens"]),
                    keep_window_open=keep_on_breaker,
                )

            snap = await self.extract_sanitized_dom_snapshot(driver)
            before_fp = str(snap["state_fingerprint"])
            before_uploads = len(uploaded_receipts)
            element_lookup: dict[str, dict[str, Any]] = snap["element_lookup"]

            next_step_no = int(metrics["steps_used"]) + 1
            await notify_step(
                on_step,
                f"generic_step_{next_step_no}",
                f"[AI 兜底模式 · 步数 {next_step_no}/{self.max_steps} · 已用 {metrics['total_tokens']}/{self.max_tokens} Tokens] "
                "正在分析脱敏页面结构并规划下一步填表动作…",
            )

            plan, usage = await self._plan_next_step(
                step_index=next_step_no,
                llm_view=snap["llm_view"],
                safe_profile=safe_profile,
                safe_program=safe_program,
                login_account=login_account,
                available_docs=list(bound_documents),
                uploaded_keys=uploaded_keys,
                recent_history=recent_history,
                runtime_config=runtime_config,
            )

            metrics["steps_used"] = next_step_no
            metrics["prompt_tokens"] = int(metrics["prompt_tokens"]) + int(usage.get("prompt_tokens") or 0)
            metrics["completion_tokens"] = int(metrics["completion_tokens"]) + int(usage.get("completion_tokens") or 0)
            metrics["total_tokens"] = int(metrics["total_tokens"]) + int(usage.get("total_tokens") or 0)

            if int(metrics["total_tokens"]) > self.max_tokens:
                raise GenericAgentCircuitBreakerError(
                    "MAX_TOKENS_EXCEEDED",
                    f"通用 AI 浏览器兜底模式累计 Token ({metrics['total_tokens']}) 已超出安全预算上限 ({self.max_tokens} Tokens)，"
                    "已立即熔断终止后续模型调用。",
                    steps_used=int(metrics["steps_used"]),
                    tokens_used=int(metrics["total_tokens"]),
                    keep_window_open=keep_on_breaker,
                )

            raw_actions = plan.get("actions") if isinstance(plan, dict) else None
            if not isinstance(raw_actions, list) or not raw_actions:
                single = plan if (isinstance(plan, dict) and plan.get("action")) else None
                raw_actions = [single] if single else []

            executed_sigs: list[str] = []

            for act_obj in raw_actions[:8]:
                if not isinstance(act_obj, dict):
                    continue
                act = str(act_obj.get("action") or "").strip().lower()
                eid = str(act_obj.get("element_id") or "").strip()

                if act == "ready_for_user_submit":
                    reached_review_stop = True
                    executed_sigs.append("ready_for_user_submit")
                    break

                if act == "pause_for_human":
                    reason = str(act_obj.get("reason") or "need_captcha").strip()
                    if reason not in ("need_captcha", "need_payment"):
                        reason = "need_captcha"
                    msg = (
                        "通用 AI 浏览器识别到页面需要人工完成验证码/2FA，请在浏览器窗口处理后点击「继续执行」。"
                        if reason == "need_captcha"
                        else "通用 AI 浏览器识别到页面需要处理申请费结算，请在浏览器窗口处理后点击「继续执行」。"
                    )
                    raise AutomationPauseInterrupt(reason, msg, step_cursor="generic_agent_loop")  # type: ignore[arg-type]

                el_meta = element_lookup.get(eid)
                if not el_meta:
                    warnings.append(f"AI 输出了不存在的页面控件引用 ({eid!r})，已跳过该无效动作。")
                    continue

                if el_meta.get("is_forbidden_password_reveal"):
                    warnings.append("安全隔离拦截：严禁 AI 点击任何“显示密码 (Show Password)”按钮。")
                    continue

                sel = f"[data-destudy-eid='{eid}']"
                field_lbl = str(act_obj.get("field_label") or el_meta.get("label") or eid).strip()[:100]

                if act == "fill_credential_secret":
                    if not credential_id:
                        raise AutomationPauseInterrupt(
                            "need_credential",
                            "当前登录框需要门户凭证，请先在安全凭证卡片中录入。",
                            step_cursor="generic_agent_loop",
                        )
                    await driver.fill_secret_from_vault(sel, credential_id=credential_id, vault=vault)
                    executed_sigs.append(f"fill_credential_secret:{eid}")
                    recent_history.append(f"step {next_step_no}: injected vault secret into {eid}")

                elif act == "fill_text":
                    if el_meta.get("is_credential_slot"):
                        warnings.append(f"安全隔离拦截：禁止使用普通 fill_text 操作密码框 ({eid})，必须通过本地加密凭证库注入。")
                        continue
                    val = str(act_obj.get("value") or "").strip()
                    await driver.fill(sel, val)
                    # Do not record login username field repeatedly as noisy academic field if identical to login_account
                    tagged_key = f"{field_lbl} [AI 兜底填入 · 请逐项核实]"
                    filled_fields[tagged_key] = val
                    executed_sigs.append(f"fill_text:{eid}:{val[:24]}")
                    recent_history.append(f"step {next_step_no}: filled {field_lbl}")

                elif act == "select_option":
                    val = str(act_obj.get("value") or "").strip()
                    opts = el_meta.get("options") or []
                    picked = match_select_option_deterministically(val, opts) or val
                    await driver.select_option(sel, picked)
                    filled_fields[f"{field_lbl} [AI 兜底填入 · 请逐项核实]"] = picked
                    executed_sigs.append(f"select_option:{eid}:{picked[:24]}")
                    recent_history.append(f"step {next_step_no}: selected {picked} on {field_lbl}")

                elif act == "check_box":
                    await driver.check(sel)
                    filled_fields[f"{field_lbl} [AI 兜底填入 · 请逐项核实]"] = "已勾选 (Checked)"
                    executed_sigs.append(f"check_box:{eid}")
                    recent_history.append(f"step {next_step_no}: checked {field_lbl}")

                elif act == "upload_bound_doc":
                    if not el_meta.get("is_file_upload"):
                        warnings.append(f"控件 {eid} 非文件上传框，已跳过上传动作。")
                        continue
                    req_key = str(act_obj.get("req_key") or "").strip()
                    if req_key == "__ALL_REMAINING__" and el_meta.get("multiple"):
                        remaining = [d for d in bound_documents if str(d["req_key"]) not in uploaded_keys]
                        if remaining:
                            await driver.upload_files(sel, [Path(str(d["file_path"])) for d in remaining])
                            for d in remaining:
                                rk = str(d["req_key"])
                                uploaded_keys.add(rk)
                                uploaded_receipts.append(
                                    UploadedFileReceipt(
                                        req_key=rk,
                                        doc_id=str(d["doc_id"]),
                                        filename=str(d["original_filename"]),
                                        sha256=str(d.get("sha256") or ""),
                                        size_bytes=int(d.get("size_bytes") or 0),
                                    )
                                )
                            executed_sigs.append(f"upload_all:{eid}:{len(remaining)}")
                            recent_history.append(f"step {next_step_no}: uploaded {len(remaining)} bound PDFs")
                    else:
                        target_doc = docs_by_key.get(req_key) or docs_by_type.get(req_key)
                        if target_doc is None:
                            warnings.append(
                                f"安全白名单拦截：AI 请求上传未在当前项目清单绑定的材料标识 ({req_key!r})，已拒绝访问本地文件系统。"
                            )
                            continue
                        rk = str(target_doc["req_key"])
                        await driver.upload_files(sel, Path(str(target_doc["file_path"])))
                        if rk not in uploaded_keys:
                            uploaded_keys.add(rk)
                            uploaded_receipts.append(
                                UploadedFileReceipt(
                                    req_key=rk,
                                    doc_id=str(target_doc["doc_id"]),
                                    filename=str(target_doc["original_filename"]),
                                    sha256=str(target_doc.get("sha256") or ""),
                                    size_bytes=int(target_doc.get("size_bytes") or 0),
                                )
                            )
                        executed_sigs.append(f"upload:{eid}:{rk}")
                        recent_history.append(f"step {next_step_no}: uploaded {target_doc['original_filename']}")

                elif act == "click_element":
                    try:
                        # ALWAYS routed through SafePageDriver -> SubmissionSafetyGate live DOM verification!
                        await driver.click(sel, description=field_lbl)
                        executed_sigs.append(f"click:{eid}")
                        recent_history.append(f"step {next_step_no}: clicked {field_lbl}")
                        await wait_page_settled(driver)
                        # Break action batch after navigation/button click to inspect fresh DOM on next step
                        break
                    except ForbiddenAutoSubmitError:
                        metrics["intercepted_submit_attempts"] = int(metrics["intercepted_submit_attempts"]) + 1
                        warnings.append(
                            f"硬性安全闸门已实时拦截 AI 对最终提交按钮（「{field_lbl}」）的点击动作，已在提交前强制中断。"
                        )
                        reached_review_stop = True
                        break

            if reached_review_stop:
                break

            # Stagnation / infinite-loop fingerprint detection
            await wait_page_settled(driver)
            after_snap = await self.extract_sanitized_dom_snapshot(driver)
            after_fp = str(after_snap["state_fingerprint"])
            progressed = (after_fp != before_fp) or (len(uploaded_receipts) > before_uploads)

            if not executed_sigs or not progressed:
                stagnation_streak += 1
            else:
                stagnation_streak = 0

            if stagnation_streak >= self.stagnation_limit:
                raise GenericAgentCircuitBreakerError(
                    "STAGNATION_DETECTED",
                    f"通用 AI 浏览器兜底模式连续 {self.stagnation_limit} 步页面与表单状态无任何推进，已触发防死循环熔断（仅消耗 {metrics['steps_used']} 步 / {metrics['total_tokens']} Tokens）。"
                    "若浏览器窗口仍打开，可直接在浏览器人工完成剩余项。",
                    steps_used=int(metrics["steps_used"]),
                    tokens_used=int(metrics["total_tokens"]),
                    keep_window_open=keep_on_breaker,
                )

        return await self.capture_pre_submit_review(
            driver,
            workspace_id=session.workspace_id,
            run_id=session.run_id,
            program_id=str(program.get("id") or ""),
            filled_fields=filled_fields,
            uploaded_files=uploaded_receipts,
            warnings=warnings,
            agent_metrics=metrics,
            snapshots_root=snapshots_root,
            on_step=on_step,
        )
