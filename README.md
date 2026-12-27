# CompCommand

A Mac-first, self-hosted development bridge for working on projects such as ReelForge from an MCP-capable assistant. Python 3.11+ · local files and processes · official MCP SDK · no CompCommand subscription, public listener, or custom relay service.

**Version 0.1.0** is a focused developer workflow, not an unrestricted remote desktop or arbitrary shell. It does not copy Desktop Commander code, connect to that service, or alter its limits. The owner selects the folders and the exact build/test commands. A private connection to ChatGPT is a separate enrollment step; local Codex can use the server directly. No computer is enrolled merely by installing this.

## What works

| Capability | Tools |
|---|---|
| Discover approved workspaces | `list_workspaces` |
| Browse project files | `list_files` (paginated) |
| Inspect source | `read_text`, `search_text` |
| Download small binary chunks | `read_chunk` |
| Create or update text files safely | `write_text`, `patch_text` (expected SHA-256, no blind overwrite) |
| Create a folder | `create_directory` |
| Request a build or test | `request_task` (fixed local task, approval by default) |
| Monitor background work | `list_jobs`, `job_status`, `job_output`, `cancel_job` |

There is no remote shell, OS-wide browsing, remote permission editing, file deletion, credential collection, SSH key access, or screen control. File edits are disabled until the owner explicitly enables them per workspace. Locally approved task execution is a separate permission: a task can write files even when file tools are read-only. Local tasks are **not** an OS sandbox: build/test code runs as the account that runs CompCommand. See [security notes](docs/SECURITY.md) before enabling unattended tasks.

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

Disconnect the MCP client/tunnel to stop incoming work. Remove the custom plugin or revoke the tunnel's runtime credential/association through its owner controls. Locally edit the config to remove a workspace or turn it read-only; permission changes are reloaded on each call. Stop/cancel running jobs separately; disconnecting is not cancellation. No service is installed by default.

## Status and roadmap

- v0.1: scoped development filesystem, exact-text patch, locally authorized named jobs, audit metadata, MCP stdio.
- Next: live Mac smoke and private plugin enrollment; optional native owner UI/launch agent **only with explicit permission**; then richer transfers and review workflow if needed.
- Windows is not supported by v0.1 (POSIX file descriptors and process groups). macOS/Linux are the intended platforms.
