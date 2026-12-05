# ADR-0004 语音层用 LiveKit（自部署 Server + Python Agents 框架）

- 状态：已采纳（PRD 阶段决定；PR-27 锁定 `livekit-agents==1.8.11`；2026-12-05 补写成 ADR）
- 相关：PRD“系统架构”，[ADR-0003](0003-pipeline-not-speech-to-speech.md)，
  [challenges.md](../challenges.md) C29、C34、C51、C57

## 背景

流水线方案（ADR-0003）需要：

- 浏览器到服务端的实时音频；
- 服务端的 VAD 和轮次检测；
- 流式识别和合成的编排、打断；
- 字幕和状态推送，以及录音。

v0 在本机跑，以后要部署到国内云并支持多人同时面试。

## 选项

1. **LiveKit**：开源媒体服务器（WebRTC，可自部署）加 Python agents 框架。框架自带：
   - VAD（Silero）和本地轮次检测模型；
   - 打断处理、显式派发 worker；
   - 文字流（字幕、事件）和 RPC（控制命令）。
2. **其它语音 agent 框架**：同样能编排识别、大模型、合成，但媒体传输要另找 WebRTC 服务或用 WebSocket 传音频。没有做对比实测。
3. **自己写**：浏览器用 WebSocket 发 PCM，服务端自己做 VAD、轮次、打断。回声消除、丢包、NAT 穿透都要自己处理。

## 决策

用 LiveKit：

- **Server**：本机以官方原生程序运行（`make fetch-livekit` / `make livekit`，macOS 从固定 tag 的源码编译）。以后上云按 PRD 用多节点 + Redis。
- **Worker**：`livekit-agents` 1.8.11，固定版本，升级要重新核对下面这些默认行为。
  - VAD 用 Silero。
  - 轮次检测固定 `TurnDetector(version="v1-mini")`，在本机推理（C34）。
  - 识别和合成是自写的百炼插件。
- **派发**：入房 token 只允许加入本场面试的房间、只能发布麦克风；token 里带显式派发（agent_name + 面试 metadata），worker 不查库就能开始。
- **前端**：用 `livekit-client`。字幕走 `lk.transcription` 文字流，面试官状态走自定义的 `interview.events` 文字流，暂停、跳过等命令走 RPC。

## 结果与代价

- **少写了很多底层代码**：浏览器自带的回声消除、降噪，加上 WebRTC 的抖动缓冲和重连，都不用自己做。打断、轮次、录音（复用框架的 RecorderIO 录双方声音）也有现成的接入点。
- **没有百炼插件**：识别、合成插件自己写，并且要处理厂商协议的坑，例如识别最终结果晚到（C42）、合成不能取消（C9）。这是 PRD 预估的风险，已兑现。
- **框架默认值多次和需求冲突**，都是读已安装版本的源码才发现的：
  - 轮次检测在开发模式下默认走 LiveKit Cloud，候选人音频会出本机（C34）。
  - token 里的派发只在建房时生效，面试官进程退出后重新入房没人接（C29）。
  - 刷新页面会直接关掉面试官会话（`close_on_disconnect` 默认 True，C57）。
  - CPU 超过负载门槛时不派发，面试官一直不进房间（C51）。
- **升级成本**：这些行为都写了单元测试或 challenges 记录，升级 `livekit-agents` 时要逐条复核。
