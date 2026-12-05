# 常用命令入口。Python 相关命令都在 backend/ 下通过 uv 运行。
# Windows 上可以用 Git Bash + make（例如 winget install ezwinports.make），
# 或者直接执行每个目标里对应的 uv 命令。

BACKEND := backend
UV := uv run --directory $(BACKEND)

.PHONY: help install fmt lint typecheck test check test-live hooks api worker obs-smoke migrate migration seed test-db cost metrics recordings-cleanup backfill-resume-hashes backfill-job-titles hotwords benchmark recordings prompts-lock eval eval-quick eval-voice \
	vps-deploy vps-env vps-ps vps-logs obs-up obs-down tunnel check-env fetch-livekit livekit \
	web-lint web-typecheck web-test web-build web-dev web-check web-deps gen-types

help:
	@echo "install    安装依赖并安装 git hooks"
	@echo "fmt        自动格式化并修复可自动修复的 lint 问题"
	@echo "lint       格式检查 + lint（不修改文件）"
	@echo "typecheck  pyright 类型检查"
	@echo "test       单元测试（不含 live 测试）"
	@echo "check      后端检查 + web-check（合并前必须通过）"
	@echo "web-check  前端 lint + typecheck + test（先安装 web 依赖）"
	@echo "web-lint / web-typecheck / web-test  单独运行前端检查"
	@echo "web-build  前端生产构建（CI 必跑）"
	@echo "web-dev    启动前端（http://localhost:3000）"
	@echo "gen-types  导出后端 OpenAPI 并生成前端类型（接口变更后运行）"
	@echo "test-live  调用真实厂商的测试（需要 .env，手动运行）"
	@echo "api        启动 API（http://127.0.0.1:8000，改代码自动重载；/readyz 需要隧道）"
	@echo "worker     启动语音 worker（需要隧道、make livekit；Ctrl+C 一次等面试结束，两次强退）"
	@echo "migrate    把数据库迁移到最新版本（需要隧道）"
	@echo "migration  按模型变化生成迁移：make migration name=add_xxx（需要隧道，生成后人工检查）"
	@echo "seed       创建本地用户并把 id 写入 .env 的 DEFAULT_USER_ID（需要隧道，先 migrate）"
	@echo "test-db    数据库集成测试：建临时库、跑迁移和测试、结束后删除（需要隧道）"
	@echo "cost       一场面试的成本拆解：make cost id=<面试ID>（需要隧道）"
	@echo "metrics    语音每轮耗时 P50/P95、打断率、抢话率、成本：make metrics id=<面试ID> 或 since=YYYY-MM-DD [until=...]（需要隧道）"
	@echo "recordings-cleanup 删除超过 RECORDING_RETENTION_DAYS（默认 30 天）的面试录音（需要隧道；args=--dry-run 只统计；args=--orphans 删除没有记录的录音文件）"
	@echo "backfill-resume-hashes  给旧简历补文件指纹，列表去重（需要隧道，一次性）"
	@echo "backfill-job-titles      给旧面试补岗位名，历史面试题按岗位分组（需要隧道，一次性，会调用模型）"
	@echo "hotwords   从文本文件创建百炼热词表并打印 id：make hotwords file=words.txt prefix=xxx"
	@echo "benchmark  厂商实测（识别、合成、大模型），报告写入 docs/benchmarks/（会产生少量费用）"
	@echo "recordings 把实测原始录音（data/raw/）转成 16 kHz 单声道 wav（data/asr/），已有的跳过"
	@echo "prompts-lock 改完提示词并把 version 加一后，更新 prompts/versions.lock（与提示词一起提交）"
	@echo "eval       模拟候选人文字层评测（6 人设 × 5 材料，要花钱），结果写入 backend/evals/results/"
	@echo "eval-quick 每个人设 1 场的快速评测（同一份材料）"
	@echo "eval-voice 语音层评测：模拟候选人进语音房间面试，统计抢话、误打断、端到端延迟和完成率（需要 tunnel、livekit、worker）"
	@echo "obs-smoke  发送一条示例链路到 Langfuse 并暴露示例指标（需要隧道和 obs-up）"
	@echo "vps-deploy 部署 / 更新 VPS 上的开发依赖（可重复执行）"
	@echo "obs-up     启动可观测性服务（本机 Langfuse + VPS 上的 Prometheus、Grafana）"
	@echo "obs-down   停止可观测性服务（数据保留，不影响核心服务）"
	@echo "vps-env    把 VPS 上生成的连接信息写入本机 .env（不显示密码）"
	@echo "vps-ps     查看 VPS 上依赖容器的状态"
	@echo "vps-logs   查看 VPS 上依赖容器的日志（service=postgres 指定服务）"
	@echo "tunnel     建立到 VPS 的 SSH 隧道（开发时保持运行）"
	@echo "check-env  检查各依赖是否可用（需要隧道已建立）"
	@echo "fetch-livekit 下载并校验本机 LiveKit Server（官方 release）"
	@echo "livekit    在本机启动 LiveKit Server（前台运行）"

install:
	uv sync --directory $(BACKEND)
	pnpm --dir web install
	$(UV) pre-commit install

hooks:
	$(UV) pre-commit run --all-files

fmt:
	$(UV) ruff format .
	$(UV) ruff check --fix .

lint:
	$(UV) ruff format --check .
	$(UV) ruff check .

typecheck:
	$(UV) pyright

test:
	$(UV) pytest

check: lint typecheck test web-check

web-deps:
	@test -d web/node_modules || { echo "先运行 pnpm --dir web install"; exit 1; }

web-check: web-lint web-typecheck web-test

web-lint: web-deps
	pnpm --dir web run lint

web-typecheck: web-deps
	pnpm --dir web run typecheck

web-test: web-deps
	pnpm --dir web run test

web-build: web-deps
	pnpm --dir web run build

web-dev: web-deps
	pnpm --dir web run dev

gen-types:
	$(UV) python tools/export_openapi.py $(abspath web/openapi.json)
	pnpm --dir web gen-types

test-live:
	$(UV) pytest -m live

API_PORT ?= 8000

api:
	# 关掉 uvicorn 自带的纯文本访问日志：中间件已经输出带 trace_id 的 JSON 访问日志
	$(UV) uvicorn interview.api.app:create_app --factory --reload --no-access-log --host 127.0.0.1 --port $(API_PORT)

worker:
	# 非 dev 模式：Ctrl+C 时不再接新面试，等进行中的面试结束（LIVEKIT_DRAIN_TIMEOUT_S）
	$(UV) python -m livekit.agents start src/interview/voice/main.py --log-format json

migrate:
	$(UV) alembic upgrade head

migration:
	@test -n "$(name)" || { echo "用法：make migration name=add_xxx"; exit 1; }
	$(UV) alembic revision --autogenerate -m "$(name)"

seed:
	$(UV) python -m interview.db.seed

test-db:
	$(UV) pytest -m db

cost:
	@test -n "$(id)" || { echo "用法：make cost id=<面试ID>"; exit 1; }
	$(UV) python tools/cost_report.py $(id)

metrics:
	@test -n "$(id)$(since)" || { echo "用法：make metrics id=<面试ID> 或 make metrics since=YYYY-MM-DD [until=YYYY-MM-DD]"; exit 1; }
	$(UV) python tools/metrics_summary.py $(if $(id),--id $(id)) $(if $(since),--since $(since)) $(if $(until),--until $(until))

recordings-cleanup:
	$(UV) python tools/cleanup_recordings.py $(args)

backfill-resume-hashes:
	# 一次性：给加指纹之前上传的简历补上原件 SHA-256，列表里同一文件只显示一份
	$(UV) python tools/backfill_resume_hashes.py

backfill-job-titles:
	# 一次性：给保存岗位名之前的面试重新解析 JD 补上岗位名（每场一次便宜模型调用）
	$(UV) python tools/backfill_job_titles.py

hotwords:
	@test -n "$(file)" -a -n "$(prefix)" || { echo "用法：make hotwords file=words.txt prefix=xxx"; exit 1; }
	$(UV) python tools/create_hotwords.py $(abspath $(file)) --prefix $(prefix)

# args 透传给 run_all.py，如 make benchmark args="--skip-asr --model bailian:qwen3.8-plus"
benchmark:
	PYTHONPATH=tools $(UV) python -m benchmark.run_all $(args)

prompts-lock:
	$(UV) python -m interview.prompts.lock

# 文字层模拟候选人评测，要花钱，CI 不跑。args 透传，如 make eval args="--personas strong,weak"
eval:
	$(UV) python -m evals.run $(args)

# 语音层评测（PR-38）：模拟候选人进真实语音房间面试。需要先运行 make tunnel、make livekit、make worker；
# 按真实时间跑，默认一场“英语非母语”约 5 分钟、0.2 元（候选人用 macOS say 发声）。args 例：args="--personas average,non_native"
eval-voice:
	PYTHONPATH=tools $(UV) python -m evals.voice_run $(args)

# 每个人设 1 场，都用 backend 材料
eval-quick:
	$(UV) python -m evals.run --quick $(args)

recordings:
	bash scripts/convert-recordings.sh

obs-smoke:
	$(UV) python tools/obs_smoke.py

vps-deploy:
	bash scripts/vps-deploy.sh

vps-env:
	bash scripts/vps-env.sh

vps-ps:
	bash -c 'source scripts/_lib.sh && vps_ssh "cd $$VPS_DIR && docker compose --profile observability ps -a"'

vps-logs:
	bash -c 'source scripts/_lib.sh && vps_ssh "cd $$VPS_DIR && docker compose --profile observability logs --tail=100 $(service)"'

obs-up:
	bash scripts/obs.sh up

obs-down:
	bash scripts/obs.sh down

tunnel:
	bash scripts/tunnel.sh

check-env:
	$(UV) python $(abspath scripts/check_env.py)

fetch-livekit:
	bash scripts/fetch-livekit.sh

livekit:
	bash scripts/livekit.sh
