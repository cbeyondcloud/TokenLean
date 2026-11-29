"""The delegate plugin's manifest, hook wiring and public-repo routing."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import _common

PLUGIN = Path(_common.__file__).resolve().parents[1]

ROOT = PLUGIN.parents[1]


def _json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_marketplace_points_at_the_plugin_and_names_match():
    market = _json(ROOT / ".claude-plugin" / "marketplace.json")
    assert market["name"] and market["owner"]["name"]
    entry = market["plugins"][0]
    assert entry["source"].startswith("./") and (ROOT / entry["source"]).resolve() == PLUGIN
    assert entry["name"] == _json(PLUGIN / ".claude-plugin" / "plugin.json")["name"] == "delegate"


def test_hook_matches_read_and_both_shells_and_runs_an_existing_script():
    (entry,) = _json(PLUGIN / "hooks" / "hooks.json")["hooks"]["PreToolUse"]
    assert set(entry["matcher"].split("|")) == {"Read", "Bash", "PowerShell"}
    (hook,) = entry["hooks"]
    assert hook["type"] == "command"
    scripts = set(re.findall(r"\$\{CLAUDE_PLUGIN_ROOT\}/([\w/.]+)", hook["command"]))
    assert scripts == {"scripts/check_read.py"} and (PLUGIN / "scripts" / "check_read.py").is_file()
    # python3 first, python as the fallback: Windows installs often have only the latter
    assert "python3 " in hook["command"] and "|| python " in hook["command"]


def test_skill_frontmatter_names_the_skill_and_points_at_a_real_script():
    text = (PLUGIN / "skills" / "bulk-reader" / "SKILL.md").read_text(encoding="utf-8")
    front = text.split("---")[1]
    assert re.search(r"^name: bulk-reader$", front, re.M) and re.search(r"^description: .{40,}", front, re.M)
    assert "${CLAUDE_PLUGIN_ROOT}/scripts/bulk_read.py" in text and (PLUGIN / "scripts" / "bulk_read.py").is_file()


def test_notice_credits_the_original_idea():
    assert "spotify/portal-ai-plugins" in (PLUGIN / "NOTICE").read_text(encoding="utf-8")


def test_no_plugin_file_is_gitignored():
    """`skills/` is ignored repo-wide; a plugin file caught by any ignore rule would be
    routed to the private repo and silently missing from the public one."""
    if not shutil.which("git") or not (ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    files = [str(p.relative_to(ROOT)).replace("\\", "/") for base in (PLUGIN, ROOT / ".claude-plugin")
             for p in base.rglob("*") if p.is_file() and "__pycache__" not in p.parts]
    assert any("skills/" in f for f in files)
    proc = subprocess.run(["git", "check-ignore", "--no-index", *files], cwd=ROOT, capture_output=True, text=True)
    assert proc.returncode == 1, f"ignored plugin files: {proc.stdout}"
