<div align="center">

<img src="docs/icon.png" width="112" alt="Claude Manager icon">

# Claude Manager

**Run several Claude desktop accounts side by side, and move chats between them.**

A free macOS app: one Claude window for work, one for personal, one for a client.
Each runs separately with its own account at the same time, and your chats move from one to another in a click.

[![Download for macOS](https://img.shields.io/badge/Download-Claude--Manager.dmg-c96442?style=for-the-badge&logo=apple&logoColor=white)](https://github.com/pokharnajay/claude-manager/releases/latest/download/Claude-Manager.dmg)

![macOS 13+](https://img.shields.io/badge/macOS-13%2B-black?style=flat-square)
![Apple Silicon and Intel](https://img.shields.io/badge/Apple%20Silicon%20%2B%20Intel-universal-555?style=flat-square)
![License MIT](https://img.shields.io/badge/license-MIT-blue?style=flat-square)
[![Tests](https://img.shields.io/github/actions/workflow/status/pokharnajay/claude-manager/tests.yml?branch=main&label=tests&style=flat-square)](https://github.com/pokharnajay/claude-manager/actions/workflows/tests.yml)

<img src="docs/screenshots/instances.png" width="720" alt="Claude Manager listing three Claude instances, each with its own account">

</div>

---

## Install

1. **[Download Claude-Manager.dmg](https://github.com/pokharnajay/claude-manager/releases/latest/download/Claude-Manager.dmg)** (one app for Apple Silicon and Intel Macs, macOS 13 or newer).
2. Open it and drag **Claude Manager** onto **Applications**.
3. Open Claude Manager from Applications.

**The first time only**, macOS says it can't check the app for malware, because
it isn't signed with a paid Apple Developer ID. To allow it:

- **macOS 15 and newer:** click **Done**, open **System Settings › Privacy & Security**,
  scroll down to *"Claude Manager" was blocked*, click **Open Anyway**, and confirm.
- **macOS 13 and 14:** right-click the app in Applications, choose **Open**, then **Open** again.

After that it opens like any other app. If you'd rather check what you're running first,
the whole source is here, and you can [build the app yourself](#build-it-yourself).

You also need the [Claude desktop app](https://claude.ai/download) installed.

## What it does

### Instances: several Claude accounts at once

Every **instance** is a separate copy of the Claude desktop app with its own
sign-in, chats and settings, running at the same time as the others.

- **New instance**: name it (e.g. *Work*), press **Start**, and sign in to any account.
- See at a glance which instances are **running** and which **account** each one is signed in to.
- **Start**, **Show**, **Stop** and **Rename** each one from Claude Manager.
- Each instance also appears in `~/Applications` with its own badge, so Spotlight and the Dock can open it directly.

Your normal Claude app stays as it is and shows up as **Claude (main)**.

> All instances share `~/.claude`, so your Claude Code settings, skills, plugins and
> `CLAUDE.md` are the same everywhere. Chats, Cowork and desktop settings are kept per instance.

### Migrate: move chats from one account to another

<img src="docs/screenshots/migrate.png" width="720" alt="The Migrate page: pick an instance on the left and one on the right">

Pick an instance on the **left** and one on the **right**, then press **Migrate**.
The left account's chats, Cowork sessions, scheduled tasks and desktop setup are
added to the right one.

- **Nothing on the right is removed.** Its own chats stay, and the left side's are added.
- **No chat is ever doubled.** A chat both sides have is kept once, in its newest version.
  Migrate 1 → 2, keep chatting in 2, then migrate 2 → 1: account 1 gets the newer
  turns, and nothing appears twice.
- **The right side is backed up first.** Before anything changes, its whole account is
  saved to `~/Downloads`, so you can always go back.

Both instances must be stopped while migrating (Claude keeps these files open);
Claude Manager offers to stop them for you.

### Backups

The **Backups in Downloads** list shows every backup Claude Manager made, with:

- **Import into…** adds a backup to the instance on the right, under the same rules as Migrate.
- **Show in Finder**.
- **Delete** removes it permanently.

**Back up** saves the left instance on its own, e.g. to move it to another Mac
(copy the folder across and import it there).

## How migrating decides

One rule covers every file:

- **Not there yet** → added.
- **There already** → replaced only if the incoming copy is newer; kept if the one there is newer.

A chat is matched by its session file, so migrating or importing twice changes
nothing the second time. "Newer" means newer contents, not a newer file date: a
chat is judged by when it last had a message (Claude rewrites chat files on
sign-in without changing the conversation), a Cowork chat's folder follows its
chat, and a transcript, which only ever grows, is judged by its length.

A chat you deleted on the right stays deleted, unless the left side shows you
carried it on after deleting it. The archive list, Cowork's artifacts and
scheduled tasks are merged, not replaced.

## What it will never do

- **Never deletes a chat** or anything else already in an account.
- **Never loses what it replaces:** the right side is backed up to Downloads before every migration.
- **Never half-writes:** every file is written beside its destination and renamed into place.
- **Never touches sign-in:** Claude's tokens, cookies and account config are never copied or written.
- **Never trusts a backup folder:** each one is checked against its own manifest before
  import, and any path pointing outside it is refused.
- **Never deletes outside Downloads:** **Delete** only removes Claude Manager's own backup folders there.

## Privacy

Everything happens on your Mac. Claude Manager makes no network requests; there
is no networking code in it. Account e-mails are read from Claude's own local
files only to label the instances.

## FAQ

**Is this made by Anthropic?** No. It's an independent open-source tool. It runs
the official Claude desktop app; it doesn't change or patch it.

**An instance shows "Account a1b2c3d4" instead of an e-mail.** Newer Claude versions
don't store the e-mail on disk. Click **Name this account…** and type it once.

**Why does a running instance show the normal Claude icon in the Dock?** Claude
sets its own Dock icon while it runs. The badged icon is on the instance's app in
`~/Applications`, which is what Spotlight and a pinned Dock shortcut use.

**Can I rename the main Claude app?** No: only instances made in Claude Manager.

**Where is everything?** Instance apps: `~/Applications`. Instance data:
`~/Library/Application Support/Claude Instances`. Backups: `~/Downloads/claude-app-backup-…`.

**How do I remove an instance?** Stop it, then delete its app from `~/Applications`
and its folder from `~/Library/Application Support/Claude Instances`.

## Build it yourself

```bash
git clone https://github.com/pokharnajay/claude-manager.git
cd claude-manager
python3 app.py          # first run sets up a .venv with PySide6, then opens the window
```

Make the app and the disk image:

```bash
.venv/bin/pip install pyinstaller dmgbuild
.venv/bin/python packaging/build.py --dmg       # dist/Claude Manager.app and dist/Claude-Manager.dmg
.venv/bin/python packaging/build.py --install   # or put the app straight into /Applications
```

Needs Python 3.10+ and the Xcode command line tools (`xcode-select --install`) for the small Swift launcher.

Run the tests (they never touch real Claude data; everything is built in a temp folder):

```bash
.venv/bin/pip install pytest
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
```

<details>
<summary>How it is put together</summary>

| Module | Responsibility |
|---|---|
| [`app.py`](app.py) | Entry point: bootstraps the environment, opens the window |
| [`instances.py`](claude_migrator/instances.py) | Finds, starts, stops, creates and renames instances |
| [`launcher/main.swift`](claude_migrator/launcher/main.swift) | The tiny app inside each instance: opens Claude with its own data folder |
| [`instances_ui.py`](claude_migrator/instances_ui.py) | The window: Instances, Migrate & Backups |
| [`transfer.py`](claude_migrator/transfer.py) | Migrate and import, with the automatic backup first |
| [`saved.py`](claude_migrator/saved.py) | The backups list in Downloads |
| [`storage.py`](claude_migrator/storage.py) | Accounts, workspaces and chat counts |
| [`identity.py`](claude_migrator/identity.py), [`leveldb.py`](claude_migrator/leveldb.py) | Which e-mail belongs to which account |
| [`backup.py`](claude_migrator/backup.py), [`restore.py`](claude_migrator/restore.py) | Making, checking and importing backups |
| [`safety.py`](claude_migrator/safety.py) | Every write: containment, free space, atomic placement, locking |

</details>

## License

MIT. See [LICENSE](LICENSE).

Claude is a trademark of Anthropic. This project is not affiliated with or endorsed by Anthropic.
