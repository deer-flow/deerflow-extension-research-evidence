# B1 · Opt-in research evidence capture

[Issue #3 and the bilingual implementation plan](https://github.com/deer-flow/deerflow-extension-research-evidence/issues/3#issuecomment-8216286235) · [B0 matrix](b0-capability-matrix.md) · [Stage B](https://github.com/bytedance/deer-flow/issues/9752)

B1 records which selected passages survived tool processing in one authenticated lead run. It never issues a verified report. Use only public synthetic data, including in your question. [Stage D](https://github.com/bytedance/deer-flow/issues/9754#issuecomment-8215118294) tracks a host sharing issue. The host journal and an imported share can retain tool text omitted from the model input. Removing an extension record does not erase host messages, uploads or imported copies.

## Deployment

Use the [operator configuration](../README.md#operator-configuration) on the [reviewed host](../.github/deerflow-compatibility.toml) with Extension API 0.2.16, authenticated browser sessions, one Gateway worker, a local POSIX sandbox and the built-in `read_file` tool. The extension ships no new model tools or Skill. No changes to the chat composer, Gateway or Harness are required.

- The outer `enabled` controls package loading. `config.enabled: true` separately enables the B1 page, service and hooks. An empty configuration leaves capture off, as in the B0 test setup. Restart the Gateway after installing the wheel or changing its configuration.
- Choose an absolute `storage_dir` owned by the Gateway user. The service creates it with mode 0700. Keep it outside the application checkout, thread directories, uploads, outputs, static assets, exports and sandbox mounts. A POSIX lock rejects a second writer using the same directory. The operator must keep dispatch on one worker. Remote sandboxes and multiple workers are outside this pilot.
- The directory contains `studies.sqlite3`, a local key for keyed request fingerprints, and a worker lock. Keep the key with this installation. Study expiry is checked on read and cleanup runs on startup and every minute. Live candidate text stays in memory. Logical deletion cannot guarantee removal from external backups.

## Try it

1. Sign in, open **Research evidence / 研究证据**, select Q1 and Q2, and ask “How did the number of requests change across the two quarters?” Check **Enable evidence mapping for this run only / 本次研究启用证据映射** and start.
2. The server imports `quarter-v1` into a new thread. The synthetic sample has 10 requests in Q1 and 8 in Q2. The model chooses how to answer. A full, unmodified read can cover both passages. If the model never reads the sample, the extension cannot infer coverage from the answer.
3. Watch the selected and covered counts. Open the conversation to see the answer. Ordinary follow-ups, resumes, child tasks and copied threads do not inherit this study. Start a fresh study for another capture.
4. Cancelling closes the extension queue immediately after authorization. The host interrupt is a separate request and may complete later. The plugin does not delete the host thread.

## Actions and identity

The page calls the plugin dispatcher under `/api/plugins/research-evidence/actions/`. All actions require a host-stamped browser session, a non-internal principal, an enabled plugin and a scoped `AgentRuns` handle. The server owns all resource IDs, paths, execution keys, permissions and retention settings.

| Action | Input | Behavior |
| --- | --- | --- |
| `start_study` | `request_id`, explicit `opt_in=true`, `question`, `fixture_id=quarter-v1`, nonempty subset of `q1`, `q2`, `period` in `selected` | Reserve one study per principal and request ID. Retry the identical payload after lost acknowledgement. A changed request conflicts. A run of uncertain admission is never automatically resubmitted. |
| `get_study` | `study_id` | Recheck ownership and known run access. Return metadata only. Missing, expired and inaccessible studies are unavailable. |
| `cancel_study` | `study_id` | Discard candidates and any committed excerpts, reject late writes and request a host interrupt for an active confirmed run. Remember cancellation if the acknowledgement is delayed. |

The action persists its intent and the import receipt binding before starting the run. A thread ID locates a pending admission. The lead callback verifies `TaskInfo` and calls `validate_artifact_source` using the initiating principal's plugin-scoped execution key. Only a validated lead may stage data before the action receives the run ID. Both paths must agree before any excerpt is written. A rejection records only a sanitized code when the run is attributable. Process-local handles are never serialized.

## Capture contract

- The middleware runs at `AgentScope.LEAD` and `Placement.TOOL_VISIBLE`. Both wrappers invoke the downstream handler once, preserve the result object and propagate downstream exceptions. A failure inside the extension cannot retry a tool. The task store and runtime must agree on the run, thread and task. The first successful eligible result supplies the server-owned thread incarnation. Missing or changed identity prevents retention.
- Only the pinned built-in `read_file` adapter is supported. Match the registered upload path, range, successful result, selection, and exact unique visible passage. Handle direct `ToolMessage` and reduced `Command` writes, including deletion. Text comes from the visible result. The fixture checks it without filling in omitted text. File references, raw logs and tool artifacts never supply passages.
- The unique study binding covers principal, thread incarnation, run and lead task. Inside it use the stable result message ID and the fixture line ordinal. A call ID only matches a request. Missing message IDs produce a gap because this observation point supplies no independently bound durable event sequence. Replays do not consume capacity. Diverging visible digests for one identity quarantine both versions. Coverage counts distinct selectors even if multiple messages read the same line.
- At most 16 studies can be pending. Each task has a keyed, bounded in-memory queue with 64 results, 64 excerpts, 2 KiB per excerpt and 64 KiB of total UTF-8 excerpt text. Across tasks this caps staging at 1,024 excerpts and 1 MiB. Admission expires after five minutes. A sealed batch is flushed through one SQLite writer. No network or disk waits occur on the tool path.
- Before persisting, recheck the run, successful persisted stop, acknowledgement, current authorization, deadline and cancellation. A nonempty checkpoint `next` or interrupts can veto retention. The mutable checkpoint never attests report finality. A restart abandons pending batches and records `restart_gap`. Committed rows expire 24 hours after registration. The request deduplication window ends with the study.
- `studies` stores identity and scope, `observations` stores result metadata, `fragments` holds minimal selected passages and `gaps` records distinct reason codes. The extension does not store the question, full result, model reply, raw exceptions or credentials.

| Result | Interpretation |
| --- | --- |
| `complete` | All selected passages were covered without known gaps. |
| `partial` | Some authorized text was retained, with missing selections or other gaps. Check `reason_codes`. |
| `truncated` / `over_budget` | Host clipping or externalization, or an extension limit. No hidden bytes are reconstructed. |
| `incomplete` / `no_match` / `conflict` | Missing proof, no matching passage or divergent results. |
| `cancelled` / `paused` / `interrupted` / `failed` | Capture stopped. No candidate text should survive. |

`run_status`, `capture_status` and `verification_status` are independent. B1 always returns `unverified`. File revision and line mapping belong to B2, report and claim verification to B3, and provider-specific authorization to B4.

## Verification

Run [the isolated build and test recipe](../README.md#reproduce-b0) with the pinned host. The B0 fixture keeps the package inert. The B1 scenarios install the wheel in a clean interpreter, enable only the real plugin, and use the real Gateway, signed-in sessions, CSRF, SQLite, sandbox and lead graph with a scripted model. No external model or knowledge provider is needed.

| Issue #3 criterion | Regression coverage |
| --- | --- |
| 1. One authorized lead | `tests/test_registration.py`, `tests/test_service.py` and `tests/integration/test_b1.py` cover non-session calls, reordered callbacks, wrong identity, cross-user actions and ordinary follow-ups. |
| 2. Identity and replay | `tests/test_observer.py` and `tests/test_service.py` cover repeated call IDs, conflicting digests, duplicate admission and recovery. The Gateway test restarts the process and reuses a deleted thread ID. |
| 3. Completeness and cleanup | Default and forced-budget reads compare actual model input with persisted fragments. Tests cover quotas, cancellation, pending checkpoints, length caps, expiry and SQLite rollback. |
| 4. Transparent execution | Sync and async handlers retain object identity and propagate graph control and cancellation. A scripted short reply needs one model call and zero tools. |

The optional browser contract tests use Node, Playwright from the DeerFlow frontend, and headless Chrome. They mount the shipped page in a shadow root with simulated action responses for two locales, retries, polling and cancellation. They run separately from the real Gateway tests. Set `B1_UI_DIR` to the installed package's `ui` directory to test a wheel. Omit it to test the source tree.

```sh
NODE_PATH=/path/to/deer-flow/frontend/node_modules B1_CHROME_CHANNEL=chrome node --test tests/ui.cjs
```
