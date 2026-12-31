# B3 · Check a reported change against the selected material

[Issue #5 and bilingual plan](https://github.com/deer-flow/deerflow-extension-research-evidence/issues/5#issuecomment-8237994528) · [B2 upload instructions](b2-source-mapping.md) · [Host findings](b0-capability-matrix.md)

**Use public synthetic material only.** DeerFlow receives the entire file. Its sharing and import paths can expose content outside an extension selection. See the [Stage D reproducer](https://github.com/bytedance/deer-flow/issues/9754#issuecomment-8215118294). This pilot uses one Gateway worker, local POSIX storage, SQLite, the built-in `read_file` and the pinned DeerFlow 2.3.0-dev host with Extension API 0.2.16.

## Try a study

1. Follow the [B1 deployment instructions](b1-capture.md#deployment). Set the keys below on the existing operator-controlled entry. Restart the Gateway. Both optional switches default to off. The Gateway ignores `claim_checks` when `controlled_uploads` is off.
2. Sign in, choose **Research evidence → Upload for this study** and select [weekly.md](b2-source-mapping.md#reproducible-example). Select the team A and team B data rows with their context. Only select sources you want considered. A study can distinguish different copies of a file by upload order (`S1` through `S4`).
3. Check **Check numerical claims in the final answer / 核验最终答复中的数值论点** and consent for this study. Ask for a comparison of both weeks with the exact claims repeated in the candidate table. The extension adds formatting guidance to the same request. It registers no model tools and makes no additional model calls.
4. Keep the initiating page open for live corrections. The owner must subscribe before the lead stops. Up to 32 comparisons can be collected once, including across short polling gaps. Each shows the report's character range (one-based, inclusive), source lines and units. The page clears the numbers after one minute or at study expiry, whichever comes first. History shows only the summary.
5. Inspect the counts for **source location**, **inputs**, **draft arithmetic**, **source arithmetic** and **meaning** separately. A completed check can have findings. Meaning remains unreviewed.

```yaml
config:
  enabled: true
  controlled_uploads: true
  claim_checks: true
  storage_dir: /var/lib/deerflow-private/research-evidence
```

## A deliberately wrong report

This is an example of the model's final Markdown, including the candidate table. The [scripted Gateway test](../tests/integration/gateway_b3.py) supplies deterministic reports to exercise these outcomes. A live model can choose a different format.

```text
甲组平均响应时间由第1周的10分钟降至第2周的6分钟，下降40%。

| Claim ID and text | Type | Scope | Source, locator and exact passage | Relation | Calculation | Excerpt check and evidence gap |
| --- | --- | --- | --- | --- | --- | --- |
| C1 · 甲组平均响应时间由第1周的10分钟降至第2周的6分钟，下降40%。 | calculation | 甲组，平均响应时间，第1周至第2周，分钟 | S1 第5行 | supports | 基准=10分钟，本期=6分钟，百分比变化=−40% | 未审 |
```

The source's 8 is on line 5, column 13, bytes `[101,102)` under 第2周. The draft's 6 occupies `[23,24)` in the sentence. Report offsets count Unicode code points from zero. File coordinates keep the [B2 conventions](b2-source-mapping.md#capabilities-and-limits). Both ranges exclude the end.

| Report | Draft calculation | Source calculation | Expected diagnosis |
| --- | --- | --- | --- |
| 10 → 6, down 40% | −40% | −20% | Wrong current input, internally consistent |
| 10 → 8, down 40% | −20% | −20% | Draft arithmetic error |
| 10 → 8, down 20% | −20% | −20% | No numerical discrepancy |
| 20 → 16, down 20% | −20% | −20% | Both inputs differ despite matching rates |
| 10 → 6, down 30% | −40% | −20% | Both transcription and arithmetic errors |
| Down 40% with no supplied operands | Unavailable | −20% with a unique scope | Result differs, cause unknown |
| 10 → 6, down 40%, second cell clipped | −40% | Unavailable | No conclusion about the source value |

## Accepted structure

- Name the subject and metric in the numerical sentence. Repeat the exact claim in the report and first column. Use a local ID followed by a middle dot and the sentence. Each occurrence has its own range. Multiple rows can associate one claim with supporting, contradicting, qualifying or contextual passages. Keep the same claim text, type, scope and calculation when repeating an ID. Do not count copied files as independent corroboration.
- Only `supports` rows supply the source calculation. The other relations keep their own evidence links. A `contradicts` row for a different team does not block the calculation. If a unique pair for the same subject, metric, periods and unit has different values, the result includes `counterevidence_conflict`.
- The report may contain up to 128 numerical or table-linked sentences and 128 candidate rows. Each repeated occurrence counts. Ordinary unlinked prose without digits is skipped. A mapped qualitative claim still receives a link check. The overall limits are 128 KiB, 4,096 lines, 4,096 characters per line and 256 combined occurrence-to-row entries.
- The [candidate Stage A reference](https://github.com/xypw/deer-flow/blob/5b76cfb3b62d9b9e975561344a7693a3c54342af/skills/public/deep-research/references/claim-evidence.md) is a compatibility target. No script or Skill installation is needed. Use the seven pipe-delimited columns with leading and trailing pipes. English template headers and compact Chinese headers `论点 | 类型 | 范围 | 来源 | 关系 | 计算 | 缺口` are supported.
- Use scope `subject; metric; baseline period; current period; unit`. A sixth field can name the population for dated geographic counts. Semicolons keep dates such as `April 1, 2010` intact. The Chinese compact form above also works. Give the selected file slot and preferably a line, such as `S1 line 5`. A quotation in backticks or double quotes is checked separately against complete visible fragments. Quoted numbers do not decide which candidate wins.
- Use whole words for Latin-script subjects and metrics. Explicit weeks, years and dates must agree with the scope. For example, `2010 to 2020` can identify the two Census Day dates below. `2000 to 2020` and `April 2, 2010 to April 1, 2020` conflict with those dates.
- Give each quantity a role and a simple unit. Both `from 10 minutes to 8 minutes` and `to 8 minutes from 10 minutes` assign the same roles. Named periods can also supply roles. For an explicit arrow pair the scope supplies the unit. A calculation row may state `baseline=10 minutes; current=6 minutes; change=-40%`. End each field at its delimiter. Expressions such as `10 minutes * 2` and compound units such as `minutes per hour` leave gaps.
- State a sign or direction, for example `−20%`, `down approximately 20%`, `a reduction of 20%`, `a 20% decrease`, `降幅为20%`, `下降了约20%`, `grew 7.4%` or `增长7.4%`. A bare unsigned rate without a direction or an unclear operand order leaves the calculation unresolved.
- Compare the candidate result and the sentence at the coarser precision, so `down 20%` agrees with `−20.0%`. Both independent calculations still use the precision in the sentence. Absolute differences use the magnitude and check direction separately. For example, `a reduction of 2 minutes` agrees with `difference=2 minutes` and conflicts with `an increase of 2 minutes`. Signed percentage change uses `100 × (current − baseline) / baseline` with a strictly positive baseline. Use finite decimal tokens with up to 24 integer and 12 fractional digits, optionally with valid thousands grouping. Compare exact rational values and round just once, ties to even, at the reported precision. No implicit unit conversion.
- Table binding requires a matching row, metric, unit, separator and period headers on the same table revision. Simple prose can use two complete lines such as `甲组第1周平均响应时间为10分钟。` and `甲组第2周平均响应时间为8分钟。`. For the Stage A week-before and following-week sentence use periods `before; after`. For the dated population example select the geography statement, header, delimiter and numeric rows as B2 text. Use `US; resident population; April 1, 2010; April 1, 2020; people`. Other statistical populations need their own data.
- This is a bounded grammar. Unsupported structures, missing tables, unrelated passages, draft-only quotations, unresolved combinations, unit conflicts and weak revision evidence leave explicit gaps. Numerical checking cannot determine causation, source authenticity, exhaustive coverage of prose or whether a model correctly classified a counterargument.

## Access and lifecycle

B3 confirms the last lead response using the authorized run status, its paged journal and an idle checkpoint. The message ID and the exact UTF-8 digest must agree. Hidden, interrupted, length-limited or tool-calling answers cannot be promoted. Documents referenced by a file link are outside this path. Only the B2 finalizer supplies source fragments. Every required target and context fragment needs a `full_visible` observation. The journal is never a substitute for missing tool text.

The session action `start_study` accepts `claim_checks: true` on the controlled form. The choice is bound to the request fingerprint. The first authorized `wait_for_checks` must arrive before lead stop. An eight-second poll timeout preserves the subscription. Only the same owner, study and original request ID can resume it. Once the check commits, the Gateway holds the comparisons in memory for up to five seconds. Delivery rechecks the run and report. Collection, cancellation, deletion, expiry or shutdown clears the result. A lost response after collection cannot be replayed. Late subscribers and `get_study` receive only status, counts and reasons.

Studies are checked independently. The journal reader requests up to 2,000 events per page with a 2,048-event total limit. If both a result write and its failure update fail, the next successful cleanup marks the abandoned check failed. The owner can delete a finished study's retained checks even when capture was incomplete, conflicted or truncated.

The local v3 ledger keeps the confirmed revision, positions, keyed dependency fingerprints and categorical findings. It does not duplicate the report, source quotations or calculated numbers. Rule changes, a moved checkpoint or a changed message invalidate old summaries. A new run does not inherit an old result. A failed check does not roll back successful capture. Pending checks after a restart remain blocked. Selection, deletion and the original 24-hour study deadline also govern the index. A local delete cannot retract host files or shares. Disable `claim_checks` to stop new checks. Before reverting to an older v2-only package, restore an appropriate backup or use a separate empty private directory.

**Practice resolving ambiguous sources** is a separate, signed-in exercise. A fresh one-hour grant exposes two built-in public pairs only. Compare the draft's −40% with −20% or −10%, confirm one choice, then change it. Each write rechecks ownership, expiry, the expected revision and the server's candidate IDs. The audit stores the prior choice, new choice, reason, actor and timestamp. Revoking the exercise or starting another one clears the previous grant and history. User uploads cannot be opened through these actions. Historical uploads remain `access_unverifiable`. A real provider with read-time authorization is needed for post-run rebinding of private passages.

## Verification

Run `bash scripts/test-locked-host.sh` and [the bilingual browser suite](b1-capture.md#verification). To include authenticated headless Chrome in an installed environment, use the [B2 browser setup](b2-source-mapping.md#verification) with `B2_BROWSER=1` and the pytest selection `tests/integration/test_b2.py -k 'claims or default'`. This exercises the actual installed assets and signed-in Gateway via TestClient. It does not measure autonomous model accuracy or a multi-worker deployment.
