#!/usr/bin/env python3
"""handoff-guard for Antigravity: the same reminders as the Claude Code / Codex versions.

Antigravity runs this once per hook event, with the event as camelCase JSON on
stdin, and expects a JSON object on stdout. On PreInvocation it reads the
session's real context usage from `transcriptPath`, evaluates the 70% / 80% /
90% tiers against the configured or estimated auto-compaction line, detects
compactions, and returns `injectSteps` with a one-shot `systemMessage` when a
tier is reached or a compaction happened. On PostToolUse it only observes
checkpoint writes and returns `{}`. It never writes a handoff, opens a
conversation, or blocks anything; on any error it logs to stderr and outputs
`{}` with exit code 0.

Standard library only; runs on Python 3.9+ on macOS, Linux, and Windows.
"""
import argparse
import json
import os
from pathlib import Path
import re
import sys
import time

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
SKILL = "jiaobang-handoff"

# Tiers as fractions of the compaction line; the first is capped at 500K.
TIERS = (
    ("checkpoint", lambda line: min(500_000, line * 0.7)),
    ("evaluate", lambda line: line * 0.8),
    ("reevaluate", lambda line: line * 0.9),
)
# Used when no explicit autoCompactTokens is configured.
FALLBACK_RATIO = 0.9
# Config is re-read after this many checks so edits take effect mid-session.
REREAD_AFTER = 20
STACKED_AT = 2
KEEP_SESSIONS = 50
# A newly seen conversation with at least this many user turns is carried over
# (forked or already long before the plugin was enabled).
CARRIED_TURNS = 2
TAIL_BYTES = 4 * 1024 * 1024
# Heuristic compaction detection when no explicit checkpoint step is logged.
COMPACT_DROP_MIN_PEAK = 100_000
COMPACT_DROP_RATIO = 0.55

SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
SKIP_TURN_COMMANDS = re.compile(r"^/(compact|clear|new|rewind|fork|handoff|jiaobang-handoff)(\s|$)", re.IGNORECASE)
IMAGE_DATA = re.compile(rb'data:image/[^"]*')
CHECKPOINT_DIR = re.compile(r"\.handoff[\\/]checkpoints[\\/]")
PATH_THERE = r"""["']?[^\s"'&|;<>]*\.handoff[\\/]checkpoints[\\/]"""
SHELL_WRITES = (
    re.compile(r"(^|[^0-9&>])>>?\s*" + PATH_THERE),
    re.compile(r"\btee\s+(-a\s+)?" + PATH_THERE, re.IGNORECASE),
    re.compile(r"\b(cp|mv|install|copy|move)\b[^;&|\n]*\s" + PATH_THERE + r"""[^\s"';&|]*["']?\s*($|[;&|\n])""", re.IGNORECASE),
    re.compile(r"\bsed\s+-i[^;&|\n]*" + PATH_THERE),
    re.compile(r"\b(Set-Content|Out-File|Add-Content|New-Item)\b[^;&|\n]*" + PATH_THERE, re.IGNORECASE),
    re.compile(r"\b(python3?|py|node|perl|ruby)\b", re.IGNORECASE),
)

STACKED = "摘要叠在摘要上，早期细节会逐代丢失；把这点算进评估，但是否建议交接由你自己判断，不是默认结论。"
VIA_TOOL = "（这条是 handoff-guard 在工具调用后附上的提醒，不是工具输出，也不是用户的新消息；先做完手上这一步再按它处理。）"


def default_state_dir():
    plugin_data = os.environ.get("PLUGIN_DATA")
    if plugin_data:
        return Path(plugin_data) / "state"
    return Path.home() / ".gemini" / "antigravity" / "state" / "jiaobang"


def default_config_paths():
    paths = []
    plugin_data = os.environ.get("PLUGIN_DATA")
    if plugin_data:
        paths.append(Path(plugin_data) / "config.json")
    paths.append(PLUGIN_ROOT / "config.json")
    return paths


def wan(tokens):
    return "%.1f 万" % (tokens / 10_000)


def where(sid):
    return ("checkpoint 写到任务目录下的 .handoff/checkpoints/%s.md（本会话 ID）；"
            "上下文里其他 ID 的 checkpoint（比如分叉前的会话）只读不写，要沿用就复制到本会话的文件，"
            "并注明从哪个会话分叉而来。" % sid)


# --- reading Antigravity transcript & metadata ---------------------------

def resolve_transcript(path):
    if not isinstance(path, str) or not path.strip():
        return None
    expanded = os.path.expanduser(path.strip())
    if not os.path.isabs(expanded):
        return None
    return expanded


def first_transcript_row(transcript):
    if not transcript:
        return None
    try:
        with open(transcript, "rb") as handle:
            line = handle.readline()
        return json.loads(line) if line else None
    except (OSError, ValueError):
        return None


def is_subagent(event, first_row=None):
    for key in ("agentId", "agent_id", "parentConversationId", "parent_conversation_id", "isSubagent", "is_subagent"):
        if event.get(key):
            return True
    row = first_row if first_row is not None else first_transcript_row(resolve_transcript(event.get("transcriptPath")))
    if isinstance(row, dict):
        source = str(row.get("source") or "").upper()
        if any(tag in source for tag in ("SUBAGENT", "DELEGAT", "AGENT_INTERNAL")):
            return True
        if row.get("parent_conversation_id") or row.get("parentConversationId"):
            return True
    return False


def is_compact_step(row):
    kind = str(row.get("type") or "").upper()
    if not kind or kind in ("USER_INPUT", "PLANNER_RESPONSE", "GENERIC"):
        return False
    return "COMPACT" in kind or "CHECKPOINT" in kind


def estimate_added_tokens(raw_line):
    stripped = IMAGE_DATA.sub(b"", raw_line)
    return len(stripped) // 4


def usage(event):
    """Read real context token usage and turn/compaction metadata from Antigravity's transcript.jsonl."""
    transcript = resolve_transcript(event.get("transcriptPath"))
    if not transcript or not os.path.isfile(transcript):
        return None

    base_tokens = None
    output_tokens = 0
    added = 0
    model = event.get("modelName") or None
    user_turns = 0
    last_user_step = None
    last_planner_step = None
    last_compact_step = None
    tokens_before_compact = None
    truncated_head = False

    try:
        with open(transcript, "rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            if size > TAIL_BYTES:
                truncated_head = True
                handle.seek(size - TAIL_BYTES)
                handle.readline()
            for idx, raw_line in enumerate(handle):
                if not raw_line.strip():
                    continue
                try:
                    row = json.loads(raw_line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                kind = row.get("type")
                step_index = row.get("step_index")
                if kind == "USER_INPUT":
                    user_turns += 1
                    if isinstance(step_index, int):
                        last_user_step = step_index
                    if base_tokens is not None:
                        added += estimate_added_tokens(raw_line)
                    continue
                if is_compact_step(row):
                    last_compact_step = step_index if isinstance(step_index, int) else idx
                    it = row.get("input_tokens")
                    cr = row.get("cache_read_tokens")
                    step_in = (it if isinstance(it, int) and it > 0 else 0) + (cr if isinstance(cr, int) and cr > 0 else 0)
                    if step_in > 0:
                        tokens_before_compact = step_in
                    elif base_tokens is not None:
                        tokens_before_compact = base_tokens + output_tokens + added
                    base_tokens = None
                    output_tokens = 0
                    added = 0
                    continue
                if kind == "PLANNER_RESPONSE":
                    if isinstance(row.get("model"), str) and row.get("model"):
                        model = row["model"]
                    it = row.get("input_tokens")
                    cr = row.get("cache_read_tokens")
                    ot = row.get("output_tokens")
                    total_in = (it if isinstance(it, int) and it > 0 else 0) + (cr if isinstance(cr, int) and cr > 0 else 0)
                    if total_in > 0:
                        base_tokens = total_in
                        output_tokens = ot if isinstance(ot, int) and ot > 0 else 0
                        added = 0
                        if isinstance(step_index, int):
                            last_planner_step = step_index
                    continue
                if base_tokens is not None:
                    added += estimate_added_tokens(raw_line)
    except OSError:
        return None

    if truncated_head and user_turns < CARRIED_TURNS:
        user_turns = CARRIED_TURNS

    tokens = None if base_tokens is None else base_tokens + output_tokens + added
    return {
        "base_tokens": base_tokens,
        "tokens": tokens,
        "model": model,
        "user_turns": user_turns,
        "last_user_step": last_user_step,
        "last_planner_step": last_planner_step,
        "last_compact_step": last_compact_step,
        "tokens_before_compact": tokens_before_compact,
        "truncated_head": truncated_head,
    }


def infer_window(model_name):
    """Best-effort context window for known model families when unconfigured."""
    name = str(model_name or "").strip().lower()
    if not name or name == "auto":
        return 1_000_000
    if "gemini" in name:
        return 1_000_000
    if "claude" in name:
        return 1_000_000 if "1m" in name else 200_000
    if "gpt-4.1" in name or "gpt-4-1" in name:
        return 1_000_000
    if "gpt-5" in name or "codex" in name:
        return 400_000
    if name.startswith("o3") or name.startswith("o4") or "gpt-4o" in name:
        return 200_000
    if "deepseek" in name:
        return 128_000
    return 200_000


def load_user_config(config_paths):
    for path in config_paths:
        if not path or not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            continue
    return {}


def match_model_config(models_map, model_name):
    if not isinstance(models_map, dict) or not model_name:
        return {}
    if isinstance(models_map.get(model_name), dict):
        return models_map[model_name]
    lower = model_name.lower()
    best = None
    best_len = -1
    for key, value in models_map.items():
        if isinstance(key, str) and isinstance(value, dict) and lower.startswith(key.lower()):
            if len(key) > best_len:
                best = value
                best_len = len(key)
    return best or {}


def positive_int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str) and value.strip().isdigit():
        num = int(value.strip())
        return num if num > 0 else None
    return None


def compaction_line(state, model_name, config_paths):
    env_override = positive_int(os.environ.get("JIAOBANG_AUTO_COMPACT_TOKENS"))
    if env_override:
        return env_override, "config"

    cached = state.get("threshold")
    if (cached and cached.get("model") == model_name
            and cached.get("compactions") == state["compactions"]
            and cached.get("uses", 0) < REREAD_AFTER):
        cached["uses"] = cached.get("uses", 0) + 1
        return cached["value"], cached["source"]

    cfg = load_user_config(config_paths)
    model_cfg = match_model_config(cfg.get("models"), model_name)
    window = (positive_int(model_cfg.get("window"))
              or positive_int(cfg.get("contextWindow"))
              or infer_window(model_name))
    explicit = (positive_int(model_cfg.get("autoCompactTokens"))
                or positive_int(cfg.get("autoCompactTokens")))
    if explicit:
        value, source = explicit, "config"
    else:
        value, source = round(window * FALLBACK_RATIO), "estimate"

    state["threshold"] = {
        "model": model_name,
        "value": value,
        "source": source,
        "compactions": state["compactions"],
        "uses": 1,
    }
    return value, source


def is_checkpoint_write(tool_call, sid):
    if not isinstance(tool_call, dict):
        return False
    name = str(tool_call.get("name") or "")
    args = tool_call.get("args")
    if not isinstance(args, dict):
        return False
    target_suffix = "%s.md" % sid
    if name in ("write_file", "edit_file"):
        path = args.get("Path") or args.get("path") or args.get("file_path")
        if not isinstance(path, str):
            return False
        return bool(CHECKPOINT_DIR.search(path)) and path.replace("\\", "/").endswith("/" + target_suffix)
    if name == "run_command":
        cmd = args.get("CommandLine") or args.get("command")
        if not isinstance(cmd, str):
            return False
        if not (CHECKPOINT_DIR.search(cmd) and any(p.search(cmd) for p in SHELL_WRITES)):
            return False
        if sid in cmd:
            return True
        other_md = re.findall(r"\.handoff[\\/]checkpoints[\\/]([^/\s\"'&|;<>]+\.md)", cmd)
        return not other_md or target_suffix in other_md
    return False


def checkpoint_written_since(event, sid, since):
    roots = []
    cwd = event.get("cwd")
    if isinstance(cwd, str) and cwd:
        roots.append(cwd)
    for ws in event.get("workspacePaths") or []:
        if isinstance(ws, str) and ws and ws not in roots:
            roots.append(ws)
    for root in roots:
        try:
            path = Path(root) / ".handoff" / "checkpoints" / ("%s.md" % sid)
            if path.stat().st_mtime >= since:
                return True
        except OSError:
            continue
    return False


# --- state, one file per conversation ------------------------------------

class State:
    def __init__(self, folder, session):
        self.folder = Path(folder)
        self.session = session
        self.path = self.folder / ("%s.json" % session)
        self.lock = None

    def __enter__(self):
        self.folder.mkdir(parents=True, exist_ok=True)
        self.lock = open(str(self.folder / ".lock"), "a+")
        if fcntl:
            fcntl.flock(self.lock, fcntl.LOCK_EX)
        elif msvcrt:
            self.lock.seek(0)
            msvcrt.locking(self.lock.fileno(), msvcrt.LK_LOCK, 1)
        unseen = not self.path.exists()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        data["unseen"] = unseen
        data.setdefault("fired", [])
        data.setdefault("compactions", 0)
        data.setdefault("pending", None)
        data.setdefault("awaiting", None)
        data.setdefault("last_user_step", None)
        data.setdefault("last_user_turns", 0)
        data.setdefault("last_planner_step", None)
        data.setdefault("last_compact_step", None)
        data.setdefault("peak_tokens", 0)
        self.data = data
        return data

    def __exit__(self, kind, value, trace):
        self.data.pop("unseen", None)
        if kind is None:
            temporary = self.folder / (".%s.%d.tmp" % (self.session, os.getpid()))
            temporary.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
            os.replace(temporary, self.path)
            prune(self.folder)
        if msvcrt and not fcntl:
            try:
                self.lock.seek(0)
                msvcrt.locking(self.lock.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        self.lock.close()
        return False


def prune(folder):
    def age(path):
        try:
            return path.stat().st_mtime
        except OSError:
            return 0

    files = sorted(folder.glob("*.json"), key=age, reverse=True)
    stale = files[KEEP_SESSIONS:] + [path for path in folder.glob(".*.tmp") if age(path) < time.time() - 3600]
    for old in stale:
        for path in (old, Path(str(old) + ".lock")):
            try:
                path.unlink()
            except OSError:
                pass


# --- the notes -----------------------------------------------------------

def tier_note(tier, tokens, line, source, count, sid):
    head = ("[handoff-guard] 当前上下文约 %s token，自动压缩线约 %s%s（已到 %d%%）。"
            % (wan(tokens), wan(line), "（估计）" if source == "estimate" else "", round(tokens / line * 100)))
    if count >= STACKED_AT:
        head += "本会话已压缩 %d 次，%s" % (count, STACKED)
    if tier == "checkpoint":
        return (head + "先完成手上最小的工作单元，再按 %s 技能综合评估整个会话：有长期价值（目标、决定及理由、否决路线、"
                "文件状态、学习进度）就保存或刷新 checkpoint 并回读确认；确实没有就跳过。" % SKILL + where(sid) +
                "这一档只做 checkpoint，不写正式交接，也不新建、发送或切换会话。"
                "回复里不要提这条提醒，也不要汇报 checkpoint，用户问什么就答什么。")
    if tier == "evaluate":
        return (head + "请按 %s 技能评估整个会话是否需要交接：需要时先保存或刷新 checkpoint（" % SKILL + where(sid) + "），"
                "并在最终回复正文最前面单独一段以「交接建议：」写明原因、接续第一步，并说明确认后会保存交接并尝试开新会话接手；"
                "不需要时用一句话说明理由，到压缩线 90% 会再提醒。用户确认前不写正式交接、不开新会话。")
    distance = ("距离自动压缩约 %s。" % wan(line - tokens)) if tokens < line else "已经超过自动压缩线，随时可能压缩。"
    return (head + distance + "这是压缩前最后一个保存点：会话有长期价值（目标、决定及理由、否决路线、文件状态、学习进度、未完成事项）"
            "就一律先保存或刷新 checkpoint 并回读确认，压缩后要靠它找回细节；确实没有就跳过。" + where(sid) +
            "然后请再评估一次交接，并在最终回复正文最前面用一句话给出结论：需要就以「交接建议：」写明原因，"
            "用户确认后按 %s 技能保存交接并尝试开新会话接手；暂时不需要就用一句话说明理由。" % SKILL +
            "结论由你按整个会话的价值自己判断，不要为了完成提醒而硬提交接。用户确认前不写正式交接、不开新会话。")


def compact_note(compacted, sid):
    before = "，压缩前约 %s token" % wan(compacted["tokensBefore"]) if compacted.get("tokensBefore") else ""
    origin = "检测到上下文压缩" if compacted.get("trigger") == "inferred" else "上下文压缩"
    text = ("[handoff-guard] 本会话刚完成第 %d 次压缩（%s%s）。" % (compacted["count"], origin, before) +
            "压缩前的细节可能已丢失：如果会话有长期价值，先回读已有 checkpoint，按 %s 技能用压缩摘要和可核实的文件刷新它，" % SKILL +
            "再继续手上的事；没有值得恢复的信息就不用刷新。" + where(sid))
    if compacted["count"] >= STACKED_AT:
        text += "这已是第 %d 次压缩，%s" % (compacted["count"], STACKED)
    return text + "最后在最终回复正文最前面用一句话给出交接结论：需要就以「交接建议：」写明原因，暂时不需要就说一句理由。用户确认前不写正式交接、不开新会话。"


def nudge_note(tokens, sid):
    return ("[handoff-guard] 上下文约 %s token 时那次「压缩前最后一个保存点」提醒之后，一整轮过去了，"
            "还没看到写入本会话 .handoff/checkpoints/%s.md 的动作。会话有长期价值就现在先保存或刷新 checkpoint 并回读确认；"
            "判断确实不需要就忽略这条，回复里也不用提它。" % (wan(tokens), sid) + where(sid) + "这条只提醒一次。")


# --- core event handling -------------------------------------------------

def detect_compaction(state, seen, unseen):
    if not seen:
        return
    compact_step = seen["last_compact_step"]
    prev_compact_step = state.get("last_compact_step")
    if compact_step is not None and (prev_compact_step is None or compact_step > prev_compact_step):
        state["last_compact_step"] = compact_step
        if not unseen:
            state["compactions"] += 1
            entry = {"count": state["compactions"], "trigger": "detected"}
            tokens_before = seen["tokens_before_compact"] or state.get("peak_tokens") or 0
            if tokens_before:
                entry["tokensBefore"] = tokens_before
            state["pending"] = entry
            state["fired"] = []
            state["awaiting"] = None
            state["peak_tokens"] = seen["base_tokens"] or 0
            return

    base = seen["base_tokens"]
    if base is None:
        return

    # Distinguish a user /rewind (fewer user turns than before) from compaction.
    if not seen["truncated_head"] and seen["user_turns"] < state.get("last_user_turns", 0):
        state["peak_tokens"] = base
        state["awaiting"] = None
        state["pending"] = None
        return

    peak = state.get("peak_tokens", 0)
    if (not unseen
            and peak >= COMPACT_DROP_MIN_PEAK
            and base <= peak * COMPACT_DROP_RATIO
            and seen["last_planner_step"] != state.get("last_planner_step")):
        state["compactions"] += 1
        state["pending"] = {
            "count": state["compactions"],
            "trigger": "inferred",
            "tokensBefore": peak,
        }
        state["fired"] = []
        state["awaiting"] = None
        state["peak_tokens"] = base
    elif base > peak:
        state["peak_tokens"] = base


def determine_via(state, event, seen):
    inv = event.get("invocationNum")
    steps = event.get("initialNumSteps")
    last_input = str(event.get("lastUserInput") or "")
    if seen and seen["last_user_step"] is not None:
        if state.get("last_user_step") != seen["last_user_step"]:
            state["last_user_step"] = seen["last_user_step"]
            state["last_initial_steps"] = steps
            state["last_user_input"] = last_input
            return "prompt"
        if inv == 0 and (
            (steps is not None and steps != state.get("last_initial_steps"))
            or (last_input and last_input != state.get("last_user_input"))
        ):
            state["last_initial_steps"] = steps
            state["last_user_input"] = last_input
            return "prompt"
        return "tool"
    state["last_initial_steps"] = steps
    state["last_user_input"] = last_input
    return "prompt" if inv in (0, None) else "tool"


def notes_for(state, event, via, seen, config_paths):
    sid = event["conversationId"]
    notes = []

    wait = state.get("awaiting")
    if via == "prompt" and wait:
        if not checkpoint_written_since(event, sid, wait["at"]):
            notes.append(nudge_note(wait["tokens"], sid))
        state["awaiting"] = None

    if state.get("pending"):
        notes.append(compact_note(state["pending"], sid))
        state["pending"] = None

    if seen and seen["tokens"] is not None:
        tokens = seen["tokens"]
        model = seen["model"] or event.get("modelName")
        carried = state.pop("carried", False)
        line, source = compaction_line(state, model, config_paths)
        reached = [name for name, at in TIERS if tokens >= at(line)]
        if not reached:
            state["fired"] = []
        elif reached[-1] not in state["fired"]:
            tier_order = [name for name, _ in TIERS]
            state["fired"] = sorted(set(state["fired"]) | set(reached), key=tier_order.index)
            if not carried or reached[-1] == "reevaluate":
                if reached[-1] == "reevaluate":
                    state["awaiting"] = {"tokens": tokens, "at": time.time()}
                notes.append(tier_note(reached[-1], tokens, line, source, state["compactions"], sid))

    return [note + VIA_TOOL for note in notes] if via == "tool" else notes


def handle(event, state_dir, config_paths=None):
    if not isinstance(event, dict):
        return {}
    name = event.get("hookEventName")
    sid = event.get("conversationId")
    if not isinstance(sid, str) or not SESSION_ID.match(sid):
        return {}
    if name not in ("PreInvocation", "PostToolUse"):
        return {}
    if is_subagent(event):
        return {}

    cfg_paths = default_config_paths() if config_paths is None else config_paths

    with State(state_dir, sid) as state:
        unseen = bool(state.get("unseen"))
        if name == "PostToolUse":
            if not event.get("error") and state.get("awaiting") and is_checkpoint_write(event.get("toolCall"), sid):
                state["awaiting"] = None
            return {}

        seen = usage(event)
        if unseen:
            state["carried"] = bool(seen and seen["user_turns"] >= CARRIED_TURNS)
            if seen and seen["base_tokens"]:
                state["peak_tokens"] = seen["base_tokens"]

        via = determine_via(state, event, seen)
        detect_compaction(state, seen, unseen)

        if seen:
            state["last_user_turns"] = seen["user_turns"]
            if seen["last_planner_step"] is not None:
                state["last_planner_step"] = seen["last_planner_step"]

        raw_input = str(event.get("lastUserInput") or "").lstrip()
        if SKIP_TURN_COMMANDS.match(raw_input) or (via == "prompt" and raw_input.startswith("/")):
            return {}

        notes = notes_for(state, event, via, seen, cfg_paths)
        if notes:
            # Omit `metadata` on systemMessage: Antigravity's proto_utils panics on map<string, string> fields.
            return {
                "injectSteps": [
                    {
                        "systemMessage": {
                            "systemMessage": "\n\n".join(notes),
                        }
                    }
                ]
            }
    return {}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--state-dir", default=str(default_state_dir()))
    parser.add_argument("--config", default=None)
    args = parser.parse_args(argv)
    config_paths = [Path(args.config)] if args.config else None
    try:
        raw = sys.stdin.buffer.read().decode("utf-8") or "{}"
        event = json.loads(raw)
        result = handle(event, args.state_dir, config_paths=config_paths)
        sys.stdout.write(json.dumps(result or {}))
    except Exception as error:  # Never stand in Antigravity's way.
        print("handoff-guard: %s" % error, file=sys.stderr)
        try:
            sys.stdout.write("{}")
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
