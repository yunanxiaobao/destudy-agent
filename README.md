# 🇩🇪 DeStudy v2 — 德国硕士申请开源 AI Agent 平台

面向所有留德硕士申请者的生产级开源智能顾问，整合 **全德 191 所高校 1,611+ 英语授课硕士库（SQLite）** + **三级跨语言知识瀑布流（精爬官网库 → 全专业 DAAD 目录兜底 → 实时解析任意官网链接）** + **双模可插拔 RAG（默认云端 API 0MB 下载秒开 / 可选本地 GPU FP16）** + **FastAPI (SSE) + React 19 现代工作台（支持公网多租户无状态部署与访客自带 API Key）** + **标准 MCP v2 Server**。

```mermaid
flowchart LR
    subgraph Web["React + TS + Tailwind 工作台"]
        UI1["💬 60fps 流式顾问 + 官方引用抽屉"]
        UI2["🎓 1,611 全德项目库多维筛选"]
        UI3["🧮 巴伐利亚算分 / 自保金 / 倒推时间线"]
        UI4["🔐 浏览器本地档案 & BYOK 密钥隔离"]
    end

    subgraph Server["双出口接入层"]
        API["⚡ FastAPI + SSE (:8000)"]
        MCP["🔌 MCP v2 Server (stdio / :8765)"]
    end

    subgraph Engine["无状态多租户内核"]
        R["<1ms 混合规则预路由 + LLM 兜底"]
        LG["LangGraph 多轮记忆 CRAG + 并发工具"]
        T["进程内 0ms 工具执行器"]
    end

    subgraph Data["无锁三级知识层"]
        K1["Tier 1: 官方网页分块 + 无锁 vectors.npz + BM25"]
        K2["Tier 2: SQLite 1,611 全德全专业项目库"]
        K3["Tier 3: SSRF 安全实时官网/PDF 解析器"]
    end

    Web <--> API
    API --> R --> LG --> T
    MCP --> T
    T --> K1 & K2 & K3
```

---

## ✨ v2 核心特性亮点

- **零门槛秒级启动（告别 4.5GB 模型强制下载）**：内置开箱即用的官方知识分块与结构化库，默认支持云端 Embedding/Rerank API（如 SiliconFlow 硅基流动免费/低价 `bge-m3` 接口）或纯词法 BM25 优雅降级；有显卡用户也可随时安装可选依赖启用本地 PyTorch FP16 推理。
- **无状态公网多用户安全（BYOK 模式）**：个人申请档案、聊天历史与自定义 API Key 均隔离存储在访客浏览器 `localStorage` 中，后端零共享可变状态、零密钥落盘，可直接部署为实验室或公开在线 Demo。
- **无锁并发向量检索**：以轻量压缩 `NumpyVectorStore (float16 .npz)` 替代本地单进程排他锁向量目录，Web 多 Worker、CLI 与离线评测可同时并发毫秒级读取。
- **三级知识覆盖（不再局限于 CS）**：
  1. **Tier 1（精校官网库）**：深度覆盖标杆院校申请截止日、模块学分、GRE 豁免等细则，点击 `[1]` 角标右侧滑出官方原文核查；
  2. **Tier 2（全德 1,611 项目库自动兜底）**：覆盖全德 191 所高校的机械、电气、商科、经济、自然科学等全部英语硕士；
  3. **Tier 3（实时官网阅读器 `inspect_official_url`）**：支持在对话框直接粘贴任意德国高校项目官网链接或 PDF，实时抓取正文评估要求。
- **多模型生态原生兼容**：内置 **SiliconFlow、DeepSeek、通义千问（百炼）、OpenAI、Google Gemini、本地 Ollama** 一键预设，自动处理不同厂商的流式与 JSON 输出差异。

---

## 🚀 30 秒快速开始

### 方式一：本地一键运行（推荐）

```bash
# 1. 创建虚拟环境并安装轻量核心依赖（秒级完成，无需下载数 GB PyTorch）
uv venv .venv --python 3.13
uv pip install --python .venv -r requirements.txt

# 2. 构建前端静态产物（首次或修改前端后执行）
cd frontend && npm install && npm run build && cd ..

# 3. 启动单端口全栈服务（也可复制 .env.example 为 .env 预填默认 Key，或直接在网页右上角配置）
.venv/Scripts/python -m backend.app      # Windows
# .venv/bin/python -m backend.app        # macOS / Linux
```

打开浏览器访问 **`http://localhost:8000`**：
- 点击右上角 **「模型与个人档案」**，一键选择服务商预设（如 SiliconFlow / DeepSeek / OpenAI）填入 API Key 即可开始流式对话；
- **「项目库」** 与 **「换算与时间线工具箱」** 无需消耗任何 API Token 即可免费检索与实时计算！

> **前后端热更新开发模式**：终端 1 运行 `uvicorn backend.app:app --reload --port 8000`，终端 2 进入 `frontend/` 运行 `npm run dev`（访问 `http://localhost:5173`）。

### 方式二：Docker Compose 一键部署

```bash
cp .env.example .env
docker compose up --build -d                   # 启动全栈 Web 服务 -> http://localhost:8000
docker compose --profile mcp up --build -d     # 同时启动独立 HTTP MCP Server -> http://localhost:8765/mcp
```

---

## 🔌 在 Claude Desktop / Cursor 中接入 MCP Server

```json
{
  "mcpServers": {
    "destudy": {
      "command": "/ABS/PATH/destudy-agent/.venv/bin/python",
      "args": ["-m", "mcp_server.server"],
      "cwd": "/ABS/PATH/destudy-agent"
    }
  }
}
```

暴露的 MCP 原语：
- **7 Tools**：`search_knowledge`, `inspect_official_url`, `search_programs`, `get_program_stats`, `convert_grade`, `calc_blocked_account`, `build_timeline`
- **2 Resources**：`destudy://programs`, `destudy://programs/{program_id}`
- **2 Prompts**：`application_checklist`, `motivation_letter_review`

---

## 🛠️ 数据更新与本地向量构建（维护者 / 进阶用户）

```bash
# 刷新 DAAD 全德英语硕士目录并重建 SQLite 项目库
python -m data_pipeline.ingest_daad
python -m data_pipeline.programs_db

# 可选：深度抓取 sources.yaml 中配置的德国高校官网并切块
python -m data_pipeline.crawl --clean
python -m data_pipeline.chunk

# 可选：构建本地 float16 稠密向量索引 data/vectors.npz
python -m data_pipeline.index --provider api     # 使用云端 API 生成向量（零本地显卡占用）
# pip install -e ".[local]" && python -m data_pipeline.index --provider local
```

欢迎社区同学向 [`data_pipeline/sources.yaml`](data_pipeline/sources.yaml) 和 [`data/programs.yaml`](data/programs.yaml) 提交 PR 补充更多德国院校与专业！

---

## 🧪 自动化测试与三层离线评测

```bash
pytest -v                                                      # 单元、架构、SSRF 防护、FastAPI SSE 与 MCP 集成测试
python -m evaluation.eval_retrieval [--rewrite]                # 跨语言检索消融 (Recall@5 / MRR)
python -m evaluation.eval_e2e --limit 10                       # 端到端忠实度 / 相关性 / 防幻觉拒答率
python -m evaluation.eval_agent --engine langgraph             # Agent 多步工具轨迹评测
```

---

## 📂 项目目录结构

```text
backend/        FastAPI 异步服务 (REST + SSE 流式对话 + 单端口托管前端 SPA)
frontend/       React 19 + TypeScript + Vite + Tailwind CSS 现代工作台
agent/          <1ms 混合预路由器 + LangGraph (多轮记忆 CRAG) + 手写 ReAct + 进程内工具执行器
rag/            云端/本地可插拔 Provider + 无锁 NumpyVectorStore + BM25 + 实时官网解析器
mcp_server/     MCP v2 标准服务端 (stdio & Streamable HTTP) 与纯函数工具集
data_pipeline/  DAAD 目录同步、礼貌爬虫、LLM Pydantic 抽取、结构化分块与向量构建
prompts/        路由、Agent 系统提示词、跨语言改写、带引用生成与结构化抽取模板
evaluation/     检索消融、端到端 LLM-as-a-Judge 与 Agent 轨迹评测集
tests/          全套单元、安全防护、API 流式与 MCP 协议集成测试
```

> ⚠️ 免责声明：德国高校录取政策、截止日期与签证金额可能随学期调整，所有申请决策请务必以学校官网及德国驻华使领馆/APS 最新官方公告为准。
