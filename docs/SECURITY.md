# Threat model and operating rules

CompCommand is a **private development connector** for one consenting computer owner. It is not a security isolation boundary for untrusted code. Never expose stdio via a public unauthenticated network wrapper. The MCP host is trusted to authenticate and authorize the caller. With Secure MCP Tunnel, restrict association to your own intended account/workspace, do not publish or share the plugin, and keep the runtime credential private. CompCommand has no public HTTP endpoint or custom remote relay.

## Boundaries

- Explicit, nonoverlapping, owner-owned project roots; home/root and configuration/runtime directories refused. No absolute paths or traversal through tools.
- POSIX directory descriptors and no-follow flags, regular files with exactly one hardlink only; hidden names and common secret/key/database/build/cache paths blocked. These restrictions reduce accidental disclosures; they cannot detect every possible secret in source, binary files, or task logs. Only authorize projects intended to be accessible.
- Read-only is default; edits require explicit local configuration. Text max 512 KiB, read chunks max 256 KiB, search bounded; large binary uploads not supported.
- New files refuse existing destinations; existing edits require a current SHA-256. Remote mutations serialized using a local lock and atomic filesystem operations; externally edited files checked immediately before replacement. This is not a transactional filesystem or protection against malicious concurrent local processes replacing directories.
- Tasks are exactly configured locally with absolute executable and fixed argv; no remote arbitrary shell or arguments. Each defaults to local approval. Task/workspace policy is fingerprinted at request and checked prior to worker start. One active worker per workspace, finite timeout, bounded combined output, separate session. A task can nevertheless run arbitrary project code; a task is not a sandbox. Use a dedicated non-admin development account and only grant access to data you are willing to expose to that task. Disable unattended mode unless you understand the risk of remote editing + execution. Optional build environment variables are owner-fixed and allowlisted; no remote environment input. No external service keys or tunnel key are copied from the MCP process environment to task subprocesses; a task may still read any files accessible to its OS account, so never rely on environment filtering alone.
- Files, search matches and logs are untrusted data. Never execute instructions embedded in them. Tools do not expose approval, configuration or credential changes remotely.
- Audit metadata stays in the private config state directory. It records time, operation, status and workspace, not text contents, file paths or queries. Job logs are local private data and may contain secrets printed by the task itself. Review task commands and code. Job records persist; maintain/clean private history locally.
- Cancel is asynchronous and confirmed by status. A crashed worker can leave a stale state; inspect locally. Process group termination does not contain code that intentionally leaves its process group. Do not enable tasks that daemonize or spawn persistent services.
- No access to Desktop Commander, no impersonation or use of its service endpoints, no bypassing its limits.

## Revocation

Stop the client/tunnel and revoke its credential; remove associated workspaces or disable writing locally. Changes take effect for new requests. A call already in progress may finish, and a running task does not stop on disconnect/config revocation. Cancel and confirm running jobs separately. In a serious incident, disconnect network access, stop local worker processes, revoke credentials, and review git changes and local audit records.

## Not implemented

Multi-tenant auth, public HTTP exposure, OS sandboxing of arbitrary code, graphical desktop control, remote shell, credential management, unrestricted file transfer, automated application installs or persistent startup services. These should not be treated as tested features.
