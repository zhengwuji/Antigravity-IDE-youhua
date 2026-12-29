"""Advance one integer release per batch, preserving source line endings."""
import json
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parent
LABELS = ("README.md", "bili.py", "plugin/README.md", "plugin/agents/context-curator.md",
          "plugin/rules/AGENTS.md", "plugin/skills/acp-context-management/SKILL.md",
          "plugin/ui/dashboard.html", "tests/test_v43_suite.py")
VERSIONS = ("plugin/plugin.json", "plugin/core/cost_model.py", "plugin/server/mcp_server.py",
            "plugin/sidecars/watchdog/package.json", "plugin/ui/context_estimator.html",
            "plugin/ui/dashboard.html", "pyproject.toml", "tests/test_v43_suite.py")


def advance(root, previous):
    current = json.loads((root / "plugin/plugin.json").read_bytes())["version"]
    if current != previous:
        if current == f"{int(previous.split('.')[0])+1}.0.0":
            return current
        raise ValueError("Check the release number against HEAD")
    if not re.fullmatch(r"[1-9]\d*\.0\.0", current):
        raise ValueError("Expected N.0.0")
    n = int(current.split(".")[0])
    new = f"{n+1}.0.0"
    changes = {}
    for name in sorted(set(LABELS + VERSIONS)):
        path = root / name
        text = path.read_bytes().decode("utf8")
        for group, old, replacement in ((LABELS, f"V{n}", f"V{n+1}"), (VERSIONS, current, new)):
            if name in group:
                text, count = re.subn(r"\b"+re.escape(old)+r"\b", replacement, text)
                if not count:
                    raise ValueError(f"Missing {old} in {name}")
        changes[path] = text.encode("utf8")
    log = root / "CHANGELOG.md"
    data = log.read_bytes()
    newline = b"\r\n" if b"\r\n" in data else b"\n"
    heading = f"## V{n+1}".encode() + newline
    if heading not in data:
        start = data.index(b"## V")
        changes[log] = data[:start] + heading + newline + data[start:]
    for path, data in changes.items():
        path.write_bytes(data)
    return new


if __name__ == "__main__":
    previous = json.loads(subprocess.check_output(
        ["git", "show", "HEAD:plugin/plugin.json"], cwd=ROOT))["version"]
    print(advance(ROOT, previous))
