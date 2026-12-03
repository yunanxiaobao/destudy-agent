import { useEffect, useState } from "react";
import { Calculator, CalendarClock, Coins, Trash2 } from "lucide-react";
import {
  buildTimelineApi,
  calcBlockedAccountApi,
  convertGradeApi,
  fetchWizardMeta,
} from "../lib/api";
import type { UpcomingIntakeOption, UserProfile } from "../lib/types";

interface Props {
  profile?: UserProfile;
  pinnedPrograms: { id: string; label: string }[];
  onRemovePin: (id: string) => void;
}

export function ApplicationToolkit({ profile, pinnedPrograms, onRemovePin }: Props) {
  // Grade state
  const [score, setScore] = useState("85");
  const [maxScore, setMaxScore] = useState("100");
  const [minPass, setMinPass] = useState("60");
  const [gradeRes, setGradeRes] = useState<{
    german_grade: number;
    label: string;
    formula: string;
    note: string;
  } | null>(null);
  const [gradeErr, setGradeErr] = useState("");

  // Blocked account state
  const [months, setMonths] = useState(12);
  const [baRes, setBaRes] = useState<{
    months: number;
    monthly_eur: number;
    total_eur: number;
    as_of: string;
    note: string;
  } | null>(null);

  // Timeline state (synced dynamically with upcoming intakes & user profile!)
  const [upcomingIntakes, setUpcomingIntakes] = useState<UpcomingIntakeOption[]>([
    { id: "SS2027", label: "SS 2027 夏季入学", semester_start: "2027-04-01", typical_deadline: "2027-01-15", weeks_to_deadline: 6, recommended: false },
    { id: "WS2027", label: "WS 2027 冬季入学", semester_start: "2027-10-01", typical_deadline: "2027-05-31", weeks_to_deadline: 26, recommended: true },
    { id: "SS2028", label: "SS 2028 夏季入学", semester_start: "2028-04-01", typical_deadline: "2028-01-15", weeks_to_deadline: 58, recommended: false },
    { id: "WS2028", label: "WS 2028 冬季入学", semester_start: "2028-10-01", typical_deadline: "2028-05-31", weeks_to_deadline: 78, recommended: false },
  ]);
  const [intake, setIntake] = useState("WS2027");
  const [hasAps, setHasAps] = useState(false);
  const [hasLang, setHasLang] = useState(false);
  const [timelineRes, setTimelineRes] = useState<{
    intake: string;
    semester_start: string;
    milestones: { date: string; task: string; why: string; status: string }[];
    disclaimer: string;
  } | null>(null);

  useEffect(() => {
    fetchWizardMeta()
      .then((d) => {
        if (d.upcoming_intakes.length > 0) setUpcomingIntakes(d.upcoming_intakes);
      })
      .catch(() => {});
  }, []);

  // Auto-hydrate from user's Wizard / Advisor profile when available
  useEffect(() => {
    if (!profile) return;
    if (typeof profile.target_intake === "string" && /^(WS|SS)\d{4}$/i.test(profile.target_intake.trim())) {
      setIntake(profile.target_intake.trim().toUpperCase());
    }
    if (typeof profile.aps_status === "string") {
      const a = profile.aps_status.toLowerCase();
      if (a.includes("passed") || a.includes("免") || a.includes("已拿") || a.includes("已通过")) {
        setHasAps(true);
      }
    }
    if (typeof profile.language_score === "string") {
      const l = profile.language_score.toLowerCase();
      if (l.includes("ielts") || l.includes("toefl") || l.includes("免语言") || l.includes("c1")) {
        setHasLang(true);
      }
    }
    if (typeof profile.gpa_score === "string") {
      const m = profile.gpa_score.match(/^(\d+(?:\.\d+)?)\s*\/\s*(\d+(?:\.\d+)?)/);
      if (m) {
        const sc = parseFloat(m[1]);
        const mx = parseFloat(m[2]);
        if (mx > 1.0) {
          setScore(String(sc));
          setMaxScore(String(mx));
          setMinPass(mx <= 5.0 ? "1.0" : mx === 80 ? "40" : "60");
        }
      }
    }
  }, [profile]);

  useEffect(() => {
    convertGradeApi(Number(score), Number(maxScore), Number(minPass))
      .then((r) => {
        setGradeRes(r);
        setGradeErr("");
      })
      .catch((e) => setGradeErr(e.message));
  }, [score, maxScore, minPass]);

  useEffect(() => {
    calcBlockedAccountApi(months).then(setBaRes).catch(() => {});
  }, [months]);

  useEffect(() => {
    buildTimelineApi({
      intake,
      program_ids: pinnedPrograms.map((p) => p.id),
      has_aps: hasAps,
      has_language_score: hasLang,
    })
      .then(setTimelineRes)
      .catch(() => {});
  }, [intake, pinnedPrograms, hasAps, hasLang]);

  return (
    <div className="mx-auto max-w-6xl px-4 py-6 space-y-6">
      <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
        {/* Bavarian Grade Converter */}
        <div className="rounded-2xl border border-slate-200 bg-white p-5 shadow-2xs space-y-4">
          <div className="flex items-center gap-2">
            <Calculator className="h-5 w-5 text-blue-600" />
            <h3 className="font-bold text-slate-900">改良巴伐利亚公式均分换算（免 Token 实时计算）</h3>
          </div>

          <div className="grid grid-cols-3 gap-3 text-xs">
            <div>
              <label className="text-slate-500">你的均分 / GPA</label>
              <input
                type="number"
                step="0.1"
                value={score}
                onChange={(e) => setScore(e.target.value)}
                className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm font-medium"
              />
            </div>
            <div>
              <label className="text-slate-500">满分制 (如 100 / 4.0)</label>
              <input
                type="number"
                step="0.1"
                value={maxScore}
                onChange={(e) => setMaxScore(e.target.value)}
                className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm font-medium"
              />
            </div>
            <div>
              <label className="text-slate-500">最低及格线 (如 60 / 1.0)</label>
              <input
                type="number"
                step="0.1"
                value={minPass}
                onChange={(e) => setMinPass(e.target.value)}
                className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm font-medium"
              />
            </div>
          </div>

          {gradeErr ? (
            <div className="rounded-xl bg-rose-50 p-3 text-xs text-rose-700">{gradeErr}</div>
          ) : (
            gradeRes && (
              <div className="rounded-xl bg-slate-900 p-4 text-white flex items-center justify-between">
                <div>
                  <div className="text-xs text-slate-400">德国等级分（截断一位小数）</div>
                  <div className="mt-1 text-3xl font-bold text-amber-400">
                    {gradeRes.german_grade.toFixed(1)}
                  </div>
                  <div className="mt-0.5 text-xs text-emerald-300">{gradeRes.label}</div>
                </div>
                <div className="text-right text-xs text-slate-300 max-w-xs">
                  <div className="font-mono">{gradeRes.formula}</div>
                  <p className="mt-1 text-[11px] text-slate-400">{gradeRes.note}</p>
                </div>
              </div>
            )
          )}
        </div>

        {/* Blocked Account Calculator */}
        <div className="rounded-2xl border border-slate-200 bg-white p-5 shadow-2xs space-y-4">
          <div className="flex items-center gap-2">
            <Coins className="h-5 w-5 text-amber-600" />
            <h3 className="font-bold text-slate-900">留学签证自保金计算器（Sperrkonto）</h3>
          </div>

          <div>
            <div className="flex justify-between text-xs text-slate-600">
              <span>存入月数</span>
              <span className="font-semibold text-slate-900">{months} 个月</span>
            </div>
            <input
              type="range"
              min={6}
              max={24}
              value={months}
              onChange={(e) => setMonths(Number(e.target.value))}
              className="mt-2 w-full accent-slate-900"
            />
          </div>

          {baRes && (
            <div className="rounded-xl border border-amber-200 bg-amber-50/60 p-4 space-y-1.5">
              <div className="flex items-baseline justify-between">
                <span className="text-xs text-amber-900">法定最低冻结总额</span>
                <span className="text-2xl font-bold text-slate-900">
                  {baRes.total_eur.toLocaleString()} €
                </span>
              </div>
              <div className="text-xs text-slate-600">
                标准：{baRes.monthly_eur} € / 月（参考基线：{baRes.as_of}）
              </div>
              <p className="text-[11px] leading-relaxed text-slate-500">{baRes.note}</p>
            </div>
          )}
        </div>
      </div>

      {/* Backwards Application Timeline */}
      <div className="rounded-2xl border border-slate-200 bg-white p-5 shadow-2xs space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <CalendarClock className="h-5 w-5 text-emerald-600" />
            <h3 className="font-bold text-slate-900">倒推式留德申请时间线规划（已同步个人档案）</h3>
          </div>

          <div className="flex flex-wrap items-center gap-3 text-xs">
            <select
              value={intake}
              onChange={(e) => setIntake(e.target.value)}
              className="rounded-lg border border-slate-200 bg-slate-50 px-3 py-1.5 font-medium"
            >
              {upcomingIntakes.map((it) => (
                <option key={it.id} value={it.id}>
                  {it.label}
                </option>
              ))}
            </select>

            <label className="inline-flex items-center gap-1.5">
              <input
                type="checkbox"
                checked={hasAps}
                onChange={(e) => setHasAps(e.target.checked)}
                className="accent-slate-900"
              />
              已拿到 / 免除 APS 证书
            </label>

            <label className="inline-flex items-center gap-1.5">
              <input
                type="checkbox"
                checked={hasLang}
                onChange={(e) => setHasLang(e.target.checked)}
                className="accent-slate-900"
              />
              已考出合格语言 / 免语言
            </label>
          </div>
        </div>

        {/* Pinned target programs */}
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <span className="text-slate-500">绑定截止日期的候选项目：</span>
          {pinnedPrograms.length === 0 ? (
            <span className="text-slate-400">
              暂未绑定（可在「规划向导」或「项目库」加入看板，自动带入各校真实截止日）
            </span>
          ) : (
            pinnedPrograms.map((p) => (
              <span
                key={p.id}
                className="inline-flex items-center gap-1 rounded-full bg-amber-100 px-2.5 py-0.5 text-amber-950 font-medium"
              >
                {p.label}
                <button onClick={() => onRemovePin(p.id)} className="hover:text-rose-600">
                  <Trash2 className="h-3 w-3" />
                </button>
              </span>
            ))
          )}
        </div>

        {timelineRes && (
          <div className="relative mt-2 border-l-2 border-slate-200 pl-5 space-y-3">
            {timelineRes.milestones.map((m, idx) => (
              <div key={idx} className="relative">
                <span
                  className={`absolute -left-[25px] top-1.5 h-3 w-3 rounded-full border-2 border-white ${
                    m.status ? "bg-rose-500" : "bg-slate-900"
                  }`}
                />
                <div className="flex flex-wrap items-baseline gap-2">
                  <span className="font-mono text-xs font-semibold text-slate-900">{m.date}</span>
                  {m.status && (
                    <span className="rounded bg-rose-100 px-1.5 py-0.5 text-[10px] font-medium text-rose-700">
                      {m.status}
                    </span>
                  )}
                  <span className="text-sm font-medium text-slate-800">{m.task}</span>
                </div>
                {m.why && <p className="text-xs text-slate-500 mt-0.5">{m.why}</p>}
              </div>
            ))}
            <p className="pt-2 text-[11px] text-slate-400">{timelineRes.disclaimer}</p>
          </div>
        )}
      </div>
    </div>
  );
}
