# CompCommand

A Mac-first, local-first development bridge for working on any approved project from an MCP-capable assistant. Python 3.11+ · local files and processes · official MCP SDK · no CompCommand subscription, public listener, or custom relay service.

**Version 0.3.2** is a focused developer workflow, not an unrestricted remote desktop or arbitrary shell. It does not copy Desktop Commander code, connect to that service, or alter its limits. The owner selects the folders and the exact build/test commands. A private connection to ChatGPT is a separate enrollment step; local Codex can use the server directly. No computer is enrolled merely by installing this.

## What works

| Capability | Tools |
|---|---|
| Discover approved workspaces | `list_workspaces` |
| Browse project files | `list_files` (paginated), `bridge_health` |
| Inspect source | `read_text`, `read_text_excerpt`, `search_text` |
| Inspect Git | `git_status`, `git_diff` (bounded, read-only) |
| Download small binary chunks | `read_chunk` |
| Create or update text files safely | `write_text`, `patch_text` (expected SHA-256, no blind overwrite) |
| Create a folder | `create_directory` |
| Rename, move, copy, recoverably trash/restore | `file_info`, `preview_file_ops`, `move_file`, `copy_file`, `trash_file`, `list_trash`, `restore_file` |
| Inspect local video/audio (opt-in) | `probe_media`, `sample_frames`, `audio_activity`, `scene_changes`, `transcribe_media` |
| Request a build or test | `request_task` (fixed local task, approval by default) |
| Monitor background work | `list_jobs`, `job_status`, `job_summary`, `job_output`, `cancel_job` |

There is no remote shell, OS-wide browsing, remote permission editing, permanent remote file deletion, credential collection, SSH key access, or screen control. File edits are disabled until the owner explicitly enables them per workspace. Locally approved task execution is a separate permission: a task can write files even when file tools are read-only. Local tasks are **not** an OS sandbox: build/test code runs as the account that runs CompCommand. See [security notes](docs/SECURITY.md) before enabling unattended tasks.

## 1. Install on the Mac

Review this repository first. Run in Terminal:

```bash
mkdir -p "$HOME/Developer"
cd "$HOME/Developer"
git clone https://github.com/tylerthibault/comp_command.git CompCommand
cd CompCommand
sh scripts/install.sh
CC="$HOME/.local/share/compcommand/current/bin/compcommand"
"$CC" --version
```

The installer uses a dedicated Python venv, installs the pinned MCP SDK, runs tests before switching the active version, and does not request admin access or start a service. Requires Python 3.11+ and access to Python packages. Rerun the installer after reviewing a future update. The previous version stays in its own runtime directory for rollback; existing configuration and job records are untouched.

## Owner dashboard and daily connection

Open both the connection and dashboard with one command after your tunnel is enrolled:

```bash
ccstart
```

If `~/.local/bin` is not on your PATH, use `"$HOME/.local/share/compcommand/current/bin/compcommand" start`. The connection and dashboard share one local session, and Ctrl+C stops both. Existing `connect` and `dashboard` commands remain available separately. The browser opens and signs in automatically with a one-use local launch token; no username or password to type. The dashboard still requires a private authenticated session, CSRF protection, and exact loopback origin validation. A separately launched no-browser dashboard retains the interactive local Basic-auth fallback. No dashboard is exposed over the tunnel.

### Update CompCommand from CCW

Open **Updates → Check for updates**. The dashboard checks the official project’s main branch and shows the newer stable version and exact revision. Select **Install update** to stage the new runtime, run its full test suite and installed smoke test, and atomically activate it only after success. Refresh the status while it runs; the installer output is available locally. Select **Restart CompCommand** to reconnect and reopen the dashboard when launched with `ccstart`. If you launched the dashboard and tunnel separately, switch to `ccstart` once after installation. No project registration, repeated shell commands, or remote approval changes are required. The same page lists already registered project update tasks (for example, update-reelforge); prepare or inspect a job, then approve its exact command in the existing Jobs view. Credentials, existing projects, permissions and the previous runtime are retained.

The updater is owner-dashboard-only and is not callable by MCP. It does not accept repository URLs, shell commands, or arbitrary release revisions from forms. Only install repository revisions you trust. Keep the application running while installing; finish running jobs first.

On the first launch, the dashboard starts with an empty private configuration and no authorized folders. Under **Projects → + Project setup wizard**, browse to an exact project directory, choose Read only or Read and edit, optionally enable local media tools, choose detected Git/npm/Python tasks or define a fixed custom executable and arguments, then review and authorize everything together. No permissions are written until you confirm the review. Existing projects have their own **Setup wizard** to adjust permissions and add tasks while preserving current tasks. Use **Edit task** on any existing task to change its fixed arguments, timeout, allowed build variables or approval mode in place. The exact task is prefilled; save to confirm. Active jobs must finish or be cancelled first. Builds/installs remain locally approved by default; an explicit custom-task unattended option is available, but nothing silently gains broader access. File permissions and task execution are separate: even a read-only workspace can run an owner-approved task with your OS account privileges.

The launcher checks the configured official client with its doctor command, uses existing runtime credentials in the local environment or macOS Keychain (preferring `CompCommand Tunnel Key`, with legacy `CompCommand Runtime` fallback), then privately prompts if neither exists. Bounded reconnects remain supported. It does not enroll a tunnel or create credentials.

The owner may save the existing restricted tunnel runtime key once in macOS Keychain with this prompt (do not enter it in chat):

```bash
/usr/bin/security add-generic-password -U -a "$USER" -s "CompCommand Tunnel Key" -w
```

## File cleanup and optional local video review

- Use `file_info` or `preview_file_ops` (up to 50 explicit files) before file changes. Copy and move/rename never overwrite an existing file and require the source's current version. Trash is a reversible removal of one file at a time; use `list_trash` and `restore_file` to recover. No permanent remote erase or recursive folder removal. Copies are capped at 512 MiB. Moves and trash require one filesystem; large media is never uploaded just to rename it.
- Trash payloads normally remain in private CompCommand state. On a different filesystem the implementation can use a protected hidden project trash; review Git staging and do not commit `.compcommand-trash`. Restore before changing or removing the corresponding workspace authorization. See the security notes for limits.
- Optional media is **disabled by default** per project. Use the dashboard to authorize installed FFmpeg/FFprobe binaries outside authorized project directories, or locally:

```bash
"$CC" media-configure --workspace reelforge \
  --ffmpeg /opt/homebrew/opt/ffmpeg-full/bin/ffmpeg \
  --ffprobe /opt/homebrew/opt/ffmpeg-full/bin/ffprobe
```

Use your actual installed absolute paths and a current FFmpeg supporting the seekable `fd:` input protocol. For local speech-to-text, also specify `--whisper-cli /absolute/path/to/whisper-cli --whisper-model /absolute/path/to/local-model.bin`. Both must already be installed, outside all authorized workspaces; no models are downloaded and no paid transcription API is called. Revoke with the dashboard or `media-disable --workspace NAME`.

Media inspection returns compact metadata, up to six timestamped JPEG samples (actual image content, with approximate requested times), quiet spans and audio levels, approximate scene changes, and optional timestamped local whisper.cpp transcription for segments up to 120 seconds. It is not full video playback or a streaming service. Larger videos can be inspected in repeated windows. Whisper output may be inaccurate and must be checked before making editing decisions. FFmpeg was exercised with real synthetic footage; the Whisper adapter was tested with a fake CLI rather than a downloaded model.

## 2. Start with a disposable workspace

```bash
CC="$HOME/.local/share/compcommand/current/bin/compcommand"
mkdir -p "$HOME/Developer/CompCommandSandbox"
"$CC" setup --workspace sandbox --root "$HOME/Developer/CompCommandSandbox" --writable
"$CC" doctor
"$CC" task-add --workspace sandbox --name verify --timeout 30 -- /usr/bin/printf 'CompCommand test passed\n'
```

The setup command creates a private config at `~/.config/compcommand/config.json`, not in your project. It refuses to overwrite an existing config. Omit `--writable` for read-only. The example task will require local approval. The Mac should remain awake, signed into the intended account, and connected for remote work.

After the disposable test succeeds, add the exact ReelForge checkout root locally:

```bash
"$CC" workspace-add --workspace reelforge --root "$HOME/Developer/ReelForge"
```

This is read-only initially; turn on writes in the local configuration after verifying scope (or use `--writable` when adding a new workspace). See [example configuration](docs/config.example.json). Do not add your whole home folder, Downloads, entire disk, or the CompCommand installation directory.

To configure a build/test task, use an executable's absolute path and fixed arguments. First check it and the project's scripts locally. Example (if Homebrew npm is installed at this path and the project's package.json has a test script):

```bash
"$CC" task-add --workspace reelforge --name test --timeout 900 -- /opt/homebrew/bin/npm test
```

ReelForge may need additional fixed build variables. Specify them locally with repeated `--env NAME=VALUE` before the `--` separator. For example:

```bash
"$CC" task-add --workspace reelforge --name test-media --timeout 900 \
  --env FFMPEG_PATH=/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg \
  --env FFPROBE_PATH=/opt/homebrew/opt/ffmpeg-full/bin/ffprobe \
  -- /opt/homebrew/bin/npm test
```

The build-variable allowlist does not accept API keys or passwords. No automatic installs, pushes or package replacements are built in. An owner can define a specific trusted release task separately. Do not provide arbitrary command strings to the assistant.

## 3. Connect a client

### Local Codex

If the Codex CLI is available on the Mac, register CompCommand as a stdio MCP server:

```bash
CC="$HOME/.local/share/compcommand/current/bin/compcommand"
codex mcp add compcommand -- "$CC" serve
codex mcp list
```

In a new local Codex session, ask it to call `list_workspaces`, then create a small file in the sandbox and read it back. This only makes the local server available to clients that start it.

### ChatGPT/web or Dot

Use OpenAI's [Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels) to keep the server private, with no inbound firewall ports or public HTTP listener. Check access, costs/limits, supported product and workspace before enrollment. The tunnel requires its own authorized Platform tunnel identity and restricted runtime key. A tunnel does not remove ChatGPT limits or guarantee Dot/plugin availability. [Connection walkthrough](docs/CONNECT_CHATGPT.md).

## 4. Review and run tasks

The assistant calls `request_task("sandbox","verify")`, then reports the returned job ID and pending approval. Locally:

```bash
"$CC" jobs
"$CC" inspect JOB_ID
"$CC" approve JOB_ID
"$CC" status JOB_ID
"$CC" output JOB_ID
```

Replace `JOB_ID` with the actual ID. The worker runs in the chosen workspace, asynchronously; it retains status and up to 1 MiB combined output across MCP reconnects. It times out and terminates its process group. A stale-heartbeat warning means to check locally rather than retry. `cancel JOB_ID` is available locally or through the MCP cancellation tool.

**Unattended mode:** locally adding a task with `--auto-approve` explicitly enables immediate execution of that named task; this can execute changed project code with the local account's privileges. Leave it off by default, especially for installs, release/push, deployments or tasks that access private credentials. Prefer a dedicated low-privilege development account for unattended execution. Approval in ChatGPT is separate from this local approval.

## Test the project yourself

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
python -m unittest discover -s tests -v
```

Tests use disposable directories and a real MCP SDK client communicating with the subprocess. They cover the entire small edit → request → owner approve → execute → result flow, background reconnects, rejected path traversal/symlink/hardlink access, optimistic concurrency, cancellation, timeout and bounded output. They never touch the owner's projects. The CI pipeline is intended to exercise macOS/Linux with Python 3.11, 3.12 and 3.14. See [acceptance criteria](docs/TESTING.md).

### Stop or revoke

Disconnect the MCP client/tunnel to stop incoming work. Remove the custom plugin or revoke the tunnel's runtime credential/association through its owner controls. Use the local dashboard or CLI `workspace-permission --workspace NAME --mode read-only`, `workspace-remove --workspace NAME` or `task-remove --workspace NAME --name TASK`; permissions are reloaded on each call. Stop/cancel running jobs separately; disconnecting is not cancellation. No service is installed by default.

## Status and roadmap

- v0.1: scoped development filesystem, exact-text patch, locally authorized named jobs, audit metadata, MCP stdio.
- v0.2: owner dashboard, more compact code/job results, read-only Git inspection, optional local tunnel launcher and project-scoped file and media workflows. Existing v1 config is preserved. No automatic startup agent, AI API billing, or unrestricted command execution.
- Windows is not supported by v0.2 (POSIX file descriptors and process groups). macOS/Linux are the intended platforms.

## Visual Control (0.4.0 preview)

CompCommand now has an opt-in visual session, independent of authorized project
files and build tasks. It does **not** run an AI model or use a paid model API.
Use the existing local **CCW dashboard → Visual Control**.

**Browser workflow (for example, a Coolify dashboard):**

1. Open Visual Control and enter the exact starting URL. Add any additional
   exact HTTP(S) origins needed for authentication or the app, separated by
   spaces. Local loopback, private CCW dashboard, browser settings, and file URLs
   are refused. A normal LAN address such as a homelab host is supported.
2. Check the consent box and open a separate, visible Chromium-based browser.
   Chrome, Brave or Edge must already be installed in /Applications on macOS.
   The session starts paused. Sign in yourself in that window if needed.
   Your normal browser profile, cookies, saved passwords and extensions are not
   imported. Additional origins might be needed for an SSO flow.
3. Return to CCW and click **Enable remote control**. CompCommand can now return
   a page screenshot and click, scroll, type plain text in ordinary fields, or
   navigate within approved sites. Each action uses a fresh one-use snapshot.
   No arbitrary JavaScript or keyboard shortcuts are exposed. Password and
   one-time-code fields are blocked from text entry and known password fields
   are masked in screenshots. Pause before handling sensitive information.
4. **Pause remote control** preserves the browser for local use but blocks remote
   snapshots/actions; **Stop session** closes it and discards temporary cookies.
   A session expires after 15 minutes. Remote clients can end access early but
   cannot create, enable, extend or change the scope.

This intentionally is not remote desktop sharing. The visible browser window is
temporary and has a single controlled page. Cross-origin requests are filtered
to approved origins; page redirects outside the scope stop visual access.
Downloads, file choosers, popups, browser settings, and WebSockets are not
supported. Complex websites may be limited; the owner can use their ordinary
browser for unsupported actions. Visual output can contain whatever a website
shows inside the approved viewport; do not enable access to a page displaying
secrets or private data. The bridge never reads cookies or password stores.

**Native applications (experimental on macOS):** open an installed supported
app first (ReelForge, TextEdit, Preview, Calculator, Pages, Numbers or Keynote).
Select it in CCW, grant Accessibility permission in macOS System Settings if
required, and enable remote control, then bring the app to the foreground. The bridge lists accessible control labels
and supports pressing accessible buttons and editing ordinary text fields,
rather than recording the screen or injecting global mouse events. App support
depends on its accessibility tree. Menus, modal dialogs, password fields, file
managers, terminal apps, System Settings and browser chrome are not controlled.
Physical Mac verification is still required before treating native support as
production-ready. No multi-cursor or background desktop surveillance is provided.

Visual tools are advertised over the existing MCP bridge. A connector may need
to refresh the tool list following an update/reconnect; a healthy local
dashboard does not prove the remote tunnel works. Use visual_status to confirm
the session and use visual_stop to end remotely when finished. A changed MCP server connection requires locally pausing and enabling again.
