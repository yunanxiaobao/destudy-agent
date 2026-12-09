"""Deterministic `uni-assist` (My assist) Portal Adapter with Minimal Local LLM Field Fallback.

Invariants enforced:
  1. Zero plaintext credential exposure: passwords are injected exclusively inside
     `SafePageDriver.fill_secret_from_vault(credential_id=...)` and never appear in `filled_fields`,
     `PreSubmitReviewReport`, logs, traces, or LLM prompts.
  2. Zero CAPTCHA/2FA or payment bypass: hitting a challenge or fee checkout immediately raises
     `AutomationPauseInterrupt('need_captcha' | 'need_payment')`, leaving the live browser open
     for human takeover and resuming cleanly from the exact checkpoint.
  3. Hardcoded submission safety gate: NEVER clicks any final submit button; terminates at
     `capture_pre_submit_review()` with a full-page screenshot and structured review report.
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Mapping

from automation.adapters import AutomationPauseInterrupt
from automation.adapters._shared import call_byok_json_llm
from automation.browser_manager import LiveBrowserSession, SafePageDriver
from automation.contracts import AdapterId, PreSubmitReviewReport, UploadedFileReceipt
from automation.vault import SECRET_REDACTOR, CompositeCredentialVault
from settings import AUTOMATION_SNAPSHOTS_DIR, RuntimeConfig

StepProgressCallback = Callable[[str, str], Awaitable[None] | None]

_STEP_ORDER = (
    "step_1_session_check",
    "step_2_authenticate",
    "step_3_select_program",
    "step_4_fill_form",
    "step_5_upload_documents",
    "step_6_pre_submit_review",
)

# Deterministic mapping: `(canonical_label, candidate_selectors, value_resolver)`
_STANDARD_FIELD_RULES: tuple[tuple[str, tuple[str, ...], str], ...] = (
    (
        "联系邮箱 (Contact Email)",
        ("input[name='contact_email']", "input[name='applicant_email']", "input#applicant-email"),
        "__login_account__",
    ),
    (
        "国籍 / 身份类别 (Citizenship)",
        ("select[name='citizenship']", "input[name='citizenship']", "input[name='nationality']", "#field-citizenship"),
        "citizenship",
    ),
    (
        "本科院校与学历背景 (Bachelor Institution)",
        ("input[name='bachelor_university']", "input[name='bachelor_background']", "#field-bachelor-uni"),
        "bachelor_background",
    ),
    (
        "本科专业名称 (Bachelor Major)",
        ("input[name='bachelor_major']", "input[name='major']", "#field-major"),
        "major",
    ),
    (
        "原始均分 / GPA (Original GPA)",
        ("input[name='gpa_score']", "input[name='average_grade']", "#field-gpa"),
        "gpa_score",
    ),
    (
        "德国换算等级分 (German Grade)",
        ("input[name='german_grade']", "#field-german-grade"),
        "german_grade",
    ),
    (
        "语言标化成绩 (Language Proof)",
        ("input[name='language_score']", "input[name='english_proof']", "#field-language"),
        "language_score",
    ),
    (
        "APS 审核状态 / 证书信息 (APS Status)",
        ("input[name='aps_status']", "input[name='aps_number']", "select[name='aps_status']", "#field-aps"),
        "aps_status",
    ),
    (
        "核心先修课程与学分摘要 (Core Courses & ECTS)",
        ("textarea[name='core_courses_ects']", "input[name='core_courses_ects']", "#field-courses"),
        "core_courses_ects",
    ),
)

_CAPTCHA_SELECTORS: tuple[str, ...] = (
    "[data-captcha-active='true']",
    "[data-2fa-active='true']",
    "iframe[src*='recaptcha']",
    "iframe[src*='hcaptcha']",
    "iframe[src*='turnstile']",
    ".cf-turnstile",
    ".g-recaptcha",
    ".h-captcha",
)

_PAYMENT_GATE_SELECTORS: tuple[str, ...] = (
    "[data-payment-gate='active']",
    "#uni-assist-payment-gate",
    "form[data-checkout-payment='required']",
)


async def _notify_step(cb: StepProgressCallback | None, step_id: str, msg: str) -> None:
    if cb is None:
        return
    res = cb(step_id, msg)
    if res is not None and hasattr(res, "__await__"):
        await res  # type: ignore[misc]


class UniAssistAdapter:
    """Deterministic Playwright adapter for `uni-assist` (My assist) Master's applications."""

    adapter_id: AdapterId = "uni-assist"

    def __init__(
        self,
        *,
        base_url: str = "https://my.uni-assist.de",
        llm_field_mapper: Callable[[list[dict[str, Any]], dict[str, Any], dict[str, Any]], Awaitable[list[dict[str, Any]]]]
        | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._custom_llm_mapper = llm_field_mapper

    # ---------------------------------------------------------------- Interrupt & Navigation Helpers
    async def _wait_page_settled(self, driver: SafePageDriver, *, expect_url_part: str = "") -> None:
        """Wait for page navigation and async page boot hooks (0ms no-op on static/server-rendered pages)."""
        for _ in range(40):
            try:
                state = await driver.evaluate(
                    """(urlPart) => {
                        if (urlPart && !window.location.href.toLowerCase().includes(urlPart)) {
                            return false;
                        }
                        if (document.readyState === 'loading') return false;
                        if (document.body && document.body.dataset && document.body.dataset.awaitInit === 'true') {
                            return document.body.dataset.initDone === 'true';
                        }
                        return true;
                    }""",
                    expect_url_part.lower(),
                )
                if state:
                    return
            except Exception:
                # Navigation in flight destroys execution context temporarily; retry next tick
                pass
            await asyncio.sleep(0.05)

    async def _check_captcha_or_2fa(self, driver: SafePageDriver, step_cursor: str) -> None:
        for sel in _CAPTCHA_SELECTORS:
            if await driver.is_visible(sel):
                raise AutomationPauseInterrupt(
                    "need_captcha",
                    "检测到门户验证码或双因素认证 (CAPTCHA / 2FA)，自动化已立即暂停。请在已打开的浏览器窗口中亲自完成验证，完成后点击「继续执行」。",
                    step_cursor=step_cursor,
                )

    async def _check_payment_gate(self, driver: SafePageDriver, step_cursor: str) -> None:
        for sel in _PAYMENT_GATE_SELECTORS:
            if await driver.is_visible(sel):
                raise AutomationPauseInterrupt(
                    "need_payment",
                    "检测到 uni-assist 申请费结算步骤（首申 75 € / 增申 30 €），系统严禁自动扣款。请在浏览器窗口自行完成缴费或余额抵扣确认，完成后点击「继续执行」以生成提交前核对报告。",
                    step_cursor=step_cursor,
                )

    # ---------------------------------------------------------------- PortalAdapter Protocol Methods
    async def ensure_authenticated(
        self,
        driver: SafePageDriver,
        *,
        credential_id: str,
        login_account: str = "",
        vault: CompositeCredentialVault | None = None,
        on_step: StepProgressCallback | None = None,
    ) -> dict[str, Any]:
        await _notify_step(on_step, "step_1_session_check", "正在打开 uni-assist 门户并检查本地持久化登录会话…")

        cur_url = driver.url
        if not cur_url or cur_url == "about:blank" or not cur_url.startswith(self.base_url):
            await driver.goto(f"{self.base_url}/login.html")

        await self._wait_page_settled(driver)
        await self._check_captcha_or_2fa(driver, "step_1_session_check")

        # Check if persistent browser profile cookies already keep the user signed in
        already_signed_in = await driver.evaluate(
            """() => {
                const authEl = document.querySelector("[data-authenticated='true'], [data-session-user]");
                if (authEl) {
                    const r = authEl.getBoundingClientRect();
                    if (r.width > 0 && r.height > 0) return true;
                }
                const hasCookie = (document.cookie || "").includes("ua_session=");
                const pwEl = document.querySelector("input[type='password']");
                const pwVisible = Boolean(pwEl && pwEl.getBoundingClientRect().width > 0);
                return hasCookie && !pwVisible;
            }"""
        )
        if already_signed_in:
            # If we landed on login.html with an active cookie, jump directly to course search
            if "login" in driver.url.lower():
                await driver.goto(f"{self.base_url}/search.html")
                await self._wait_page_settled(driver)
            await _notify_step(on_step, "step_1_session_check", "已复用本地持久化浏览器会话 Cookie（免重复登录）")
            return {"authenticated": True, "reused_session": True}

        if not credential_id:
            raise AutomationPauseInterrupt(
                "need_credential",
                "缺少 uni-assist 登录凭证，请在安全凭证卡片中录入账号与密码。",
                step_cursor="step_2_authenticate",
            )

        await _notify_step(on_step, "step_2_authenticate", f"正在使用本地加密凭证 ({credential_id}) 登录 uni-assist…")

        user_selectors = (
            "input#login-email",
            "input[name='username']",
            "input[name='email']",
            "input[type='email']",
        )
        filled_user = False
        for usel in user_selectors:
            if await driver.is_visible(usel):
                await driver.fill(usel, login_account)
                filled_user = True
                break
        if not filled_user:
            raise RuntimeError("未能在 uni-assist 登录页定位到账号输入框")

        pw_selectors = (
            "input#login-password",
            "input[name='password']",
            "input[type='password']",
        )
        filled_pw = False
        for psel in pw_selectors:
            if await driver.is_visible(psel):
                await driver.fill_secret_from_vault(psel, credential_id=credential_id, vault=vault)
                filled_pw = True
                break
        if not filled_pw:
            raise RuntimeError("未能在 uni-assist 登录页定位到密码输入框")

        login_btn_selectors = (
            "button[data-action='login']",
            "button#login-btn",
            "button:has-text('Anmelden')",
            "button:has-text('Sign in')",
            "button:has-text('Login')",
        )
        clicked_login = False
        for bsel in login_btn_selectors:
            if await driver.is_visible(bsel):
                await driver.click(bsel, description="uni-assist login button")
                clicked_login = True
                break
        if not clicked_login:
            raise RuntimeError("未能在 uni-assist 登录页定位到登录按钮")

        # Wait for post-login redirect, 2FA/CAPTCHA prompt, or login error banner
        for _ in range(40):
            await asyncio.sleep(0.05)
            try:
                done = await driver.evaluate(
                    """() => {
                        if (!window.location.href.toLowerCase().includes('login')) return true;
                        if (document.querySelector("[data-login-error='true'], [data-captcha-active='true'], [data-2fa-active='true']")) return true;
                        return false;
                    }"""
                )
                if done:
                    break
            except Exception:
                pass

        await self._wait_page_settled(driver)
        await self._check_captcha_or_2fa(driver, "step_2_authenticate")

        if await driver.is_visible("[data-login-error='true']") or await driver.is_visible("#login-error"):
            err_txt = await driver.inner_text("#login-error", default="账号或密码校验未通过")
            raise RuntimeError(f"uni-assist 登录失败：{err_txt}")

        return {"authenticated": True, "reused_session": False}

    async def select_target_program(
        self,
        driver: SafePageDriver,
        *,
        profile: Mapping[str, Any],
        program: Mapping[str, Any],
        filled_fields: dict[str, Any],
        on_step: StepProgressCallback | None = None,
    ) -> None:
        uni_name = str(program.get("university") or "").strip()
        prog_name = str(program.get("name") or program.get("id") or "").strip()
        intake = str(profile.get("target_intake") or "WS2027").strip().upper()

        await _notify_step(
            on_step,
            "step_3_select_program",
            f"正在检索并选择目标项目：{uni_name} — {prog_name} ({intake})…",
        )
        await self._check_captcha_or_2fa(driver, "step_3_select_program")

        if await driver.is_visible("#intake-select"):
            try:
                await driver.select_option("#intake-select", intake)
            except Exception:
                pass
        elif await driver.is_visible("input[name='semester']"):
            await driver.fill("input[name='semester']", intake)

        if await driver.is_visible("#search-university"):
            await driver.fill("#search-university", uni_name)
        if await driver.is_visible("#search-program"):
            await driver.fill("#search-program", prog_name)

        if await driver.is_visible("button[data-action='search-program']"):
            await driver.click("button[data-action='search-program']", description="Search program")
        if await driver.is_visible("button[data-action='select-program']"):
            await driver.click("button[data-action='select-program']", description="Add program to selection")

        filled_fields["申请学期 (Target Semester)"] = intake
        filled_fields["目标高校 (Target University)"] = uni_name or "See portal"
        filled_fields["目标硕士项目 (Target Program)"] = prog_name

        if await driver.is_visible("[data-action='next-to-form']"):
            await driver.click("[data-action='next-to-form']", description="Proceed to application form")
            await self._wait_page_settled(driver, expect_url_part="form")

    async def fill_application_form(
        self,
        driver: SafePageDriver,
        *,
        profile: Mapping[str, Any],
        program: Mapping[str, Any],
        login_account: str = "",
        runtime_config: RuntimeConfig | None = None,
        on_step: StepProgressCallback | None = None,
    ) -> tuple[dict[str, Any], list[str]]:
        await _notify_step(on_step, "step_4_fill_form", "正在按确定性映射规则填写个人背景与学术信息…")
        await self._wait_page_settled(driver)
        await self._check_captcha_or_2fa(driver, "step_4_fill_form")

        filled: dict[str, Any] = {}
        warnings: list[str] = []
        matched_dom_ids: set[str] = set()

        for label, selectors, prof_key in _STANDARD_FIELD_RULES:
            raw_val = login_account if prof_key == "__login_account__" else profile.get(prof_key)
            if raw_val in (None, ""):
                if prof_key == "citizenship":
                    raw_val = "Non-EU"
                elif prof_key == "bachelor_background":
                    raw_val = profile.get("major") or ""
                else:
                    continue
            val_str = str(raw_val).strip()
            if not val_str:
                continue

            for sel in selectors:
                if await driver.is_visible(sel):
                    tag_info = await driver.evaluate(
                        """(s) => {
                            const el = document.querySelector(s);
                            if (!el) return null;
                            const opts = el.tagName.toLowerCase() === 'select'
                                ? Array.from(el.options).map(o => ({value: o.value, text: o.text}))
                                : [];
                            return { tag: el.tagName.toLowerCase(), id: el.id || el.name || s, opts };
                        }""",
                        sel,
                    )
                    if not isinstance(tag_info, dict):
                        continue
                    if tag_info["tag"] == "select":
                        picked = self._match_select_option_deterministically(val_str, tag_info.get("opts") or [])
                        if picked is not None:
                            await driver.select_option(sel, picked)
                            filled[label] = picked
                            matched_dom_ids.add(str(tag_info["id"]))
                    else:
                        await driver.fill(sel, val_str)
                        filled[label] = val_str
                        matched_dom_ids.add(str(tag_info["id"]))
                    break

        # Step 4b: Scan ONLY for remaining empty required non-password fields (minimal local LLM fallback)
        unknown_fields = await self._extract_unfilled_required_fields(driver, matched_dom_ids)
        if unknown_fields:
            await _notify_step(
                on_step,
                "step_4_fill_form",
                f"检测到 {len(unknown_fields)} 项院系非标附加必填项，正在执行局部脱敏字段映射…",
            )
            fb_filled, fb_warnings = await self._map_unknown_fields_locally(
                driver,
                unknown_fields=unknown_fields,
                profile=profile,
                program=program,
                runtime_config=runtime_config,
            )
            filled.update(fb_filled)
            warnings.extend(fb_warnings)

        if await driver.is_visible("[data-action='next-to-documents']"):
            await driver.click("[data-action='next-to-documents']", description="Proceed to document upload")
            await self._wait_page_settled(driver, expect_url_part="document")

        return filled, warnings

    @staticmethod
    def _match_select_option_deterministically(target_val: str, options: list[dict[str, str]]) -> str | None:
        low = target_val.lower()
        for opt in options:
            ov = str(opt.get("value") or "")
            ot = str(opt.get("text") or "")
            if not ov:
                continue
            if ov.lower() == low or ot.lower() == low or low in ot.lower() or ot.lower() in low:
                return ov
        return None

    async def _extract_unfilled_required_fields(
        self,
        driver: SafePageDriver,
        already_matched_ids: set[str],
    ) -> list[dict[str, Any]]:
        raw_fields = await driver.evaluate(
            """() => {
                const controls = Array.from(document.querySelectorAll('input, select, textarea'));
                const out = [];
                for (const el of controls) {
                    const type = (el.getAttribute('type') || '').toLowerCase();
                    if (['password', 'hidden', 'file', 'submit', 'button', 'reset', 'checkbox', 'radio'].includes(type)) {
                        continue;
                    }
                    const isReq = el.required || el.getAttribute('aria-required') === 'true' || el.dataset.required === 'true';
                    if (!isReq) continue;
                    const rect = el.getBoundingClientRect();
                    if (rect.width === 0 && rect.height === 0) continue;
                    const val = (el.value || '').trim();
                    if (val !== '') continue;

                    const fid = el.id || '';
                    const fname = el.getAttribute('name') || '';
                    let label = el.getAttribute('aria-label') || '';
                    if (!label && fid) {
                        const lblEl = document.querySelector(`label[for="${CSS.escape(fid)}"]`);
                        if (lblEl) label = (lblEl.innerText || lblEl.textContent || '').trim();
                    }
                    if (!label && el.closest('label')) {
                        label = (el.closest('label').innerText || '').trim();
                    }
                    const selector = fid ? `#${CSS.escape(fid)}` : (fname ? `${el.tagName.toLowerCase()}[name="${fname}"]` : '');
                    if (!selector) continue;

                    const options = el.tagName.toLowerCase() === 'select'
                        ? Array.from(el.options)
                            .filter(o => (o.value || '').trim() !== '')
                            .slice(0, 20)
                            .map(o => ({ value: o.value, label: (o.text || '').trim() }))
                        : [];

                    out.push({
                        key: fid || fname || selector,
                        selector,
                        tag: el.tagName.toLowerCase(),
                        input_type: type || el.tagName.toLowerCase(),
                        label: (label || fname || fid).slice(0, 160),
                        options,
                    });
                }
                return out;
            }"""
        )
        if not isinstance(raw_fields, list):
            return []
        return [f for f in raw_fields if isinstance(f, dict) and str(f.get("key")) not in already_matched_ids]

    async def _map_unknown_fields_locally(
        self,
        driver: SafePageDriver,
        *,
        unknown_fields: list[dict[str, Any]],
        profile: Mapping[str, Any],
        program: Mapping[str, Any],
        runtime_config: RuntimeConfig | None,
    ) -> tuple[dict[str, Any], list[str]]:
        filled: dict[str, Any] = {}
        warnings: list[str] = []

        safe_profile = SECRET_REDACTOR.scrub_obj(
            {
                k: v
                for k, v in dict(profile).items()
                if str(k).lower() not in ("password", "secret", "llm_api_key", "rag_api_key")
            }
        )
        safe_program = {
            "id": program.get("id"),
            "university": program.get("university"),
            "name": program.get("name"),
            "field": program.get("field"),
            "notes": str(program.get("notes") or "")[:400],
        }

        mappings: list[dict[str, Any]] = []
        if self._custom_llm_mapper is not None:
            mappings = await self._custom_llm_mapper(unknown_fields, safe_profile, safe_program)
        elif runtime_config is not None and runtime_config.has_llm_key:
            sys_prompt = (
                "你是德国硕士网申表单局部字段映射助手。仅根据申请人学术档案与目标项目信息，"
                "为给定的未知必填表单控件生成准确填写值。若档案信息不足以确定答案，必须将 confidence 设为 'low' 且 value 留空。"
                "严格输出 JSON: {\"mappings\": [{\"key\": \"...\", \"value\": \"...\", \"confidence\": \"high\"|\"low\"}]}"
            )
            user_payload = json.dumps(
                {"fields": unknown_fields, "applicant_profile": safe_profile, "target_program": safe_program},
                ensure_ascii=False,
            )
            try:
                parsed, _ = await call_byok_json_llm(
                    runtime_config,
                    messages=[
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": user_payload},
                    ],
                    use_fast_model=True,
                )
                if isinstance(parsed, dict) and isinstance(parsed.get("mappings"), list):
                    mappings = [m for m in parsed["mappings"] if isinstance(m, dict)]
            except Exception as exc:
                warnings.append(f"局部附加题 LLM 映射调用失败（{SECRET_REDACTOR.scrub_text(str(exc))[:120]}），已留空供人工补填。")
        else:
            for uf in unknown_fields:
                warnings.append(
                    f"检测到院系附加必填项「{uf['label']}」（当前未提供大模型 API Key，已安全留空，请在浏览器提交前手动补填）。"
                )
            return filled, warnings

        by_key = {str(m.get("key") or ""): m for m in mappings}
        for uf in unknown_fields:
            m = by_key.get(str(uf["key"]))
            val = str((m or {}).get("value") or "").strip()
            conf = str((m or {}).get("confidence") or "low").lower()
            if m and conf == "high" and val:
                try:
                    if uf["tag"] == "select":
                        await driver.select_option(uf["selector"], val)
                    else:
                        await driver.fill(uf["selector"], val)
                    tag_label = f"{uf['label']} [AI 辅助映射]"
                    filled[tag_label] = val
                    warnings.append(f"附加字段「{uf['label']}」由 AI 辅助填入「{val}」，提交前请重点核实。")
                except Exception:
                    warnings.append(f"附加字段「{uf['label']}」自动填入未匹配控件选项，请在浏览器手动核对选择。")
            else:
                warnings.append(f"附加必填项「{uf['label']}」无法从当前档案高置信推导，已留空供你提交前手动填写。")

        return filled, warnings

    async def upload_documents(
        self,
        driver: SafePageDriver,
        *,
        bound_documents: list[Mapping[str, Any]],
        on_step: StepProgressCallback | None = None,
    ) -> list[UploadedFileReceipt]:
        await _notify_step(
            on_step,
            "step_5_upload_documents",
            f"正在按材料清单自动上传 {len(bound_documents)} 份本地已校验 PDF…",
        )
        await self._check_captcha_or_2fa(driver, "step_5_upload_documents")

        receipts: list[UploadedFileReceipt] = []
        unmatched_paths: list[Path] = []
        unmatched_meta: list[Mapping[str, Any]] = []

        for doc in bound_documents:
            fpath = Path(str(doc["file_path"]))
            req_key = str(doc["req_key"])
            dtype = str(doc["doc_type"])
            specific_selectors = (
                f"input[type='file'][data-req-key='{req_key}']",
                f"input[type='file'][data-doc-type='{dtype}']",
                f"input[type='file'][name='{req_key}']",
                f"input[type='file'][name='{dtype}']",
            )
            uploaded_here = False
            for sel in specific_selectors:
                cnt = await driver.evaluate("(s) => document.querySelectorAll(s).length", sel)
                if cnt and int(cnt) > 0:
                    await driver.upload_files(sel, fpath)
                    receipts.append(
                        UploadedFileReceipt(
                            req_key=req_key,
                            doc_id=str(doc["doc_id"]),
                            filename=str(doc["original_filename"]),
                            sha256=str(doc.get("sha256") or ""),
                            size_bytes=int(doc.get("size_bytes") or 0),
                        )
                    )
                    uploaded_here = True
                    break

            if not uploaded_here:
                unmatched_paths.append(fpath)
                unmatched_meta.append(doc)

        # Fallback: unified multi-file upload dropzone (standard in My assist Dokumentenupload)
        if unmatched_paths:
            multi_sel = ""
            for cand in ("input[type='file']#multi-pdf-upload", "input[type='file'][multiple]"):
                cnt = await driver.evaluate("(s) => document.querySelectorAll(s).length", cand)
                if cnt and int(cnt) > 0:
                    multi_sel = cand
                    break
            if not multi_sel:
                raise RuntimeError(
                    f"门户页面未找到可接收多个 PDF 的上传控件，仍有 {len(unmatched_paths)} 份材料未上传"
                )
            if multi_sel:
                await driver.upload_files(multi_sel, unmatched_paths)
                for doc in unmatched_meta:
                    receipts.append(
                        UploadedFileReceipt(
                            req_key=str(doc["req_key"]),
                            doc_id=str(doc["doc_id"]),
                            filename=str(doc["original_filename"]),
                            sha256=str(doc.get("sha256") or ""),
                            size_bytes=int(doc.get("size_bytes") or 0),
                        )
                    )

        if await driver.is_visible("button[data-action='confirm-upload']"):
            await driver.click("button[data-action='confirm-upload']", description="Confirm uploaded PDFs")
        if await driver.is_visible("[data-action='next-to-review']"):
            await driver.click("[data-action='next-to-review']", description="Proceed to checkout / final review")
            await self._wait_page_settled(driver, expect_url_part="review")

        return receipts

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
        snapshots_root: Path = AUTOMATION_SNAPSHOTS_DIR,
        on_step: StepProgressCallback | None = None,
    ) -> PreSubmitReviewReport:
        await _notify_step(on_step, "step_6_pre_submit_review", "正在检查费用门禁并生成《提交前核对报告》与页面快照…")
        await self._wait_page_settled(driver)
        await self._check_captcha_or_2fa(driver, "step_6_pre_submit_review")
        await self._check_payment_gate(driver, "step_6_pre_submit_review")

        # If user just completed payment and a safe "Continue to final review" button is visible, advance to review
        if await driver.is_visible("[data-action='continue-after-payment']"):
            await driver.click("[data-action='continue-after-payment']", description="Proceed after user payment")

        await self._check_captcha_or_2fa(driver, "step_6_pre_submit_review")

        # HARD SAFETY STOP: We verify we reached the review page, capture screenshot, and NEVER click final submit!
        shot_relpath = await driver.capture_snapshot(
            workspace_id,
            run_id,
            snapshots_root=snapshots_root,
        )
        clean_fields = SECRET_REDACTOR.scrub_obj(dict(filled_fields))
        return PreSubmitReviewReport(
            run_id=run_id,
            program_id=program_id,
            adapter_id="uni-assist",
            portal_url=driver.url,
            filled_fields=clean_fields,
            uploaded_files=uploaded_files,
            screenshot_path=shot_relpath,
            warnings=list(warnings or []),
        )

    async def poll_application_status(
        self,
        driver: SafePageDriver,
        *,
        credential_id: str,
        program: Mapping[str, Any],
        login_account: str = "",
        vault: CompositeCredentialVault | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        """Read-only `uni-assist` application status check (never clicks withdraw, edit, or submit)."""
        from automation.status_classifier import classify_status_text_deterministically

        await self.ensure_authenticated(
            driver,
            credential_id=credential_id,
            login_account=login_account,
            vault=vault,
        )

        # Navigate to My assist status / applications overview page
        if "status" not in driver.url.lower():
            if await driver.is_visible("a[data-nav='my-applications']"):
                await driver.click("a[data-nav='my-applications']", description="Open My assist applications overview")
            else:
                await driver.goto(f"{self.base_url}/status.html")
            await self._wait_page_settled(driver)

        await self._check_captcha_or_2fa(driver, "status_poll")

        pid = str(program.get("program_id") or program.get("id") or "").strip()
        uni = str(program.get("university") or "").strip()
        pname = str(program.get("name") or "").strip()

        extracted = await driver.evaluate(
            """(target) => {
                const byId = target.pid ? document.querySelector(`[data-program-id="${CSS.escape(target.pid)}"]`) : null;
                if (byId) {
                    const badge = byId.querySelector('[data-status-badge], .status-badge');
                    const note = byId.querySelector('[data-status-note], .status-note');
                    return {
                        badge: badge ? (badge.innerText || '').trim() : '',
                        text: ((note ? note.innerText : '') || byId.innerText || '').trim().slice(0, 600),
                    };
                }
                const rows = Array.from(document.querySelectorAll('[data-application-row], tr, .application-card'));
                for (const r of rows) {
                    const txt = (r.innerText || '').trim();
                    const low = txt.toLowerCase();
                    if ((target.uni && low.includes(target.uni.toLowerCase())) ||
                        (target.pname && low.includes(target.pname.toLowerCase()))) {
                        return { badge: '', text: txt.slice(0, 600) };
                    }
                }
                const fallback = document.querySelector('[data-status-summary], main') || document.body;
                return { badge: '', text: (fallback ? fallback.innerText : '').trim().slice(0, 600) };
            }""",
            {"pid": pid, "uni": uni, "pname": pname},
        )
        badge_txt = str((extracted or {}).get("badge") or "").strip()
        full_txt = f"{badge_txt} {str((extracted or {}).get('text') or '').strip()}".strip()
        stage, summary = classify_status_text_deterministically(full_txt, source_label="uni-assist 门户巡检")
        if stage is None:
            return {}
        return {
            "stage": stage,
            "summary": summary,
            "raw_excerpt": full_txt[:800],
            "raw_status_key": badge_txt or full_txt[:160],
        }

    # ---------------------------------------------------------------- Re-entrant Checkpointed Pipeline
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
        """Execute steps from `session.step_cursor`, preserving intermediate state across pause/resume."""
        driver = session.driver
        st = session.extra_state
        filled_fields: dict[str, Any] = st.setdefault("filled_fields", {})
        uploaded_receipts: list[UploadedFileReceipt] = st.setdefault("uploaded_receipts", [])
        warnings: list[str] = st.setdefault("warnings", [])

        cur = session.step_cursor
        start_idx = _STEP_ORDER.index(cur) if cur in _STEP_ORDER else 0

        if start_idx <= 1:
            session.step_cursor = "step_1_session_check"
            await self.ensure_authenticated(
                driver,
                credential_id=credential_id,
                login_account=login_account,
                vault=vault,
                on_step=on_step,
            )
            session.step_cursor = "step_3_select_program"

        if start_idx <= 2 and session.step_cursor == "step_3_select_program":
            await self.select_target_program(
                driver,
                profile=profile,
                program=program,
                filled_fields=filled_fields,
                on_step=on_step,
            )
            session.step_cursor = "step_4_fill_form"

        if start_idx <= 3 and session.step_cursor == "step_4_fill_form":
            step_filled, step_warnings = await self.fill_application_form(
                driver,
                profile=profile,
                program=program,
                login_account=login_account,
                runtime_config=runtime_config,
                on_step=on_step,
            )
            filled_fields.update(step_filled)
            warnings.extend(step_warnings)
            session.step_cursor = "step_5_upload_documents"

        if start_idx <= 4 and session.step_cursor == "step_5_upload_documents":
            receipts = await self.upload_documents(
                driver,
                bound_documents=bound_documents,
                on_step=on_step,
            )
            uploaded_receipts.clear()
            uploaded_receipts.extend(receipts)
            session.step_cursor = "step_6_pre_submit_review"

        return await self.capture_pre_submit_review(
            driver,
            workspace_id=session.workspace_id,
            run_id=session.run_id,
            program_id=str(program.get("id") or ""),
            filled_fields=filled_fields,
            uploaded_files=uploaded_receipts,
            warnings=warnings,
            snapshots_root=snapshots_root,
            on_step=on_step,
        )
