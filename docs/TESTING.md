# Acceptance and regression

Run `python -m unittest discover -s tests -v` after any change.

| Requirement | Automated evidence |
|---|---|
| Scope listing, text reads, writes + conflict hashes, exact patches, directories, binary reads, bounded literal search | Core fixture tests |
| Absolute paths, traversal, hidden/protected paths, symlinks, hardlinks, special files, large files, read-only and config rejection | Core negative tests |
| Simultaneous writers cannot both overwrite a file with the same hash | Concurrent edit test |
| Local approval by default; exact fixed configured tasks; changed rule and unknown task rejection | Job tests |
| Asynchronous success/failure/timeout/cancellation, credential not inherited, allowlisted build environment, revoked root/job access, bounded output | Job tests |
| Real stdio initialize/list_tools/read/write/approve/poll/log flow, write revocation without restart, audit excludes content | MCP process integration tests |
| Reconnect while task runs | Actual SDK subprocess integration |
| Local setup, additional workspace, fixed command authoring, and doctor | CLI integration |
| Actual installed console script outside the checkout | `scripts/smoke_installed.py` run by installer and CI |

Live Mac acceptance (requires owner's computer and permissions): install, select a disposable workspace, verify SDK discovery, create/read/patch a sandbox file, request/approve/finish a harmless task, reject hidden/out-of-scope paths, disconnect. Then connect the intended ChatGPT/Dot client privately and repeat. Do not call live connection tested until the actual tool response has been observed. The Linux and macOS CI workflows are distinct from the live Mac/ChatGPT acceptance test.
