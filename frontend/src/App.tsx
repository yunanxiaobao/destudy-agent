import { useEffect, useState } from "react";
import {
  Activity,
  BrainCircuit,
  Calculator,
  GraduationCap,
  Kanban,
  KeyRound,
  Settings2,
  Terminal,
} from "lucide-react";
import {
  fetchDocumentsApi,
  fetchHealth,
  fetchPresets,
  fetchProgramStats,
  fetchWorkspaceState,
  mutateShortlistApi,
  syncWorkspaceState,
} from "./lib/api";
import { storage } from "./lib/storage";
import type {
  BYOKConfig,
  CredentialPromptContext,
  DocumentItem,
  HealthInfo,
  MatchedProgramCard,
  ProgramItem,
  ProgramStats,
  ProviderPreset,
  ShortlistBoardItem,
  UserProfile,
} from "./lib/types";
import { AdvisorChatWorkspace } from "./components/AdvisorChatWorkspace";
import { ApplicationToolkit } from "./components/ApplicationToolkit";
import { ApplicationWorkbench } from "./components/ApplicationWorkbench";
import { AutomationMonitorOverlay } from "./components/AutomationMonitorOverlay";
import { CredentialPromptCard } from "./components/CredentialPromptCard";
import { CredentialVaultModal } from "./components/CredentialVaultModal";
import { GuidedAdvisorWizard } from "./components/GuidedAdvisorWizard";
import { ObservabilityView } from "./components/ObservabilityView";
import { ProfileSettingsModal } from "./components/ProfileSettingsModal";
import { ProgramExplorer } from "./components/ProgramExplorer";
import {
   ProgramPipelineDrawer,
  type DrawerTab,
} from "./components/ProgramPipelineDrawer";

type TabId = "wizard" | "chat" | "workbench" | "programs" | "toolkit" | "obs";

export default function App() {
  const [tab, setTab] = useState<TabId>("wizard");
  const [profile, setProfile] = useState<UserProfile>(() => storage.loadProfile());
  const [config, setConfig] = useState<BYOKConfig>(() => storage.loadConfig());
  const [board, setBoard] = useState<ShortlistBoardItem[]>(() => storage.loadBoard());

  const [health, setHealth] = useState<HealthInfo | null>(null);
  const [presets, setPresets] = useState<ProviderPreset[]>([]);
  const [stats, setStats] = useState<ProgramStats | null>(null);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [settingsTab, setSettingsTab] = useState<"api" | "profile">("api");

  // DeStudy v3 Milestone 1 workbench state
  const [documents, setDocuments] = useState<DocumentItem[]>([]);
  const [drawerProgramId, setDrawerProgramId] = useState<string | null>(null);
  const [drawerInitialTab, setDrawerInitialTab] = useState<DrawerTab>("checklist");
  const [vaultOpen, setVaultOpen] = useState(false);
  const [credentialPrompt, setCredentialPrompt] = useState<CredentialPromptContext | null>(null);
  const [credRefreshKey, setCredRefreshKey] = useState(0);
  const [monitorRunId, setMonitorRunId] = useState<string | null>(null);

  // Cross-tab handoff state into AdvisorChatWorkspace
  const [chatIncomingPrompt, setChatIncomingPrompt] = useState("");
  const [chatSeedContext, setChatSeedContext] = useState("");

  const refreshDocuments = () => {
    fetchDocumentsApi().then(setDocuments).catch(() => {});
  };

  useEffect(() => {
    storage.saveProfile(profile);
  }, [profile]);

  useEffect(() => {
    storage.saveConfig(config);
  }, [config]);

  useEffect(() => {
    storage.saveBoard(board);
  }, [board]);

  useEffect(() => {
    fetchHealth().then(setHealth).catch(() => {});
    fetchPresets()
      .then((d) => setPresets(d.presets))
      .catch(() => {});
    fetchProgramStats().then(setStats).catch(() => {});
    fetchWorkspaceState()
      .then((ws) => {
        if (ws.profile && Object.keys(ws.profile).length > 0) {
          setProfile((prev) => ({ ...prev, ...ws.profile }));
        }
        if (ws.board && ws.board.length > 0) {
          setBoard(ws.board);
        }
      })
      .catch(() => {});
    refreshDocuments();
  }, []);

  const hasReadyKey = Boolean(config.llm_api_key?.trim() || health?.server_has_default_key);

  const pinnedCompat = board.map((x) => ({
    id: x.program_id,
    label:
      x.label ||
      (x.university && x.name ? `${x.university} - ${x.name}` : x.name || x.program_id),
  }));

  const handleMutateShortlist = (payload: {
    action: "add" | "update" | "remove";
    program_id: string;
    university?: string;
    name?: string;
    tier?: ShortlistBoardItem["tier"];
    status?: ShortlistBoardItem["status"];
    url?: string;
  }) => {
    mutateShortlistApi(payload)
      .then((res) => setBoard(res.board))
      .catch(() => {
        // Optimistic local fallback if offline
        setBoard((prev) => {
          if (payload.action === "remove") {
            return prev.filter((x) => x.program_id !== payload.program_id);
          }
          const exists = prev.some((x) => x.program_id === payload.program_id);
          if (exists) {
            return prev.map((x) =>
              x.program_id === payload.program_id
                ? { ...x, tier: payload.tier || x.tier, status: payload.status || x.status }
                : x
            );
          }
          return [
            ...prev,
            {
              program_id: payload.program_id,
              university: payload.university,
              name: payload.name,
              label:
                payload.university && payload.name
                  ? `${payload.university} - ${payload.name}`
                  : payload.program_id,
              tier: payload.tier || "undecided",
              status: payload.status || "interested",
              url: payload.url,
            },
          ];
        });
      });
  };

  const togglePin = (prog: ProgramItem, tierKey?: "reach" | "match" | "safe") => {
    const exists = board.some((x) => x.program_id === prog.id);
    handleMutateShortlist({
      action: exists ? "remove" : "add",
      program_id: prog.id,
      university: prog.university,
      name: prog.name,
      tier: tierKey || "undecided",
      url: prog.url,
    });
  };

  const importPortfolioToBoard = (cards: MatchedProgramCard[]) => {
    setBoard((prev) => {
      const byId = new Map(prev.map((x) => [x.program_id, x]));
      for (const c of cards) {
        byId.set(c.id, {
          program_id: c.id,
          university: c.university,
          name: c.name,
          label: `${c.university} - ${c.name}`,
          tier: c.tier_key || "match",
          status: byId.get(c.id)?.status || "interested",
          notes: c.tier_label,
          url: c.url,
        });
      }
      const next = Array.from(byId.values());
      syncWorkspaceState(profile, next).catch(() => {});
      return next;
    });
  };

  const jumpToAdvisorChat = (prompt: string, seedContext = "") => {
    setChatSeedContext(seedContext);
    setChatIncomingPrompt(prompt);
    setTab("chat");
  };

  return (
    <div className="min-h-screen bg-slate-50 text-slate-900">
      {/* Top navigation header */}
      <header className="sticky top-0 z-30 h-16 border-b border-slate-200 bg-white/90 backdrop-blur-md">
        <div className="mx-auto flex h-full max-w-7xl items-center justify-between px-4">
          <div className="flex items-center gap-3">
            <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-slate-900 text-sm font-bold text-amber-400 shadow-xs">
              DE
            </div>
            <div>
              <div className="flex items-center gap-2">
                <span className="font-bold tracking-tight text-slate-900">DeStudy</span>
                <span className="rounded bg-amber-100 px-1.5 py-0.5 text-[10px] font-semibold text-amber-900">
                  v3 Workbench
                </span>
              </div>
              <p className="hidden text-[11px] text-slate-500 xl:block">
                德国硕士多专长协作智能体 · 191 校全专业库 + 官方证据闭环
              </p>
            </div>
          </div>

          {/* Center nav tabs */}
          <nav className="flex items-center gap-1 rounded-xl bg-slate-100 p-1 text-xs font-medium">
            <button
              onClick={() => setTab("wizard")}
              className={`inline-flex items-center gap-1.5 rounded-lg px-2.5 sm:px-3 py-1.5 transition ${
                tab === "wizard"
                  ? "bg-white text-slate-900 shadow-2xs"
                  : "text-slate-600 hover:text-slate-900"
              }`}
            >
              <Terminal className="h-3.5 w-3.5" />
              <span>规划向导</span>
            </button>
            <button
              onClick={() => setTab("chat")}
              className={`inline-flex items-center gap-1.5 rounded-lg px-2.5 sm:px-3 py-1.5 transition ${
                tab === "chat"
                  ? "bg-white text-slate-900 shadow-2xs"
                  : "text-slate-600 hover:text-slate-900"
              }`}
            >
              <BrainCircuit className="h-3.5 w-3.5 text-amber-600" />
              <span>AI 顾问工作台</span>
            </button>
            <button
              onClick={() => setTab("workbench")}
              className={`inline-flex items-center gap-1.5 rounded-lg px-2.5 sm:px-3 py-1.5 transition ${
                tab === "workbench"
                  ? "bg-white text-slate-900 shadow-2xs"
                  : "text-slate-600 hover:text-slate-900"
              }`}
            >
              <Kanban className="h-3.5 w-3.5 text-blue-600" />
              <span>申请工作台</span>
              {board.length > 0 && (
                <span className="rounded-full bg-slate-900 px-1.5 py-0.2 text-[10px] font-bold text-amber-300">
                  {board.length}
                </span>
              )}
            </button>
            <button
              onClick={() => setTab("programs")}
              className={`inline-flex items-center gap-1.5 rounded-lg px-2.5 sm:px-3 py-1.5 transition ${
                tab === "programs"
                  ? "bg-white text-slate-900 shadow-2xs"
                  : "text-slate-600 hover:text-slate-900"
              }`}
            >
              <GraduationCap className="h-3.5 w-3.5" />
              <span className="hidden sm:inline">项目库 ({stats?.total_programs ?? 1611})</span>
              <span className="sm:hidden">项目</span>
            </button>
            <button
              onClick={() => setTab("toolkit")}
              className={`inline-flex items-center gap-1.5 rounded-lg px-2.5 sm:px-3 py-1.5 transition ${
                tab === "toolkit"
                  ? "bg-white text-slate-900 shadow-2xs"
                  : "text-slate-600 hover:text-slate-900"
              }`}
            >
              <Calculator className="h-3.5 w-3.5" />
              <span className="hidden md:inline">换算与时间线</span>
              <span className="md:hidden">工具</span>
            </button>
            <button
              onClick={() => setTab("obs")}
              className={`inline-flex items-center gap-1.5 rounded-lg px-2.5 sm:px-3 py-1.5 transition ${
                tab === "obs"
                  ? "bg-white text-slate-900 shadow-2xs"
                  : "text-slate-600 hover:text-slate-900"
              }`}
            >
              <Activity className="h-3.5 w-3.5" />
              <span className="hidden lg:inline">监控与评测</span>
            </button>
          </nav>

          {/* Right Vault + BYOK & Profile buttons */}
          <div className="flex items-center gap-2">
            <button
              onClick={() => setVaultOpen(true)}
              className="inline-flex items-center gap-1.5 rounded-xl border border-slate-200 bg-white px-2.5 sm:px-3 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50 shadow-2xs"
              title="管理本地加密门户凭证"
            >
              <KeyRound className="h-4 w-4 text-amber-600" />
              <span className="hidden md:inline">凭证库</span>
            </button>
            <button
              onClick={() => setSettingsOpen(true)}
              className="relative inline-flex items-center gap-1.5 rounded-xl border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50 shadow-2xs"
            >
              <Settings2 className="h-4 w-4 text-slate-600" />
              <span className="hidden sm:inline">模型与档案</span>
              {!hasReadyKey && (
                <span
                  title="尚未配置 API Key（向导仍可免 Key 生成确定性选校报告）"
                  className="h-2 w-2 rounded-full bg-amber-500"
                />
              )}
            </button>
          </div>
        </div>
      </header>

      {/* Main view */}
      <main>
        {tab === "wizard" && (
          <GuidedAdvisorWizard
            profile={profile}
            onProfileUpdate={(next) => {
              setProfile((prev) => {
                const merged = { ...prev, ...next };
                syncWorkspaceState(merged, board).catch(() => {});
                return merged;
              });
            }}
            config={config}
            hasReadyKey={hasReadyKey}
            onOpenSettings={() => setSettingsOpen(true)}
            pinnedPrograms={pinnedCompat}
            onTogglePin={togglePin}
            onImportPortfolio={importPortfolioToBoard}
            prefillExtra=""
            clearPrefillExtra={() => {}}
            onOpenChatWithContext={jumpToAdvisorChat}
          />
        )}

        {tab === "chat" && (
          <AdvisorChatWorkspace
            profile={profile}
            onProfileUpdate={(next) => setProfile((prev) => ({ ...prev, ...next }))}
            board={board}
            onBoardUpdate={setBoard}
            onMutateShortlist={handleMutateShortlist}
            config={config}
            hasReadyKey={hasReadyKey}
            onOpenSettings={() => setSettingsOpen(true)}
            incomingPrompt={chatIncomingPrompt}
            incomingSeedContext={chatSeedContext}
            onClearIncoming={() => {
              setChatIncomingPrompt("");
              setChatSeedContext("");
            }}
            onOpenProgramDrawer={(it) => setDrawerProgramId(it.program_id)}
          />
        )}

        {tab === "workbench" && (
          <ApplicationWorkbench
            board={board}
            documents={documents}
            config={config}
            refreshKey={credRefreshKey}
            onRefreshDocuments={refreshDocuments}
            onBoardUpdate={setBoard}
            onMutateShortlist={handleMutateShortlist}
            onOpenProgramDrawer={(it, targetTab = "checklist") => {
              setDrawerInitialTab(targetTab);
              setDrawerProgramId(it.program_id);
            }}
            onOpenCredentialVault={() => setVaultOpen(true)}
            onOpenCredentialPrompt={(ctx) => setCredentialPrompt(ctx)}
            onJumpToPrograms={() => setTab("programs")}
          />
        )}

        {tab === "programs" && (
          <ProgramExplorer
            stats={stats}
            pinnedPrograms={pinnedCompat}
            onTogglePin={togglePin}
            onAskAdvisor={(prompt) => jumpToAdvisorChat(prompt)}
          />
        )}

        {tab === "toolkit" && (
          <ApplicationToolkit
            profile={profile}
            pinnedPrograms={pinnedCompat}
            onRemovePin={(id) => handleMutateShortlist({ action: "remove", program_id: id })}
          />
        )}

        {tab === "obs" && <ObservabilityView />}
      </main>

      <ProfileSettingsModal
        open={settingsOpen}
        initialTab={settingsTab}
        onClose={() => {
          setSettingsOpen(false);
          setSettingsTab("api");
        }}
        presets={presets}
        serverHasDefaultKey={Boolean(health?.server_has_default_key)}
        config={config}
        onSaveConfig={setConfig}
        profile={profile}
        onSaveProfile={(nextProf) => {
          setProfile(nextProf);
          syncWorkspaceState(nextProf, board)
            .then(() => setCredRefreshKey((k) => k + 1))
            .catch(() => {});
        }}
      />

      <ProgramPipelineDrawer
        item={board.find((x) => x.program_id === drawerProgramId) || null}
        initialTab={drawerInitialTab}
        profile={profile}
        documents={documents}
        onClose={() => setDrawerProgramId(null)}
        onDocumentsChanged={refreshDocuments}
        onBoardUpdate={setBoard}
        onMutateShortlist={handleMutateShortlist}
        onOpenCredentialPrompt={(ctx) => setCredentialPrompt(ctx)}
        onOpenProfileSettings={(targetTab = "profile") => {
          setSettingsTab(targetTab);
          setSettingsOpen(true);
        }}
        onOpenRunMonitor={(rid) => setMonitorRunId(rid)}
        onAskAdvisor={(prompt) => jumpToAdvisorChat(prompt)}
        config={config}
        hasReadyLlmKey={hasReadyKey}
        credentialRefreshKey={credRefreshKey}
      />

      <AutomationMonitorOverlay
        runId={monitorRunId}
        config={config}
        onClose={() => setMonitorRunId(null)}
        onOpenCredentialPrompt={(ctx) => setCredentialPrompt(ctx)}
        onOpenProfileSettings={() => {
          setSettingsTab("profile");
          setSettingsOpen(true);
        }}
        onBoardUpdate={setBoard}
        onRunMutated={() => setCredRefreshKey((k) => k + 1)}
      />

      <CredentialVaultModal
        open={vaultOpen}
        onClose={() => setVaultOpen(false)}
        onOpenPromptCard={(ctx) => setCredentialPrompt(ctx)}
        refreshTrigger={credRefreshKey}
      />

      <CredentialPromptCard
        promptCtx={credentialPrompt}
        onClose={() => setCredentialPrompt(null)}
        onSaved={({ resumed_run }) => {
          setCredentialPrompt(null);
          setCredRefreshKey((k) => k + 1);
          if (resumed_run) {
            setMonitorRunId(resumed_run.run_id);
          }
        }}
      />
    </div>
  );
}
