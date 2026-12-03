import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowLeft,
  ArrowRight,
  BookmarkPlus,
  CalendarClock,
  Check,
  CheckCircle2,
  CornerDownLeft,
  ExternalLink,
  FolderPlus,
  Info,
  KeyRound,
  Loader2,
  MessageSquareShare,
  RotateCcw,
  ShieldAlert,
  SkipForward,
  Sparkles,
  Terminal,
  Zap,
} from "lucide-react";
import {
  fetchWizardMeta,
  previewWizardPoolApi,
  streamChat,
  streamWizardEvaluate,
} from "../lib/api";
import { DEFAULT_WIZARD_ANSWERS, storage } from "../lib/storage";
import type {
  BYOKConfig,
  CitationItem,
  CorePillarOption,
  GradeScaleMode,
  IntakeFeasibilityInfo,
  MatchedProgramCard,
  ProgramItem,
  SubjectCategory,
  TurnTrace,
  UpcomingIntakeOption,
  UserProfile,
  WizardAnswers,
  WizardDiagnosis,
} from "../lib/types";
import { CitationDrawer } from "./CitationDrawer";
import { RichCitationMarkdown } from "./RichCitationMarkdown";

type StepId =
  | "bachelor_region"
  | "joint_mode"
  | "aps_status"
  | "subjects"
  | "grade"
  | "language"
  | "gre"
  | "budget_intake"
  | "target_extra";

interface Props {
  profile: UserProfile;
  onProfileUpdate: (p: UserProfile) => void;
  config: BYOKConfig;
  hasReadyKey: boolean;
  onOpenSettings: () => void;
  pinnedPrograms: { id: string; label: string }[];
  onTogglePin: (prog: ProgramItem, tierKey?: "reach" | "match" | "safe") => void;
  onImportPortfolio?: (cards: MatchedProgramCard[]) => void;
  prefillExtra: string;
  clearPrefillExtra: () => void;
  onOpenChatWithContext?: (prompt: string, seedContext?: string) => void;
}

const PURE_NON_GRE_SUBJECTS = new Set(["humanities", "soc_law", "arch_art"]);

function formatProgramTitle(degree: string | undefined, name: string): string {
  const cleanName = (name || "").trim();
  const deg = (degree || "").trim();
  if (!deg) return cleanName;
  const low = cleanName.toLowerCase();
  if (
    low.startsWith(deg.toLowerCase()) ||
    low.startsWith("m.sc") ||
    low.startsWith("m.a.") ||
    low.includes("(msc)") ||
    low.includes("(m.sc") ||
    low.includes("(ma)")
  ) {
    return cleanName;
  }
  return `${deg} ${cleanName}`;
}

function shouldShowGreStep(a: WizardAnswers): boolean {
  if (
    a.subject_ids.length > 0 &&
    a.subject_ids.every((sid) => PURE_NON_GRE_SUBJECTS.has(sid)) &&
    !a.custom_subject.trim()
  ) {
    return false;
  }
  if (a.bachelor_region === "germany" && !a.subject_ids.includes("biz")) {
    return false;
  }
  return true;
}

function computeActiveStepFlow(a: WizardAnswers): StepId[] {
  const flow: StepId[] = ["bachelor_region"];
  if (a.bachelor_region === "joint_program") {
    flow.push("joint_mode");
    if (a.joint_mode === "3plus1_cn" || a.joint_mode === "") {
      flow.push("aps_status");
    }
  } else if (a.bachelor_region === "cn_mainland") {
    flow.push("aps_status");
  }
  flow.push("subjects", "grade", "language");
  if (shouldShowGreStep(a)) {
    flow.push("gre");
  }
  flow.push("budget_intake", "target_extra");
  return flow;
}

function sanitizeBachelorTransition(
  prev: WizardAnswers,
  nextRegion: WizardAnswers["bachelor_region"]
): WizardAnswers {
  const next: WizardAnswers = { ...prev, bachelor_region: nextRegion };
  if (nextRegion !== "joint_program") {
    next.joint_mode = "";
  }
  if (nextRegion === "germany" || nextRegion === "overseas" || nextRegion === "hk_mo_tw") {
    next.aps_status = "";
  }
  if (nextRegion === "germany") {
    next.grade_scale_mode = "german_native";
    next.grade_max = 4.0;
    next.grade_min_pass = 4.0;
    if (next.grade_score != null && (next.grade_score < 1.0 || next.grade_score > 5.0)) {
      next.grade_score = null;
    }
    if (!next.subject_ids.includes("biz")) {
      next.gre_willing = "skipped";
    }
  } else if (prev.grade_scale_mode === "german_native") {
    // Moving away from native German scale -> reset scale & stale 1.0-4.0 score
    next.grade_scale_mode = nextRegion === "overseas" ? "uk_honours" : "percentage";
    next.grade_max = nextRegion === "overseas" ? 80 : 100;
    next.grade_min_pass = nextRegion === "overseas" ? 40 : 60;
    next.grade_score = null;
  } else if (nextRegion === "overseas" && prev.grade_score == null) {
    next.grade_scale_mode = "uk_honours";
    next.grade_max = 80;
    next.grade_min_pass = 40;
  }
  return next;
}

const GRADE_PRESETS: Array<{
  mode: GradeScaleMode;
  label: string;
  max: number;
  min: number;
  placeholder: string;
}> = [
  { mode: "percentage", label: "陆本百分制 (满分100 / 及格60)", max: 100, min: 60, placeholder: "如：85" },
  { mode: "uk_honours", label: "英联邦 Honours (及格40 / 70+一等)", max: 80, min: 40, placeholder: "如：68" },
  { mode: "gpa4", label: "4.0 制 GPA (满分4.0 / 及格1.0)", max: 4.0, min: 1.0, placeholder: "如：3.4" },
  { mode: "gpa43", label: "港澳台 4.3 制 GPA (及格1.0)", max: 4.3, min: 1.0, placeholder: "如：3.6" },
  { mode: "gpa5", label: "5.0 制 GPA (满分5.0 / 及格1.0)", max: 5.0, min: 1.0, placeholder: "如：4.1" },
  { mode: "german_native", label: "德国本土 1.0–4.0 直填 (无需换算)", max: 4.0, min: 4.0, placeholder: "如：1.9" },
  { mode: "custom", label: "自定义满分与最低及格线", max: 100, min: 70, placeholder: "输入均分" },
];

export function GuidedAdvisorWizard({
  profile,
  onProfileUpdate,
  config,
  hasReadyKey,
  onOpenSettings,
  pinnedPrograms,
  onTogglePin,
  onImportPortfolio,
  prefillExtra,
  clearPrefillExtra,
  onOpenChatWithContext,
}: Props) {
  const [answers, setAnswers] = useState<WizardAnswers>(() => storage.loadWizardAnswers());
  const [categories, setCategories] = useState<SubjectCategory[]>([]);
  const [upcomingIntakes, setUpcomingIntakes] = useState<UpcomingIntakeOption[]>([
    { id: "SS2027", label: "SS 2027 夏季学期", semester_start: "2027-04-01", typical_deadline: "2027-01-15", weeks_to_deadline: 6, recommended: false },
    { id: "WS2027", label: "WS 2027 冬季学期 (主力季·项目最多)", semester_start: "2027-10-01", typical_deadline: "2027-05-31", weeks_to_deadline: 26, recommended: true },
    { id: "SS2028", label: "SS 2028 夏季学期", semester_start: "2028-04-01", typical_deadline: "2028-01-15", weeks_to_deadline: 58, recommended: false },
    { id: "WS2028", label: "WS 2028 冬季学期 (早鸟规划)", semester_start: "2028-10-01", typical_deadline: "2028-05-31", weeks_to_deadline: 78, recommended: false },
  ]);
  const [stepIdx, setStepIdx] = useState<number>(0);
  const [mode, setMode] = useState<"wizard" | "report">("wizard");

  // Live preview states
  const [poolCount, setPoolCount] = useState<number>(1611);
  const [liveGrade, setLiveGrade] = useState<{ german_grade: number; label: string } | null>(null);
  const [liveFeasibility, setLiveFeasibility] = useState<IntakeFeasibilityInfo | null>(null);

  // Local numeric inputs
  const [gradeInput, setGradeInput] = useState<string>(() =>
    answers.grade_score != null ? String(answers.grade_score) : ""
  );
  const [ieltsInput, setIeltsInput] = useState<string>(() =>
    answers.ielts_score != null ? String(answers.ielts_score) : "6.5"
  );
  const [toeflInput, setToeflInput] = useState<string>(() =>
    answers.toefl_score != null ? String(answers.toefl_score) : "95"
  );

  // Report & Streaming states
  const [diagnosis, setDiagnosis] = useState<WizardDiagnosis | null>(null);
  const [tierFilter, setTierFilter] = useState<"all" | "reach" | "match" | "safe">("all");
  const [importedToast, setImportedToast] = useState<boolean>(false);
  const [aiStatus, setAiStatus] = useState<string>("");
  const [aiCommentary, setAiCommentary] = useState<string>("");
  const [aiStreaming, setAiStreaming] = useState<boolean>(false);
  const [citations, setCitations] = useState<CitationItem[]>([]);
  const [drawerIdx, setDrawerIdx] = useState<number | null>(null);
  const [lastTrace, setLastTrace] = useState<TurnTrace | null>(null);

  // Targeted follow-up command bar inside report
  const [cmdInput, setCmdInput] = useState<string>("");
  const [cmdRunning, setCmdRunning] = useState<boolean>(false);
  const [followUps, setFollowUps] = useState<{ q: string; a: string; status?: string }[]>([]);

  const abortRef = useRef<AbortController | null>(null);
  const stepFlow = useMemo(() => computeActiveStepFlow(answers), [answers]);
  const safeIdx = Math.min(stepIdx, stepFlow.length - 1);
  const currentStep: StepId = stepFlow[safeIdx];

  useEffect(() => {
    fetchWizardMeta()
      .then((d) => {
        setCategories(d.categories);
        if (d.upcoming_intakes.length > 0) {
          setUpcomingIntakes(d.upcoming_intakes);
        }
      })
      .catch(() => {});
  }, []);

  useEffect(() => {
    storage.saveWizardAnswers(answers);
    const t = window.setTimeout(() => {
      previewWizardPoolApi(answers)
        .then((res) => {
          setPoolCount(res.matched_count);
          setLiveGrade(res.german_grade);
          if (res.intake_feasibility) setLiveFeasibility(res.intake_feasibility);
        })
        .catch(() => {});
    }, 90);
    return () => window.clearTimeout(t);
  }, [answers]);

  useEffect(() => {
    if (prefillExtra) {
      setAnswers((prev) => ({ ...prev, target_extra: prefillExtra }));
      clearPrefillExtra();
      setMode("wizard");
      setStepIdx(stepFlow.length - 1);
    }
  }, [prefillExtra, clearPrefillExtra, stepFlow.length]);

  // Collect deduplicated core module pillars for currently selected subject categories
  const activeCorePillars = useMemo<CorePillarOption[]>(() => {
    const seen = new Set<string>();
    const list: CorePillarOption[] = [];
    for (const sid of answers.subject_ids) {
      const cat = categories.find((c) => c.id === sid);
      for (const p of cat?.core_pillars || []) {
        if (!seen.has(p.id)) {
          seen.add(p.id);
          list.push(p);
        }
      }
    }
    return list;
  }, [answers.subject_ids, categories]);

  const runEvaluation = useCallback(
    async (finalAnswers: WizardAnswers) => {
      abortRef.current?.abort();
      const ac = new AbortController();
      abortRef.current = ac;

      setMode("report");
      setTierFilter("all");
      setAiStreaming(true);
      setAiCommentary("");
      setAiStatus("⚡ 正在执行毫秒级多维适配排序、时间倒挂校验与防坑扫描…");
      setCitations([]);
      setFollowUps([]);

      let buf = "";
      try {
        await streamWizardEvaluate(
          { answers: finalAnswers, config, signal: ac.signal },
          {
            onDiagnosis: (det) => setDiagnosis(det),
            onProfileUpdate: (prof) => onProfileUpdate(prof),
            onStatus: (txt) => setAiStatus(txt),
            onCitations: (items) => setCitations(items as CitationItem[]),
            onToken: (delta) => {
              buf += delta;
              setAiCommentary(buf);
            },
            onTrace: (tr) => setLastTrace(tr as TurnTrace),
            onError: (_code, msg) => setAiStatus(`⚠️ ${msg}`),
          }
        );
      } catch (e: unknown) {
        if ((e as Error)?.name !== "AbortError") {
          setAiStatus(`⚠️ ${(e as Error)?.message || "评估请求中断"}`);
        }
      } finally {
        setAiStreaming(false);
      }
    },
    [config, onProfileUpdate]
  );

  const advanceNext = useCallback(
    (nextAnswers?: WizardAnswers) => {
      const merged = nextAnswers ?? answers;
      if (nextAnswers) setAnswers(merged);
      const nextFlow = computeActiveStepFlow(merged);
      const curIdx = nextFlow.indexOf(currentStep);
      const targetIdx = curIdx >= 0 ? curIdx + 1 : safeIdx + 1;
      if (targetIdx >= nextFlow.length) {
        runEvaluation(merged);
      } else {
        setStepIdx(targetIdx);
      }
    },
    [answers, currentStep, safeIdx, runEvaluation]
  );

  const goPrevStep = useCallback(() => {
    setStepIdx((prev) => Math.max(0, prev - 1));
  }, []);

  const skipCurrentStep = useCallback(() => {
    const next = { ...answers };
    switch (currentStep) {
      case "joint_mode":
        next.joint_mode = "skipped";
        break;
      case "aps_status":
        next.aps_status = "skipped";
        break;
      case "grade":
        next.grade_score = null;
        setGradeInput("");
        break;
      case "language":
        next.teaching_lang = "skipped";
        next.lang_test_type = "preparing";
        next.ielts_score = null;
        next.toefl_score = null;
        next.lang_status = "skipped";
        break;
      case "gre":
        next.gre_willing = "skipped";
        break;
      case "budget_intake":
        next.max_tuition_eur = null;
        break;
      case "target_extra":
        next.target_extra = "";
        break;
      default:
        return;
    }
    advanceNext(next);
  }, [answers, currentStep, advanceNext]);

  // Toggle subject category and auto-seed core pillars when degree_fit !== "cross"
  const toggleSubjectCategory = useCallback(
    (catId: string) => {
      setAnswers((prev) => {
        const removing = prev.subject_ids.includes(catId);
        const nextIds = removing
          ? prev.subject_ids.filter((x) => x !== catId)
          : [...prev.subject_ids, catId];
        const cat = categories.find((c) => c.id === catId);
        let nextPillars = [...prev.completed_pillars];
        if (!removing && prev.degree_fit !== "cross" && cat?.core_pillars) {
          for (const p of cat.core_pillars) {
            if (!nextPillars.includes(p.id)) nextPillars.push(p.id);
          }
        }
        return { ...prev, subject_ids: nextIds, completed_pillars: nextPillars };
      });
    },
    [categories]
  );

  // Global CLI-style keyboard shortcuts
  useEffect(() => {
    if (mode !== "wizard") return;
    const onKeyDown = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement)?.tagName;
      const inInput = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";

      if (e.key === "Tab" && currentStep !== "bachelor_region" && currentStep !== "subjects") {
        e.preventDefault();
        skipCurrentStep();
        return;
      }

      if (inInput) return;

      const k = e.key.toLowerCase();
      if (currentStep === "bachelor_region") {
        const map: Record<string, WizardAnswers["bachelor_region"]> = {
          "1": "cn_mainland",
          "2": "joint_program",
          "3": "hk_mo_tw",
          "4": "overseas",
          "5": "germany",
        };
        if (map[k]) {
          const sanitized = sanitizeBachelorTransition(answers, map[k]);
          if (sanitized.grade_score == null) setGradeInput("");
          advanceNext(sanitized);
        } else if (e.key === "Enter") {
          advanceNext(answers);
        }
      } else if (currentStep === "joint_mode") {
        const map: Record<string, WizardAnswers["joint_mode"]> = {
          "1": "cdhaw_group",
          "2": "2plus2_overseas",
          "3": "3plus1_cn",
        };
        if (map[k]) {
          const next = { ...answers, joint_mode: map[k] };
          if (map[k] === "2plus2_overseas" && next.grade_score == null) {
            next.grade_scale_mode = "uk_honours";
            next.grade_max = 80;
            next.grade_min_pass = 40;
          }
          advanceNext(next);
        }
      } else if (currentStep === "aps_status") {
        if (k === "y" || k === "1") advanceNext({ ...answers, aps_status: "passed" });
        else if (k === "p" || k === "2") advanceNext({ ...answers, aps_status: "in_progress" });
        else if (k === "n" || k === "3") advanceNext({ ...answers, aps_status: "not_started" });
      } else if (currentStep === "subjects") {
        const cat = categories.find((c) => c.key === k);
        if (cat) {
          toggleSubjectCategory(cat.id);
        } else if (
          e.key === "Enter" &&
          (answers.subject_ids.length > 0 || answers.custom_subject.trim())
        ) {
          advanceNext(answers);
        }
      } else if (currentStep === "gre") {
        if (k === "y" || k === "1") advanceNext({ ...answers, gre_willing: "yes" });
        else if (k === "n" || k === "2") advanceNext({ ...answers, gre_willing: "no" });
      } else if (currentStep === "budget_intake" && e.key === "Enter") {
        advanceNext(answers);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [
    mode,
    currentStep,
    answers,
    categories,
    advanceNext,
    skipCurrentStep,
    toggleSubjectCategory,
  ]);

  const formatStepSummary = (sid: StepId): { title: string; val: string; skipped?: boolean } => {
    switch (sid) {
      case "bachelor_region": {
        const labels: Record<string, string> = {
          cn_mainland: "中国大陆统招全日制本科",
          joint_program: "中外合办 / 联合培养",
          hk_mo_tw: "中国港澳台地区高校",
          overseas: "纯海外全日制本科",
          germany: "德国本土高校本科 (德本申硕)",
          skipped: "已跳过",
        };
        const idTag = answers.citizenship === "non_eu" ? "非欧盟籍" : "欧盟/德高身份";
        return {
          title: "学历体系与身份",
          val: `${labels[answers.bachelor_region] || answers.bachelor_region} · ${idTag}`,
        };
      }
      case "joint_mode": {
        const jmap: Record<string, string> = {
          cdhaw_group: "中德合作办学 (团体 P/S 程序)",
          "2plus2_overseas": "1+3 / 2+2 含境外学位",
          "3plus1_cn": "3+1 / 4+0 国内为主",
          skipped: "已跳过",
        };
        return {
          title: "中外合办细分",
          val: jmap[answers.joint_mode] || "未指定",
          skipped: answers.joint_mode === "skipped",
        };
      }
      case "aps_status": {
        const amap: Record<string, string> = {
          passed: "已拿到 APS 证书 (Y)",
          in_progress: "材料已交排队中 (P)",
          not_started: "尚未办理 (N)",
          skipped: "已跳过",
        };
        return {
          title: "APS 审核进度",
          val: amap[answers.aps_status] || "尚未选择",
          skipped: answers.aps_status === "skipped",
        };
      }
      case "subjects": {
        const names = answers.subject_ids.map(
          (id) => categories.find((c) => c.id === id)?.label.split(" / ")[0] || id
        );
        if (answers.custom_subject.trim()) names.push(answers.custom_subject.trim());
        const fitLbl =
          answers.degree_fit === "cross"
            ? "跨专业"
            : answers.degree_fit === "related"
            ? "相近交叉"
            : "本专业直申";
        return {
          title: "目标专业与契合度",
          val: `${names.join(" + ") || "未选择"} (${fitLbl})`,
        };
      }
      case "grade":
        if (answers.grade_score == null) {
          return { title: "本科成绩评估", val: "已跳过", skipped: true };
        }
        if (answers.grade_scale_mode === "german_native") {
          return {
            title: "本科成绩评估",
            val: `德国绩点直填 ${answers.grade_score.toFixed(1)}`,
          };
        }
        return {
          title: "本科成绩评估",
          val: `${answers.grade_score} / ${answers.grade_max}${
            liveGrade ? `  ──►  德国分 ${liveGrade.german_grade.toFixed(1)}` : ""
          }`,
        };
      case "language": {
        if (answers.teaching_lang === "skipped") {
          return { title: "语言与标化", val: "已跳过", skipped: true };
        }
        if (answers.lang_test_type === "waived_native_degree") {
          return { title: "语言与标化", val: "英语母语国学位免语言 (MOI)" };
        }
        if (answers.lang_test_type === "german_c1") {
          return { title: "语言与标化", val: "德语已达 TestDaF 4×4 / DSH-2" };
        }
        if (answers.lang_test_type === "toefl" && answers.toefl_score) {
          return {
            title: "语言与标化",
            val: `英语授课 · TOEFL ${answers.toefl_score}${answers.strict_lang_filter ? " (严格过滤)" : ""}`,
          };
        }
        if (answers.lang_test_type === "ielts" && answers.ielts_score) {
          return {
            title: "语言与标化",
            val: `英语授课 · IELTS ${answers.ielts_score}${answers.strict_lang_filter ? " (严格过滤)" : ""}`,
          };
        }
        return {
          title: "语言与标化",
          val: answers.teaching_lang === "any" ? "英/德双语 · 标化备考中" : "英语授课 · 标化备考中",
        };
      }
      case "gre":
        return {
          title: "GRE 备考意愿",
          val:
            answers.gre_willing === "yes"
              ? "Y — 愿意考或已有成绩"
              : answers.gre_willing === "no"
              ? "N — 不考 GRE"
              : "已跳过",
          skipped: answers.gre_willing === "skipped",
        };
      case "budget_intake":
        return {
          title: "入学季与学费上限",
          val: `${answers.intake} · ${
            answers.citizenship !== "non_eu"
              ? "免国际生学费"
              : answers.max_tuition_eur === 0
              ? "仅看免学费 (0€)"
              : answers.max_tuition_eur != null
              ? `≤ ${answers.max_tuition_eur} €/学期`
              : "学费不限"
          }`,
        };
      case "target_extra":
        return {
          title: "附加院校 / URL",
          val: answers.target_extra.trim() || "无附加项",
          skipped: !answers.target_extra.trim(),
        };
    }
  };

  const buildReportSeedSummary = useCallback(() => {
    if (!diagnosis) return "";
    const topSummary = diagnosis.matched_programs
      .slice(0, 6)
      .map((p) => `[${p.tier_label}] ${p.university} - ${p.name}`)
      .join("；");
    return `向导定校报告摘要（共匹配 ${diagnosis.total_matched} 项）：${topSummary}。\n${aiCommentary.slice(0, 600)}`;
  }, [diagnosis, aiCommentary]);

  const handleTargetedCommand = async (rawCmd?: string) => {
    const q = (rawCmd ?? cmdInput).trim();
    if (!q || cmdRunning) return;
    setCmdInput("");
    setCmdRunning(true);

    const idx = followUps.length;
    setFollowUps((prev) => [...prev, { q, a: "", status: "正在调用多专家核验…" }]);

    const contextSummary = buildReportSeedSummary();
    const priorHistory = followUps.flatMap((fu, fIdx) => [
      { id: `fu-u-${fIdx}`, role: "user" as const, content: fu.q },
      { id: `fu-a-${fIdx}`, role: "assistant" as const, content: fu.a },
    ]);

    let acc = "";
    try {
      await streamChat(
        {
          message: q,
          history: [
            ...(contextSummary
              ? [
                  { id: "ctx-u", role: "user" as const, content: "这是我的选校初步结果" },
                  { id: "ctx-a", role: "assistant" as const, content: contextSummary },
                ]
              : []),
            ...priorHistory,
          ],
          profile: diagnosis?.synced_profile || profile,
          engine: "langgraph",
          config,
        },
        {
          onStatus: (_n, txt) => {
            setFollowUps((prev) =>
              prev.map((item, i) => (i === idx ? { ...item, status: txt } : item))
            );
          },
          onCitations: (items) => {
            setCitations((prev) => [...(items as CitationItem[]), ...prev].slice(0, 10));
          },
          onToken: (delta) => {
            acc += delta;
            setFollowUps((prev) =>
              prev.map((item, i) => (i === idx ? { ...item, a: acc, status: undefined } : item))
            );
          },
          onError: (code, msg) => {
            setFollowUps((prev) =>
              prev.map((item, i) =>
                i === idx ? { ...item, a: `⚠️ ${msg}`, status: undefined } : item
              )
            );
            if (code === "MISSING_API_KEY") onOpenSettings();
          },
        }
      );
    } finally {
      setCmdRunning(false);
    }
  };

  const canEarlyGenerate =
    answers.subject_ids.length > 0 || Boolean(answers.custom_subject.trim());
  const pinnedIds = new Set(pinnedPrograms.map((p) => p.id));
  const isLisbonBachelor =
    answers.bachelor_region === "overseas" ||
    answers.bachelor_region === "germany" ||
    (answers.bachelor_region === "joint_program" && answers.joint_mode === "2plus2_overseas");

  // ========================================================================
  // VIEW 1: Dynamic 7-Step Adaptive Wizard
  // ========================================================================
  if (mode === "wizard") {
    const completedSteps = stepFlow.slice(0, safeIdx);
    const activePreset =
      GRADE_PRESETS.find((p) => p.mode === answers.grade_scale_mode) || GRADE_PRESETS[0];

    return (
      <div className="mx-auto max-w-4xl px-4 py-6">
        <div className="overflow-hidden rounded-2xl border border-slate-300 bg-white shadow-lg">
          {/* Terminal Window Top Bar */}
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 bg-slate-900 px-4 py-3 text-xs text-slate-300">
            <div className="flex items-center gap-2.5">
              <div className="flex items-center gap-1.5">
                <span className="h-2.5 w-2.5 rounded-full bg-rose-500" />
                <span className="h-2.5 w-2.5 rounded-full bg-amber-400" />
                <span className="h-2.5 w-2.5 rounded-full bg-emerald-500" />
              </div>
              <span className="font-mono text-slate-200 flex items-center gap-1.5">
                <Terminal className="h-3.5 w-3.5 text-amber-400" />
                destudy://guided-intake-v2.6
              </span>
              <span className="rounded bg-slate-800 px-2 py-0.5 font-mono text-[11px] text-slate-400">
                步骤 {safeIdx + 1} / {stepFlow.length}
              </span>
            </div>

            <div className="flex items-center gap-3">
              <span className="rounded-full bg-emerald-500/15 border border-emerald-500/30 px-2.5 py-0.5 font-mono text-[11px] text-emerald-300">
                实时匹配库内项目: {poolCount} 项
              </span>
              {(safeIdx > 0 || answers.subject_ids.length > 0) && (
                <button
                  onClick={() => {
                    setAnswers(DEFAULT_WIZARD_ANSWERS);
                    setGradeInput("");
                    setStepIdx(0);
                  }}
                  className="inline-flex items-center gap-1 text-[11px] text-slate-400 hover:text-white"
                >
                  <RotateCcw className="h-3 w-3" />
                  重置
                </button>
              )}
            </div>
          </div>

          {/* Completed steps trail */}
          {completedSteps.length > 0 && (
            <div className="divide-y divide-slate-100 border-b border-slate-200 bg-slate-50/90 px-5 py-2.5 font-mono text-xs">
              {completedSteps.map((sid, idx) => {
                const info = formatStepSummary(sid);
                return (
                  <div key={sid} className="flex items-center justify-between py-1.5 gap-3">
                    <div className="flex items-center gap-2.5 min-w-0">
                      <span className="text-emerald-600 font-bold">✔</span>
                      <span className="text-slate-400">[{String(idx + 1).padStart(2, "0")}]</span>
                      <span className="w-32 shrink-0 text-slate-600 font-sans font-medium">
                        {info.title}
                      </span>
                      <span
                        className={`truncate font-sans ${
                          info.skipped ? "text-slate-400 italic" : "text-slate-900 font-medium"
                        }`}
                      >
                        {info.val}
                      </span>
                    </div>
                    <button
                      onClick={() => setStepIdx(idx)}
                      className="shrink-0 rounded px-2 py-0.5 font-sans text-[11px] text-blue-600 hover:bg-blue-50"
                    >
                      [修改]
                    </button>
                  </div>
                );
              })}
            </div>
          )}

          {/* Active Question Prompt Area */}
          <div className="p-6 sm:p-8 space-y-5">
            {/* STEP 01: Merged Bachelor System Entry + Lightweight Non-EU Toggle */}
            {currentStep === "bachelor_region" && (
              <div className="space-y-4">
                <div>
                  <div className="font-mono text-xs font-semibold text-amber-600">
                    ► [01/{stepFlow.length}] 本科学历与培养体系（按键盘 1–5 秒选）
                  </div>
                  <h2 className="mt-1 text-lg font-bold text-slate-900">
                    你的本科学位属于以下哪种就读体系？
                  </h2>
                  <p className="mt-1 text-xs text-slate-500">
                    一步联动决定 APS 审核路径、uni-assist VPD、默认成绩换算分制与《里斯本承认公约》GRE 豁免资格。
                  </p>
                </div>

                <div className="grid grid-cols-1 gap-2.5">
                  {[
                    {
                      id: "cn_mainland" as const,
                      key: "1",
                      title: "中国大陆普通统招全日制本科（4年/5年制）",
                      desc: "需办理 APS 一般国内申请人程序（C-Verfahren 面谈审核），默认采用百分制巴伐利亚换算",
                    },
                    {
                      id: "joint_program" as const,
                      key: "2",
                      title: "中外合作办学 / 联合培养（2+2 · 1+3 · 3+1 · 4+0 · 中德合办）",
                      desc: "下一步精准拆解中德团体免面谈（P/S）、境外学位豁免或双校成绩单公证规则",
                    },
                    {
                      id: "hk_mo_tw" as const,
                      key: "3",
                      title: "中国港澳台地区高校全日制本科",
                      desc: "免除大陆 APS 审核，通常直接走学校网申门户或 uni-assist VPD",
                    },
                    {
                      id: "overseas" as const,
                      key: "4",
                      title: "纯海外全日制本科（英 / 美 / 加 / 澳 / 欧等全程境外）",
                      desc: "免 APS 审核；支持英制 Honours / 美制 4.0 换算，里斯本公约国可豁免理工科强制 GRE",
                    },
                    {
                      id: "germany" as const,
                      key: "5",
                      title: "德国本土高校本科毕业（德本申硕 / 留德华直申）",
                      desc: "免 APS、免 VPD，自动切换德国本土 1.0–4.0 绩点直填通道并跳过冗余步骤",
                    },
                  ].map((opt) => {
                    const active = answers.bachelor_region === opt.id;
                    return (
                      <button
                        key={opt.id}
                        onClick={() => {
                          const sanitized = sanitizeBachelorTransition(answers, opt.id);
                          if (sanitized.grade_score == null) setGradeInput("");
                          advanceNext(sanitized);
                        }}
                        className={`flex w-full items-start gap-3 rounded-xl border p-3.5 text-left transition ${
                          active
                            ? "border-slate-900 bg-slate-900 text-white"
                            : "border-slate-200 hover:border-slate-400 bg-white"
                        }`}
                      >
                        <span
                          className={`mt-0.5 rounded px-2 py-0.5 font-mono text-xs font-bold ${
                            active ? "bg-amber-400 text-slate-950" : "bg-slate-100 text-slate-700"
                          }`}
                        >
                          [{opt.key}]
                        </span>
                        <div>
                          <div className="text-sm font-semibold">{opt.title}</div>
                          <div
                            className={`mt-0.5 text-xs ${
                              active ? "text-slate-300" : "text-slate-500"
                            }`}
                          >
                            {opt.desc}
                          </div>
                        </div>
                      </button>
                    );
                  })}
                </div>

                {/* Lightweight Non-EU Citizenship Switch */}
                <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-slate-200 bg-slate-50 px-4 py-3 text-xs">
                  <div>
                    <div className="font-semibold text-slate-800">
                      国籍与学费基线：
                      {answers.citizenship === "non_eu"
                        ? " 非欧盟国际生身份（如中国籍，需算签证自保金与巴符州/TUM 非欧盟学费）"
                        : " 欧盟公民 / 德国高中毕业 (Bildungsinländer，免国际生学费与自保金)"}
                    </div>
                  </div>
                  <button
                    type="button"
                    onClick={() =>
                      setAnswers((prev) => ({
                        ...prev,
                        citizenship: prev.citizenship === "non_eu" ? "eu_de" : "non_eu",
                      }))
                    }
                    className={`rounded-lg border px-3 py-1.5 font-semibold transition ${
                      answers.citizenship === "non_eu"
                        ? "border-slate-300 bg-white text-slate-700 hover:bg-slate-100"
                        : "border-emerald-300 bg-emerald-50 text-emerald-900"
                    }`}
                  >
                    {answers.citizenship === "non_eu"
                      ? "切换为欧盟/德高身份"
                      : "切换回非欧盟中国籍"}
                  </button>
                </div>
              </div>
            )}

            {/* STEP 01-A (Conditional): Sino-foreign Joint Degree Mode */}
            {currentStep === "joint_mode" && (
              <div className="space-y-4">
                <div>
                  <div className="font-mono text-xs font-semibold text-amber-600">
                    ► [中外合办细分] 不同合办模式对应截然不同的 APS 程序
                  </div>
                  <h2 className="mt-1 text-lg font-bold text-slate-900">
                    你的中外合办项目属于哪种具体培养模式？
                  </h2>
                </div>

                <div className="space-y-2.5">
                  {[
                    {
                      id: "cdhaw_group" as const,
                      key: "1",
                      title: "中德合作办学项目（CDHAW / 校际交流团体 P·S 程序）",
                      desc: "通常由本校国际处统一组织团体审核（免个人面谈），直接跳至专业选择",
                    },
                    {
                      id: "2plus2_overseas" as const,
                      key: "2",
                      title: "1+3 / 2+2（赴英/美/澳等境外修读 ≥2 年并获外方本科学位）",
                      desc: "自动启用英联邦/海外分制与里斯本公约豁免提示，并在报告中生成 APS 豁免与双成绩单清单",
                    },
                    {
                      id: "3plus1_cn" as const,
                      key: "3",
                      title: "3+1 / 4+0（主要在国内修读，或拿中方毕业证+学位证）",
                      desc: "绝大多数仍须参加 APS 常规面谈个审，下一步确认你的 APS 办理进度",
                    },
                  ].map((opt) => (
                    <button
                      key={opt.id}
                      onClick={() => {
                        const next = { ...answers, joint_mode: opt.id };
                        if (opt.id === "2plus2_overseas" && next.grade_score == null) {
                          next.grade_scale_mode = "uk_honours";
                          next.grade_max = 80;
                          next.grade_min_pass = 40;
                        }
                        advanceNext(next);
                      }}
                      className="flex w-full items-start gap-3 rounded-xl border border-slate-200 p-4 text-left hover:border-slate-900 hover:bg-slate-50 transition"
                    >
                      <span className="mt-0.5 rounded bg-slate-100 px-2 py-0.5 font-mono text-xs font-bold text-slate-800">
                        [{opt.key}]
                      </span>
                      <div>
                        <div className="text-sm font-semibold text-slate-900">{opt.title}</div>
                        <div className="mt-0.5 text-xs text-slate-500">{opt.desc}</div>
                      </div>
                    </button>
                  ))}
                </div>
              </div>
            )}

            {/* STEP 01-B (Conditional): APS Status */}
            {currentStep === "aps_status" && (
              <div className="space-y-4">
                <div>
                  <div className="font-mono text-xs font-semibold text-amber-600">
                    ► [APS 审核分支] 支持键盘按 Y / P / N 快速答复
                  </div>
                  <h2 className="mt-1 text-lg font-bold text-slate-900">
                    你目前已取得留德人员审核部（APS）证书了吗？
                  </h2>
                  <p className="mt-1 text-xs text-slate-500">
                    APS 从递交材料到面谈出证通常需 8–12 周，将直接参与后续入学季「时间倒挂」可行性校验。
                  </p>
                </div>

                <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-3">
                  {[
                    { id: "passed" as const, key: "Y", title: "已拿到 APS 证书", desc: "可直接投递网申与 VPD" },
                    { id: "in_progress" as const, key: "P", title: "已交材料排队中", desc: "预留约 4 周收尾缓冲" },
                    { id: "not_started" as const, key: "N", title: "尚未办理", desc: "时间线预留 10 周前置期" },
                  ].map((opt) => (
                    <button
                      key={opt.id}
                      onClick={() => advanceNext({ ...answers, aps_status: opt.id })}
                      className="flex flex-col justify-between rounded-xl border border-slate-200 p-4 text-left hover:border-slate-900 hover:bg-slate-50 transition"
                    >
                      <span className="w-fit rounded bg-slate-900 px-2.5 py-0.5 font-mono text-xs font-bold text-amber-400">
                        [{opt.key}]
                      </span>
                      <div className="mt-3">
                        <div className="text-sm font-bold text-slate-900">{opt.title}</div>
                        <div className="mt-0.5 text-xs text-slate-500">{opt.desc}</div>
                      </div>
                    </button>
                  ))}
                </div>
              </div>
            )}

            {/* STEP 02: Target Subjects + Degree Fit + Dynamic Core ECTS Pillars */}
            {currentStep === "subjects" && (
              <div className="space-y-4">
                <div>
                  <div className="font-mono text-xs font-semibold text-amber-600">
                    ► [专业与先修契合度] 按数字 1–9 多选方向，同页核对德国最看重的先修课匹配度
                  </div>
                  <h2 className="mt-1 text-lg font-bold text-slate-900">
                    你计划申请哪个硕士专业方向？与本科专业的契合度如何？
                  </h2>
                </div>

                <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                  {categories.map((cat) => {
                    const selected = answers.subject_ids.includes(cat.id);
                    return (
                      <button
                        key={cat.id}
                        onClick={() => toggleSubjectCategory(cat.id)}
                        className={`flex items-center gap-2.5 rounded-xl border px-3.5 py-2.5 text-left text-xs transition ${
                          selected
                            ? "border-slate-900 bg-slate-900 text-white font-semibold"
                            : "border-slate-200 text-slate-700 hover:border-slate-400"
                        }`}
                      >
                        <span
                          className={`rounded px-1.5 py-0.5 font-mono text-[11px] font-bold ${
                            selected ? "bg-amber-400 text-slate-950" : "bg-slate-100 text-slate-600"
                          }`}
                        >
                          [{cat.key}]
                        </span>
                        <span className="truncate">{cat.label}</span>
                        {selected && <Check className="ml-auto h-3.5 w-3.5 text-amber-400 shrink-0" />}
                      </button>
                    );
                  })}
                </div>

                {/* Inline Degree Fit 3-Way Selector */}
                <div className="rounded-xl border border-slate-200 bg-slate-50/80 p-3.5 space-y-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-xs font-semibold text-slate-800">
                      本科与目标硕士的专业契合度（决定德国同源连续性审查梯度）：
                    </span>
                    <div className="flex flex-wrap gap-1.5 text-xs">
                      {[
                        { id: "same" as const, label: "同源本专业直申" },
                        { id: "related" as const, label: "相近交叉专业 (如数/电申CS)" },
                        { id: "cross" as const, label: "跨大类转专业 (高危预警)" },
                      ].map((df) => (
                        <button
                          key={df.id}
                          type="button"
                          onClick={() => setAnswers((prev) => ({ ...prev, degree_fit: df.id }))}
                          className={`rounded-lg border px-2.5 py-1 font-medium transition ${
                            answers.degree_fit === df.id
                              ? df.id === "cross"
                                ? "border-rose-600 bg-rose-600 text-white"
                                : "border-slate-900 bg-slate-900 text-white"
                              : "border-slate-200 bg-white text-slate-600 hover:border-slate-400"
                          }`}
                        >
                          {df.label}
                        </button>
                      ))}
                    </div>
                  </div>

                  {/* Dynamic Core Module Pillar Checkboxes */}
                  {activeCorePillars.length > 0 && answers.degree_fit !== "cross" && (
                    <div className="border-t border-slate-200/80 pt-2.5 space-y-1.5">
                      <div className="text-[11px] text-slate-500">
                        已修核心模块自查（默认已勾，若本科未学过某项请取消勾选，报告将针对性预警拒信雷区）：
                      </div>
                      <div className="flex flex-wrap gap-1.5">
                        {activeCorePillars.map((pil) => {
                          const checked = answers.completed_pillars.includes(pil.id);
                          return (
                            <button
                              key={pil.id}
                              type="button"
                              onClick={() =>
                                setAnswers((prev) => ({
                                  ...prev,
                                  completed_pillars: checked
                                    ? prev.completed_pillars.filter((x) => x !== pil.id)
                                    : [...prev.completed_pillars, pil.id],
                                }))
                              }
                              className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 text-[11px] font-medium transition ${
                                checked
                                  ? "border-emerald-300 bg-emerald-50 text-emerald-900"
                                  : "border-amber-300 bg-amber-50 text-amber-900"
                              }`}
                            >
                              <span>{checked ? "✓" : "⚠️ 缺:"}</span>
                              <span>{pil.label}</span>
                            </button>
                          );
                        })}
                      </div>
                    </div>
                  )}
                </div>

                <div>
                  <input
                    value={answers.custom_subject}
                    onChange={(e) => setAnswers({ ...answers, custom_subject: e.target.value })}
                    onKeyDown={(e) => {
                      if (
                        e.key === "Enter" &&
                        (answers.subject_ids.length > 0 || answers.custom_subject.trim())
                      ) {
                        advanceNext(answers);
                      }
                    }}
                    placeholder="可选细分英文关键词（如 Robotics, Econometrics, Media, Law）…"
                    className="w-full rounded-xl border border-slate-300 px-3.5 py-2 text-xs sm:text-sm focus:border-slate-900 focus:outline-none"
                  />
                </div>

                <div className="flex items-center justify-end pt-1">
                  <button
                    disabled={!canEarlyGenerate}
                    onClick={() => advanceNext(answers)}
                    className="inline-flex items-center gap-1.5 rounded-xl bg-slate-900 px-5 py-2.5 text-xs font-semibold text-white hover:bg-slate-800 disabled:opacity-40"
                  >
                    确认方向并继续（匹配 {poolCount} 项）
                    <ArrowRight className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
            )}

            {/* STEP 03: Upstream-Aware Adaptive Grade Conversion */}
            {currentStep === "grade" && (
              <div className="space-y-4">
                <div>
                  <div className="font-mono text-xs font-semibold text-amber-600">
                    ► [学术成绩] 已根据你的本科学制预选分制 · 按 Tab 可跳过
                  </div>
                  <h2 className="mt-1 text-lg font-bold text-slate-900">
                    {answers.grade_scale_mode === "german_native"
                      ? "你目前的德国本科绩点（1.0 最优 – 4.0 及格）是多少？"
                      : "你目前的本科均分或 GPA 是多少？"}
                  </h2>
                </div>

                <div className="flex flex-wrap gap-1.5 text-xs">
                  {GRADE_PRESETS.map((sc) => (
                    <button
                      key={sc.mode}
                      type="button"
                      onClick={() => {
                        setGradeInput("");
                        setAnswers((prev) => ({
                          ...prev,
                          grade_scale_mode: sc.mode,
                          grade_max: sc.max,
                          grade_min_pass: sc.min,
                          grade_score: null,
                        }));
                      }}
                      className={`rounded-lg border px-2.5 py-1.5 font-medium transition ${
                        answers.grade_scale_mode === sc.mode
                          ? "border-slate-900 bg-slate-900 text-white"
                          : "border-slate-200 text-slate-600 hover:border-slate-400"
                      }`}
                    >
                      {sc.label}
                    </button>
                  ))}
                </div>

                {answers.grade_scale_mode === "custom" && (
                  <div className="flex flex-wrap items-center gap-3 rounded-xl bg-slate-50 border border-slate-200 p-3 text-xs">
                    <label className="flex items-center gap-1.5">
                      <span className="text-slate-600">学校满分：</span>
                      <input
                        type="number"
                        step="0.1"
                        value={answers.grade_max}
                        onChange={(e) =>
                          setAnswers((prev) => ({
                            ...prev,
                            grade_max: parseFloat(e.target.value) || 100,
                          }))
                        }
                        className="w-20 rounded-lg border border-slate-300 bg-white px-2 py-1 font-mono"
                      />
                    </label>
                    <label className="flex items-center gap-1.5">
                      <span className="text-slate-600">最低及格/拿学位线：</span>
                      <input
                        type="number"
                        step="0.1"
                        value={answers.grade_min_pass}
                        onChange={(e) =>
                          setAnswers((prev) => ({
                            ...prev,
                            grade_min_pass: parseFloat(e.target.value) || 60,
                          }))
                        }
                        className="w-20 rounded-lg border border-slate-300 bg-white px-2 py-1 font-mono"
                      />
                    </label>
                  </div>
                )}

                <div className="flex flex-wrap items-center gap-3">
                  <input
                    autoFocus
                    type="number"
                    step="0.1"
                    value={gradeInput}
                    onChange={(e) => {
                      const val = e.target.value;
                      setGradeInput(val);
                      const num = parseFloat(val);
                      setAnswers((prev) => ({
                        ...prev,
                        grade_score: Number.isFinite(num) ? num : null,
                      }));
                    }}
                    onKeyDown={(e) => {
                      if (e.key === "Enter") advanceNext(answers);
                    }}
                    placeholder={activePreset.placeholder}
                    className="w-44 rounded-xl border border-slate-300 px-4 py-2.5 text-base font-bold focus:border-slate-900 focus:outline-none"
                  />

                  {liveGrade && answers.grade_score != null && (
                    <div className="rounded-xl bg-emerald-50 border border-emerald-200 px-4 py-2 text-xs text-emerald-950">
                      评估德国分：
                      <strong className="ml-1 text-base font-bold text-emerald-800">
                        {liveGrade.german_grade.toFixed(1)}
                      </strong>{" "}
                      ({liveGrade.label})
                    </div>
                  )}

                  <button
                    onClick={() => advanceNext(answers)}
                    className="inline-flex items-center gap-1.5 rounded-xl bg-slate-900 px-4 py-2.5 text-xs font-semibold text-white hover:bg-slate-800"
                  >
                    确认继续
                    <CornerDownLeft className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
            )}

            {/* STEP 04: Multi-Channel Language (IELTS / TOEFL / MOI Waiver / Preparing / German) */}
            {currentStep === "language" && (
              <div className="space-y-4">
                <div>
                  <div className="font-mono text-xs font-semibold text-amber-600">
                    ► [语言准备] 支持雅思 / 托福 / 海本免语言 / 德语标化全通道 · 按 Tab 跳过
                  </div>
                  <h2 className="mt-1 text-lg font-bold text-slate-900">
                    你的目标授课语言及当前标化成绩状态？
                  </h2>
                </div>

                <div className="space-y-2.5">
                  {/* Option 1: IELTS */}
                  <div className="rounded-xl border border-slate-200 p-3.5 space-y-2.5">
                    <div className="text-xs font-bold text-slate-900">
                      [A] 英语授课 — 已考出雅思 (IELTS Academic)
                    </div>
                    <div className="flex flex-wrap items-center gap-2">
                      {[6.0, 6.5, 7.0, 7.5, 8.0].map((sc) => (
                        <button
                          key={sc}
                          onClick={() =>
                            advanceNext({
                              ...answers,
                              teaching_lang: "English",
                              lang_test_type: "ielts",
                              ielts_score: sc,
                              toefl_score: null,
                              lang_status: "ready",
                            })
                          }
                          className="rounded-lg border border-slate-300 bg-slate-50 px-3 py-1.5 text-xs font-bold text-slate-800 hover:border-slate-900 hover:bg-slate-900 hover:text-white transition"
                        >
                          IELTS {sc.toFixed(1)}
                        </button>
                      ))}
                      <div className="flex items-center gap-1.5 ml-1">
                        <input
                          type="number"
                          step="0.5"
                          value={ieltsInput}
                          onChange={(e) => setIeltsInput(e.target.value)}
                          className="w-16 rounded-lg border border-slate-200 px-2 py-1.5 text-xs"
                        />
                        <button
                          onClick={() =>
                            advanceNext({
                              ...answers,
                              teaching_lang: "English",
                              lang_test_type: "ielts",
                              ielts_score: parseFloat(ieltsInput) || 6.5,
                              toefl_score: null,
                              lang_status: "ready",
                            })
                          }
                          className="rounded-lg bg-slate-900 px-2.5 py-1.5 text-xs font-medium text-white"
                        >
                          确定
                        </button>
                      </div>
                    </div>
                  </div>

                  {/* Option 2: TOEFL iBT */}
                  <div className="rounded-xl border border-slate-200 p-3.5 space-y-2.5">
                    <div className="text-xs font-bold text-slate-900">
                      [B] 英语授课 — 已考出托福 (TOEFL iBT)
                    </div>
                    <div className="flex flex-wrap items-center gap-2">
                      {[80, 88, 95, 100, 105].map((tf) => (
                        <button
                          key={tf}
                          onClick={() =>
                            advanceNext({
                              ...answers,
                              teaching_lang: "English",
                              lang_test_type: "toefl",
                              toefl_score: tf,
                              ielts_score: null,
                              lang_status: "ready",
                            })
                          }
                          className="rounded-lg border border-slate-300 bg-slate-50 px-3 py-1.5 text-xs font-bold text-slate-800 hover:border-slate-900 hover:bg-slate-900 hover:text-white transition"
                        >
                          TOEFL {tf}
                        </button>
                      ))}
                      <div className="flex items-center gap-1.5 ml-1">
                        <input
                          type="number"
                          value={toeflInput}
                          onChange={(e) => setToeflInput(e.target.value)}
                          className="w-16 rounded-lg border border-slate-200 px-2 py-1.5 text-xs"
                        />
                        <button
                          onClick={() =>
                            advanceNext({
                              ...answers,
                              teaching_lang: "English",
                              lang_test_type: "toefl",
                              toefl_score: parseInt(toeflInput, 10) || 95,
                              ielts_score: null,
                              lang_status: "ready",
                            })
                          }
                          className="rounded-lg bg-slate-900 px-2.5 py-1.5 text-xs font-medium text-white"
                        >
                          确定
                        </button>
                      </div>
                    </div>
                  </div>

                  {/* Quick buttons: MOI Waiver / Preparing / German */}
                  <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                    <button
                      onClick={() =>
                        advanceNext({
                          ...answers,
                          teaching_lang: "English",
                          lang_test_type: "waived_native_degree",
                          ielts_score: null,
                          toefl_score: null,
                          lang_status: "waived",
                        })
                      }
                      className="rounded-xl border border-slate-200 p-3 text-left hover:border-slate-900 transition"
                    >
                      <div className="text-xs font-bold text-slate-900">
                        英语母语国本科学位免语言
                      </div>
                      <div className="mt-0.5 text-[11px] text-slate-500">
                        英/美/加/澳/爱尔兰等全英学位豁免
                      </div>
                    </button>

                    <button
                      onClick={() =>
                        advanceNext({
                          ...answers,
                          teaching_lang: "English",
                          lang_test_type: "preparing",
                          ielts_score: null,
                          toefl_score: null,
                          lang_status: "preparing",
                        })
                      }
                      className="rounded-xl border border-slate-200 p-3 text-left hover:border-slate-900 transition"
                    >
                      <div className="text-xs font-bold text-slate-900">
                        英语授课 · 标化备考中
                      </div>
                      <div className="mt-0.5 text-[11px] text-slate-500">
                        保留全部项目并插入语言考试时间轴
                      </div>
                    </button>

                    <button
                      onClick={() =>
                        advanceNext({
                          ...answers,
                          teaching_lang: "any",
                          lang_test_type: "german_c1",
                          ielts_score: null,
                          toefl_score: null,
                          lang_status: "ready",
                        })
                      }
                      className="rounded-xl border border-slate-200 p-3 text-left hover:border-slate-900 transition"
                    >
                      <div className="text-xs font-bold text-slate-900">
                        含德语授课 (TestDaF/DSH)
                      </div>
                      <div className="mt-0.5 text-[11px] text-slate-500">
                        同时纳入英德双语及德语硕士
                      </div>
                    </button>
                  </div>

                  {/* Strict Filter Checkbox */}
                  <label className="inline-flex cursor-pointer items-center gap-2 pt-1 text-xs text-slate-600">
                    <input
                      type="checkbox"
                      checked={answers.strict_lang_filter}
                      onChange={(e) =>
                        setAnswers((prev) => ({ ...prev, strict_lang_filter: e.target.checked }))
                      }
                      className="rounded accent-slate-900"
                    />
                    <span>
                      严格剔除语言要求高于我当前分数的项目（默认不勾选：保留高门槛名校并标黄刷分预警，避免筛空结果）
                    </span>
                  </label>
                </div>
              </div>
            )}

            {/* STEP 05 (Conditional): GRE Willingness + Lisbon Recognition Notice */}
            {currentStep === "gre" && (
              <div className="space-y-4">
                <div>
                  <div className="font-mono text-xs font-semibold text-amber-600">
                    ► [GRE / GMAT 意愿] 支持按键盘 Y / N 秒选 · 按 Tab 跳过
                  </div>
                  <h2 className="mt-1 text-lg font-bold text-slate-900">
                    是否已有 GRE 成绩或愿意备考 GRE？
                  </h2>
                </div>

                {isLisbonBachelor && (
                  <div className="rounded-xl border border-emerald-200 bg-emerald-50/70 p-3 text-xs text-emerald-950">
                    <strong>✓ 《里斯本承认公约》自动豁免提示：</strong>
                    检测到你属于海外/德国学位分支，申请 KIT、RWTH 等理工项目已自动豁免针对非公约国的强制 GRE（选「不考 GRE」也不会误删这些理工名校；仅曼海姆等顶尖商科全球看 GMAT/GRE）。
                  </div>
                )}

                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <button
                    onClick={() => advanceNext({ ...answers, gre_willing: "yes" })}
                    className="rounded-xl border border-slate-200 p-4 text-left hover:border-slate-900 hover:bg-slate-50 transition"
                  >
                    <span className="rounded bg-slate-900 px-2.5 py-0.5 font-mono text-xs font-bold text-amber-400">
                      [Y] 愿意考 / 已有成绩
                    </span>
                    <div className="mt-2.5 text-sm font-bold text-slate-900">保留全部名校项目</div>
                    <div className="mt-0.5 text-xs text-slate-500">
                      包含要求或推荐 GRE 的顶尖理工与经济管理项目
                    </div>
                  </button>

                  <button
                    onClick={() => advanceNext({ ...answers, gre_willing: "no" })}
                    className="rounded-xl border border-slate-200 p-4 text-left hover:border-slate-900 hover:bg-slate-50 transition"
                  >
                    <span className="rounded bg-slate-900 px-2.5 py-0.5 font-mono text-xs font-bold text-amber-400">
                      [N] 不考 GRE
                    </span>
                    <div className="mt-2.5 text-sm font-bold text-slate-900">
                      剔除对我强制要求 GRE 的项目
                    </div>
                    <div className="mt-0.5 text-xs text-slate-500">
                      自动保留免 GRE、可选提交或对我适用里斯本豁免的项目
                    </div>
                  </button>
                </div>
              </div>
            )}

            {/* STEP 06: Dynamic Intake + Live Time-Inversion Guard + Tuition Cap */}
            {currentStep === "budget_intake" && (
              <div className="space-y-4">
                <div>
                  <div className="font-mono text-xs font-semibold text-amber-600">
                    ► [入学季与预算可行性] 实时核查距网申死线剩余周数 · 按 Enter 继续
                  </div>
                  <h2 className="mt-1 text-lg font-bold text-slate-900">
                    计划哪一学期入学？{answers.citizenship === "non_eu" ? "每学期学费预算上限是多少？" : ""}
                  </h2>
                </div>

                <div className="space-y-3">
                  <div>
                    <div className="text-xs font-medium text-slate-600 mb-1.5">
                      目标入学学期（系统按当前日期动态推算近 4 季）：
                    </div>
                    <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                      {upcomingIntakes.map((it) => (
                        <button
                          key={it.id}
                          onClick={() => setAnswers({ ...answers, intake: it.id })}
                          className={`rounded-xl border px-3.5 py-2.5 text-left text-xs transition ${
                            answers.intake === it.id
                              ? "border-slate-900 bg-slate-900 text-white"
                              : "border-slate-200 text-slate-700 hover:border-slate-400"
                          }`}
                        >
                          <div className="font-bold">{it.label}</div>
                          <div
                            className={`mt-0.5 text-[11px] ${
                              answers.intake === it.id ? "text-slate-300" : "text-slate-400"
                            }`}
                          >
                            常规国际生截止约 {it.typical_deadline}（剩约 {Math.max(0, it.weeks_to_deadline)} 周）
                          </div>
                        </button>
                      ))}
                    </div>
                  </div>

                  {/* Live Time-Inversion Red Alert Banner */}
                  {liveFeasibility?.is_inverted && (
                    <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-rose-300 bg-rose-50 p-3.5 text-xs text-rose-950">
                      <div className="space-y-0.5 max-w-xl">
                        <div className="font-bold flex items-center gap-1.5 text-rose-800">
                          <AlertTriangle className="h-4 w-4 shrink-0" />
                          时间倒挂红灯预警：{answers.intake} 距常规截止仅剩约{" "}
                          {Math.max(0, liveFeasibility.weeks_left)} 周
                        </div>
                        <p className="text-rose-900/90">
                          完成 {liveFeasibility.reasons.join(" + ")} 预计至少需{" "}
                          <strong>{liveFeasibility.needed_weeks} 周</strong>，极易赶不上{" "}
                          {liveFeasibility.typical_deadline} 截止线！
                        </p>
                      </div>
                      <button
                        type="button"
                        onClick={() =>
                          setAnswers((prev) => ({
                            ...prev,
                            intake: liveFeasibility.suggested_intake,
                          }))
                        }
                        className="shrink-0 rounded-lg bg-rose-700 px-3 py-1.5 font-semibold text-white hover:bg-rose-800"
                      >
                        一键改申 {liveFeasibility.suggested_intake}
                      </button>
                    </div>
                  )}

                  {answers.citizenship === "non_eu" && (
                    <div>
                      <div className="text-xs font-medium text-slate-600 mb-1.5">
                        每学期非欧盟学费上限：
                      </div>
                      <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                        {[
                          { val: 0, label: "仅看免学费 (0 €/学期)", sub: "北威/萨克森/黑森/柏林等免学费公立校" },
                          { val: 1500, label: "≤ 1,500 €/学期", sub: "纳入巴符州名校 (KIT/海德堡/曼海姆/弗莱堡)" },
                          { val: null, label: "预算不限", sub: "纳入 TUM (4,000–6,000€) 及全部高校" },
                        ].map((b) => (
                          <button
                            key={String(b.val)}
                            onClick={() => setAnswers({ ...answers, max_tuition_eur: b.val })}
                            className={`rounded-xl border p-3 text-left transition ${
                              answers.max_tuition_eur === b.val
                                ? "border-slate-900 bg-slate-900 text-white"
                                : "border-slate-200 text-slate-700 hover:border-slate-400"
                            }`}
                          >
                            <div className="text-xs font-bold">{b.label}</div>
                            <div
                              className={`mt-0.5 text-[11px] ${
                                answers.max_tuition_eur === b.val ? "text-slate-300" : "text-slate-400"
                              }`}
                            >
                              {b.sub}
                            </div>
                          </button>
                        ))}
                      </div>
                    </div>
                  )}
                </div>

                <div className="flex justify-end pt-2">
                  <button
                    onClick={() => advanceNext(answers)}
                    className="inline-flex items-center gap-1.5 rounded-xl bg-slate-900 px-5 py-2.5 text-xs font-semibold text-white hover:bg-slate-800"
                  >
                    确认（当前匹配 {poolCount} 个项目）
                    <ArrowRight className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
            )}

            {/* STEP 07: Optional Target University / Live Official URL */}
            {currentStep === "target_extra" && (
              <div className="space-y-4">
                <div>
                  <div className="font-mono text-xs font-semibold text-amber-600">
                    ► [最后一步 · 可选补充] 直接按 Enter 立即生成分层定校报告与完整时间轴
                  </div>
                  <h2 className="mt-1 text-lg font-bold text-slate-900">
                    有没有特别想重点评估的学校，或手头某个项目的官网 URL？
                  </h2>
                  <p className="mt-1 text-xs text-slate-500">
                    若粘贴德国大学项目官网链接（http/https），Agent 会实时抓取该网页正文核查先修课学分与截止日期；没有可直接回车跳过。
                  </p>
                </div>

                <input
                  autoFocus
                  value={answers.target_extra}
                  onChange={(e) => setAnswers({ ...answers, target_extra: e.target.value })}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") runEvaluation(answers);
                  }}
                  placeholder="可选：如“重点看亚琛和达姆”或粘贴 https://... 官网链接（直接按 Enter 生成报告）"
                  className="w-full rounded-xl border border-slate-300 px-4 py-3 text-sm focus:border-slate-900 focus:outline-none"
                />

                <div className="flex flex-wrap items-center justify-end gap-3 pt-2">
                  <button
                    onClick={() => runEvaluation(answers)}
                    className="inline-flex items-center gap-2 rounded-xl bg-slate-900 px-6 py-3 text-sm font-bold text-amber-400 hover:bg-slate-800 shadow-md transition"
                  >
                    <Sparkles className="h-4 w-4" />
                    立即生成留德冲刺/主申/保底评估方案
                  </button>
                </div>
              </div>
            )}

            {/* Wizard Footer Bar: Back, Skip & Early Finish */}
            <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 pt-4 text-xs text-slate-400">
              <div className="flex items-center gap-2">
                {safeIdx > 0 && (
                  <button
                    onClick={goPrevStep}
                    className="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white px-3 py-1.5 font-medium text-slate-700 hover:bg-slate-100"
                  >
                    <ArrowLeft className="h-3.5 w-3.5" />
                    上一步
                  </button>
                )}
                <span className="hidden sm:inline">
                  按 <code>1-9</code> 或 <code>Y/N</code> 秒选 ·{" "}
                  {currentStep !== "bachelor_region" && currentStep !== "subjects"
                    ? "按 Tab 跳过本题"
                    : "本题为必选基线"}
                </span>
              </div>

              <div className="flex items-center gap-2">
                {currentStep !== "bachelor_region" &&
                  currentStep !== "subjects" &&
                  currentStep !== "target_extra" && (
                    <button
                      onClick={skipCurrentStep}
                      className="inline-flex items-center gap-1 rounded-lg border border-slate-200 px-3 py-1.5 font-medium text-slate-600 hover:bg-slate-100"
                    >
                      <SkipForward className="h-3.5 w-3.5" />
                      跳过此题
                    </button>
                  )}

                {canEarlyGenerate && currentStep !== "target_extra" && (
                  <button
                    onClick={() => runEvaluation(answers)}
                    className="inline-flex items-center gap-1 rounded-lg bg-amber-100 px-3 py-1.5 font-semibold text-amber-950 hover:bg-amber-200"
                  >
                    <Zap className="h-3.5 w-3.5" />
                    跳过后续直接生成 ({poolCount}项)
                  </button>
                )}
              </div>
            </div>
          </div>
        </div>
      </div>
    );
  }

  // ========================================================================
  // VIEW 2: Structured Assessment Report + Balanced Portfolio + Full Timeline
  // ========================================================================
  const allPrograms = diagnosis?.matched_programs || [];
  const tierCounts = {
    reach: allPrograms.filter((p) => p.tier_key === "reach").length,
    match: allPrograms.filter((p) => p.tier_key === "match").length,
    safe: allPrograms.filter((p) => p.tier_key === "safe").length,
  };
  const visiblePrograms =
    tierFilter === "all" ? allPrograms : allPrograms.filter((p) => p.tier_key === tierFilter);

  return (
    <div className="mx-auto max-w-6xl px-4 py-6 space-y-6">
      {/* Editable CLI Parameter Trail Header */}
      <div className="rounded-2xl border border-slate-300 bg-slate-900 p-4 text-xs text-slate-200 shadow-sm space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 font-mono">
            <CheckCircle2 className="h-4 w-4 text-emerald-400" />
            <span className="font-bold text-white">destudy://assessment-report-v2.6</span>
            {diagnosis && (
              <span className="rounded bg-emerald-500/20 px-2 py-0.5 text-emerald-300">
                共命中 {diagnosis.total_matched} 项 · 已智能配比 Top {allPrograms.length}
              </span>
            )}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {onOpenChatWithContext && diagnosis && (
              <button
                onClick={() =>
                  onOpenChatWithContext(
                    `基于我刚生成的向导定校结果，请帮我深入核对主申项目的先修课 ECTS 模块要求、申请材料公证清单与关键截止节点。`,
                    buildReportSeedSummary()
                  )
                }
                className="inline-flex items-center gap-1 rounded-lg border border-amber-400/40 bg-amber-400/15 px-3 py-1.5 text-xs font-semibold text-amber-300 hover:bg-amber-400/25"
              >
                <Sparkles className="h-3.5 w-3.5" />
                转入多智能体工作台深聊 →
              </button>
            )}
            <button
              onClick={() => setMode("wizard")}
              className="rounded-lg border border-slate-700 bg-slate-800 px-3 py-1.5 text-xs font-medium text-slate-200 hover:bg-slate-700"
            >
              ← 返回向导调整条件
            </button>
            <button
              onClick={() => runEvaluation(answers)}
              className="inline-flex items-center gap-1 rounded-lg bg-amber-400 px-3 py-1.5 text-xs font-bold text-slate-950 hover:bg-amber-300"
            >
              <RotateCcw className="h-3.5 w-3.5" />
              重新评估
            </button>
          </div>
        </div>

        <div className="flex flex-wrap gap-1.5">
          {stepFlow.map((sid, idx) => {
            const s = formatStepSummary(sid);
            return (
              <button
                key={sid}
                onClick={() => {
                  setStepIdx(idx);
                  setMode("wizard");
                }}
                title="点击回到该步骤修改"
                className="rounded-lg border border-slate-700 bg-slate-800/90 px-2.5 py-1 text-[11px] hover:border-amber-400 transition"
              >
                <span className="text-slate-400">{s.title}: </span>
                <span className={s.skipped ? "text-slate-400 italic" : "text-amber-300 font-medium"}>
                  {s.val}
                </span>
              </button>
            );
          })}
        </div>
      </div>

      {diagnosis && (
        <>
          {/* Quick KPI strip */}
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
            <div className="rounded-2xl border border-slate-200 bg-white p-4">
              <div className="text-xs text-slate-500">评估德国分 (1.0 最优)</div>
              <div className="mt-1 text-xl font-bold text-slate-900">
                {diagnosis.german_grade
                  ? `${diagnosis.german_grade.german_grade.toFixed(1)} (${diagnosis.german_grade.label.split(" ")[0]})`
                  : "未填写成绩 (已跳过)"}
              </div>
            </div>
            <div className="rounded-2xl border border-slate-200 bg-white p-4">
              <div className="text-xs text-slate-500">首年签证自保金 (Sperrkonto)</div>
              <div className="mt-1 text-xl font-bold text-slate-900">
                {answers.citizenship === "non_eu"
                  ? `${diagnosis.blocked_account.total_eur.toLocaleString()} € / 12个月`
                  : "欧盟/德高身份免自保金"}
              </div>
            </div>
            <div className="rounded-2xl border border-slate-200 bg-white p-4">
              <div className="text-xs text-slate-500">
                申请窗口评估 ({diagnosis.timeline.intake})
              </div>
              <div
                className={`mt-1 text-sm font-bold truncate ${
                  diagnosis.intake_feasibility?.is_inverted ? "text-rose-700" : "text-emerald-700"
                }`}
              >
                {diagnosis.intake_feasibility?.is_inverted
                  ? `⚠️ 时间倒挂预警（距死线仅 ~${Math.max(0, diagnosis.intake_feasibility.weeks_left)} 周）`
                  : `✓ 时间窗口充裕（余 ~${diagnosis.intake_feasibility?.weeks_left ?? 20} 周）`}
              </div>
            </div>
          </div>

          {/* Section 1: Gap & Risk Diagnosis Matrix */}
          <div className="rounded-2xl border border-slate-200 bg-white p-5 space-y-3">
            <h3 className="text-base font-bold text-slate-900 flex items-center gap-2">
              <ShieldAlert className="h-5 w-5 text-amber-600" />
              1. 个人背景硬性门槛、先修课与防坑诊断清单
            </h3>
            <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
              {diagnosis.risks.map((r, i) => {
                const style =
                  r.level === "high"
                    ? "border-rose-200 bg-rose-50/70 text-rose-950"
                    : r.level === "medium"
                    ? "border-amber-200 bg-amber-50/60 text-amber-950"
                    : "border-blue-200 bg-blue-50/50 text-slate-800";
                return (
                  <div key={i} className={`rounded-xl border p-4 space-y-1.5 ${style}`}>
                    <div className="flex items-start justify-between gap-2">
                      <span className="text-xs font-bold flex items-center gap-1.5">
                        {r.level === "high" ? (
                          <AlertTriangle className="h-4 w-4 text-rose-600 shrink-0" />
                        ) : (
                          <Info className="h-4 w-4 text-amber-600 shrink-0" />
                        )}
                        {r.title}
                      </span>
                      {r.url && (
                        <a
                          href={r.url}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="shrink-0 inline-flex items-center gap-0.5 text-[11px] font-medium underline"
                        >
                          官方说明
                          <ExternalLink className="h-3 w-3" />
                        </a>
                      )}
                    </div>
                    <p className="text-xs leading-relaxed opacity-90">{r.detail}</p>
                  </div>
                );
              })}
            </div>
          </div>

          {/* Section 2: Balanced Reach / Match / Safe Portfolio + 1-Click Import */}
          <div className="rounded-2xl border border-slate-200 bg-white p-5 space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <h3 className="text-base font-bold text-slate-900">
                  2. 智能适配重排与「冲刺 / 主申 / 保底」梯度组合（共命中 {diagnosis.total_matched} 项）
                </h3>
                <div className="mt-2 flex flex-wrap items-center gap-1.5 text-xs">
                  {[
                    { id: "all" as const, label: `全部推荐 (${allPrograms.length})` },
                    { id: "reach" as const, label: `冲刺 Reach (${tierCounts.reach})` },
                    { id: "match" as const, label: `主申 Match (${tierCounts.match})` },
                    { id: "safe" as const, label: `稳妥 Safe (${tierCounts.safe})` },
                  ].map((tabItem) => (
                    <button
                      key={tabItem.id}
                      onClick={() => setTierFilter(tabItem.id)}
                      className={`rounded-lg border px-2.5 py-1 font-medium transition ${
                        tierFilter === tabItem.id
                          ? "border-slate-900 bg-slate-900 text-white"
                          : "border-slate-200 bg-slate-50 text-slate-600 hover:border-slate-400"
                      }`}
                    >
                      {tabItem.label}
                    </button>
                  ))}
                </div>
              </div>

              {onImportPortfolio && allPrograms.length > 0 && (
                <button
                  onClick={() => {
                    onImportPortfolio(allPrograms.slice(0, 6));
                    setImportedToast(true);
                    window.setTimeout(() => setImportedToast(false), 2000);
                  }}
                  className="inline-flex items-center gap-1.5 rounded-xl bg-slate-900 px-3.5 py-2 text-xs font-semibold text-amber-400 hover:bg-slate-800 transition"
                >
                  <FolderPlus className="h-4 w-4" />
                  {importedToast ? "✓ 已带定档同步至选校看板" : "一键将前 6 项梯度组合导入选校看板"}
                </button>
              )}
            </div>

            {visiblePrograms.length === 0 ? (
              <div className="rounded-xl bg-slate-50 p-6 text-center text-xs text-slate-500">
                当前档位暂无候选项目，请切换上方梯度标签或放宽筛选条件。
              </div>
            ) : (
              <div className="grid grid-cols-1 gap-3 md:grid-cols-2 lg:grid-cols-3">
                {visiblePrograms.map((p) => {
                  const isPinned = pinnedIds.has(p.id);
                  const badgeCls =
                    p.tier_key === "reach"
                      ? "bg-rose-100 text-rose-900 border-rose-200"
                      : p.tier_key === "safe"
                      ? "bg-emerald-100 text-emerald-900 border-emerald-200"
                      : "bg-blue-100 text-blue-900 border-blue-200";

                  return (
                    <div
                      key={p.id}
                      className="flex flex-col justify-between rounded-xl border border-slate-200 p-4 hover:border-slate-400 transition"
                    >
                      <div>
                        <div className="flex items-center justify-between gap-2">
                          <span className={`rounded border px-2 py-0.5 text-[11px] font-bold ${badgeCls}`}>
                            {p.tier_label}
                          </span>
                          <span className="text-xs font-semibold text-emerald-700">
                            {p.tuition_non_eu_eur === 0
                              ? "免学费 0€"
                              : p.tuition_non_eu_eur != null
                              ? `${p.tuition_non_eu_eur} €/学期`
                              : "学费见官网"}
                          </span>
                        </div>
                        <h4 className="mt-2 text-sm font-bold text-slate-900 line-clamp-2">
                          {formatProgramTitle(p.degree, p.name)}
                        </h4>
                        <p className="mt-0.5 text-xs text-slate-600">
                          {p.university} {p.city ? `· ${p.city}` : ""}
                        </p>

                        {p.match_warnings.length > 0 && (
                          <div className="mt-2 flex flex-wrap gap-1">
                            {p.match_warnings.map((w, wi) => (
                              <span
                                key={wi}
                                className="rounded bg-amber-100 px-1.5 py-0.5 text-[10px] font-medium text-amber-900"
                              >
                                ⚠️ {w}
                              </span>
                            ))}
                          </div>
                        )}
                      </div>

                      <div className="mt-3 flex items-center justify-between border-t border-slate-100 pt-2.5 text-xs">
                        <button
                          onClick={() => onTogglePin(p, p.tier_key)}
                          className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 font-medium ${
                            isPinned
                              ? "border-amber-300 bg-amber-50 text-amber-900"
                              : "border-slate-200 text-slate-600 hover:bg-slate-50"
                          }`}
                        >
                          {isPinned ? <Check className="h-3.5 w-3.5" /> : <BookmarkPlus className="h-3.5 w-3.5" />}
                          {isPinned ? "已入看板" : "带定档入看板"}
                        </button>

                        <div className="flex items-center gap-2">
                          {p.url && (
                            <button
                              onClick={() =>
                                handleTargetedCommand(
                                  `请调用 inspect_official_url 实时抓取并解读 ${p.university}「${p.name}」官网页面的具体先修课学分与申请材料要求：${p.url}`
                                )
                              }
                              className="text-blue-700 hover:underline font-medium"
                            >
                              AI 读官网
                            </button>
                          )}
                          {p.url && (
                            <a
                              href={p.url}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="inline-flex items-center gap-0.5 text-slate-500 hover:text-slate-900"
                            >
                              官网
                              <ExternalLink className="h-3 w-3" />
                            </a>
                          )}
                        </div>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>

          {/* Section 3: Full Visual Backwards-Planned Timeline */}
          <div className="rounded-2xl border border-slate-200 bg-white p-5 space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h3 className="text-base font-bold text-slate-900 flex items-center gap-2">
                <CalendarClock className="h-5 w-5 text-blue-600" />
                3. {diagnosis.timeline.intake} 倒推关键节点时间轴（开学日 {diagnosis.timeline.semester_start}）
              </h3>
              <span className="text-[11px] text-slate-400">{diagnosis.timeline.disclaimer}</span>
            </div>

            <div className="relative pl-4 border-l-2 border-slate-200 space-y-2.5">
              {diagnosis.timeline.milestones.map((ms, idx) => {
                const overdue = Boolean(ms.status && ms.status.includes("已过期"));
                return (
                  <div
                    key={idx}
                    className={`relative rounded-xl border p-3 text-xs ${
                      overdue
                        ? "border-rose-200 bg-rose-50/70 text-rose-950"
                        : "border-slate-100 bg-slate-50/70 text-slate-800"
                    }`}
                  >
                    <span
                      className={`absolute -left-[21px] top-3.5 h-2.5 w-2.5 rounded-full border-2 border-white ${
                        overdue ? "bg-rose-600" : "bg-slate-800"
                      }`}
                    />
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="font-mono font-bold">
                        {ms.date}{" "}
                        {overdue && (
                          <span className="ml-1 rounded bg-rose-600 px-1.5 py-0.5 text-[10px] text-white">
                            {ms.status}
                          </span>
                        )}
                      </span>
                      <span className="font-semibold flex-1">{ms.task}</span>
                    </div>
                    {ms.why && <p className="mt-1 text-[11px] opacity-80">{ms.why}</p>}
                  </div>
                );
              })}
            </div>
          </div>

          {/* Section 4: AI Strategic Review */}
          <div className="rounded-2xl border border-slate-200 bg-white p-5 space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h3 className="text-base font-bold text-slate-900 flex items-center gap-2">
                <Sparkles className="h-5 w-5 text-amber-500" />
                4. AI 顾问深度定校策略与官方原文核验
              </h3>
              {lastTrace && (
                <span className="font-mono text-[11px] text-slate-400">
                  {(lastTrace.latency_ms / 1000).toFixed(2)}s · {lastTrace.total_tokens} tokens
                </span>
              )}
            </div>

            {!hasReadyKey && !aiCommentary ? (
              <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-amber-200 bg-amber-50/70 p-4 text-xs text-amber-950">
                <div>
                  <strong>上方确定性选校组合、时间倒挂核查与完整时间轴已生成完毕！</strong>
                  <p className="mt-0.5 text-slate-600">
                    配置你的大模型 API Key（仅存本地浏览器）即可解锁 AI 顾问针对性破局点评与实时网页阅读。
                  </p>
                </div>
                <button
                  onClick={onOpenSettings}
                  className="inline-flex items-center gap-1.5 rounded-xl bg-slate-900 px-4 py-2 font-semibold text-white hover:bg-slate-800"
                >
                  <KeyRound className="h-3.5 w-3.5 text-amber-400" />
                  配置 API Key 解锁 AI 点评
                </button>
              </div>
            ) : (
              <>
                {aiStreaming && (
                  <div className="inline-flex items-center gap-2 rounded-lg bg-slate-100 px-3 py-1.5 text-xs text-slate-600">
                    <Loader2 className="h-3.5 w-3.5 animate-spin text-amber-600" />
                    {aiStatus}
                  </div>
                )}

                {aiCommentary && (
                  <div className="markdown-body text-sm text-slate-800">
                    <RichCitationMarkdown
                      content={aiCommentary + (aiStreaming ? " ▍" : "")}
                      maxCitations={citations.length}
                      onSelectCitation={setDrawerIdx}
                    />
                  </div>
                )}

                {citations.length > 0 && (
                  <div className="flex flex-wrap items-center gap-1.5 border-t border-slate-100 pt-3">
                    <span className="text-[11px] font-medium text-slate-500">官方原文依据：</span>
                    {citations.map((c, idx) => (
                      <button
                        key={c.chunk_id || idx}
                        onClick={() => setDrawerIdx(idx)}
                        className="rounded-md border border-blue-200 bg-blue-50 px-2 py-0.5 text-[11px] font-medium text-blue-800 hover:bg-blue-100"
                      >
                        [{idx + 1}] {c.university || c.title.slice(0, 18)}
                      </button>
                    ))}
                  </div>
                )}
              </>
            )}
          </div>

          {/* Follow-up command results + 1-click promote to persistent Thread */}
          {followUps.map((f, i) => (
            <div key={i} className="rounded-2xl border border-slate-200 bg-white p-5 space-y-2.5">
              <div className="flex items-center justify-between gap-2">
                <div className="font-mono text-xs font-semibold text-slate-500">► 指令：{f.q}</div>
                {onOpenChatWithContext && !f.status && f.a && (
                  <button
                    onClick={() =>
                      onOpenChatWithContext(
                        `请继续围绕刚才的讨论深入分析：${f.q}`,
                        `${buildReportSeedSummary()}\n刚才追问：${f.q}\n顾问结论：${f.a.slice(0, 500)}`
                      )
                    }
                    className="inline-flex items-center gap-1 text-[11px] font-semibold text-blue-700 hover:underline"
                  >
                    <MessageSquareShare className="h-3.5 w-3.5" />
                    沉淀至 AI 顾问工作台继续深聊 →
                  </button>
                )}
              </div>
              {f.status ? (
                <div className="inline-flex items-center gap-2 text-xs text-slate-500">
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  {f.status}
                </div>
              ) : (
                <div className="markdown-body text-sm">
                  <RichCitationMarkdown
                    content={f.a}
                    maxCitations={citations.length}
                    onSelectCitation={setDrawerIdx}
                  />
                </div>
              )}
            </div>
          ))}

          {/* Section 5: Compact Contextual Command Bar */}
          <div className="rounded-2xl border border-slate-300 bg-white p-4 shadow-xs space-y-2.5">
            <div className="flex flex-wrap items-center gap-1.5 text-xs">
              <span className="font-mono font-semibold text-slate-500 mr-1">快捷指令:</span>
              {[
                "帮我生成上述主申项目的详细申请材料准备清单（含公证与课程描述要求）",
                "对比前 3 个推荐项目的录取硬门槛与先修课偏好差异",
                "针对我的背景，文书（动机信 / Writing Sample / CV）最该突出什么？",
              ].map((presetCmd, idx) => (
                <button
                  key={idx}
                  disabled={cmdRunning}
                  onClick={() => handleTargetedCommand(presetCmd)}
                  className="rounded-lg border border-slate-200 bg-slate-50 px-2.5 py-1 text-[11px] text-slate-700 hover:border-slate-900 hover:bg-slate-100"
                >
                  /{idx === 0 ? "checklist 材料清单" : idx === 1 ? "compare 门槛对比" : "sop 文书重点"}
                </button>
              ))}
            </div>

            <div className="flex items-center gap-2">
              <span className="font-mono text-sm font-bold text-amber-600 pl-1">&gt;</span>
              <input
                value={cmdInput}
                onChange={(e) => setCmdInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") handleTargetedCommand();
                }}
                placeholder="当场快问快答，或点击右上角『转入多智能体工作台深聊』保存到长期会话…"
                className="flex-1 bg-transparent py-1.5 text-sm focus:outline-none"
              />
              <button
                disabled={!cmdInput.trim() || cmdRunning}
                onClick={() => handleTargetedCommand()}
                className="rounded-xl bg-slate-900 px-4 py-2 text-xs font-semibold text-white hover:bg-slate-800 disabled:opacity-40"
              >
                执行
              </button>
            </div>
          </div>
        </>
      )}

      <CitationDrawer
        citations={citations}
        activeIdx={drawerIdx}
        onClose={() => setDrawerIdx(null)}
        onSelectIdx={setDrawerIdx}
      />
    </div>
  );
}
