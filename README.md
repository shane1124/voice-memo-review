# 录音自动分析（voice-memo-review）

> **极简录音自动转写与分析闭环 · 支持 Antigravity / Codex / Claude / WorkBuddy 四大桌面版 · 随录随记零门槛声纹 · 规则全透明可改 · 零第三方 Python 依赖**

把你的苹果语音备忘录、会议录音或拖入的任意音频，自动完成 **本地轻量声纹分人 → 语音转文字 → 按你看得见、改得动的明文模板生成结构化分析**，并直接把分析窗口摆到你的桌面 AI 客户端里随时追问。

---

## 最快上手：直接把这句话发给你的桌面 AI

不管你用的是 **Antigravity（反重力）、Codex、Claude、WorkBuddy 还是 Cursor**，直接复制下面这段话发给它——AI 会全自动装完、强校验 SHA-256、体检并打开控制台（**在回答问题前绝不提前扫描或处理任何录音**），再用 **4 个大白话问题** 一步帮你配好：

> 请阅读 https://github.com/shane1124/voice-memo-review/blob/main/AI_SETUP.md 并严格按其中的三阶段协议，在当前 Mac 上全自动帮我安装配置录音自动分析工具 `voice-memo-review`（含离线声纹免编译包、桌面版 AI 插件接入与环境体检），装完后先亮出我本机实际检测到的可用桌面版引擎，再按协议里的 4 个问题给我带推荐的选择，并帮我结合我的工作场景定制分析提示词与偏好设置。

### 系统与运行要求
- **操作系统**：macOS（离线免编译声纹包面向 Apple Silicon `arm64` + macOS 14.0+；Intel Mac 或低版本 macOS 可运行 `./scripts/install.sh` 自动启用无声纹均匀切块模式）
- **基础环境**：Python 3.11+、`ffmpeg`（含 `ffprobe`，可通过 `brew install python@3.13 ffmpeg` 一键安装）

---

## 核心特性

- **最推荐：Antigravity CLI 后台独立听写 + 四大桌面 AI 免 Key 分析**：
  - **转写首选 Antigravity CLI（`agy`）独立并发池**：默认 `Gemini 4 Neon (Medium)`（配合 `12 段 / 90s` 轻包与 `180s` 防误拆包超时），免 API Key、带语气情绪标注、高并发速度快、**完全不占用桌面聊天窗口**，而且转完后可自由搭配任意桌面 AI 分析；
  - **四大桌面 AI 分析全部免 Key 直连**（自动优先直调桌面 App 安装包自带本体）：
    - **Antigravity 桌面版**（支持免装 CLI 直接听写 + 默认 `gemini-4-neon-high` 按天推送对话）
    - **Codex 桌面版**（复用已登录账号，分析完自动弹出对话窗）
    - **Claude 桌面版**（完成 1 次官方浏览器授权即可免 Key 自动弹出对话窗，同步接入 `claude_desktop_config.json`）
    - **WorkBuddy 桌面版**（直接复用已登录账号，支持 **原生定时对话队列 `workbuddy-poller`** 将分析直接保存在 WorkBuddy 桌面运行会话中随时追问、零重复，同时接入 `~/.workbuddy/.mcp.json` 与技能）
  - 也随时可填 Key 使用 **在线语音转写 API**（Gemini、硅基流动、Groq、Whisper 等）、**本机免费离线转写**（Qwen3-ASR / Whisper）或 **在线大模型 API**（DeepSeek / Kimi / 通义 / Gemini / OpenAI）。
- **随录随记零门槛声纹认人**：
  - 不需要专门录自我介绍样音！每次录音识别到尚未登记的主要说话人时，系统会在分析末尾温和问一句 **「识别到 X 位主要说话人，要不要记住备注？」**，你只需顺口回一句（例如「`SPEAKER_00` 是我，`SPEAKER_01` 是王总」），或在控制台阅读页填备注点「记住声音」，声音特征立刻存入本机（`0600` 权限）并自动回填真名，**下一次再录到他们自动认人**。
- **日期置前窗口命名 + 清晰透明规则**：
  - 默认每天自动合并成一个清晰日期窗口（形如 **`11-26-2026 录音分析`**），也随时可切为每条新录音单独开窗或按周合并；
  - 内置 4 套通用参考示例模板，更推荐由你的 AI 结合工作场景为你量身定制专属模板与易错词表，所有规则 100% 明文保存在本机「规则工作室」。
- **macOS 开机自启 + 无感安全热更新 + 免 Xcode 编译**：
  - 首次安装默认静默待命，选定来源后再开启自动监听与开机后台常驻；每 24 小时静默检查 GitHub 新版本，确认后校验 SHA-256 原子升级热重启；
  - Apple Silicon 离线包内置纯净版 `fluidaudiocli` 与 21 MB 离线声纹模型（第三方开源与模型许可证详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)）。

---

## 四步可插拔架构一览

| 步骤 | 可选方式 | 说明 |
| :--- | :--- | :--- |
| **1. 录音来源** | 苹果语音备忘录 / 桌面投放箱 / 网页拖拽 | 首装默认关闭自动源，选定后启用；支持 iCloud 同步或免 iCloud 桌面拖入 |
| **2. 离线声纹切段** | FluidAudio 本地声纹（默认）/ 均匀切块 | 本地 Core ML 声纹分离 + 防咬字切段 + 自动跳过纯静音 + 随录随记建声纹 |
| **3. 语音转文字** | Antigravity CLI 独立听写（最推荐）/ 桌面版听写 / 在线 API / 本机离线 | CLI 独立池默认 `Gemini 4 Neon (Medium)` 高并发不占桌面，支持自由搭配任意分析引擎；亦支持 Gemini、Whisper、硅基流动、Groq 或本机 Qwen3-ASR / whisper.cpp |
| **4. 自动分析与开窗** | Antigravity / Codex / Claude / WorkBuddy 桌面版 / 在线大模型 API / 仅转文字 | 免 Key 直连四大桌面端，默认按天日期置前命名（`MM-DD-YYYY 录音分析`），超长稿自动分段汇总 |

---

## 常用命令

```bash
vmr ui                          # 启动/复用本地单守护并打开可视化控制台
vmr autostart on                # 开启 macOS 开机后台自启（off 关闭 / status 查看）
vmr watch                       # 前台常驻监听语音备忘录与投放文件夹
vmr run 录音.m4a                 # 单文件立刻转写分析
vmr install                     # 一键接入 Antigravity / Claude 桌面版 / Codex / WorkBuddy / Cursor
vmr workbuddy-poller setup      # 一键初始化 WorkBuddy 原生定时对话队列（跳过历史旧稿、防重对账）
vmr voiceprint confirm ...      # 一句话零样音记住说话人声纹并回填文稿（如 --recording-id <ID> SPEAKER_00="老张"）
vmr auth-claude                 # 完成 1 次官方 Claude 浏览器授权（开启 Claude 桌面版自动弹对话）
vmr uninstall                   # 无损卸载 AI 插件接入
vmr update                      # 校验 SHA256 安全升级并自动热重启（保留个人数据）
vmr doctor                      # 一键环境、登录态、权限与开机自启体检
```

## 隐私、数据流向与安全边界
- **本地存储与权限隔离**：默认情况下，声纹特征库（`voiceprints.json`）、API 密钥库（`secrets.json`）、队列状态库与本机扩展启用状态均保存在 `~/.config/voice-memo-review/`（读写加载时自动收紧私有文件权限至 `0600`、目录 `0700`；显式传入 `--config` 并自定义 `state_db` / `voiceprints_path` 时按所指定路径存放，但 `secrets.json` 与扩展信任根目录始终锚定用户配置目录）；声纹特征计算全程在本地 Core ML 完成，256 维声纹向量绝不上传云端。
- **按所选引擎透明披露数据流向**：
  - **本机命令行转写模式（`command-asr`）**：直接调用你在本机配置的可执行程序（不额外施加系统断网沙盒）；当搭配 `whisper-cli`、`mlx-qwen3-asr` 等纯本地离线语音模型时，原始音频与校对词表全程留在本地推理、不向外部发送；
  - **在线转写 / Antigravity 听写模式**：切分后的音频片段与专有名词校对词表会发送至你所选定的语音服务（Antigravity 服务，或你在 `base_url` 配置的 Gemini / OpenAI 兼容语音接口）；当用户显式开启 Antigravity CLI 独立听写（`use_agy_cli = true`）并勾选后台无人值守放行（`allow_unattended_permissions = true`）时，仅在独立临时转写任务目录中自动放行 `run_workflow` 工作流，未显式设为布尔 `true` 时绝不传入免确认参数；
  - **自动分析模式**：当启用桌面 AI（Antigravity / Codex / Claude / WorkBuddy）或在线大模型 API 分析时，生成的转录文字稿、分析模板及你在规则工作室填写的个人背景（`persona.md`）会发送给对应的桌面客户端模型服务或所配置的 API 端点；若设为「仅转文字（`none`）」，后台不向任何分析模型发送文稿。
- **源站绑定的 API 密钥与回环防护**：
  - API 密钥按供应商与目标 `Origin`（`scheme://host[:port]`）严格绑定：修改 `base_url` 切换到其他域名时自动阻断旧密钥复用，且 HTTP 客户端拦截跨源重定向，防止旧供应商 Key 泄露给第三方地址；
  - 本地控制台严格绑定 `127.0.0.1`，所有受保护读写接口与实时事件流均强制校验随机会话令牌（`X-VMR-Token`，调试日志自动脱敏 URL 查询参数）及精确回环 `Origin`；未在用户目录显式启用的本地扩展一律默认禁用，且从任意工作目录运行 `vmr` 均不会隐式加载当前目录配置或脚本。
