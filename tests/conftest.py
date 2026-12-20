"""Builds a fake Claude storage tree so tests never touch real data."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def private_downloads(tmp_path_factory, monkeypatch) -> Path:
    """No test may write to the real ~/Downloads."""
    from claude_migrator import backup

    folder = tmp_path_factory.mktemp("Downloads")
    monkeypatch.setattr(backup, "DOWNLOADS", folder)
    return folder

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Synthetic identifiers. Nothing here corresponds to a real account.
OLD = "11111111-1111-4111-8111-111111111111"
NEW = "22222222-2222-4222-8222-222222222222"
OLD_ORG = "33333333-3333-4333-8333-333333333333"
NEW_ORG = "44444444-4444-4444-8444-444444444444"

# Stands in for the sign-in tokens Claude keeps. It must never reach a backup.
SECRET = "sk-ant-oat01-NEVER-COPY-THIS"


def write_session(path: Path, session_id: str, cli_session_id: str, title: str, **extra) -> None:
    path.write_text(
        json.dumps(
            {
                "sessionId": session_id,
                "cliSessionId": cli_session_id,
                "cwd": "/tmp/project",
                "title": title,
                "isArchived": False,
                # Every real session file carries this; import judges age by it.
                "lastActivityAt": 1_790_000_000_000,
                **extra,
            }
        )
    )


@pytest.fixture
def storage_root(tmp_path: Path) -> Path:
    """A two-account tree mirroring the real layout: old account rich, new account bare.

    Returns the Application Support root; the sibling CLI home is `cli_root`.
    """
    app = tmp_path / "Claude"
    code = app / "claude-code-sessions"
    agent = app / "local-agent-mode-sessions"

    old_code = code / OLD / OLD_ORG
    old_code.mkdir(parents=True)
    for i in range(2):
        write_session(
            old_code / f"local_old{i}.json", f"old{i}", f"cli-old{i}", f"Old session {i}"
        )
    write_session(
        old_code / "local_old2.json", "old2", "cli-old2", "Nightly check (every 20 min)",
        scheduledTaskId="nightly",
    )
    (old_code / "archived-sessions.idx").write_text(
        json.dumps({"v": 1, "archived": ["local_old0"]})
    )
    (old_code / "scheduled-tasks.json").write_text(json.dumps({
        "scheduledTasks": [{"id": "nightly", "cronExpression": "*/20 * * * *", "enabled": True}],
        "recordedSkips": {},
    }))

    old_agent = agent / OLD / OLD_ORG
    old_agent.mkdir(parents=True)
    write_session(old_agent / "local_cw0.json", "cw0", "cli-cw0", "Cowork session")
    (old_agent / "local_cw0").mkdir()
    (old_agent / "local_cw0" / "blob.bin").write_bytes(b"payload")
    (old_agent / "artifacts.json").write_text(json.dumps([{"id": "art-old", "name": "Old chart"}]))
    (old_agent / "cowork_settings.json").write_text(json.dumps({"enabledPlugins": ["p1"]}))
    (old_agent / "agent" / "memory").mkdir(parents=True)
    (old_agent / "agent" / "memory" / "notes.md").write_text("remember this")
    # Caches that belong to the machine, not to the history.
    (old_agent / "cowork-gb-cache.json").write_text("{}")
    (old_agent / "rpm").mkdir()
    (old_agent / "rpm" / "manifest.json").write_text("{}")

    skills = agent / "skills-plugin" / OLD_ORG / OLD / "skills" / "tidy"
    skills.mkdir(parents=True)
    (skills / "SKILL.md").write_text("# tidy")

    new_code = code / NEW / NEW_ORG
    new_code.mkdir(parents=True)
    write_session(
        new_code / "local_current.json", "current", "cli-current", "Current session"
    )
    (agent / NEW / NEW_ORG).mkdir(parents=True)

    # Machine-wide desktop setup.
    (app / "claude_desktop_config.json").write_text(json.dumps({"mcpServers": {"files": {}}}))
    (app / "Claude Extensions" / "ext.one").mkdir(parents=True)
    (app / "Claude Extensions" / "ext.one" / "manifest.json").write_text("{}")
    # Sign-in state, which must stay out of every backup.
    (app / "Cookies").write_text(SECRET)
    (app / "config.json").write_text(
        json.dumps({"lastKnownAccountUuid": NEW, "oauth:tokenCache": SECRET})
    )

    return app


@pytest.fixture
def cli_root(storage_root: Path) -> Path:
    """The `~/.claude` counterpart. `cli-old2` has no transcript on purpose."""
    cli = storage_root.parent / "dot-claude"
    projects = cli / "projects" / "-tmp-project"
    projects.mkdir(parents=True)
    for name in ("cli-old0", "cli-old1", "cli-current", "cli-cw0"):
        (projects / f"{name}.jsonl").write_text('{"type":"user"}\n')
    (cli / "settings.json").write_text("{}")
    (cli / "CLAUDE.md").write_text("Be brief.")
    (cli / "plugins").mkdir()
    (cli / "plugins" / "installed_plugins.json").write_text("{}")
    (cli / "sessions").mkdir()
    (cli / "sessions" / "123.key").write_text(SECRET)
    (cli / "telemetry").mkdir()
    (cli / "telemetry" / "events.json").write_text("[]")

    (cli.parent / ".claude.json").write_text(json.dumps({
        "oauthAccount": {"accountUuid": NEW, "emailAddress": "new@example.org"},
        "mcpServers": {"github": {"command": "gh-mcp"}},
        "numStartups": 7,
    }))
    return cli
