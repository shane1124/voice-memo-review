# AI 代理全自动安装与装后引导协议（AI_SETUP）

> **给正在阅读本文件的 AI（Antigravity / Codex / Claude / WorkBuddy / Cursor）**：
> 当用户把本仓库链接或安装指令交给你时，请严格按下方 **三阶段闭环** 执行——先全自动完成本机安装与体检（**此阶段两个自动录音监听开关默认全关，不会提前扫描或上传任何已有录音**），再用**极简大白话（避免抛出一堆代码键名或晦涩技术词）**亮出这台 Mac 实际检测到的桌面端环境，按「录音怎么进 → 怎么转成文字 → 交给谁分析 → 你的专属模板与日常偏好」4 个清晰问题一步配好，收到回复后立刻落盘生效。

---

## 第一阶段：全自动安装与环境体检（零提前监听、强校验即停）

1. **检查本机系统、架构与依赖**
   - 确认当前为 macOS（`uname -s` 为 `Darwin`），并检查架构（`uname -m`）、系统主版本（`sw_vers -productVersion`）、Python 3.11+、`ffmpeg` 与 `ffprobe`（macOS 自带 `/usr/bin/python3` 多为 3.9，优先检查 `/opt/homebrew/bin/python3.13` / `3.12` / `3.11` 或 `/usr/local/bin/python3.*`）。
   - 若缺失 Python 3.11+ 或 `ffmpeg`（含 `ffprobe`），先通过 Homebrew 安装（`brew install python@3.13 ffmpeg`）或给出单行安装命令。

2. **下载最新版离线免编译包并强校验 SHA-256（任何一步失败立即中止，绝不继续执行安装）**：
   - **Apple Silicon Mac（`arm64`）标准免编译安装**（内置纯净版 `fluidaudiocli` 与 21MB 离线声纹模型，使用私有随机临时目录）：
     ```bash
     (
       set -euo pipefail
       if [ "$(uname -m)" != "arm64" ]; then
         echo "当前为 Intel Mac，请改走下方源码安装分支" >&2
         exit 1
       fi
       WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/vmr-setup.XXXXXX")"
       trap 'rm -rf "$WORK_DIR"' EXIT
       cd "$WORK_DIR"
       TAG="$(curl -fsSL https://api.github.com/repos/shane1124/voice-memo-review/releases/latest | grep '"tag_name"' | head -1 | sed -E 's/.*"([^"]+)".*/\1/')"
       ARCHIVE="vmr-macos-arm64-${TAG}.tar.gz"
       curl -fsSL -o "$ARCHIVE" "https://github.com/shane1124/voice-memo-review/releases/download/${TAG}/${ARCHIVE}"
       curl -fsSL -o SHA256SUMS "https://github.com/shane1124/voice-memo-review/releases/download/${TAG}/SHA256SUMS"
       awk -v f="$ARCHIVE" '($2 == f || $2 == ("*" f)) { if (NF != 2 || $1 !~ /^[0-9a-fA-F]{64}$/) exit 1; line = $1 "  " f; n++ } END { if (n != 1) exit 1; print line }' SHA256SUMS | shasum -a 256 -c -
       tar -xzf "$ARCHIVE"
       VMR_NO_OPEN_UI=1 "./voice-memo-review-${TAG}/install.sh"
     )
     ```
   - **Intel Mac（`x86_64`）或低于 macOS 14 的回退安装**：
     ```bash
     (
       set -euo pipefail
       WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/vmr-src.XXXXXX")"
       trap 'rm -rf "$WORK_DIR"' EXIT
       git clone --depth 1 https://github.com/shane1124/voice-memo-review.git "$WORK_DIR/repo"
       VMR_NO_OPEN_UI=1 "$WORK_DIR/repo/scripts/install.sh"
     )
     ```
     *（`scripts/install.sh` 会自动识别 Intel / 低版本 macOS 并将 `preprocessor.mode` 设为 `"none"` 无声纹均匀切块模式。）*

3. **一键接入 AI 桌面端、环境体检与启动控制台（保持监听关闭）**
   - 执行 `~/.local/bin/vmr install`，自动为本机检测到的 **Antigravity / Codex / Claude 桌面版 / Claude Code / WorkBuddy / Cursor** 无损接入 MCP（13 个工具）与通用 `SKILL.md`（首次自动保留 `.orig.bak` 原始备份并校验 TOML/JSON 语义不变）。
   - 检查 `~/.local/bin` 是否在 shell `PATH` 中，缺失则补入 `~/.zshrc`。
   - 执行 `~/.local/bin/vmr doctor`，记下本机实际检出的桌面端与本地能力：`Antigravity CLI (agy)`、`Antigravity 桌面版`、`Codex 桌面版`、`Claude 桌面版 / Claude Code`、`WorkBuddy 桌面版`、`FluidAudio 离线声纹` 以及是否已装本机离线转写工具（如 `mlx-qwen3-asr` / `whisper-cli`）。
   - **重要边界**：
     - 四大桌面版分析引擎（Antigravity / Codex / Claude / WorkBuddy）均优先直连桌面 App 安装包内置本体，无需额外安装分析 CLI；
     - **转写侧最推荐官方 Antigravity CLI（`agy`）独立后台听写**：免 API Key、含语气情绪、高并发不占桌面窗口、且可自由搭配任意桌面 AI 分析；本机若未安装 `agy` 且用户在第 2 题选了它，再引导安装并登录 1 次即可（不想装也可无缝选 Antigravity 桌面版、在线 API 或本机离线转写）；
     - 在 WorkBuddy 会话内执行 `vmr` 命令时直接运行即可（**切勿手动 `unset CODEBUDDY_SESSION_ID`**）；
     - 不要把「苹果语音备忘录目录存在」当成“已可自动同步”去打勾推荐——因为无法判断是否开启了 iCloud 语音备忘录同步以及空间是否充足，应在第 1 题里如实提醒前提条件。
   - 执行 `~/.local/bin/vmr ui` 打开本机极简控制台（仅监听 `127.0.0.1`）。由于首装配置默认 `voice_memos_enabled = false` 且 `drop_folder_enabled = false`，此时**仅展示设置界面，不会扫描或入队任何录音**，直到用户在第二阶段选定来源。

---

## 第二阶段：一句话汇报 + 4 个大白话选择（直接让人看懂、3 秒回完）

完成安装后，请用**自然流畅、无技术黑话的简体中文**按以下格式回复用户（**举例保持通用，不要擅自套用个人记忆中的私人姓名或敏感项目名**）：

### 1. 简短汇报安装成果与本机可用桌面端
- 一句话汇报已装版本、已接入的桌面 AI 列表、以及已打开本地控制台（当前尚未开启后台监听，等选完下面 4 项再启动）。
- **一行亮出这台 Mac 实际检测到的能力**：
  > 本机已检测到：Antigravity CLI 独立听写（✅/❌） · Antigravity 桌面版（✅/❌） · Codex 桌面版（✅/❌） · Claude 桌面版 / Claude Code（✅/❌） · WorkBuddy 桌面版（✅/❌） · 离线声纹分人（✅/❌）
- **两句轻提醒**：
  - 首次接入后，请**新开一条对话或重启桌面客户端**，让新增的录音工具生效（若未开启 `launchd` 开机自启、后台守护是在桌面客户端内置终端里启动的，重启客户端后请重新运行 `~/.local/bin/vmr ui --no-open` 或开启 `~/.local/bin/vmr autostart on`，以免重启期间投放的录音无人监听）；
  - 后台每天会自动检查一次 GitHub 新版本，有新版时会温和提醒，确认后一键升级。

### 2. 按顺手流程抛出 4 个清晰大白话问题

> **直接回复你的选择就行（例如「① + 1 + 1 + 帮我结合我的工作定制一套模板」），我立刻帮你一次配好：**
>
> **1. 录音怎么进来？**
> - **① 苹果语音备忘录自动同步【推荐 · 最省心】**：iPhone / Apple Watch / Mac 录完一按停止，自动同步到电脑并完成转写分析，全程不用动手（*需开启 iCloud 语音备忘录且 iCloud 空间充足；首次读取可能需要授一次磁盘权限*）
> - **② 桌面投放箱**：在桌面建一个「录音自动分析投放箱」，适合不用 iCloud、或从录音笔/微信/会议软件导出音频拖进去自动处理
> - **③ 只在网页控制台手动拖入**：平时不后台监听，想分析哪条拖哪条
> - *（选 ① 或 ② 时，我会默认从现在起开始监听新录音并顺手开启开机后台自启；如也想导入更早的历史录音或不需要自启，顺口说一声即可。）*
>
> **2. 怎么把录音转成文字？** *(默认首选 Antigravity CLI 独立听写)*
> - **1. Antigravity CLI 后台独立听写【最推荐 · 免 Key】**：在后台独立高并发听写并标出语气和情绪（默认 `Gemini 4 Neon (Medium)`，清晰度、速度与额度最均衡），**完全不占桌面聊天窗口，还能自由搭配 Antigravity / Codex / Claude / WorkBuddy 任意桌面端做分析**（*若本机尚未安装 `agy`，选这项后我会一步引导你装好并登录 1 次*）
> - **2. Antigravity 桌面版听写**：免装 CLI、免 API Key，发送切分后的音频片段由已登录的 Antigravity 桌面版顺手听写并标出语气情绪（*需同时搭配 Antigravity 桌面版分析*）
> - **3. 在线语音转写 API**：填自己的接口 Key，将音频片段与校对词表发往所选服务（支持 **Gemini**、**硅基流动 / Groq / Whisper 等语音接口**）
> - *(已检出本机 `mlx-qwen3-asr` / `whisper-cli` 时可附注已就绪)* **4. 本机离线免费转写**：搭配电脑本地离线语音模型（如 `mlx-qwen3-asr` / `whisper-cli`）在本地转写并自动对齐说话人，音频与词表不发往云端
>
> **3. 转成文字后，交给谁自动分析？** *(按本机已装桌面 App 动态推荐)*
> - **1. 本机桌面 AI 自动分析【推荐 · 免 API Key】**：直接把转录文字稿、已填个人背景与分析模板交给电脑上已登录的 **Antigravity 桌面版 / Codex 桌面版 / Claude 桌面版 / WorkBuddy 桌面版**（由对应桌面客户端连接其模型服务完成分析）——写完不仅本地存稿，还会在桌面窗口里直接摆出来随时追问！
>   - *(联动提醒：选第 2 题最推荐的 1「Antigravity CLI 独立听写」、3「在线 API」或 4「本机离线转写」时，这里可自由搭配任意桌面 AI 或仅转文字；仅当第 2 题选了 2「Antigravity 桌面版听写」时，需搭配 Antigravity 桌面版。)*
> - **2. 在线大模型 API**：填自己的 Key（支持 DeepSeek / Kimi / 通义 / Gemini / OpenAI 等），将转录正文、已填个人背景与分析模板发往所填接口地址生成分析稿保存到本机
> - **3. 只自动转成文字**：只把录音转成带说话人的本地文字稿，需要分析时再手动发给你聊
>
> **4. 你的专属分析模板 + 日常小偏好（已配好默认，想改顺嘴说一句）**
> - **分析模板**：内置 4 套通用参考示例（通用录音分析 / 会议纪要 / 客户拜访 / 个人复盘）随时能用；**更推荐告诉我你做什么工作、最常录什么场景**（或授权我快速扫一眼你常用的工作目录，仅在本机生成配置文件），我替你量身写一套最趁手的专属模板和易错词表；想省事也可以直接回 **「先用内置示例」**。
> - **日常默认设置（不提就直接按下面生效）**：
>   - **分析窗口怎么分**：默认**每天合并成一个清晰日期窗口**（如 `11-26-2026 录音分析`）并自动弹到桌面端给你看；想改成**每条新录音单独开一个窗口**、**按周合并**，或**只静默存文件不弹窗**，说一声就行；
>   - **怎么认出每个说话人**：声纹向量始终只保存在你本机；以后录音里识别到**尚未登记的主要说话人**时，我会在分析最末尾顺嘴问你一句「识别到 X 位主要说话人，要不要记住备注？」——你回一句（例如「SPEAKER_00 是我，SPEAKER_01 是王总」），下次再录自动认人；
>   - **保存位置与过滤**：分析稿默认存 `~/Documents/VoiceMemoReview`，自动跳过 **10 秒**以下误触（都可随时改）。

---

## 第三阶段：收到用户回答后的自动落盘动作

1. **内部映射配置并保存**（不要把内部 provider 代号抛给用户看，AI 自己在底层自动映射）：
   - 转写映射：
     - **Antigravity CLI 后台独立听写（最推荐）** → `transcriber_provider = "antigravity-flash"` + `use_agy_cli = true` + `agy_model = "Gemini 4 Neon (Medium)"` + `allow_unattended_permissions = true`（透明告知用户：后台独立听写仅对本次临时音频任务自动放行工作流；若本机尚未装 `agy`，先按 Antigravity 官方 CLI 指引帮用户安装并完成 1 次登录、待 `vmr doctor` 检出 `agy` 变绿后再启用；若用户暂不想装，可无缝改配桌面版听写或在线/离线转写）；
     - **Antigravity 桌面版听写** → `transcriber_provider = "antigravity-flash"` + `use_agy_cli = false`；
     - **Gemini 在线听写** → `gemini-api`；**硅基流动 / Groq / Whisper 等在线语音 API** → `openai-compatible-asr`；**本机离线转写（如 `mlx-qwen3-asr` / `whisper-cli`）** → `command-asr`。
   - 分析映射：Antigravity 桌面版 → `antigravity-agentapi`；Codex 桌面版 → `codex-cli`；Claude 桌面版 → `claude-cli`；WorkBuddy 桌面版 → **优先推荐 `workbuddy-poller`（WorkBuddy 原生定时对话模式，分析结果经原生会话 JSONL 验证后保存在 WorkBuddy 桌面会话记录里可随时追问、零重复；亦可选 `workbuddy-desktop`）**；DeepSeek / Kimi / 通义 / OpenAI 等在线大模型 → `openai-compatible-llm`；Gemini 大模型 → `gemini-llm`；仅转文字 → `none`。
   - **WorkBuddy 原生定时对话一键收口**：当分析选 WorkBuddy 时，执行 `~/.local/bin/vmr workbuddy-poller setup` 初始化历史基线（已有旧稿自动标为基线绝不批量重跑），按输出的 `automation_prompt.txt` 在 WorkBuddy 内置「定时任务」中建一条每小时（或用户指定间隔）任务「新转录自动分析」，拿到任务 ID 后执行 `~/.local/bin/vmr workbuddy-poller bind <任务ID>` 即可全自动闭环。
   - 调用 `vmr_update_settings(...)` 持久化用户选定的监听来源、引擎偏好与启用时刻 `import_since`（或在尚未加载 MCP 的旧对话里直接写 `~/.config/voice-memo-review/config.toml` 并按需运行 `~/.local/bin/vmr autostart on`；若在 WorkBuddy 受限沙盒内执行 `vmr autostart on` 遇到 `launchd I/O error`，请请求一次脱离沙盒的系统级执行，或先运行 `~/.local/bin/vmr ui --no-open` 启动本次守护并说明下次登录即自动由系统 `launchd` 接管）。
   - 如选了需要 API Key 的在线服务，**绝不让用户把明文 Key 发进聊天窗口**，引导用户在控制台「引擎插槽」里填写（自动以 `0600` 权限独立存入 `secrets.json` 并与目标服务域名绑定，切换域名时不会将旧密钥发往新地址）。
2. **量身定制并落盘专属模板、背景与词表**：
   - 若用户口述了工作场景或授权扫描常用工作目录：整理出专属模板、个人背景与高频易错词，写入 `~/.config/voice-memo-review/rules/` 并设为默认；若用户回「先用内置示例」，保留默认通用示例。
3. **收尾核验（一步扫清两个常见权限/授权卡点）**：
   - 运行 `~/.local/bin/vmr doctor` 确认全绿；
   - **Claude 桌面版 / Claude Code 说明**：只要本机检出 Claude 桌面版或 Claude Code 且本身能正常对话（官方账号或自定义 API/中转 Key 均可），无需前置登录体检；仅当首次运行分析报错提示未登录时，再帮用户执行 `~/.local/bin/vmr auth-claude`（或引导在控制台点 **「一键登录官方 Claude 账号」**）完成 1 次授权即可；
   - **macOS 苹果语音备忘录权限与独立守护指引**：若用户选了 ①「苹果语音备忘录」且 `vmr doctor` 报「苹果语音备忘录读取权限 ❌」，引导用户将 `vmr doctor` 输出的 Python 解释器（Homebrew 环境建议同时勾选 `.../Resources/Python.app`）加入「系统设置 → 隐私与安全性 → 完全磁盘访问权限」；**切记通过 `launchd`（`vmr autostart on`）拉起独立后台守护以使用 Python 自身权限，不要在桌面 AI 客户端会话内直接用 `nohup/fork` 替代守护**；完成后核验真实录音目录可读且 `vmr doctor` 变绿；
   - 提醒用户新开一条对话即可调用全部录音工具，并附上 3 句开箱示例：
     - 「看看我今天最新那条录音，按我的模板整理重点」
     - 「刚才那条录音里 SPEAKER_00 是我，SPEAKER_01 是王总，帮我记住声纹」
     - 「帮我检查一下录音自动分析有没有新版本」
