"""Deterministic `HISinOne` (QISServer / Hochschulportal) Adapter for German Public Universities.

Key capabilities & safety invariants (DeStudy v3 Milestone 3):
  1. Multi-university domain & entry-path resolution:
     - Per-university cookie/session isolation (`hisinone:<uni_slug>` via `BrowserSessionManager`).
     - 4-tier deterministic entry URL resolver: test DI `base_url` -> user credential `portal_url`
       -> built-in 16-university `HISINONE_PORTAL_REGISTRY` -> `program['url']` with 1-hop portal link follow.
  2. Dual authentication + Self-Registration (`Registrierung für Studieninteressierte`):
     - Passwords are injected exclusively via `SafePageDriver.fill_secret_from_vault(credential_id=...)`.
     - Strict Legal Name Protection: if an unregistered account requires first-time `Self-Registration`,
       `HisInOneAdapter` NEVER fabricates a name from the email prefix (since German HISinOne portals
       permanently lock `Vorname` / `Nachname` after registration). Missing `given_name` or `family_name`
       immediately pauses with `need_profile_name` until the user saves their passport pinyin name.
  3. JSF / PrimeFaces colon-namespaced ID compatibility (`ihreBewerbungForm:vorstudium:*`) +
     Step 4b minimal local LLM fallback for non-standard department supplementary questions.
  4. Hardcoded `ready_for_user_submit` stop: NEVER clicks `Antrag verbindlich absenden` or any final submit.
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

from automation.adapters import AutomationPauseInterrupt
from automation.adapters._shared import (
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
from automation.contracts import AdapterId, PreSubmitReviewReport, UploadedFileReceipt
from automation.vault import SECRET_REDACTOR, CompositeCredentialVault
from settings import AUTOMATION_SNAPSHOTS_DIR, RuntimeConfig

_STEP_ORDER = (
    "step_1_session_check",
    "step_2_authenticate",
    "step_3_select_program",
    "step_4_fill_form",
    "step_5_upload_documents",
    "step_6_pre_submit_review",
)

# Canonical HISinOne Hochschulportal entry points across German public universities
HISINONE_PORTAL_REGISTRY: dict[str, str] = {
    "freiburg": "https://campus.uni-freiburg.de/qisserver/pages/cs/sys/portal/hisinoneStartPage.faces",
    "bonn": "https://campus.uni-bonn.de/qisserver/pages/cs/sys/portal/hisinoneStartPage.faces",
    "mannheim": "https://campusportal.uni-mannheim.de/qisserver/pages/cs/sys/portal/hisinoneStartPage.faces",
    "tuebingen": "https://alma.uni-tuebingen.de/alma/pages/cs/sys/portal/hisinoneStartPage.faces",
    "tübingen": "https://alma.uni-tuebingen.de/alma/pages/cs/sys/portal/hisinoneStartPage.faces",
    "konstanz": "https://zeus.uni-konstanz.de/hioserver/pages/cs/sys/portal/hisinoneStartPage.faces",
    "hohenheim": "https://hohcampus.uni-hohenheim.de/qisserver/pages/cs/sys/portal/hisinoneStartPage.faces",
    "humboldt": "https://agnes.hu-berlin.de",
    "goettingen": "https://ecampus.uni-goettingen.de",
    "göttingen": "https://ecampus.uni-goettingen.de",
    "marburg": "https://marvin.uni-marburg.de/qisserver/pages/cs/sys/portal/hisinoneStartPage.faces",
    "giessen": "https://hisinone.uni-giessen.de/qisserver/pages/cs/sys/portal/hisinoneStartPage.faces",
    "gießen": "https://hisinone.uni-giessen.de/qisserver/pages/cs/sys/portal/hisinoneStartPage.faces",
    "saarland": "https://sim.uni-saarland.de/qisserver/pages/cs/sys/portal/hisinoneStartPage.faces",
    "kiel": "https://hisinone.uni-kiel.de/qisserver/pages/cs/sys/portal/hisinoneStartPage.faces",
    "rostock": "https://lsf.uni-rostock.de/qisserver/pages/cs/sys/portal/hisinoneStartPage.faces",
    "greifswald": "https://his.uni-greifswald.de/qisserver/pages/cs/sys/portal/hisinoneStartPage.faces",
    "weimar": "https://campus.uni-weimar.de/qisserver/pages/cs/sys/portal/hisinoneStartPage.faces",
}

_PORTAL_HOST_HINTS = (
    "qisserver",
    "hioserver",
    "hisinone",
    "campus.",
    "campusportal.",
    "alma.",
    "marvin.",
    "zeus.",
    "hohcampus.",
    "ecampus.",
    "sim.uni-",
)

# Deterministic JSF-aware field rules: `(canonical_label, candidate_selectors, profile_key)`
_HISINONE_FIELD_RULES: tuple[tuple[str, tuple[str, ...], str], ...] = (
    (
        "护照拼音名 (Vorname / Given Name)",
        (
            "input[id$=':vorname']",
            "input[name$=':vorname']",
            "input[name='given_name']",
            "input[name='vorname']",
        ),
        "given_name",
    ),
    (
        "护照拼音姓 (Nachname / Family Name)",
        (
            "input[id$=':nachname']",
            "input[name$=':nachname']",
            "input[name='family_name']",
            "input[name='nachname']",
        ),
        "family_name",
    ),
    (
        "联系邮箱 (Kontakt-E-Mail)",
        (
            "input[id$=':kontaktEmail']",
            "input[id$=':email']",
            "input[name='contact_email']",
            "input[name='applicant_email']",
        ),
        "__login_account__",
    ),
    (
        "国籍 / 身份类别 (Staatsangehörigkeit)",
        (
            "select[id$=':staatsangehoerigkeit']",
            "input[id$=':staatsangehoerigkeit']",
            "select[name='citizenship']",
            "input[name='citizenship']",
        ),
        "citizenship",
    ),
    (
        "本科院校与学历背景 (Hochschule des Vorstudiums)",
        (
            "input[id$=':hochschule']",
            "input[id$=':bachelorHochschule']",
            "input[name='bachelor_university']",
            "input[name='bachelor_background']",
        ),
        "bachelor_background",
    ),
    (
        "本科专业名称 (Studiengang / Fachrichtung Vorstudium)",
        (
            "input[id$=':vorstudiumFach']",
            "input[id$=':fachrichtung']",
            "input[name='bachelor_major']",
            "input[name='major']",
        ),
        "major",
    ),
    (
        "原始均分 / GPA (Original-Durchschnittsnote)",
        (
            "input[id$=':durchschnittsnote']",
            "input[id$=':originalGrade']",
            "input[name='gpa_score']",
            "input[name='average_grade']",
        ),
        "gpa_score",
    ),
    (
        "德国换算等级分 (Deutsche Gesamtnote)",
        (
            "input[id$=':deutscheNote']",
            "input[name='german_grade']",
        ),
        "german_grade",
    ),
    (
        "语言标化证明 (Sprachnachweis Englisch/Deutsch)",
        (
            "input[id$=':sprachnachweis']",
            "input[name='language_score']",
            "input[name='english_proof']",
        ),
        "language_score",
    ),
    (
        "APS 审核证书信息 (APS-Zertifikat / Nummer)",
        (
            "input[id$=':apsNummer']",
            "input[id$=':apsStatus']",
            "select[id$=':apsStatus']",
            "input[name='aps_status']",
        ),
        "aps_status",
    ),
    (
        "核心先修模块与 ECTS (Kernmodule & ECTS-Punkte)",
        (
            "textarea[id$=':kernmodule']",
            "textarea[name='core_courses_ects']",
            "input[id$=':kernmodule']",
            "input[name='core_courses_ects']",
        ),
        "core_courses_ects",
    ),
)


class HisInOneAdapter:
    """Deterministic Playwright adapter for German university `HISinOne` portals."""

    adapter_id: AdapterId = "hisinone"

    def __init__(
        self,
        *,
        base_url: str = "",
        llm_field_mapper: Callable[[list[dict[str, Any]], dict[str, Any], dict[str, Any]], Awaitable[list[dict[str, Any]]]]
        | None = None,
    ) -> None:
        # `base_url` is reserved strictly for offline test DI; empty in production so multi-university resolution runs
        self.base_url_override = base_url.rstrip("/") if base_url else ""
        self._custom_llm_mapper = llm_field_mapper

    # ---------------------------------------------------------------- Multi-School Entry URL Resolution
    def resolve_portal_entry_url(self, program: Mapping[str, Any], *, credential_portal_url: str = "") -> str:
        """Resolve university-specific HISinOne entry URL via 4-tier priority."""
        if self.base_url_override:
            return f"{self.base_url_override}/start.html"

        cred_url = (credential_portal_url or "").strip()
        if cred_url.startswith(("http://", "https://")):
            low_cred = cred_url.lower()
            if any(h in low_cred for h in _PORTAL_HOST_HINTS):
                return cred_url

        uni_low = str(program.get("university") or "").lower()
        prog_url = str(program.get("url") or "").strip()
        combined = f"{uni_low} {prog_url.lower()}"

        for key, canonical_url in HISINONE_PORTAL_REGISTRY.items():
            if key in combined:
                return canonical_url

        if cred_url.startswith(("http://", "https://")):
            return cred_url
        if prog_url.startswith(("http://", "https://")):
            return prog_url
        raise RuntimeError(
            f"未能解析高校「{program.get('university') or program.get('id')}」的 HISinOne 网申门户地址，"
            "请在门户凭证卡片中填入该校官方 HISinOne 登录链接。"
        )

    @staticmethod
    def _extract_origin(url: str) -> str:
        parsed = urlparse(url)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
        return ""

    @staticmethod
    def _extract_legal_names(profile: Mapping[str, Any]) -> tuple[str, str]:
        given = str(profile.get("given_name") or "").strip()
        family = str(profile.get("family_name") or "").strip()
        # Reject accidental email addresses or placeholder characters
        if "@" in given or "@" in family:
            return "", ""
        return given, family

    async def _maybe_follow_portal_entry_hop(self, driver: SafePageDriver) -> None:
        """If `program.url` landed on a static department info page, follow 1 hop into HISinOne."""
        has_auth_or_form = await driver.evaluate(
            """() => Boolean(
                document.querySelector(
                    "input[type='password'], [data-authenticated='true'], [data-hisinone-session-user], form[id*='login'], form[id*='Bewerbung']"
                )
            )"""
        )
        if has_auth_or_form:
            return

        hop_selectors = (
            "a[data-portal-entry='hisinone']",
            "a[href*='hisinoneStartPage']",
            "a[href*='qisserver']",
            "a[href*='hioserver']",
            "a:has-text('Zum Bewerbungsportal')",
            "a:has-text('Online Application Portal')",
        )
        for sel in hop_selectors:
            if await driver.is_visible(sel):
                await driver.click(sel, description="Follow university HISinOne portal entry link")
                await wait_page_settled(driver)
                return

    # ---------------------------------------------------------------- PortalAdapter Protocol Steps
    async def ensure_authenticated(
        self,
        driver: SafePageDriver,
        *,
        credential_id: str,
        login_account: str = "",
        profile: Mapping[str, Any] | None = None,
        program: Mapping[str, Any] | None = None,
        portal_url: str = "",
        vault: CompositeCredentialVault | None = None,
        on_step: StepProgressCallback | None = None,
    ) -> dict[str, Any]:
        entry_url = self.resolve_portal_entry_url(program or {}, credential_portal_url=portal_url)
        entry_origin = self._extract_origin(entry_url)
        uni_label = str((program or {}).get("university") or "目标高校")

        await notify_step(
            on_step,
            "step_1_session_check",
            f"正在打开 {uni_label} HISinOne 门户并检查本地持久化登录态…",
        )

        cur_url = driver.url
        if not cur_url or cur_url == "about:blank" or (entry_origin and not cur_url.startswith(entry_origin)):
            await driver.goto(entry_url)

        await wait_page_settled(driver)
        await self._maybe_follow_portal_entry_hop(driver)
        await check_captcha_or_2fa(driver, "step_1_session_check")

        already_signed_in = await driver.evaluate(
            """() => {
                const authEl = document.querySelector("[data-authenticated='true'], [data-hisinone-session-user]");
                if (authEl) {
                    const r = authEl.getBoundingClientRect();
                    if (r.width > 0 && r.height > 0) return true;
                }
                const cookies = document.cookie || "";
                const hasSession = cookies.includes("hisinone_session=") || cookies.includes("JSESSIONID=");
                const pwEl = document.querySelector("input[type='password']");
                const pwVisible = Boolean(pwEl && pwEl.getBoundingClientRect().width > 0);
                return hasSession && !pwVisible;
            }"""
        )
        if already_signed_in:
            if await driver.is_visible("[data-action='goto-degree-selection']"):
                await driver.click("[data-action='goto-degree-selection']", description="Enter HISinOne application wizard")
                await wait_page_settled(driver)
            elif self.base_url_override and "start.html" in driver.url.lower():
                await driver.goto(f"{self.base_url_override}/degree_program.html")
                await wait_page_settled(driver)
            await notify_step(on_step, "step_1_session_check", f"已复用 {uni_label} HISinOne 本地持久化会话 Cookie（免重复登录）")
            return {"authenticated": True, "reused_session": True, "registered_new_account": False}

        if not credential_id:
            raise AutomationPauseInterrupt(
                "need_credential",
                f"缺少 {uni_label} HISinOne 登录凭证，请在安全凭证卡片中录入账号与密码。",
                step_cursor="step_2_authenticate",
            )

        # If page is already on Self-Registration form (e.g. resumed after `need_profile_name`), complete registration directly
        if await driver.is_visible("[data-hisinone-register-form='active']"):
            return await self._perform_self_registration(
                driver,
                credential_id=credential_id,
                login_account=login_account,
                profile=profile or {},
                uni_label=uni_label,
                vault=vault,
                on_step=on_step,
            )

        await notify_step(
            on_step,
            "step_2_authenticate",
            f"正在使用本地加密凭证 ({credential_id}) 登录 {uni_label} HISinOne…",
        )

        user_selectors = (
            "input#his-login-user",
            "input[id$=':asdf']",
            "input[id$=':username']",
            "input[id$=':benutzerkennung']",
            "input[name='username']",
            "input[type='email']",
        )
        filled_user = False
        for usel in user_selectors:
            if await driver.is_visible(usel):
                await driver.fill(usel, login_account)
                filled_user = True
                break
        if not filled_user:
            raise RuntimeError(f"未能在 {uni_label} HISinOne 登录页定位到账号输入框")

        pw_selectors = (
            "input#his-login-password",
            "input[id$=':fdsa']",
            "input[id$=':password']",
            "input[id$=':passwort']",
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
            raise RuntimeError(f"未能在 {uni_label} HISinOne 登录页定位到密码输入框")

        login_btn_selectors = (
            "button[data-action='hisinone-login']",
            "button[id$=':login']",
            "button#his-login-btn",
            "button:has-text('Anmelden')",
            "button:has-text('Login')",
        )
        clicked_login = False
        for bsel in login_btn_selectors:
            if await driver.is_visible(bsel):
                await driver.click(bsel, description="HISinOne login button")
                clicked_login = True
                break
        if not clicked_login:
            raise RuntimeError(f"未能在 {uni_label} HISinOne 登录页定位到登录按钮")

        for _ in range(40):
            await asyncio.sleep(0.05)
            try:
                settled = await driver.evaluate(
                    """() => {
                        if (!window.location.href.toLowerCase().includes('start') && !window.location.href.toLowerCase().includes('login')) {
                            return true;
                        }
                        if (document.querySelector(
                            "[data-account-not-found='true'], [data-login-error='true'], [data-captcha-active='true'], [data-2fa-active='true'], [data-authenticated='true']"
                        )) {
                            return true;
                        }
                        return false;
                    }"""
                )
                if settled:
                    break
            except Exception:
                pass

        await wait_page_settled(driver)

        # Self-Registration fallback when account does not yet exist on this university's HISinOne instance
        if await driver.is_visible("[data-account-not-found='true']") or await driver.is_visible("#his-account-not-found"):
            can_register = await driver.is_visible("[data-action='open-self-registration']") or await driver.is_visible(
                "[data-hisinone-register-form='active']"
            )
            if can_register:
                return await self._perform_self_registration(
                    driver,
                    credential_id=credential_id,
                    login_account=login_account,
                    profile=profile or {},
                    uni_label=uni_label,
                    vault=vault,
                    on_step=on_step,
                )

        await check_captcha_or_2fa(driver, "step_2_authenticate")

        if await driver.is_visible("[data-login-error='true']") or await driver.is_visible("#his-login-error"):
            err_txt = await driver.inner_text("#his-login-error", default="HISinOne 账号或密码校验未通过")
            raise RuntimeError(f"{uni_label} HISinOne 登录失败：{err_txt}")

        return {"authenticated": True, "reused_session": False, "registered_new_account": False}

    async def _perform_self_registration(
        self,
        driver: SafePageDriver,
        *,
        credential_id: str,
        login_account: str,
        profile: Mapping[str, Any],
        uni_label: str,
        vault: CompositeCredentialVault | None,
        on_step: StepProgressCallback | None,
    ) -> dict[str, Any]:
        """Execute HISinOne applicant Self-Registration ONLY when real passport legal names exist in profile."""
        given_name, family_name = self._extract_legal_names(profile)
        if not given_name or not family_name:
            raise AutomationPauseInterrupt(
                "need_profile_name",
                f"检测到你在 {uni_label} HISinOne 尚未注册账号，需执行首次自助注册（Registrierung）。"
                "由于真实高校 HISinOne 注册后会将姓名（Vorname / Nachname）锁定在申请人档案中无法自行修改，"
                "系统严禁用邮箱前缀占位注册！请先打开「我的个人申请档案」补齐真实护照拼音名（Given Name）与姓（Family Name），"
                "保存后点击「继续执行」完成注册。",
                step_cursor="step_2_authenticate",
            )

        await notify_step(
            on_step,
            "step_2_authenticate",
            f"检测到首次申请 {uni_label}，正在使用护照拼音姓名与本地加密凭证执行 HISinOne 自助注册…",
        )

        if not await driver.is_visible("[data-hisinone-register-form='active']"):
            if await driver.is_visible("[data-action='open-self-registration']"):
                await driver.click("[data-action='open-self-registration']", description="Open HISinOne self-registration")
                await wait_page_settled(driver)

        for sel in ("input[id$=':regVorname']", "input#reg-given-name", "input[name='reg_given_name']"):
            if await driver.is_visible(sel):
                await driver.fill(sel, given_name)
                break

        for sel in ("input[id$=':regNachname']", "input#reg-family-name", "input[name='reg_family_name']"):
            if await driver.is_visible(sel):
                await driver.fill(sel, family_name)
                break

        for sel in ("input[id$=':regEmail']", "input#reg-email", "input[name='reg_email']"):
            if await driver.is_visible(sel):
                await driver.fill(sel, login_account)
                break

        # Inject password & password confirmation directly from Vault (zero plaintext contact)
        for sel in ("input[id$=':regPassword']", "input#reg-password", "input[name='reg_password']"):
            if await driver.is_visible(sel):
                await driver.fill_secret_from_vault(sel, credential_id=credential_id, vault=vault)
                break

        for sel in ("input[id$=':regPasswordConfirm']", "input#reg-password-confirm", "input[name='reg_password_confirm']"):
            if await driver.is_visible(sel):
                await driver.fill_secret_from_vault(sel, credential_id=credential_id, vault=vault)
                break

        if await driver.is_visible("input#reg-privacy-accept"):
            await driver.check("input#reg-privacy-accept")

        clicked_reg = False
        for bsel in ("button[data-action='submit-self-registration']", "button[id$=':registerBtn']", "button#reg-submit-btn"):
            if await driver.is_visible(bsel):
                await driver.click(bsel, description="Submit HISinOne applicant self-registration")
                clicked_reg = True
                break
        if not clicked_reg:
            raise RuntimeError(f"未能在 {uni_label} HISinOne 自助注册页定位到注册确认按钮")

        for _ in range(40):
            await asyncio.sleep(0.05)
            try:
                done = await driver.evaluate(
                    """() => Boolean(
                        !window.location.href.toLowerCase().includes('start') ||
                        document.querySelector(
                            "[data-email-verification-active='true'], [data-captcha-active='true'], [data-authenticated='true'], [data-reg-error='true']"
                        )
                    )"""
                )
                if done:
                    break
            except Exception:
                pass

        await wait_page_settled(driver)
        await check_captcha_or_2fa(
            driver,
            "step_2_authenticate",
            custom_message=(
                f"已提交 {uni_label} HISinOne 账号自助注册表单，门户要求输入邮件激活码或完成人机验证。"
                "请在已打开的浏览器窗口输入邮箱收到的激活码并确认，完成后点击「继续执行」。"
            ),
        )

        if await driver.is_visible("[data-reg-error='true']"):
            err_txt = await driver.inner_text("#his-reg-error", default="HISinOne 自助注册校验未通过")
            raise RuntimeError(f"{uni_label} HISinOne 自助注册失败：{err_txt}")

        return {"authenticated": True, "reused_session": False, "registered_new_account": True}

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
        degree_str = str(program.get("degree") or "M.Sc.").strip()
        intake = str(profile.get("target_intake") or "WS2027").strip().upper()

        await notify_step(
            on_step,
            "step_3_select_program",
            f"正在 HISinOne 申请向导中选择学期与学位项目：{uni_name} — {prog_name} ({intake})…",
        )
        await wait_page_settled(driver)
        await check_captcha_or_2fa(driver, "step_3_select_program")

        for sel in ("select[id$=':bewerbungssemester']", "select#his-semester-select"):
            if await driver.is_visible(sel):
                try:
                    await driver.select_option(sel, intake)
                except Exception:
                    pass
                break

        for sel in ("select[id$=':abschluss']", "select#his-degree-select"):
            if await driver.is_visible(sel):
                opts = await driver.evaluate(
                    "(s) => Array.from(document.querySelector(s)?.options || []).map(o => ({value: o.value, text: o.text}))",
                    sel,
                )
                picked = match_select_option_deterministically(degree_str, opts if isinstance(opts, list) else [])
                if picked:
                    await driver.select_option(sel, picked)
                break

        for sel in ("input[id$=':studiengang']", "input#his-program-input", "select[id$=':studiengang']"):
            if await driver.is_visible(sel):
                tag = await driver.evaluate("(s) => (document.querySelector(s)?.tagName || '').toLowerCase()", sel)
                if tag == "select":
                    opts = await driver.evaluate(
                        "(s) => Array.from(document.querySelector(s)?.options || []).map(o => ({value: o.value, text: o.text}))",
                        sel,
                    )
                    picked = match_select_option_deterministically(prog_name, opts if isinstance(opts, list) else [])
                    if picked:
                        await driver.select_option(sel, picked)
                else:
                    await driver.fill(sel, prog_name)
                break

        if await driver.is_visible("button[data-action='confirm-studiengang']"):
            await driver.click("button[data-action='confirm-studiengang']", description="Select HISinOne degree program")

        filled_fields["申请学期 (Bewerbungssemester)"] = intake
        filled_fields["目标高校 (Hochschule)"] = uni_name or "HISinOne University"
        filled_fields["目标学位 (Angestrebter Abschluss)"] = degree_str
        filled_fields["目标硕士专业 (Studiengang)"] = prog_name

        if await driver.is_visible("[data-action='next-to-applicant-form']"):
            await driver.click("[data-action='next-to-applicant-form']", description="Proceed to HISinOne applicant form")
            await wait_page_settled(driver, expect_url_part="form")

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
        await notify_step(on_step, "step_4_fill_form", "正在填写 HISinOne 申请人背景与本科先修学术信息（JSF 确定性映射）…")
        await wait_page_settled(driver)
        await check_captcha_or_2fa(driver, "step_4_fill_form")

        filled: dict[str, Any] = {}
        warnings: list[str] = []
        matched_dom_ids: set[str] = set()

        for label, selectors, prof_key in _HISINONE_FIELD_RULES:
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
                        picked = match_select_option_deterministically(val_str, tag_info.get("opts") or [])
                        if picked is not None:
                            await driver.select_option(sel, picked)
                            filled[label] = picked
                            matched_dom_ids.add(str(tag_info["id"]))
                    else:
                        await driver.fill(sel, val_str)
                        filled[label] = val_str
                        matched_dom_ids.add(str(tag_info["id"]))
                    break

        # Step 4b: Minimal local LLM mapping ONLY for remaining empty required non-password fields
        unknown_fields = await self._extract_unfilled_required_fields(driver, matched_dom_ids)
        if unknown_fields:
            await notify_step(
                on_step,
                "step_4_fill_form",
                f"检测到 {len(unknown_fields)} 项高校 HISinOne 院系特定必填问题，正在执行局部脱敏字段映射…",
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

        if await driver.is_visible("[data-action='next-to-uploads']"):
            await driver.click("[data-action='next-to-uploads']", description="Proceed to HISinOne document upload")
            await wait_page_settled(driver, expect_url_part="upload")

        return filled, warnings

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
                    if (el.getAttribute('data-destudy-secret-injected') === 'true') continue;
                    const isReq = el.required || el.getAttribute('aria-required') === 'true' || el.dataset.required === 'true';
                    if (!isReq) continue;
                    const rect = el.getBoundingClientRect();
                    if (rect.width === 0 && rect.height === 0) continue;
                    if ((el.value || '').trim() !== '') continue;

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
                    const selector = fid ? `#${CSS.escape(fid)}` : (fname ? `${el.tagName.toLowerCase()}[name="${CSS.escape(fname)}"]` : '');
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
        safe_profile = sanitize_profile_for_llm(profile)
        safe_program = sanitize_program_for_llm(program)

        mappings: list[dict[str, Any]] = []
        if self._custom_llm_mapper is not None:
            mappings = await self._custom_llm_mapper(unknown_fields, safe_profile, safe_program)
        elif runtime_config is not None and runtime_config.has_llm_key:
            sys_prompt = (
                "你是德国高校 HISinOne 网申表单局部字段映射助手。仅根据申请人学术档案与目标硕士项目信息，"
                "为给定的未知必填表单控件生成准确填写值。若档案不足以确定答案，必须将 confidence 设为 'low' 且 value 留空。"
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
                warnings.append(
                    f"HISinOne 附加题局部 LLM 映射失败（{SECRET_REDACTOR.scrub_text(str(exc))[:120]}），已安全留空供提交前手填。"
                )
        else:
            for uf in unknown_fields:
                warnings.append(
                    f"检测到 HISinOne 院系特定必填项「{uf['label']}」（未配置 BYOK API Key，已留空，请在浏览器提交前手动补填）。"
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
                    filled[f"{uf['label']} [AI 辅助映射]"] = val
                    warnings.append(f"附加字段「{uf['label']}」由 AI 辅助填入「{val}」，提交前请重点核实。")
                except Exception:
                    warnings.append(f"附加字段「{uf['label']}」自动选择未匹配选项，请在浏览器手动核对。")
            else:
                warnings.append(f"附加必填项「{uf['label']}」无法高置信推导，已留空供提交前手动填写。")

        return filled, warnings

    async def upload_documents(
        self,
        driver: SafePageDriver,
        *,
        bound_documents: list[Mapping[str, Any]],
        on_step: StepProgressCallback | None = None,
    ) -> list[UploadedFileReceipt]:
        await notify_step(
            on_step,
            "step_5_upload_documents",
            f"正在向 HISinOne 材料槽位上传 {len(bound_documents)} 份本地已校验 PDF…",
        )
        await wait_page_settled(driver)
        await check_captcha_or_2fa(driver, "step_5_upload_documents")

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
                f"input[type='file'][id$=':{req_key}']",
                f"input[type='file'][id$=':{dtype}']",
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

        if unmatched_paths:
            multi_sel = ""
            for cand in (
                "input[type='file']#his-multi-pdf-upload",
                "input[type='file']#multi-pdf-upload",
                "input[type='file'][multiple]",
            ):
                cnt = await driver.evaluate("(s) => document.querySelectorAll(s).length", cand)
                if cnt and int(cnt) > 0:
                    multi_sel = cand
                    break
            if not multi_sel:
                raise RuntimeError(
                    f"HISinOne 材料上传页未找到匹配的文件上传槽位，仍有 {len(unmatched_paths)} 份 PDF 未上传"
                )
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
            await driver.click("button[data-action='confirm-upload']", description="Confirm HISinOne PDF uploads")
        if await driver.is_visible("[data-action='next-to-summary']"):
            await driver.click("[data-action='next-to-summary']", description="Proceed to HISinOne Zusammenfassung")
            await wait_page_settled(driver, expect_url_part="summary")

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
        await notify_step(
            on_step,
            "step_6_pre_submit_review",
            "已到达 HISinOne 汇总确认页（Zusammenfassung），正在最终提交前强制暂停并生成核对报告与快照…",
        )
        await wait_page_settled(driver)
        await check_captcha_or_2fa(driver, "step_6_pre_submit_review")
        await check_payment_gate(driver, "step_6_pre_submit_review")

        # HARD SAFETY STOP: Never click `Antrag verbindlich absenden`!
        shot_relpath = await driver.capture_snapshot(
            workspace_id,
            run_id,
            snapshots_root=snapshots_root,
        )
        clean_fields = SECRET_REDACTOR.scrub_obj(dict(filled_fields))
        return PreSubmitReviewReport(
            run_id=run_id,
            program_id=program_id,
            adapter_id="hisinone",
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
        portal_url: str = "",
        vault: CompositeCredentialVault | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        """Read-only `HISinOne` Bewerbungsstatus check (never self-registers, withdraws, edits, or submits)."""
        from automation.status_classifier import classify_status_text_deterministically

        entry_url = self.resolve_portal_entry_url(program, credential_portal_url=portal_url)
        entry_origin = self._extract_origin(entry_url)
        if not driver.url or driver.url == "about:blank" or (entry_origin and not driver.url.startswith(entry_origin)):
            await driver.goto(entry_url)
            await wait_page_settled(driver)

        await check_captcha_or_2fa(driver, "status_poll")

        signed_in = await driver.evaluate(
            """() => {
                const authEl = document.querySelector("[data-authenticated='true'], [data-hisinone-session-user]");
                if (authEl && authEl.getBoundingClientRect().width > 0) return true;
                const cookies = document.cookie || "";
                const hasSess = cookies.includes("hisinone_session=") || cookies.includes("JSESSIONID=");
                const pwEl = document.querySelector("input[type='password']");
                return hasSess && !Boolean(pwEl && pwEl.getBoundingClientRect().width > 0);
            }"""
        )
        if not signed_in:
            if not credential_id:
                raise AutomationPauseInterrupt("need_credential", "缺少 HISinOne 凭证", step_cursor="status_poll")
            for usel in ("input#his-login-user", "input[id$=':asdf']", "input[id$=':username']", "input[name='username']", "input[type='email']"):
                if await driver.is_visible(usel):
                    await driver.fill(usel, login_account)
                    break
            for psel in ("input#his-login-password", "input[id$=':fdsa']", "input[id$=':password']", "input[type='password']"):
                if await driver.is_visible(psel):
                    await driver.fill_secret_from_vault(psel, credential_id=credential_id, vault=vault)
                    break
            for bsel in ("button[data-action='hisinone-login']", "button[id$=':login']", "button#his-login-btn", "button:has-text('Anmelden')"):
                if await driver.is_visible(bsel):
                    await driver.click(bsel, description="HISinOne status login")
                    break
            await asyncio.sleep(0.1)
            await wait_page_settled(driver)
            await check_captcha_or_2fa(driver, "status_poll")

        if await driver.is_visible("a[data-nav='application-status']"):
            await driver.click("a[data-nav='application-status']", description="Open HISinOne Bewerbungsstatus")
            await wait_page_settled(driver)
        elif self.base_url_override and "status.html" not in driver.url.lower():
            await driver.goto(f"{self.base_url_override}/status.html")
            await wait_page_settled(driver)

        await check_captcha_or_2fa(driver, "status_poll")

        pid = str(program.get("program_id") or program.get("id") or "").strip()
        pname = str(program.get("name") or "").strip()

        extracted = await driver.evaluate(
            """(target) => {
                const byId = target.pid ? document.querySelector(`[data-program-id="${CSS.escape(target.pid)}"]`) : null;
                if (byId) {
                    const badge = byId.querySelector('[data-status-badge], .his-status');
                    const note = byId.querySelector('[data-status-note], .his-note');
                    return {
                        badge: badge ? (badge.innerText || '').trim() : '',
                        text: ((note ? note.innerText : '') || byId.innerText || '').trim().slice(0, 600),
                    };
                }
                const rows = Array.from(document.querySelectorAll('[data-application-row], tr, .his-application-row'));
                for (const r of rows) {
                    const txt = (r.innerText || '').trim();
                    if (target.pname && txt.toLowerCase().includes(target.pname.toLowerCase())) {
                        return { badge: '', text: txt.slice(0, 600) };
                    }
                }
                const fallback = document.querySelector('[data-status-summary], main') || document.body;
                return { badge: '', text: (fallback ? fallback.innerText : '').trim().slice(0, 600) };
            }""",
            {"pid": pid, "pname": pname},
        )
        badge_txt = str((extracted or {}).get("badge") or "").strip()
        full_txt = f"{badge_txt} {str((extracted or {}).get('text') or '').strip()}".strip()
        uni_label = str(program.get("university") or "HISinOne")
        stage, summary = classify_status_text_deterministically(full_txt, source_label=f"{uni_label} 门户巡检")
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
        driver = session.driver
        st = session.extra_state
        filled_fields: dict[str, Any] = st.setdefault("filled_fields", {})
        uploaded_receipts: list[UploadedFileReceipt] = st.setdefault("uploaded_receipts", [])
        warnings: list[str] = st.setdefault("warnings", [])

        cur = session.step_cursor
        start_idx = _STEP_ORDER.index(cur) if cur in _STEP_ORDER else 0

        if start_idx <= 1:
            session.step_cursor = "step_1_session_check"
            auth_res = await self.ensure_authenticated(
                driver,
                credential_id=credential_id,
                login_account=login_account,
                profile=profile,
                program=program,
                portal_url=portal_url,
                vault=vault,
                on_step=on_step,
            )
            if auth_res.get("registered_new_account"):
                given_name, family_name = self._extract_legal_names(profile)
                filled_fields["HISinOne 首次注册名 (Vorname)"] = given_name
                filled_fields["HISinOne 首次注册姓 (Nachname)"] = family_name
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
