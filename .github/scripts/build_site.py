"""Build the GitHub Pages demo site.

Usage: python .github/scripts/build_site.py [OUTPUT_DIR]

Copies ``site/`` into OUTPUT_DIR (default ``_site``) and fills in the demo: a
real command-line session against ``examples/dublin.json``, recorded at build
time. That config only uses the offline ``mock`` provider, so the build makes
no network requests, and the session runs in a throwaway directory, so it
never touches your own state or alert files. Fails when a command exits with
an unexpected code, so a broken demo is never published.
"""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[2]
CONFIG = "examples/dublin.json"
MARKER = re.compile(r"<!-- build:([a-z]+) -->")
TIMEOUT = 60  # seconds per command; the mock provider answers immediately


class Step(NamedTuple):
    """One command of the recorded demo; notes may use `backticks` for code."""

    slug: str
    label: str
    title: str
    note: str
    args: tuple[str, ...]
    exit_code: int


STEPS = (
    Step(
        "validate",
        "1. Validate",
        "Check the config offline",
        "`--validate-config` checks the config, providers, and notifiers "
        "without touching the network.",
        ("--validate-config",),
        0,
    ),
    Step(
        "list",
        "2. List slots",
        "See what is on offer",
        "`--list-slots` polls each watch once and prints the slots that pass "
        "the filters, without alerting or writing state.",
        ("--list-slots",),
        0,
    ),
    Step(
        "alert",
        "3. First run",
        "Get alerted",
        "`--once` runs one polling cycle. Every slot is new, so each notifier "
        "gets the alerts: the console prints them and the file notifier "
        "appends them to `.openclaw/dublin-alerts.jsonl`. Exit code 10 means "
        "alerts were dispatched.",
        ("--once",),
        10,
    ),
    Step(
        "repeat",
        "4. Run again",
        "No duplicate alerts",
        "The same command again. Persisted state remembers which slots were "
        "already alerted, so nothing is sent twice.",
        ("--once",),
        0,
    ),
    Step(
        "stats",
        "5. Stats",
        "Check watch health",
        "`--stats` prints the persisted health counters without polling. "
        "`--list-slots` writes no state, so only the two `--once` runs count.",
        ("--stats",),
        0,
    ),
)


def project_version(root: Path = ROOT) -> str:
    project = (root / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'(?m)^version = "([^"]+)"$', project)
    if match is None:
        raise SystemExit("pyproject.toml has no version")
    return match.group(1)


def command_line(step: Step) -> str:
    return " ".join(("python -m openclaw --config", CONFIG, *step.args))


def record(
    steps: Sequence[Step] = STEPS, root: Path = ROOT, today: date | None = None
) -> list[str]:
    """Run the steps in order in a fresh directory; return each one's output."""
    env = dict(
        os.environ,
        PYTHONIOENCODING="utf-8",
        PYTHONPATH=str(root),
        PYTHONUNBUFFERED="1",
        TZ="UTC",
    )
    outputs: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        config = json.loads((root / CONFIG).read_text(encoding="utf-8"))
        today = today or datetime.now(timezone.utc).date()
        for watch in config["watches"]:
            for slot in watch["options"]["slots"]:
                if "in_days" in slot:
                    slot["date"] = (today + timedelta(days=slot.pop("in_days"))).isoformat()
        config_path = Path(tmp) / CONFIG
        config_path.parent.mkdir(parents=True)
        config_path.write_text(json.dumps(config), encoding="utf-8")
        for step in steps:
            result = subprocess.run(
                [sys.executable, "-m", "openclaw", "--config", CONFIG, *step.args],
                cwd=tmp,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                timeout=TIMEOUT,
                check=False,
            )
            if result.returncode != step.exit_code:
                raise SystemExit(
                    f"`{command_line(step)}` exited with {result.returncode}, "
                    f"expected {step.exit_code}:\n{result.stdout}"
                )
            outputs.append(result.stdout.rstrip())
    return outputs


def inline_code(text: str) -> str:
    return re.sub(r"`([^`]+)`", r"<code>\1</code>", html.escape(text))


def render_demo(steps: Sequence[Step], outputs: Sequence[str]) -> str:
    parts: list[str] = []
    for step, output in zip(steps, outputs, strict=True):
        parts.append(
            f'<div class="step" id="step-{step.slug}" '
            f'data-label="{html.escape(step.label)}">\n'
            f"  <h3>{html.escape(step.title)}</h3>\n"
            f'  <p class="step-note">{inline_code(step.note)}</p>\n'
            '  <pre class="terminal"><code><span class="prompt">$ </span>'
            f'<span class="command">{html.escape(command_line(step))}</span>\n'
            f"{html.escape(output)}</code></pre>\n"
            f'  <p class="exit-code">Exit code <code>{step.exit_code}</code></p>\n'
            "</div>"
        )
    return "\n".join(parts)


def commit_html(env: Mapping[str, str]) -> str:
    """Link the commit being built on GitHub Actions; describe a local build."""
    sha = env.get("GITHUB_SHA", "")
    repository = env.get("GITHUB_REPOSITORY", "")
    server = env.get("GITHUB_SERVER_URL", "")
    if not server.startswith("https://"):
        server = "https://github.com"
    if re.fullmatch(r"[0-9a-f]{40,64}", sha) and re.fullmatch(
        r"[\w.-]+/[\w.-]+", repository
    ):
        url = html.escape(f"{server}/{repository}/commit/{sha}")
        return f'commit <a href="{url}"><code>{sha[:7]}</code></a>'
    return "a local checkout"


def fill(template: str, values: Mapping[str, str]) -> str:
    """Replace every ``<!-- build:NAME -->`` marker, requiring an exact match."""
    found = set(MARKER.findall(template))
    if found != set(values):
        raise SystemExit(
            "site/index.html markers do not match the build: "
            f"unknown {sorted(found - set(values))}, "
            f"missing {sorted(set(values) - found)}"
        )
    return MARKER.sub(lambda match: values[match.group(1)], template)


def build(output: Path, root: Path = ROOT) -> None:
    source = (root / "site").resolve()
    target = output.resolve()
    if target == source or source in target.parents or target in source.parents:
        raise SystemExit(f"OUTPUT_DIR must be outside {source}")
    template = (source / "index.html").read_text(encoding="utf-8")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    page = fill(
        template,
        {
            "demo": render_demo(STEPS, record(STEPS, root, now.date())),
            "config": html.escape((root / CONFIG).read_text(encoding="utf-8").rstrip()),
            "version": html.escape(project_version(root)),
            "recorded": (
                f'<time datetime="{now.isoformat()}">'
                f"{now:%Y-%m-%d %H:%M} UTC</time>"
            ),
            "commit": commit_html(os.environ),
        },
    )
    shutil.copytree(source, target, dirs_exist_ok=True)
    (target / "index.html").write_text(page, encoding="utf-8")


def main(argv: list[str]) -> int:
    if len(argv) > 1 or (argv and argv[0].startswith("-")):
        raise SystemExit(__doc__)
    output = Path(argv[0] if argv else "_site")
    build(output)
    print(f"wrote {output / 'index.html'}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
