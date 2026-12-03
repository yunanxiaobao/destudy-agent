import type {
  BYOKConfig,
  ChatMessage,
  ShortlistBoardItem,
  UserProfile,
  WizardAnswers,
} from "./types";

const KEYS = {
  WORKSPACE_ID: "destudy_workspace_id_v25",
  ACTIVE_THREAD: "destudy_active_thread_v25",
  MESSAGES: "destudy_messages_v2",
  PROFILE: "destudy_profile_v2",
  CONFIG: "destudy_byok_config_v2",
  PINNED: "destudy_pinned_programs_v2",
  BOARD: "destudy_board_v25",
  WIZARD: "destudy_wizard_answers_v2",
};

export const DEFAULT_WIZARD_ANSWERS: WizardAnswers = {
  citizenship: "non_eu",
  bachelor_region: "cn_mainland",
  joint_mode: "",
  aps_status: "",
  subject_ids: [],
  custom_subject: "",
  degree_fit: "same",
  completed_pillars: [],
  grade_scale_mode: "percentage",
  grade_score: null,
  grade_max: 100,
  grade_min_pass: 60,
  teaching_lang: "English",
  lang_test_type: "ielts",
  ielts_score: null,
  toefl_score: null,
  strict_lang_filter: false,
  lang_status: "",
  gre_willing: "skipped",
  intake: "WS2027",
  max_tuition_eur: null,
  target_extra: "",
};

function safeRead<T>(key: string, fallback: T): T {
  try {
    const raw = window.localStorage.getItem(key);
    return raw ? (JSON.parse(raw) as T) : fallback;
  } catch {
    return fallback;
  }
}

function safeWrite(key: string, val: unknown): void {
  try {
    window.localStorage.setItem(key, JSON.stringify(val));
  } catch {
    // ignore quota errors
  }
}

function mintWorkspaceId(): string {
  const rand =
    typeof crypto !== "undefined" && "randomUUID" in crypto
      ? crypto.randomUUID().replace(/-/g, "").slice(0, 16)
      : Math.random().toString(36).slice(2, 14) + Date.now().toString(36);
  return `ws-${rand}`;
}

export const storage = {
  getWorkspaceId: (): string => {
    try {
      const existing = window.localStorage.getItem(KEYS.WORKSPACE_ID);
      if (existing && existing.startsWith("ws-")) return existing;
      const fresh = mintWorkspaceId();
      window.localStorage.setItem(KEYS.WORKSPACE_ID, fresh);
      return fresh;
    } catch {
      return "ws-ephemeral";
    }
  },

  loadActiveThreadId: (): string => safeRead<string>(KEYS.ACTIVE_THREAD, ""),
  saveActiveThreadId: (tid: string) => safeWrite(KEYS.ACTIVE_THREAD, tid),

  loadMessages: (): ChatMessage[] => safeRead<ChatMessage[]>(KEYS.MESSAGES, []),
  saveMessages: (msgs: ChatMessage[]) => safeWrite(KEYS.MESSAGES, msgs.slice(-40)),
  clearMessages: () => window.localStorage.removeItem(KEYS.MESSAGES),

  loadProfile: (): UserProfile => safeRead<UserProfile>(KEYS.PROFILE, {}),
  saveProfile: (p: UserProfile) => safeWrite(KEYS.PROFILE, p),

  loadConfig: (): BYOKConfig =>
    safeRead<BYOKConfig>(KEYS.CONFIG, {
      preset_id: "siliconflow",
      rag_provider: "auto",
    }),
  saveConfig: (c: BYOKConfig) => safeWrite(KEYS.CONFIG, c),

  loadBoard: (): ShortlistBoardItem[] => {
    const board = safeRead<ShortlistBoardItem[]>(KEYS.BOARD, []);
    if (board.length > 0) return board;
    // Migrate legacy v2 pinned programs seamlessly
    const legacy = safeRead<{ id: string; label: string }[]>(KEYS.PINNED, []);
    return legacy.map((x) => ({
      program_id: x.id,
      label: x.label,
      tier: "undecided",
      status: "interested",
    }));
  },
  saveBoard: (items: ShortlistBoardItem[]) => {
    safeWrite(KEYS.BOARD, items);
    safeWrite(
      KEYS.PINNED,
      items.map((x) => ({
        id: x.program_id,
        label:
          x.label ||
          (x.university && x.name ? `${x.university} - ${x.name}` : x.name || x.program_id),
      }))
    );
  },

  loadPinnedPrograms: (): { id: string; label: string }[] =>
    storage.loadBoard().map((x) => ({
      id: x.program_id,
      label:
        x.label ||
        (x.university && x.name ? `${x.university} - ${x.name}` : x.name || x.program_id),
    })),
  savePinnedPrograms: (items: { id: string; label: string }[]) =>
    storage.saveBoard(
      items.map((x) => ({
        program_id: x.id,
        label: x.label,
        tier: "undecided",
        status: "interested",
      }))
    ),

  loadWizardAnswers: (): WizardAnswers => ({
    ...DEFAULT_WIZARD_ANSWERS,
    ...safeRead<Partial<WizardAnswers>>(KEYS.WIZARD, {}),
  }),
  saveWizardAnswers: (a: WizardAnswers) => safeWrite(KEYS.WIZARD, a),
};
