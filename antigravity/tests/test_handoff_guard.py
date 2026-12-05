"""Run from antigravity/: python3 -m unittest discover -s tests -v"""
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hg = load_module("handoff_guard", PLUGIN_ROOT / "scripts" / "handoff_guard.py")
installer = load_module("install", PLUGIN_ROOT / "install.py")
SID = "ec33ebf9-0cba-4100-8142-c61503f6c587"


class World(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.state = root / "state"
        self.cwd = root / "project"
        self.cwd.mkdir()
        self.config = root / "config.json"
        self.transcript = root / "transcript.jsonl"
        self.addCleanup(self.tmp.cleanup)
        self.use(100_000)

    def set_config(self, payload):
        self.config.write_text(json.dumps(payload), encoding="utf-8")

    def line(self, value):
        self.set_config({"autoCompactTokens": value})

    def use(
        self,
        tokens,
        cache_read=0,
        output=0,
        model="gemini-4-neon-xhigh",
        turns=1,
        source="USER_EXPLICIT",
        after=(),
        before=(),
    ):
        """Write an Antigravity-style transcript.jsonl."""
        rows = []
        idx = 0
        for row in before:
            entry = dict(row)
            entry.setdefault("step_index", idx)
            rows.append(entry)
            idx += 1
        for t in range(turns):
            rows.append({
                "step_index": idx,
                "source": source,
                "type": "USER_INPUT",
                "status": "DONE",
                "content": "user turn %d" % t,
            })
            idx += 1
            if t == turns - 1 and tokens is not None:
                rows.append({
                    "step_index": idx,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "model": model,
                    "input_tokens": tokens,
                    "cache_read_tokens": cache_read,
                    "output_tokens": output,
                })
                idx += 1
        for row in after:
            entry = dict(row)
            entry.setdefault("step_index", idx)
            rows.append(entry)
            idx += 1
        self.transcript.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        return idx

    def fire(self, name="PreInvocation", **extra):
        event = {
            "hookEventName": name,
            "conversationId": SID,
            "transcriptPath": str(self.transcript),
            "cwd": str(self.cwd),
            "workspacePaths": [str(self.cwd)],
            "modelName": "gemini-4-neon-xhigh",
            "lastUserInput": "continue working",
            "invocationNum": 0,
            "initialNumSteps": 2,
        }
        event.update(extra)
        return hg.handle(event, str(self.state), config_paths=[self.config])

    def notes(self, name="PreInvocation", **extra):
        result = self.fire(name, **extra)
        if not result or "injectSteps" not in result:
            return []
        steps = result["injectSteps"]
        self.assertEqual(len(steps), 1)
        sys_msg = steps[0]["systemMessage"]
        # Regression guard: Antigravity's proto_utils panics on map<string, string> metadata.
        self.assertNotIn("metadata", sys_msg)
        msg = sys_msg["systemMessage"]
        return msg.split("\n\n")


class Tiers(World):
    def test_quiet_below_first_tier(self):
        self.line(500_000)
        self.use(200_000, cache_read=140_000)  # 340K < 350K
        self.assertEqual(self.notes(), [])

    def test_sums_input_and_cache_read_tokens_and_speaks_once(self):
        self.line(500_000)
        self.use(55_000, cache_read=300_000)  # 355K >= 350K
        first = self.notes()
        self.assertEqual(len(first), 1)
        self.assertIn("只做 checkpoint", first[0])
        self.assertIn("50.0 万", first[0])
        self.assertIn("回复里不要提这条提醒", first[0])
        self.assertIn(".handoff/checkpoints/%s.md" % SID, first[0])
        self.assertEqual(self.notes(invocationNum=1), [])
        self.use(55_000, cache_read=300_000, turns=2)
        self.assertEqual(self.notes(), [])

    def test_tool_followup_carries_via_tool_notice(self):
        self.line(500_000)
        self.use(200_000, cache_read=100_000, turns=1)
        self.assertEqual(self.notes(invocationNum=0), [])
        self.use(105_000, cache_read=300_000, turns=1)
        told = self.notes(invocationNum=1)
        self.assertEqual(len(told), 1)
        self.assertIn("是否需要交接", told[0])
        self.assertIn("不是工具输出", told[0])

    def test_jump_speaks_highest_tier_only(self):
        self.line(500_000)
        self.use(155_000, cache_read=300_000)  # 455K >= 450K
        told = self.notes()
        self.assertEqual(len(told), 1)
        self.assertIn("最后一个保存点", told[0])
        self.assertIn("距离自动压缩约 4.5 万", told[0])

    def test_past_the_line_says_so(self):
        self.line(500_000)
        self.use(210_000, cache_read=300_000)
        self.assertIn("已经超过自动压缩线", self.notes()[0])

    def test_carried_session_skips_early_tiers_but_still_hears_reevaluate(self):
        self.line(500_000)
        self.use(60_000, cache_read=300_000, turns=4)
        self.assertEqual(self.notes(), [])
        self.use(105_000, cache_read=300_000, turns=5)
        self.assertIn("是否需要交接", self.notes()[0])

    def test_carried_session_past_90_percent_still_hears_last_saving_point(self):
        self.line(500_000)
        self.use(155_000, cache_read=300_000, turns=4)
        self.assertIn("最后一个保存点", self.notes()[0])

    def test_added_tool_output_counts_but_image_base64_is_excluded(self):
        self.line(500_000)
        img = {"type": "GENERIC", "source": "MODEL", "content": "data:image/png;base64," + "A" * 400_000}
        self.use(330_000, turns=1, after=[img])
        self.assertEqual(self.notes(), [])
        text = {"type": "GENERIC", "source": "MODEL", "content": "x" * 120_000}
        self.use(330_000, turns=1, after=[img, text])
        told = self.notes(invocationNum=1)
        self.assertEqual(len(told), 1)
        self.assertIn("只做 checkpoint", told[0])
        self.assertIn("36.0 万", told[0])

    def test_slash_commands_and_subagents_are_ignored(self):
        self.line(500_000)
        self.use(455_000)
        self.assertEqual(self.fire("PreInvocation", lastUserInput="/compact"), {})
        self.assertEqual(self.fire("PreInvocation", lastUserInput="  /jiaobang-handoff"), {})
        self.assertEqual(self.fire("PreInvocation", agentId="sub-1"), {})
        self.assertEqual(self.fire("PreInvocation", parentConversationId="parent-1"), {})
        self.use(455_000, source="SUBAGENT_DELEGATED")
        self.assertEqual(self.fire("PreInvocation"), {})

    def test_bad_session_id_is_ignored(self):
        self.assertEqual(hg.handle({"hookEventName": "PreInvocation", "conversationId": "../escape"}, str(self.state)), {})


class ConfigAndModels(World):
    def test_default_estimate_for_gemini_and_claude(self):
        self.use(510_000, model="gemini-4-neon-xhigh")
        told = self.notes(modelName="gemini-4-neon-xhigh")
        self.assertIn("90.0 万（估计）", told[0])
        self.assertIn("只做 checkpoint", told[0])

        self.use(150_000, model="claude-sonnet-4")
        other = self.notes(conversationId="claude-sess-1", modelName="claude-sonnet-4")
        self.assertIn("18.0 万（估计）", other[0])
        self.assertIn("是否需要交接", other[0])

    def test_model_specific_config_overrides_top_level(self):
        self.set_config({
            "autoCompactTokens": 600_000,
            "models": {
                "gemini-4": {"autoCompactTokens": 400_000},
            },
        })
        self.use(330_000, model="gemini-4-neon-xhigh")
        told = self.notes()
        self.assertIn("自动压缩线约 40.0 万（已到", told[0])
        self.assertNotIn("估计", told[0])
        self.assertIn("是否需要交接", told[0])

    def test_env_override_takes_precedence_even_when_cached(self):
        self.line(800_000)
        self.use(360_000)
        self.assertEqual(self.notes(), [])
        with mock.patch.dict(os.environ, {"JIAOBANG_AUTO_COMPACT_TOKENS": "400000"}):
            told = self.notes(invocationNum=1)
        self.assertIn("40.0 万", told[0])
        self.assertIn("最后一个保存点", told[0])

    def test_config_is_reread_after_20_checks(self):
        self.line(900_000)
        self.use(330_000)
        for i in range(20):
            self.notes(invocationNum=i)
        self.line(400_000)
        told = self.notes(invocationNum=21)
        self.assertIn("40.0 万", told[0])


class Compactions(World):
    def test_explicit_checkpoint_step_counts_and_rearms_tiers(self):
        self.line(500_000)
        self.use(455_000, turns=1)
        self.notes()
        self.use(
            455_000,
            turns=1,
            after=[
                {"type": "CONVERSATION_CHECKPOINT", "source": "SYSTEM", "content": "summary"},
                {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "next"},
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-xhigh", "input_tokens": 40_000, "cache_read_tokens": 0},
            ],
        )
        told = self.notes()
        self.assertEqual(len(told), 1)
        self.assertIn("第 1 次压缩", told[0])
        self.assertIn("45.5 万", told[0])
        self.assertIn("先回读已有 checkpoint", told[0])
        self.assertEqual(self.notes(invocationNum=1), [])
        self.use(
            455_000,
            turns=1,
            after=[
                {"type": "CONVERSATION_CHECKPOINT", "source": "SYSTEM", "content": "summary"},
                {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "next"},
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-xhigh", "input_tokens": 355_000, "cache_read_tokens": 0},
            ],
        )
        self.assertIn("只做 checkpoint", self.notes(invocationNum=2)[0])

    def test_real_antigravity_checkpoint_step_uses_exact_pre_compact_tokens(self):
        self.line(500_000)
        self.use(340_000, turns=1)
        self.notes()
        self.use(
            340_000,
            turns=1,
            after=[
                {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "/compact continue"},
                {
                    "type": "CHECKPOINT",
                    "source": "SYSTEM",
                    "input_tokens": 37_240,
                    "cache_read_tokens": 342_680,
                    "output_tokens": 1200,
                    "content": "# Resuming from a compaction\n...",
                },
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-carbon-low", "input_tokens": 24_000, "cache_read_tokens": 0},
            ],
        )
        told = self.notes()
        self.assertEqual(len(told), 1)
        self.assertIn("第 1 次压缩（上下文压缩，压缩前约 38.0 万 token）", told[0])
        self.assertIn("先回读已有 checkpoint", told[0])

    def test_inferred_compaction_on_steep_drop_without_rewind(self):
        self.line(500_000)
        self.use(460_000, turns=1)
        self.notes()
        self.use(50_000, turns=2)
        told = self.notes()
        self.assertEqual(len(told), 1)
        self.assertIn("第 1 次压缩（检测到上下文压缩，压缩前约 46.0 万 token）", told[0])
        self.use(460_000, turns=3)
        self.notes()
        self.use(50_000, turns=4)
        second = self.notes()
        self.assertIn("第 2 次压缩", second[0])
        self.assertIn("摘要叠在摘要上", second[0])

    def test_rewind_with_fewer_turns_is_not_counted_as_compaction(self):
        self.line(500_000)
        self.use(460_000, turns=3)
        self.notes()
        self.use(40_000, turns=1)
        self.assertEqual(self.notes(), [])


class CheckpointWatch(World):
    def test_no_checkpoint_after_90_percent_nudges_once(self):
        self.line(500_000)
        self.use(455_000, turns=1)
        self.notes()
        self.use(460_000, turns=2)
        nudge = self.notes()
        self.assertEqual(len(nudge), 1)
        self.assertIn("还没看到写入本会话 .handoff/checkpoints/%s.md" % SID, nudge[0])
        self.assertIn("只提醒一次", nudge[0])
        self.use(465_000, turns=3)
        self.assertEqual(self.notes(), [])

    def test_post_tool_use_write_file_clears_awaiting_even_outside_cwd(self):
        self.line(500_000)
        self.use(455_000, turns=1)
        self.notes()
        res = self.fire(
            "PostToolUse",
            toolCall={
                "id": "t1",
                "name": "write_file",
                "args": {"Path": "/some/other/dir/.handoff/checkpoints/%s.md" % SID},
            },
            error="",
        )
        self.assertEqual(res, {})
        self.use(460_000, turns=2)
        self.assertEqual(self.notes(), [])

    def test_post_tool_use_windows_paths_and_powershell_writes_clear_awaiting(self):
        self.line(500_000)
        self.use(455_000, turns=1)
        self.notes()
        self.fire(
            "PostToolUse",
            toolCall={
                "id": "w1",
                "name": "write_file",
                "args": {"Path": r"C:\Users\Ann\proj\.handoff\checkpoints\%s.md" % SID},
            },
            error="",
        )
        self.use(460_000, turns=2)
        self.assertEqual(self.notes(), [])

        # Also verify PowerShell Set-Content clears awaiting
        self.assertTrue(
            hg.is_checkpoint_write(
                {
                    "name": "run_command",
                    "args": {"CommandLine": r'Set-Content -Path .\.handoff\checkpoints\%s.md -Value "# cp"' % SID},
                },
                SID,
            )
        )

    def test_post_tool_use_failed_or_wrong_session_does_not_clear_awaiting(self):
        self.line(500_000)
        self.use(455_000, turns=1)
        self.notes()
        self.fire(
            "PostToolUse",
            toolCall={"id": "t1", "name": "write_file", "args": {"Path": "/x/.handoff/checkpoints/%s.md" % SID}},
            error="permission denied",
        )
        self.fire(
            "PostToolUse",
            toolCall={"id": "t2", "name": "write_file", "args": {"Path": "/x/.handoff/checkpoints/other-id.md"}},
            error="",
        )
        self.use(460_000, turns=2)
        self.assertIn("只提醒一次", self.notes()[0])

    def test_post_tool_use_run_command_redirect_clears_awaiting(self):
        self.line(500_000)
        self.use(455_000, turns=1)
        self.notes()
        self.fire(
            "PostToolUse",
            toolCall={
                "id": "t3",
                "name": "run_command",
                "args": {"CommandLine": "cat <<'EOF' > .handoff/checkpoints/%s.md\n# cp\nEOF" % SID},
            },
            error="",
        )
        self.use(460_000, turns=2)
        self.assertEqual(self.notes(), [])

    def test_disk_mtime_fallback_clears_awaiting(self):
        self.line(500_000)
        self.use(455_000, turns=1)
        self.notes()
        folder = self.cwd / ".handoff" / "checkpoints"
        folder.mkdir(parents=True)
        (folder / ("%s.md" % SID)).write_text("# cp", encoding="utf-8")
        self.use(460_000, turns=2)
        self.assertEqual(self.notes(), [])

    def test_old_checkpoint_on_disk_does_not_clear_awaiting(self):
        folder = self.cwd / ".handoff" / "checkpoints"
        folder.mkdir(parents=True)
        cp = folder / ("%s.md" % SID)
        cp.write_text("# old", encoding="utf-8")
        os.utime(cp, (time.time() - 3600, time.time() - 3600))
        self.line(500_000)
        self.use(455_000, turns=1)
        self.notes()
        self.use(460_000, turns=2)
        self.assertIn("只提醒一次", self.notes()[0])


class MainAndState(unittest.TestCase):
    def test_cli_outputs_valid_ascii_json_and_zero_on_errors(self):
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", str(PLUGIN_ROOT / "scripts" / "handoff_guard.py")],
            input=b"not valid json",
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout.decode("utf-8")), {})

    def test_output_is_ascii_json(self):
        out = io.StringIO()
        payload = {"injectSteps": [{"systemMessage": {"systemMessage": "提醒内容"}}]}
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(hg, "handle", return_value=payload), \
                mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"{}"))), \
                mock.patch.object(sys, "stdout", out):
            self.assertEqual(hg.main(["--state-dir", tmp]), 0)
        raw = out.getvalue()
        self.assertTrue(raw.isascii())
        self.assertEqual(json.loads(raw), payload)

    def test_old_sessions_are_pruned_to_keep_sessions(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for number in range(hg.KEEP_SESSIONS + 3):
                path = folder / ("s%d.json" % number)
                path.write_text("{}", encoding="utf-8")
                os.utime(path, (number, number))
            with hg.State(folder, "s-new"):
                pass
            self.assertEqual(len(list(folder.glob("*.json"))), hg.KEEP_SESSIONS)
            self.assertFalse((folder / "s0.json").exists())
            self.assertTrue((folder / "s-new.json").exists())
            self.assertEqual(list(folder.glob(".*.tmp")), [])


class Installer(unittest.TestCase):
    def test_hook_command_on_unix_and_windows_cmd(self):
        # Unix (sh -c)
        self.assertEqual(
            installer.hook_command("/opt/homebrew/bin/python3", windows=False),
            '"/opt/homebrew/bin/python3" -X utf8 ./scripts/handoff_guard.py',
        )
        # Windows plain path (no spaces)
        plain = r"C:\Users\ann\AppData\Local\Programs\Python\Python312\python.exe"
        self.assertEqual(
            installer.hook_command(plain, windows=True),
            r"C:\Users\ann\AppData\Local\Programs\Python\Python312\python.exe -X utf8 scripts/handoff_guard.py",
        )
        # Windows spaced path -> 8.3 short path preferred
        spaced = r"C:\Program Files\Python312\python.exe"
        with mock.patch.object(installer, "short_path", return_value=r"C:\PROGRA~1\PYTHON~1\python.exe"):
            self.assertEqual(
                installer.hook_command(spaced, windows=True),
                r"C:\PROGRA~1\PYTHON~1\python.exe -X utf8 scripts/handoff_guard.py",
            )
        # Windows spaced path without 8.3 -> quotes only exe, trailing arg unquoted so cmd /c won't strip quotes
        with mock.patch.object(installer, "short_path", side_effect=lambda p: p):
            cmd = installer.hook_command(spaced, windows=True)
            self.assertEqual(cmd, r'"C:\Program Files\Python312\python.exe" -X utf8 scripts/handoff_guard.py')
            self.assertFalse(cmd.endswith('"'))
        # Windows path with cmd metacharacters -> fallback to py or python
        weird = r"C:\Users\a&b\python.exe"
        with mock.patch.object(installer, "short_path", side_effect=lambda p: p), \
                mock.patch.object(installer.shutil, "which", side_effect=lambda n: n == "py" and r"C:\Windows\py.exe"):
            self.assertEqual(installer.hook_command(weird, windows=True), "py -X utf8 scripts/handoff_guard.py")
        with mock.patch.object(installer, "short_path", side_effect=lambda p: p), \
                mock.patch.object(installer.shutil, "which", return_value=None):
            self.assertEqual(installer.hook_command(weird, windows=True), "python -X utf8 scripts/handoff_guard.py")

    def test_install_updates_idempotently_preserves_user_config_and_uninstalls_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"ANTIGRAVITY_CONFIG_DIR": tmp}), \
                mock.patch.object(sys, "stdout", io.StringIO()):
            plugin_dir = Path(tmp) / "plugins" / "jiaobang"
            self.assertEqual(installer.main([]), 0)
            self.assertTrue((plugin_dir / "plugin.json").is_file())
            self.assertTrue((plugin_dir / "hooks.json").is_file())
            self.assertTrue((plugin_dir / "scripts" / "handoff_guard.py").is_file())
            self.assertTrue((plugin_dir / "skills" / "jiaobang-handoff" / "SKILL.md").is_file())

            # User writes custom config.json -> reinstall preserves it
            user_cfg = plugin_dir / "config.json"
            user_cfg.write_text('{"autoCompactTokens": 500000}\n', encoding="utf-8")
            self.assertEqual(installer.main([]), 0)
            self.assertEqual(user_cfg.read_text(encoding="utf-8"), '{"autoCompactTokens": 500000}\n')

            # Uninstall removes managed files but preserves user's config.json
            self.assertEqual(installer.main(["--uninstall"]), 0)
            self.assertFalse((plugin_dir / "plugin.json").exists())
            self.assertFalse((plugin_dir / "hooks.json").exists())
            self.assertFalse((plugin_dir / "scripts").exists())
            self.assertTrue(user_cfg.is_file())

            # Without user files, uninstall removes the directory cleanly
            user_cfg.unlink()
            self.assertEqual(installer.main([]), 0)
            self.assertEqual(installer.main(["--uninstall"]), 0)
            self.assertFalse(plugin_dir.exists())


if __name__ == "__main__":
    unittest.main()
