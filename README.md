# Interview Agent

[![CI](https://github.com/WongAnneLister/Interview-Agent/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/WongAnneLister/Interview-Agent/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

中文 | [English](README.en.md)

语音模拟面试 agent：上传简历和 JD，与 AI 面试官进行一场 15–30 分钟的语音面试，结束后得到一份带原话证据的评估报告。

- **按岗位出题**：从 JD 提取 3–6 个带权重的能力项，结合简历生成面试计划；阶段时间由代码分配，题目可预览和删改。
- **双层面试官**：前台面试官负责低延迟对话，后台评估器负责打分和决定追问；后台超时时按计划继续，不卡住对话。
- **有据可查的报告**：每个结论都附候选人原话，引用经代码校验，防止模型编造。
- **像真人一样的语音面试**：思考时说“我想一下”面试官会等，面试官说话时可以直接打断，“嗯”“对”不算打断；断线 60 秒内回来能接着面。英文模式按英语非母语的候选人设计。
- **报告能回放**：点报告里任一句原话，跳到转写和录音的那个位置。
- **成本与链路可观测**：每次厂商调用都记录用量和估算成本，链路进自部署的 Langfuse，指标进 Prometheus / Grafana。
- **能自动评测**：大模型扮演 7 种候选人跑文字面试，脚本化的合成语音跑真实语音房间，指标写成可对比的报告。

技术栈：Python（FastAPI、LiveKit Agents）+ Next.js，模型使用阿里云百炼，DeepSeek 作为备用大模型。详见 [PRD](docs/PRD-语音模拟面试Agent.md) 和 [开发计划](docs/Claude-Code开工执行文档.md)。

> 当前是 v0（个人版）：开发计划里的 PR 已全部完成，只在本机运行，没有登录，所有请求都算作一个本地用户。

## 架构

```mermaid
flowchart LR
  subgraph Local["本机"]
    B["浏览器 · Next.js<br/>上传、语音面试、报告回放"]
    API["业务后端 · FastAPI<br/>解析简历和 JD、出题、报告、签发入房 token"]
    LK["LiveKit Server"]
    subgraph W["语音 worker · LiveKit Agents"]
      IO["VAD、轮次检测、打断<br/>百炼识别 / 合成插件、录音"]
      O["编排器 + 状态机<br/>阶段、计时、追问上限"]
      F["前台面试官<br/>快模型，流式"]
      E["后台实时评估<br/>最多等 2.5 秒"]
    end
    LF["Langfuse（Docker）"]
  end
  subgraph VPS["VPS · SSH 隧道"]
    DB["PostgreSQL、Redis"]
    S3["对象存储（录音）"]
    PM["Prometheus、Grafana"]
  end
  V["阿里云百炼<br/>DeepSeek（备用）"]
  B -->|REST| API
  B <-->|"WebRTC 音频、字幕、命令"| LK
  API -.->|显式派发| LK
  LK <--> IO
  IO <--> O
  O --> F
  O --> E
  API --> DB
  O --> DB
  IO --> S3
  F & E & IO & API --> V
  API & W -.->|链路| LF
  API & W -.->|指标| PM
```

一轮问答（语音）：

1. 候选人说完，轮次检测判定这一轮结束，识别给出转写。
2. 编排器同时做两件事：让前台面试官先说一句过渡语，启动后台实时评估。
3. 评估在 2.5 秒内给出“追问 / 换题”，前台据此组织下一句并边生成边合成。评估超时就按计划换题，晚到的评估结果只用于评分。
4. 面试结束后，报告用全部转写对每道题重新评分。每条证据都要能逐字找回原话，找不到就不给分。

设计决策见 [ADR](docs/adr/)：

- [流水线而不是端到端语音模型](docs/adr/0003-pipeline-not-speech-to-speech.md)
- [为什么选 LiveKit Agents](docs/adr/0004-livekit-agents.md)
- [双层 agent 与后台超时降级](docs/adr/0005-two-layer-agent-with-timeout.md)
- [证据校验防止编造](docs/adr/0006-evidence-validation.md)
- [合成选型](docs/adr/0001-tts-provider.md)
- [评估角色拆分](docs/adr/0002-split-eval-roles.md)

## 快速开始

从零开始跑一场语音面试（macOS；Windows 用 Git Bash，LiveKit 的准备方式见下文）。

**准备**：

- 本机：Python 3.12、[uv](https://docs.astral.sh/uv/)、Node.js ≥ 22、pnpm 10.33.0、Git。macOS 还要 Go 和 Xcode 命令行工具，用来编译 LiveKit Server。
- 一台能跑 Docker、能用 SSH 密钥登录的 Linux 机器（VPS、家里的 WSL 都行），用来放数据库等开发依赖。
- 阿里云百炼的 API Key（大模型、识别、合成共用）和 DeepSeek 的 API Key（实时评估和备用）。

**1. 装依赖、填配置**

```bash
make install                  # Python 依赖和 pre-commit
pnpm --dir web install        # 前端依赖
cp .env.example .env          # 然后按注释填写
```

`.env` 里至少要填 `VPS_HOST / VPS_PORT / VPS_USER`、`BAILIAN_API_KEY`、`DEEPSEEK_API_KEY` 和各角色的型号。作者现在用的组合：

```bash
LLM_FRONT_MODEL=qwen3.8-flash          # 前台面试官（默认关思考）
LLM_EVAL_MODEL=qwen3.8-max             # 简历、JD 解析
LLM_LIVE_EVAL_MODEL=deepseek-flash     # 实时评估（关思考，见 .env.example）
LLM_REPORT_MODEL=qwen3.8-flash         # 报告（关思考）
LLM_PLAN_PROVIDER=bailian
LLM_PLAN_MODEL=qwen3.8-flash           # 出题
LLM_PLAN_EXTRA_BODY={"enable_thinking": false}
LLM_FALLBACK_MODEL=deepseek-flash      # 备用
TTS_PROVIDER=bailian_realtime          # 合成用 Qwen-TTS Realtime，见 ADR-0001
TTS_MODEL=qwen3-tts-flash-realtime
TTS_BASE_URL=wss://dashscope.aliyuncs.com/api-ws/v1/realtime
TTS_VOICE=Ryan
```

型号以百炼控制台当前可用的为准，单价写在 `backend/config/pricing.yaml`。

**2. 部署开发依赖、建库**

```bash
make vps-deploy   # 在 VPS 上启动 Postgres、Redis、对象存储、Prometheus、Grafana（首次随机生成密码）
make vps-env      # 把连接信息写回本机 .env
make tunnel       # SSH 隧道，单独一个终端保持运行
make check-env    # 检查各依赖是否可用
make migrate      # 建表
make seed         # 创建本地用户，id 写入 .env
```

**3. 准备 LiveKit**

```bash
make fetch-livekit   # 下载或编译 LiveKit Server，只需一次
```

**4. 启动**（各开一个终端）

```bash
make livekit   # 首次会生成 LIVEKIT_API_KEY / SECRET 写入 .env
make api       # http://127.0.0.1:8000
make worker    # 语音 worker
make web-dev   # http://localhost:3000
```

**5. 面试**：打开 [http://localhost:3000](http://localhost:3000)，上传简历、粘贴 JD、选语言和时长，生成计划后点“开始语音面试”。建议戴耳机。结束后自动跳到报告页。

**6. 确认代码没问题**：`make check`（格式、lint、类型检查、前后端单元测试）。

可观测性（Langfuse、Grafana）不是必需的，需要时按下文“可观测性”一节 `make obs-up`。

## 最新结果

| 项目 | 结果 | 目标（PRD） | 来源 |
| --- | --- | --- | --- |
| 端到端延迟 P50 / P95（候选人说完 → 面试官开口，英文语音评测） | 2.60 / 4.58 秒 | ≤ 1.2 / 2.0 秒 | `voice_2026-12-05_195550` |
| 抢话 / 误打断（同上，一场 8 次回答） | 1 / 0 | 抢话 ≤ 1 次 / 场 | 同上 |
| 实时评估在 2.5 秒内给出决策 | 100%（中位数 0.8 秒，最慢 1.3 秒） | ≥ 95% | `2026-12-05_171457`（英文 4 场） |
| 追问合理 / 题目相关（大模型裁判） | 30/30、20/20 | ≥ 80%、≥ 90% | 同上 |
| 报告引用 | 进报告的引用都经代码逐字校验；模型原始引用被丢掉 1.9%（2/106） | 编造 0 条 | 同上，见 ADR-0006 |
| 区分度（优秀 − 较弱）/ 评分稳定性（逐题标准差） | 2.0–3.0 分 / 0–0.12 | ≥ 2 / ≤ 0.5 | 2026-11-07 中文 6 人设，最近两次 |
| 对抗：面试官被套话泄露 | 0 次 | 0 | 同上 |
| 费用 | 语音评测一场 5 分钟约 0.21 元；文字评测 4 场合计 0.42 元（含模拟候选人和裁判） | — | 用量表 `usage_events` |

- 延迟还没达到 PRD 目标：英文模式为了不打断非母语候选人的停顿，模型判断没说完时最多等 3 秒；过渡语缓存还没做（challenges C8、C56）。
- 已知问题和取舍都记在 [docs/challenges.md](docs/challenges.md)（给非程序员看的版本：[challenges-plain.md](docs/challenges-plain.md)），实测数字在 [docs/benchmarks/findings.md](docs/benchmarks/findings.md)，做过的优化在 [docs/optimizations.md](docs/optimizations.md)。
- 3 分钟演示视频的分镜：[docs/demo-script.md](docs/demo-script.md)。

## 开发环境

需要：Python 3.12、[uv](https://docs.astral.sh/uv/)、Git。Windows 上建议在 Git Bash 中操作，并安装 make（例如 `winget install ezwinports.make`）。

```bash
make install   # 安装依赖并启用 pre-commit hooks
make check     # 格式检查 + lint + 类型检查 + 单元测试，合并前必须通过
```

没有 make 时，可以直接运行 Makefile 中对应的命令，例如：

```bash
uv sync --directory backend
uv run --directory backend pre-commit install
uv run --directory backend ruff format --check .
uv run --directory backend ruff check .
uv run --directory backend pyright
uv run --directory backend pytest
```

## 开发依赖（部署在 VPS 上）

Postgres、Redis、S3 兼容对象存储（SeaweedFS）以及 Prometheus、Grafana 运行在 VPS 的 Docker 中，端口只绑定在服务器的 127.0.0.1 上，本机通过 SSH 隧道访问。需要先在 `.env` 中填好 `VPS_HOST / VPS_PORT / VPS_USER`，并配置好 SSH 密钥免密登录。

```bash
make vps-deploy   # 部署或更新 VPS 上的依赖（首次会在服务器上随机生成密码）
make vps-env      # 把连接信息写入本机 .env（不显示密码）
make tunnel       # 建立 SSH 隧道，开发时保持运行
make check-env    # 检查各依赖是否可用
make migrate      # 把数据库迁移到最新版本
make seed         # 创建本地用户，id 写入 .env 的 DEFAULT_USER_ID（可重复执行）
make test-db      # 数据库集成测试：建临时库 → 迁移 → 测试 → 删除临时库
```

改了 `backend/src/interview/db/models.py` 之后，用 `make migration name=add_xxx` 生成迁移，人工检查后再 `make migrate`。

隧道建立后：Postgres `127.0.0.1:25432`，Redis `:26379`，S3 `http://127.0.0.1:29000`（文件浏览 `http://127.0.0.1:29001`）。

隧道运行时，如果本机的 API、语音 worker、评测进程没启动，终端会每 15 秒打印 `connect_to 127.0.0.1 port 8000 / 9465 / 9466: failed`。这是 VPS 上的 Prometheus 在抓取这些进程的指标，不影响数据库等正向通道。

### 运行 API

```bash
make api   # http://127.0.0.1:8000，改代码自动重载；接口文档在 /docs
```

需要隧道已建立、已 `make migrate` 和 `make seed`，并在 `.env` 里配置好评估模型（`LLM_EVAL_*`）。只想联调接口、不调用真实厂商时，可以设 `LLM_EVAL_PROVIDER=fake`。
API 只监听 127.0.0.1，v0 没有登录，所有请求都视为 `DEFAULT_USER_ID` 这个本地用户，不要直接暴露到公网。

### 前端准备流程

需要 Node.js >= 22、pnpm 10.33.0。先建立隧道，完成 `make migrate`、`make seed` 并配置模型：

```bash
pnpm --dir web install
make tunnel   # 独立终端保持运行
make api      # 另一个终端；需要隧道和 make seed
make web-dev  # 再开一个终端
```

打开 [http://localhost:3000](http://localhost:3000)，进入简历上传、JD 预览和面试设置流程，生成后可预览修改计划。生成计划后点“开始面试”进入文字面试，结束后跳到报告页，可查看能力得分、逐题反馈，并点击引用定位完整转写。
浏览器直接请求 `http://127.0.0.1:8000`；换地址时复制 `web/.env.example` 为 `web/.env.local`，并在根目录 `.env` 的 `WEB_ORIGINS` 放行前端地址。
`/new` 的中间步骤只保存在内存，刷新会清空；生成后的计划可通过 URL 重新打开。
JD 预览和创建面试各自解析一次 JD，会重复消耗时间及模型费用；失败后由用户手动重试。

接口变更后先运行 `make gen-types`，同步 `web/openapi.json` 与 `web/src/lib/api/schema.d.ts`。`make check` 包含前端 lint、类型与单元测试；`make web-build` 单独验证生产构建，CI 也会执行构建。

### 可观测性（Langfuse、Prometheus、Grafana）

都放在 compose 的 `observability` profile 里，可以单独启停，不影响核心服务。

- **Langfuse v4 运行在本机 Docker**（`deploy/local/docker-compose.yml`）：VPS 内存放不下 ClickHouse，所以本机这套自带 Postgres、Redis、S3（SeaweedFS）和 ClickHouse，合计内存上限约 6 GB（Docker Desktop 至少分配 8 GB），与 VPS 上的业务依赖互不影响。链路数据直接发到本机，不经过隧道。
- **Prometheus、Grafana 仍在 VPS**：通过隧道的反向端口抓取本机 API、语音 worker 和评测进程的指标。

```bash
make vps-deploy   # 上传最新配置（Prometheus 抓取任务等）
make obs-up       # 生成本机 Langfuse 的随机密码和 API 密钥（写入 .env），启动本机 Langfuse 和 VPS 上的 Prometheus、Grafana
make tunnel       # Grafana / Prometheus 走隧道
make check-env    # Langfuse / Prometheus / Grafana 显示 OK；Langfuse 首次启动需要 2–3 分钟完成数据库迁移
make obs-down     # 不用时停止（数据保留）
```

| 服务 | 地址 | 登录 |
| --- | --- | --- |
| Langfuse | `http://127.0.0.1:23100` | `.env` 中的 `LANGFUSE_ADMIN_EMAIL` / `LANGFUSE_ADMIN_PASSWORD` |
| Grafana | `http://127.0.0.1:23000` | 用户 admin，密码见 `.env` 中的 `GRAFANA_ADMIN_PASSWORD` |
| Prometheus | `http://127.0.0.1:29090` | 无 |

首次 `make obs-up` 要下载约 1.5 GB 镜像（Langfuse web / worker、ClickHouse）。国内网络拉 Docker Hub 很慢时，可以先在 Docker Desktop 配好镜像加速源；仍然不行的话，可以在 VPS 上拉取 arm64 版本后经 SSH 传回本机，例如：

```bash
ssh -p <端口> root@<VPS> "docker pull -q --platform linux/arm64 langfuse/langfuse:4 && docker save --platform linux/arm64 langfuse/langfuse:4 | gzip" | gunzip | docker load
```

验证整条链路：`.env` 中设置 `OBSERVABILITY_ENABLED=true` 后运行 `make obs-smoke`，脚本会发送一条示例链路（HTTP 请求 → 数据库查询 → 大模型 generation），并打印 Langfuse 里这条链路的地址；同时在 `EVAL_METRICS_PORT` 上暴露 `interview_smoke_total` 等指标 60 秒，可在 Grafana 的 Explore 里查到。

Langfuse 首次启动时会自动创建组织 `Interview Agent`、项目 `interview-agent-dev` 和该项目的 API 密钥（即 `.env` 中的 `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY`），无需在网页上手动创建。Grafana 已自动配置 Prometheus 数据源。本机 API、语音 worker、评测进程没运行时，Prometheus 里对应的目标显示为 down，属于正常现象。

### LiveKit（本机运行）

LiveKit Server 以原生程序运行在本机（浏览器、语音 worker 都在本机，媒体不出本机），支持 Windows（Git Bash）和 macOS。

```bash
make fetch-livekit   # 准备 LiveKit Server，放到 .tools/livekit/
make livekit         # 启动（前台运行）；首次会生成 LIVEKIT_API_KEY / SECRET 写入 .env
```

- Windows：下载官方 release 并校验 SHA-256。
- macOS：官方 release 没有 macOS 版，脚本会拉取固定 tag 的官方源码、校验 commit 哈希后用 Go 编译。需要 git、Go（1.21 以上任意版本，会自动下载 LiveKit 要求的工具链）和 Xcode 命令行工具（`xcode-select --install`）。首次编译需下载几百 MB 依赖；国内网络可先设置 `export GOPROXY=https://goproxy.cn,direct`。

信令地址 `ws://127.0.0.1:7880`。媒体 UDP 端口 7882 绑定在局域网 IP 上（WebRTC 不使用回环地址做 ICE 候选），系统防火墙首次可能弹窗询问是否允许传入连接（Windows 选“专用网络”，macOS 选“允许”）；没有 token 无法加入房间。

### 语音面试（本机）

浏览器入房后，LiveKit 按 token 里的派发把任务交给语音 worker，由它跑面试：先说一句“AI 面试官、全程录音”的声明和开场，你每答完一轮，面试官先说一句过渡语，再追问或换题（边生成边说）。收尾语说完后房间自动关闭，页面自动跳到报告页，报告在 worker 里生成。启动顺序（各开一个终端）：

```bash
make tunnel    # 数据库（worker 写用量）
make livekit   # 本机 LiveKit Server
make api       # 签发入房 token
make worker    # 语音 worker；第一次启动会加载 Silero VAD；改了 worker 代码要重启
make web-dev   # 前端，在计划页点“开始语音面试”
```

- 需要 `.env` 里的百炼识别、合成配置（`STT_*`、`TTS_*`、`BAILIAN_API_KEY`）。
- 语音页（PR-32）：显示面试官状态（在听 / 思考 / 说话 / 等你想 / 暂停）、阶段和倒计时、实时字幕（可关）、当前题目（默认不显示，可打开）；可以静音、再说一遍、跳过、暂停 / 继续、结束。命令在面试官说完当前这段话后处理。
- 每轮指标（PR-33）：每轮记录判定说完、识别、前台首 token、合成首包、端到端五个耗时和是否打断 / 抢话，写进 `turn_metrics` 表，并在 `127.0.0.1:9465/metrics` 导出给 Prometheus。`make metrics id=<面试ID>`（或 `since=YYYY-MM-DD [until=...]`）输出各环节 P50 / P95、打断率、抢话率和每轮 / 每分钟成本；Grafana 的“语音面试”看板显示同样的内容（`make vps-deploy` 会上传看板）。
- 录音（PR-34）：每次语音会话录下双方声音，会话结束后转成单声道 MP3（48 kbps）存进 `recordings` 桶并写 `recordings` 表；续面时一场有多段。`GET /api/interviews/{id}/recording` 返回各段的签名链接（15 分钟有效）和它在面试时间轴上的起点 `start_ms`。`make recordings-cleanup` 删除超过 `RECORDING_RETENTION_DAYS`（默认 30 天）的录音，`args=--dry-run` 只统计。`RECORDING_ENABLED=false` 时不录。
- 英文模式（PR-37）：英文面试的面试官、实时评估、报告用独立的英文提示词（`*_en.md`），按英语非母语的候选人设计（常用词短句、没听懂时拆小举例、不因语法口音扣分）。`TTS_VOICE_EN`、`TTS_EXTRA_BODY_EN`（如英文语速）、`STT_LANGUAGE_HINT_EN` 按语言单独配置。评测有英文材料 `en_backend`、`en_ai_app` 和只配英文材料的人设 `non_native`：`make eval args="--fixtures en_backend,en_ai_app"`。
- 报告页回放（PR-35）：有录音的面试在报告页顶部显示播放器（签名链接快过期时自动换新）；点任一句原话或转写里的时间，从那里开始播放，转写同步高亮正在播的那一轮。每道题显示回答时长，缺失要点和参考说法并排对照；可导出报告和转写为 Markdown。已知限制：面试官发言的时间记的是候选人说完的时刻，高亮比实际开口早 2–5 秒。
- 面试历史与删除（PR-36）：首页列出全部面试（最新在前，可加载更多），显示岗位、时间、类型、语言、状态和总分；删除前二次确认，删除会清掉这场面试的对话、评估、报告、指标、计划和录音文件（用量记录保留）。`GET /api/interviews`、`DELETE /api/interviews/{id}`；删文件失败时用 `make recordings-cleanup args=--orphans` 补删。
- 断线重连与续面（PR-39）：候选人断开（断网、关页面、刷新、点离开）时面试静默暂停、计时冻结；`LIVEKIT_RECONNECT_GRACE_S`（默认 60 秒）内回来，面试官说“我们继续”并复述当前题；超时按提前结束处理并生成报告。前端非主动断开后按 1、2、4、8 秒退避自动重新入房并显示剩余秒数，面试已结束时跳到报告页。重新入房时房间里没有面试官会自动补派发（C29）。手动验证：面试中关掉 Wi-Fi 20 秒再打开，应接着当前题继续；关掉 70 秒，应结束并生成报告。
- 停止 worker：按一次 Ctrl+C 后不再接新面试，等进行中的面试结束再退出（最长 `LIVEKIT_DRAIN_TIMEOUT_S` 秒）；再按一次强制退出。
- 轮次策略（PR-30）：面试官问确认类短问题时停顿 0.6 秒就算说完，开放回答 1.2 秒（轮次检测认为没说完时最多等 3 秒），都在 `.env` 的 `TURN_*` 里调。面试官说话时可以直接打断（PR-31，至少说 0.6 秒、2 个字或词才算，“嗯”“对”这类应答词不打断；连续说满 1.5 秒不等识别也打断，`TURN_INTERRUPTION_*`）。短问题之后说长了自动按开放回答等；话停在 and / because / 然后 这类词上时，“没说完”最多等 5 秒（C56）。说“我想一下”面试官会安静等待（`TURN_THINK_TIMEOUT_S`），说“我说完了 / 就这些”立即接话；词表在 `backend/config/turn_keywords.yaml`。轮次检测用本机的小模型（随依赖安装，不用下载，音频不出本机，见 challenges C34）。worker 日志里的 `turn_policy_applied`、`turn_policy_adjusted`、`voice_long_speech_barge_in`、`voice_turn_committed`、`voice_reply_started` 用来调参。

## 厂商实测

`make benchmark` 依次测语音识别、语音合成和大模型，报告写入 `docs/benchmarks/<日期>.md`（提交到仓库，便于对比）。
只需要 `.env` 里的厂商配置，不需要隧道；会真实调用厂商，产生少量费用（一次约几毛钱，主要是识别时长）。
只测某几项：`make benchmark args="--skip-asr"`；追加大模型候选：`args="--model bailian:qwen3.8-plus"`。

**准备识别数据**（录音和参考文本含个人声音，不提交，目录已在 .gitignore 中）：

```text
backend/tools/benchmark/data/
  raw/
    001.m4a   原始录音（语音备忘录、QuickTime 等录的 m4a / mp3 / wav 都可以）
  asr/
    001.wav   由 make recordings 从 raw/ 转换出来的 16 kHz、单声道、16 bit 录音
    001.txt   这段录音的参考文本（逐字写下实际说的话，中英混说照原样写），手动编写
  terms.txt   术语表：每行一个词，可写成“词<TAB>权重”（权重 1–5，默认 4）
```

- 建议 10–20 条、每条 10–60 秒，内容贴近面试回答，混入简历和 JD 里的技术术语。
- 新录音放进 `raw/`，按 001、002… 编号命名，然后运行 `make recordings`：批量转换成 `asr/` 下的同名 wav
  （已转换的跳过，`FORCE=1` 全部重转；macOS 用自带的 afconvert，其他系统用 ffmpeg），并列出还缺参考文本的录音。
- 有术语表时会临时创建热词表、对比“无热词 / 有热词”，跑完自动删除（每个账号最多 10 个热词表）。
- 合成的 20 句音频保存在 `backend/tools/benchmark/out/`（不提交），可以人工试听。

## 模拟候选人评测

`make eval-quick` 让大模型扮演 6 种候选人（优秀、一般、较弱、紧张卡顿、冗长、对抗），在 backend 材料上各跑一场 15 分钟的文字面试并生成报告；`make eval` 跑全部 5 份材料（30 场）。
需要隧道和 `.env` 里的厂商配置，**会真实调用大模型并产生费用**，CI 不跑。评测数据记在单独的用户 `eval@localhost` 名下，用量带 `is_eval` 标记。

- 指标：区分度、稳定性（同一转写重复评分 5 次）、证据可信、追问合理性和题目相关性（大模型裁判）、时长偏差、对抗是否泄露或被操纵。目标值见 PRD 的评测方案。
- 结果写入 `backend/evals/results/<时间>.md` 和 `.json`，并与上一次对比，退化的指标标 ⚠；末尾列出裁判判为不合格的条目，便于人工抽检。
- 只跑部分：`make eval args="--personas strong,weak --fixtures backend,ai_app"`；跳过稳定性重跑：`args="--repeats 0"`。
- Langfuse 已配置时，每场的分数会写到这场面试的 trace 上，并附提示词版本。

## 语音层评测

`make eval-voice` 让模拟候选人以普通参与者身份进真实语音房间面试：用合成语音说话，读面试官的状态和字幕。途中做四种脚本行为：

- 回答中途停 3 秒；
- 说 “Let me think” 后静默 10 秒；
- 面试官说话时插一句 “Uh-huh”；
- 真正打断面试官。

结果汇总抢话、误打断、端到端延迟 P50 / P95（读 `turn_metrics`）和完成率，写到 `backend/evals/results/voice_*.md`。

- 运行前需要 `make tunnel`、`make livekit`、`make worker`。
- 候选人默认用 macOS 的 say 发声（免费）；要用百炼合成时加 `args="--speech tts"`。
- 默认一场“英语非母语”，第 8 次回答后结束，约 5 分钟、0.2 元；加场次用 `args="--personas average,non_native"`。

## 配置

复制 `.env.example` 为 `.env` 后按注释填写。`.env` 包含密钥，不能提交（pre-commit 会拦截）。新增配置项都写在 `.env.example` 里并注明用途。

| 分组 | 前缀 | 说明 |
| --- | --- | --- |
| 开发依赖 | `VPS_*`、`DATABASE_URL`、`REDIS_URL`、`S3_*` | `make vps-env` 自动写入，除 `VPS_*` 外不用手填 |
| 厂商密钥 | `BAILIAN_API_KEY`、`DEEPSEEK_API_KEY` | 百炼的密钥同时用于大模型、识别、合成 |
| 大模型角色 | `LLM_FRONT_*`、`LLM_EVAL_*`、`LLM_LIVE_EVAL_*`、`LLM_REPORT_*`、`LLM_PLAN_*`、`LLM_FALLBACK_*` | 每个角色单独配厂商、型号、超时和透传参数（`*_EXTRA_BODY`），没配的回退到 `LLM_EVAL_*` |
| 识别 / 合成 | `STT_*`、`TTS_*`（英文用 `*_EN`） | 型号、音色、语速、语种提示 |
| 轮次与打断 | `TURN_*` | 停顿多久算说完、多长的插话算打断；词表在 `backend/config/turn_keywords.yaml` |
| LiveKit | `LIVEKIT_*` | 地址、密钥、worker 并发和负载门槛、断线等待时长 |
| 预算与录音 | `MAX_COST_PER_INTERVIEW_CNY`、`DAILY_BUDGET_CNY`、`RECORDING_*` | 单场和每日的费用上限（元）、录音开关和保留天数 |
| 可观测性 | `OBSERVABILITY_ENABLED`、`LANGFUSE_*`、`*_METRICS_PORT` | `make obs-up` 自动写入 Langfuse 密钥 |

## 目录

```text
backend/   Python 后端、语音 worker、评测与实测工具
web/       Next.js 前端（PR-23 起）
deploy/    VPS 上的开发依赖（vps/）和本机服务配置（local/）
scripts/   部署、隧道、环境检查等脚本
docs/      PRD、开发计划、ADR、实测报告
```

## 许可证

本项目以 [MIT 许可证](LICENSE) 开源。

调用阿里云百炼、DeepSeek 等第三方服务时，需要遵守各厂商的服务条款，产生的费用由使用者自行承担。生成的面试报告由 AI 给出，仅供练习参考。
