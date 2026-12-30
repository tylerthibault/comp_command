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

## v0.2 additions

- Actual MCP discovery, compact excerpt/log tail, file preview → copy → rename → trash → restore; all mutations verified by reading real disposable files.
- Real Git fixture status/staged/working diff; hooks/filters/config and protected file attacks are tested.
- Real local HTTP owner dashboard with authentication, host/origin/CSRF and stale-policy checks.
- Mocked official-client launch/health and bounded reconnect; actual Mac tunnel enrollment remains an owner verification step.
- Optional real FFmpeg video fixture tests verify metadata, JPEGs returned as MCP image content, audio and approximate scene analysis. They skip explicitly if compatible FFmpeg is unavailable; install current FFmpeg with `fd:` support for full media tests. Offline Whisper CLI wrapper uses a synthetic transcription fixture, not an installed model.
- Missing workspace isolation, revocation and text excerpt pagination regressions.

## v0.2.1 browser regression

The loopback dashboard uses `Referrer-Policy: same-origin`; authenticated same-origin browser forms preserve their Origin header. A missing/null Origin is accepted only with explicit browser-managed `Sec-Fetch-Site: same-origin`, valid owner authentication and CSRF. Cross-site/same-site or mismatched Origin and stale or absent authorization remain refused. The Chromium test submits a real HTML registration form and changes access policy. To exercise it locally, install optional Playwright, then point `COMPCOMMAND_TEST_CHROMIUM` to an installed Chromium/Chrome browser executable (or install Playwright Chromium). The Ubuntu Python 3.12 CI job runs this test with an actual browser. No browser dependency is required for CompCommand runtime.

## v0.3.0 project wizard and combined launcher

- Browser setup wizard registers a bounded owner-selected folder, reviews file access, media configuration and fixed tasks, then saves only after explicit confirmation; existing configuration is preserved unless intentionally changed.
- Replayed, stale and forged approvals, duplicate/overlapping workspace roots, invalid executable paths, and disallowed build variables are refused.
- Real Chromium verifies guided project registration and local automatic sign-in; HTTP tests verify token replay/expiry, origin, cookie host binding and CSRF. Fake tunnel tests exercise one-command startup, normal exit, and Ctrl+C without enrolling or contacting a real tunnel.

### Visual control regression
The default suite tests the actual loopback owner dashboard authorization and
private broker, expiry and revocation, URL/operation validation, and a fake Mac
Accessibility adapter. To run the optional real Chromium fixture:
```sh
COMPCOMMAND_TEST_VISUAL_BROWSER=1 COMPCOMMAND_TEST_CHROMIUM=/path/to/chrome \
  python -m unittest discover -s tests -p test_visual.py -v
```
The fixture expressly permits just its disposable local test page; real
sessions never permit loopback. It checks screenshot JPEG, clicks, ordinary
text, password field refusal and unapproved navigation. On the physical Mac,
test the visible browser, manual login while paused, stop and expiry, then
open TextEdit, authorize macOS Accessibility, inspect/press/modify supported
controls and stop. Never perform native tests on real personal documents.
