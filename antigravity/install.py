#!/usr/bin/env python3
"""Install (or remove) the Antigravity jiaobang plugin on macOS, Linux, and Windows.

Copies the plugin bundle into ~/.gemini/config/plugins/jiaobang/ (or
$ANTIGRAVITY_CONFIG_DIR/plugins/jiaobang/) and configures hooks.json with the
verified Python interpreter command for this OS (sh -c on macOS/Linux, cmd /c
on Windows). Re-running updates the plugin in place while preserving any user
config.json.

    python3 install.py            # macOS / Linux install or update
    python3 install.py --uninstall
    py install.py                 # Windows install or update
    py install.py --uninstall
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys

HERE = Path(__file__).resolve().parent

# Bundled files installed and owned by this script (relative to plugin root).
MANAGED_FILES = (
    "plugin.json",
    "README.md",
    "assets/logo.svg",
    "scripts/handoff_guard.py",
    "skills/jiaobang-handoff/SKILL.md",
    "tests/test_handoff_guard.py",
)

# Bare path safe for cmd /c and PowerShell without quoting.
BARE = re.compile(r"^[\w.:\\/~-]+$")
# Path safe inside double quotes for cmd /c (no %, ", &, |, <, >, ^, !).
CMD_QUOTABLE = re.compile(r'^[^%"&|<>^!]+$')


def default_config_dir():
    env = os.environ.get("ANTIGRAVITY_CONFIG_DIR")
    if env:
        return Path(os.path.expanduser(env))
    return Path.home() / ".gemini" / "config"


def short_path(path):
    """Return the Windows 8.3 short path (no spaces), or the original path."""
    try:
        import ctypes
        get = ctypes.windll.kernel32.GetShortPathNameW
        size = get(path, None, 0)
        buffer = ctypes.create_unicode_buffer(size)
        return buffer.value if size and get(path, buffer, size) else path
    except (AttributeError, ImportError, OSError):
        return path


def hook_command(python=sys.executable, windows=os.name == "nt"):
    """Build the hook command run from the plugin root directory.

    Antigravity runs hook commands via `sh -c` on Unix and `cmd /c` on Windows,
    with CWD set to the plugin root. On Windows, keeping the trailing script
    path unquoted (`scripts/handoff_guard.py`, which has no spaces) avoids
    `cmd /c`'s outer-quote stripping quirk when the interpreter path is quoted.
    """
    python = str(python or "")
    if not windows:
        if not python:
            return "python3 -X utf8 ./scripts/handoff_guard.py"
        return '"%s" -X utf8 ./scripts/handoff_guard.py' % python

    script = "scripts/handoff_guard.py"
    if BARE.match(python):
        return "%s -X utf8 %s" % (python, script)
    compact = short_path(python)
    if BARE.match(compact):
        return "%s -X utf8 %s" % (compact, script)
    if python and CMD_QUOTABLE.match(python):
        return '"%s" -X utf8 %s' % (python, script)
    fallback = "py" if shutil.which("py") else "python"
    return "%s -X utf8 %s" % (fallback, script)


def build_hooks_json(command):
    return {
        "handoff-guard": {
            "PreInvocation": [
                {
                    "type": "command",
                    "command": command,
                    "timeout": 5,
                }
            ],
            "PostToolUse": [
                {
                    "matcher": "write_file|edit_file|run_command",
                    "hooks": [
                        {
                            "type": "command",
                            "command": command,
                            "timeout": 5,
                        }
                    ],
                }
            ],
        }
    }


def write_atomic(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(".%s.%d.tmp" % (path.name, os.getpid()))
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def warn_conflicting_global_hooks(config_dir):
    hooks_file = config_dir / "hooks.json"
    if not hooks_file.is_file():
        return []
    try:
        data = json.loads(hooks_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    found = []
    for name, spec in data.items():
        if "handoff" in str(name).lower() or "jiaobang" in str(name).lower():
            found.append(str(name))
        elif "handoff" in json.dumps(spec, ensure_ascii=False).lower():
            found.append(str(name))
    return sorted(set(found))


def prune_empty_dirs(root, rel_paths):
    dirs = sorted({(root / p).parent for p in rel_paths}, key=lambda p: len(p.parts), reverse=True)
    for folder in dirs:
        cur = folder
        while cur != root and root in cur.parents:
            try:
                cur.rmdir()
            except OSError:
                break
            cur = cur.parent
    try:
        root.rmdir()
    except OSError:
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(description="Install or remove the Antigravity jiaobang plugin")
    parser.add_argument("--uninstall", action="store_true", help="Remove installed plugin files")
    parser.add_argument("--target", default=None, help="Override plugin install directory")
    args = parser.parse_args(argv)

    config_dir = default_config_dir()
    target = Path(os.path.expanduser(args.target)) if args.target else (config_dir / "plugins" / "jiaobang")

    if args.uninstall:
        removed = []
        for rel in (*MANAGED_FILES, "hooks.json"):
            path = target / rel
            if path.is_file():
                path.unlink()
                removed.append(rel)
        # Clean __pycache__ left by running tests inside the installed plugin.
        for cache_dir in (target / "tests" / "__pycache__", target / "scripts" / "__pycache__"):
            if cache_dir.is_dir():
                shutil.rmtree(cache_dir, ignore_errors=True)
        prune_empty_dirs(target, (*MANAGED_FILES, "hooks.json"))
        if removed:
            print("已卸载交棒 Antigravity 插件：%s" % target)
        else:
            print("未找到已安装的交棒插件文件：%s" % target)
        if target.exists():
            print("保留了目录中你自己的文件（例如 config.json）：%s" % target)
        return 0

    target.mkdir(parents=True, exist_ok=True)
    for rel in MANAGED_FILES:
        src = HERE / rel
        dst = target / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        if rel == "scripts/handoff_guard.py" and os.name != "nt":
            try:
                mode = dst.stat().st_mode
                dst.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            except OSError:
                pass

    command = hook_command()
    hooks_text = json.dumps(build_hooks_json(command), ensure_ascii=False, indent=2) + "\n"
    write_atomic(target / "hooks.json", hooks_text)

    print("已安装交棒（Antigravity 版）：%s" % target)
    print("Hook 命令：%s" % command)

    conflicts = warn_conflicting_global_hooks(config_dir)
    if conflicts:
        print("\n注意：%s 里还有其他交接类 hook，同时启用可能会重复提醒：" % (config_dir / "hooks.json"))
        for name in conflicts:
            print("  - %s" % name)

    print("\nAntigravity 会自动发现并加载插件（下一轮消息或新会话即生效）。")
    print("如需自定义压缩线，可在插件目录创建 config.json；详情见 README.md。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
