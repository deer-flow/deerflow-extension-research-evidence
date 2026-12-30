# B2 · Map controlled uploads to visible source passages

[Issue #4 and bilingual plan](https://github.com/deer-flow/deerflow-extension-research-evidence/issues/4#issuecomment-8219225986) · [B0 matrix](b0-capability-matrix.md) · [B1 lifecycle](b1-capture.md#capture-contract) · [B3](https://github.com/deer-flow/deerflow-extension-research-evidence/issues/5)

Use public synthetic material only. A study thread receives the entire uploaded file. Selection limits the excerpts the extension retains. The [Stage D sharing reproducer](https://github.com/bytedance/deer-flow/issues/9754#issuecomment-8215118294) shows why even omitted tool text can be exposed in a native share or an imported copy. This also applies to the question. No private data, external model or knowledge service is needed for the tests below.

## Operating limits

Use [the B1 deployment](b1-capture.md#deployment) with a signed-in browser, one Gateway worker, a local POSIX sandbox, SQLite and the built-in `read_file`. The reviewed host is [DeerFlow 2.3.0-dev at 9e30379a](https://github.com/bytedance/deer-flow/commit/9e30379a5581e3fa4c3b468732de9edc9f1b3ddb) with Extension API 0.2.16. Set the following keys under the existing operator-managed plugin entry and restart the Gateway. The uploads flag defaults to false. Leave it off for the original sample and five B1 actions.

```yaml
config:
  enabled: true
  controlled_uploads: true
  storage_dir: /var/lib/deerflow-private/research-evidence
```

1. Sign in and open **Research evidence / 研究证据**. Choose **Upload for this study / 本次上传**. Pick one to four nonempty UTF-8 `.txt` or `.md` files, at most 2 MiB each. Mark converted Markdown explicitly.
2. Place the cursor on a line and choose **Add text / 选取文字** or select a complete phrase. Multiline selections authorize whole lines. For a Markdown data row, choose **Add table row / 选取表格行**. To change the context setting for a row, adjust the checkbox and add that row again. The latest selection replaces the earlier one.
3. Ask a question, check the single-run consent box and start. The page sends original bytes only after consent. Use **Stop upload / 停止上传** before dispatch to discard the batch. Use **Cancel research / 取消研究** after admission. If the host may have written a file before admission failed or was cancelled, the page warns that a copy may remain, even if the first import never returned a valid receipt.
4. Inspect the three counts. The denominator is the number of unique selected text spans and data cells. Context fragments such as headers are dependencies. The counts measure visible values, complete context and sufficient revision evidence separately. `capture_status=complete` alone cannot establish that a claim is correct. `verification_status` stays `unverified`.
5. **Delete excerpts / 删除片段** erases local excerpts, observations, references, sources and gaps. The owner can do this after thread deletion or ID reuse. Deletion and cancellation retain the original selection count and a small idempotency record until expiry. They clear the individual target IDs. Host uploads, conversation history, logs and imported copies have separate lifetimes.

## Reproducible example

Save the following as `weekly.md` with UTF-8, no BOM, LF endings and one final LF. Its 126 bytes have SHA-256 `d43cb77eed7b7a928423caf1b0b90dc83fd75a3c22c08b46702bcec595f0974b`.

```text
# 平均响应时间（分钟）

| 组别 | 第1周 | 第2周 |
| --- | --- | --- |
| 甲组 | 10 | 8 |
| 乙组 | 10 | 11 |
```

Select line 5 with context. A successful unmodified full read covers both values. The `8` is on line 5 in code-point columns `[13,14)` and bytes `[101,102)`. Its header is `第2周` on line 3 in columns `[14,17)` and bytes `[55,62)`. The other `10` on line 6 cannot supply the baseline for line 5. Selecting only team A leaves the team B row out of the ledger. A draft saying “10 to 6, down 40%” cannot supply the missing `8`. Transcription checks and recomputation belong to B3.

## Capabilities and limits

| Path | What the pilot can establish | Limits |
| --- | --- | --- |
| Ordinary chat upload | The Gateway test uploads, lists, replaces or resubmits, and deletes the same named synthetic input. Upload and list metadata lack a revision digest. | No background scan. `start_study` rejects ordinary upload IDs and paths with `unverifiable_upload`. Select a local copy to begin a new study. This cannot retroactively validate a historical read. |
| Controlled full read | Unique server aliases, receipt paths, original sizes and SHA-256 digests. A successful untransformed full result matching all admitted bytes yields `full_visible`. | A supplied mark must agree. A successful start alone proves only pre-run admission. |
| Ranged or clipped read | A unique visible window and matching `deerflow_read_mark` yield `window_correlated`. A missing mark on a range gives `read_revision_unproven`. A conflicting revision withdraws all candidates for that source. | The host computes the mark with a separate full read under a cooperative lock. A writer outside that lock could swap the file. Correlation alone is insufficient for an automatic B3 finding. |
| Conversion | A user-declared `derived_text` source has its own version and coordinates. | No reconstruction of the original PDF, document or spreadsheet positions. |
| Replay | Owner-scoped counts and fixed reason codes. An inaccessible study is unavailable. | Extension API 0.2.16 checks keyed runs and reads output artifacts. It cannot recheck historical upload existence, deletion, revision and current grants. `access_unverifiable` blocks excerpt replay, reverse lookup, export and cross-study reuse. Never probe by reimporting. Host deletion notifications and automatic immediate erasure are unavailable. |

Only explicit, uniquely located selections qualify. Use simple pipe tables with leading and trailing pipes, a unique header row, a delimiter row, one row-label column and adjacent values. Use a preceding ATX title with a parenthesized unit as in the example. The parser looks back at most 256 rows. Unsupported structures such as escaped pipes or potentially fenced tables fall back to a text span with `missing_structure`. A selection that excludes context and cannot isolate data cells is rejected. Browser offsets are converted from UTF-16 to Unicode code points. Lines and columns are one-based, byte offsets and visible text offsets are zero-based. Stored spans exclude the end. Host read ranges include the end line. LF, CRLF, mixed endings, final newlines and BOM are preserved in original coordinates. Lone CR, NUL, malformed UTF-8 and empty selections are rejected.

## Session contract and lifecycle

Only the extension's signed-in page uses the actions. The extension registers no model tools. Every action checks the deployment switch and the session principal. No browser-provided owner, thread, host path or receipt participates in admission.

| Action | Input and effect |
| --- | --- |
| `begin_upload` | `request_id`, `opt_in=true` and `files`. Each slot has `type` (`txt` or `md`), raw `size`, optional `derived` and nonempty `selections`. A selection specifies `kind=text` and `line`, with optional `end_line` or a pair of `start_column` and exclusive `end_column`. Use `kind=table` with `line` and optional `context` (default true) for a data row. Receives batch and ordered source IDs. |
| `append_upload_chunk` | `batch_id`, `source_id`, zero-based `index` and Base64 `data`. Send 128 KiB chunks except for the last one. Identical retries return the next index. Reject changed, out-of-order and oversized data. A UTF-8 character can span chunks. |
| `seal_upload` | `batch_id`. Recheck the assembled bytes and selections, then compute the server manifest and sparse line index off the event loop. No excerpt is produced at this step. |
| `start_study` | `request_id`, `opt_in=true`, `question` and `batch_id`, or the existing B1 fixture form. Reserve by owner and request fingerprint. One dedicated thread, unique aliases even for identical filenames and contents, one run with all original verified receipts. The prompt contains the question, paths and line numbers. Retry the same request after a lost acknowledgement. |
| `discard_upload` | `batch_id`. Release unconsumed memory. A running study uses `cancel_study`. |

Only the first start attempt owns the sealed buffers during reservation. Cancelling a duplicate leaves those buffers intact. A rejected reservation releases them on the server. After a rejection or expiry, retry with the files still selected. Editing the form discards the old batch before the next upload begins. If a response is lost, retry without editing to reuse the original request and batch.

The host accepts up to 256 KiB JSON per action with a 30-second handler timeout. Reserve up to 8 MiB of original data per unused batch, one such batch per user. The process limits original bytes and packed sparse indexes to 64 MiB and 32 batch slots. Index every 128th line and retain selected coordinates. Temporary processing allocations and the host's own copies count separately. Batches expire five minutes after creation. Abandonment, timeout, cancellation, rejection, stop and shutdown release private buffers. Restart marks unfinished studies with `restart_gap`. B1's independent five-minute capture deadline, 16 pending studies and 24-hour expiry still apply.

The observer accepts only a bound lead task and the exact built-in reader. It validates tool success, tool metadata, receipt path, effective range, result ID and the ordered transform trail. It never issues a second tool call. A tool-level `partial_success` cannot support a passage. Budget middleware clipping after success can support complete anchored units. Only the raw sample of a recognized external preview is eligible. A synopsis, pointer, journal or model output cannot supply text. The observer scans at most 128 KiB per result or source window. Large files may require bounded ranges. The retention limits are 64 observations and 64 excerpts per study, 2 KiB per fragment and 64 KiB total. Shared headers consume capacity once.

The SQLite migration preserves B1 records and deletion receipts without backfilling proof. The writer checks identity, authorization, cancellation, expiry, acknowledgement, persisted stop and checkpoint state. `study_sources` and `study_targets` map each selection. `source_reads` binds result metadata. `source_fragments` and `visible_spans` keep minimal quotes and each supporting message. `target_gaps` and `coverage` account for missing roles, lost operands and weak evidence. A conflicting replay drops the affected message's links. A changed version quarantines the source. A mismatched task invalidates the capture.

For B3, the finalizer returns a short-lived `StudyEvidence`. Resolve a fragment only within the same access reference, expected revision and target ID. Each visible span preserves its message ID, half-open offsets, revision basis and transform fingerprint. Context is limited to authorized visible fragments from that source, revision and table, with the weakest applicable read basis. Require sufficient version evidence and complete roles before calculating. There is no historical excerpt endpoint.

## Verification

Run `bash scripts/test-locked-host.sh` from the extension root for the installed wheel, B0/B1 regressions and B2 Gateway scenarios. Run the [browser suite](b1-capture.md#verification) for both locales. Tests use synthetic markers, the pinned host, real login, CSRF, SQLite, sandbox and a scripted model. Only the test driver observes raw records.

To also connect headless Chrome to authenticated in-process Gateway actions, install Chrome and the same Playwright dependency as the browser job. In a matching host environment with the current wheel installed, run the following from the extension root. The browser request bridge serves the actual installed assets and forwards requests to the signed-in TestClient without opening a listener.

```sh
export DEERFLOW_BACKEND=/path/to/deer-flow/backend
export NODE_PATH=/path/to/deer-flow/frontend/node_modules
B2_BROWSER=1 "$DEERFLOW_BACKEND/.venv/bin/python" -B -m pytest -p no:cacheprovider -qs tests/integration/test_b2.py -k default
```

| Scenario | Expected observation |
| --- | --- |
| Two identical files, different selected teams | Four values, four complete contexts and four full-revision matches. Paths and row labels remain independent. |
| Only the data row | Two visible values, no complete context or full-revision proof. Explicit missing headers and units. |
| Replace the header before reading an unchanged row | Revision conflict, zero retained values for that source. |
| Append a line after a full read, then read only the new line | A changed read mark withdraws the earlier excerpts even though the new line falls outside the original index. |
| Disable the host mark for a ranged read | Zero retained values and a revision gap. |
| Force clipping or externalization | One of two selected lines survives. The hidden marker and visible unselected tail never enter the extension store. |
| Four files of 2 MiB | All imports succeed. Four row reads cover eight cells with limited evidence. |
| Signed-in browser | The small report has full context. The two-chunk file exceeds the host full-read limit and yields an explicit partial-result gap. |

The unit suite additionally covers owner and thread isolation, phrase boundaries, overlapping positions, malformed input, replay conflicts, cancellation, expired batches, interrupted indexing, withdrawal of authority, migration, database rollback and owner deletion. The B1 ordinary follow-up regression still checks that short answers add no calls.
