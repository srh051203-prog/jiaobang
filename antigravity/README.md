# 交棒 · Antigravity 版

和 Claude Code 版、Codex 版同一套规则、同一种 `.handoff/` 交接文件：在 Claude Code、Codex 或 Antigravity 里写的交接，换到另外两个工具里都能读着接着做。

- **按真实用量提醒**：读取本会话 `transcript.jsonl` 里每步 `PLANNER_RESPONSE` 的真实 `input_tokens + cache_read_tokens`（叠加最新工具输出增量估算），到自动压缩线的 **70%（最晚 50 万）/ 80% / 90%** 各提醒一次。
- **工具调用后也检查**：挂在 `PreInvocation` 上，用户发新消息前、以及工具调用完进入下一次模型调用前都会检查，并通过 `injectSteps` 注入一次性 `systemMessage`。
- **压缩后自动提醒回读**：直接识别 `transcript.jsonl` 里的原生 `type: "CHECKPOINT"` 压缩记录及其压缩前精确 `input_tokens + cache_read_tokens`（非回滚场景下的 token 断崖回落作为兜底），压缩后提醒先回读并刷新 checkpoint，并把三档重新布防；从第 2 次压缩起提醒「摘要叠在摘要上」。
- **盯着 checkpoint 有没有写**：90% 那次提醒后一整轮，既没在 `PostToolUse` 捕获到写入本会话 `.handoff/checkpoints/<会话ID>.md`，磁盘上也没有新写入，就在下一轮消息前补提醒一次（只补一次）。
- **不重复唠叨**：状态按 `conversationId` 存在 Antigravity 分配的 `$PLUGIN_DATA/state/`（未设置时回落到 `~/.gemini/antigravity/state/jiaobang/`，留最近 50 个会话）；续接或分叉的长会话跳过已越过的 70% / 80% 档，90% 档照常提醒；斜杠命令和子代理自动跳过。
- 脚本只观测与提醒，不写交接、不开会话、不拦截任何操作；任何异常只记到 stderr，始终输出合法 JSON `{}` 并以退出码 `0` 放行。

## 安装

需要 Python 3.9 或更新，只用 Python 标准库：macOS 自带即可；Windows 从 [python.org](https://www.python.org/downloads/) 或 Microsoft Store 安装。

### 方式一：安装脚本（推荐，macOS / Linux / Windows 通用）

安装脚本会把插件复制到 `~/.gemini/config/plugins/jiaobang/`（支持 `ANTIGRAVITY_CONFIG_DIR` 覆盖），并把 `hooks.json` 里的命令写成当前机器已验证的 Python 路径（macOS / Linux 适配 `sh -c`，Windows 适配 `cmd /c` 规避 `python3` 占位符和空格路径问题），**不会改动全局 `hooks.json` 或 `config.json`**。

macOS / Linux，在终端里：

```bash
git clone https://github.com/srh051203-prog/jiaobang.git
python3 jiaobang/antigravity/install.py
```

Windows，在 PowerShell 或「命令提示符」里（提示找不到 `py` 就换成 `python`）：

```powershell
git clone https://github.com/srh051203-prog/jiaobang.git
py jiaobang\antigravity\install.py
```

再跑一次就是原地更新，并会保留你自己创建的 `config.json`。Antigravity 会自动发现并热加载插件，无需重启。

卸载（Windows 上把 `python3` 换成 `py` 或 `python`）：

```bash
python3 jiaobang/antigravity/install.py --uninstall
```

### 方式二：用 `agy` CLI 直接安装（macOS / Linux）

如果你的终端 PATH 里已有 `python3`，也可以直接用官方插件命令：

```bash
git clone https://github.com/srh051203-prog/jiaobang.git
agy plugin install ./jiaobang/antigravity
```

## 用法

- **自动**：插件启用后自动生效，到档位会提醒。
- **手动**：随时说「保存进度」（只存 checkpoint）、「交接」（正式交接并尝试开新会话）、「只保存交接」（不开新会话），或「读取 `<交接文件>` 继续」；也可以直接调用技能 `/jiaobang-handoff`。

## 自定义压缩线（可选）

Antigravity 目前不向 Hook 暴露真实的自动压缩阈值，默认按模型上下文窗口（如 Gemini 系列 1M、Claude 非 1M 系列 200K）的 90% 估算并在提醒里标明「估计」。

想提前提醒或覆盖模型窗口，可以在插件安装目录 `~/.gemini/config/plugins/jiaobang/config.json`（Windows 为 `%USERPROFILE%\.gemini\config\plugins\jiaobang\config.json`，或 `$PLUGIN_DATA/config.json`）里配置：

```json
{
  "autoCompactTokens": 500000,
  "models": {
    "gemini-4-neon-xhigh": { "window": 1000000, "autoCompactTokens": 500000 },
    "claude-opus": { "window": 200000, "autoCompactTokens": 160000 }
  }
}
```

也可以通过环境变量 `JIAOBANG_AUTO_COMPACT_TOKENS` 临时覆盖（即时生效）。`config.json` 每 20 次检查自动重读，改完不用重启。

## 与 Claude Code / Codex 版的差异与限制

- Antigravity 目前只提供 6 个生命周期 Hook，没有 `PreCompact` / `PostCompact` / `session.compact`，无法在压缩前往摘要器注入自定义 `KEEP` 清单（依赖 Antigravity 内置 `/compact` 的结构化摘要）。
- 自动开新会话通过 Antigravity 内置 `ConversationService/CreateConversation` 本地 HTTP API 尝试创建；若终端运行在禁止访问本地端口的沙箱中，会自动退回给出可复制的恢复开场白。
- **实测情况**：已在 macOS 的 **Antigravity App**（热加载与状态追踪）和 **Antigravity CLI 1.5.25**（10 轮完整端到端实测，覆盖 `PreInvocation` 注入、90% 提醒与补提醒、`PostToolUse` 捕获写入、`/compact <指令>` 原生 `CHECKPOINT` 压缩检测与回读刷新、以及「只保存交接」正式交付）验证通过；Windows 的 `cmd /c` 命令拼接、路径处理和安装脚本已通过单元测试验证，尚未在真机 Windows 电脑上跑完完整流程。

## 测试与校验

```bash
cd jiaobang/antigravity
python3 -m unittest discover -s tests -v
agy plugin validate --strict .
```
