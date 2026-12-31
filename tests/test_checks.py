"""B3 deterministic cases, independent of the model and Stage A installation."""

import hashlib
import json
from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_observer import ROW, WEEKLY

from deerflow_extension_research_evidence import checks
from deerflow_extension_research_evidence.arithmetic import (
    DIFFERENCE,
    PERCENT,
    Inputs,
    Statement,
    compute,
)
from deerflow_extension_research_evidence.bindings import Fact, Pair, candidates
from deerflow_extension_research_evidence.claims import parse, scope_for
from deerflow_extension_research_evidence.mapping import Evidence, StudyEvidence
from deerflow_extension_research_evidence.positions import Index, targets
from deerflow_extension_research_evidence.reports import (
    Report,
    Unconfirmed,
    confirm,
    read_report,
)

SCOPE = ("alice", "study", "thread", "incarnation", "run", "task")
METRIC = "甲组，平均响应时间，第1周至第2周，分钟"
SENTENCE = "甲组平均响应时间由第1周的10分钟降至第2周的6分钟，下降40%。"
HEADER = """| Claim ID and text | Type (observation / calculation / inference) | Scope (population, period, metric) | Source, locator and exact passage | Relation (supports / contradicts / qualifies / context) | Calculation: inputs, formula, result | Excerpt check and evidence gap |
| --- | --- | --- | --- | --- | --- | --- |"""


def evidence(*sources):
    out = []
    revisions = {}
    for i, (text, selections) in enumerate(sources or [(WEEKLY, [ROW, dict(ROW, line=6)])]):
        raw = text.encode()
        name = f"source{i}"
        revisions[name] = hashlib.sha256(raw).hexdigest()
        for t in targets(Index(raw), name, selections, True):
            quote = raw[t.span.start_byte : t.span.end_byte].decode()
            out.append(
                Evidence(
                    (*SCOPE, name),
                    revisions[name],
                    "md",
                    t.id,
                    t.role,
                    quote if t.role != "separator" else "",
                    asdict(t.span),
                    ((str(i), 12, 12 + len(quote), "full_visible", "digest"),),
                    t.table,
                    t.column,
                    t.refs,
                    t.missing,
                    "full_visible",
                )
            )
    return StudyEvidence(tuple(out), ()), revisions


def row(
    sentence=SENTENCE,
    metric=METRIC,
    locator="S1 第5行",
    calculation="",
    kind="calculation",
    relation="supports",
    key="C1",
):
    return f"| {key} · {sentence} | {kind} | {metric} | {locator} | {relation} | {calculation} | 未审 |"


def report(sentence=SENTENCE, **kw):
    return f"{sentence}\n\n{HEADER}\n{row(sentence, **kw)}\n"


def run(text=None, data=None, live=None):
    text = text or report()
    ev, sources = data or evidence()
    ref = Report("checkpoint", "message", 8, hashlib.sha256(text.encode()).hexdigest(), text)
    return checks.evaluate(ref, ev, SCOPE, sources, b"test-key", live)


@pytest.mark.parametrize(
    "baseline,current,claimed,precision",
    [
        ("8", "7", "-12", 0),
        ("8", "5", "-38", 0),
        ("8", "9", "12", 0),
        ("8", "11", "38", 0),
        ("8", "7", "-12.5", 1),
        ("8", "5", "-37.5", 1),
        ("8", "9", "12.5", 1),
        ("8", "11", "37.5", 1),
        ("8", "7.000000000001", "-12", 0),
        ("8", "6.999999999999", "-13", 0),
        ("308,745,538", "331,449,281", "7.4", 1),
        ("10", "8", "-20.00", 2),
    ],
)
def test_exact_rounding(baseline, current, claimed, precision):
    statement = Statement(PERCENT, claimed)
    out = compute(statement, Inputs(baseline, current, "分钟", "minutes"))
    assert statement.precision == precision
    assert out.status == "match" and out.computed == claimed


@pytest.mark.parametrize(
    "a,b,reason",
    [
        (None, "1", "missing_baseline"),
        ("1", None, "missing_current"),
        ("0", "8", "zero_baseline"),
        ("-1", "2", "negative_baseline"),
        ("1e2", "2", "invalid_number"),
        ("1,23", "2", "invalid_number"),
        ("8", "x", "invalid_number"),
        ("1", "1" * 25, "invalid_number"),
    ],
)
def test_unsupported(a, b, reason):
    assert compute(Statement(PERCENT, "20"), Inputs(a, b, "kg", "kg")).reason == reason


def test_difference_has_direction_but_no_denominator():
    a = Inputs("0", "8", "people", "people")
    assert compute(Statement(DIFFERENCE, "8", 1), a).status == "match"
    assert compute(Statement(DIFFERENCE, "8", -1), a).status == "mismatch"
    assert compute(Statement(PERCENT, "+20", -1), Inputs("10", "8", "kg", "kg")).reason == "direction_conflict"
    assert compute(Statement(DIFFERENCE, "2"), Inputs("10", "8", "kg", "minutes")).reason == "unit_conflict"
    assert compute(Statement("exec", "4"), a).reason == "unsupported_formula"


@pytest.mark.parametrize(
    "base,current,change,expected",
    [
        (10, 6, 40, {"current_miscopied", "source_disagrees"}),
        (10, 6, 30, {"current_miscopied", "source_disagrees", "calculation_error"}),
        (10, 8, 40, {"source_disagrees", "calculation_error"}),
        (10, 8, 20, set()),
        (20, 16, 20, {"baseline_miscopied", "current_miscopied"}),
    ],
)
def test_diagnoses(base, current, change, expected):
    sentence = f"甲组平均响应时间由第1周的{base}分钟降至第2周的{current}分钟，下降{change}%。"
    result = run(report(sentence))
    assert not result["gaps"]
    [r] = result["records"]
    assert set(r["findings"]) == expected
    assert r["semantic_review"] == "unreviewed"
    assert r["bindings"][0]["current"]["bytes"] == [101, 102]
    assert r["bindings"][0]["baseline"]["bytes"] == [96, 98]
    assert r["bindings"][0]["current"]["columns"] == [13, 14]
    assert sentence[slice(*r["inputs"]["current"])] == str(current)
    assert "甲组" not in json.dumps(result, ensure_ascii=False)


def test_different_inputs_identical_rates():
    pair = Pair(Fact("a", (), "10", 0, 2), Fact("b", (), "8", 0, 1), "min")
    out = checks.compare(Statement(PERCENT, "40", -1), Inputs("10", "6", "min", "min"), pair)
    assert (out.draft.computed, out.source.computed) == ("-40", "-20")


def test_no_draft_inputs_do_not_assign_blame():
    [r] = run(report("甲组平均响应时间第1周至第2周下降40%。"))["records"]
    assert r["draft_arithmetic"] == "not_checkable" and r["source_arithmetic"] == "mismatch"
    assert r["findings"] == ("source_disagrees",)


def test_same_metric_different_group_and_same_number():
    sentence = "乙组平均响应时间由第1周的10分钟增至第2周的11分钟，上升10%。"
    [r] = run(report(sentence, metric=METRIC.replace("甲", "乙"), locator="S1 第6行"))["records"]
    assert r["source_arithmetic"] == "match" and r["bindings"][0]["current"]["line"] == 6
    [r] = run(report(sentence))["records"]
    assert "subject_conflict" in r["gaps"] and not r["bindings"]


def test_multiple_relations_and_separate_occurrences():
    claim = "两组都变快。"
    text = "## 摘要\r\n" + claim + "\r\n\r\n## 正文\r\n" + claim + "\r\n" + HEADER + "\n"
    for relation, n in (("supports", 5), ("contradicts", 6), ("qualifies", 5), ("context", 6)):
        text += row(claim, kind="inference", relation=relation, locator=f"S1 第{n}行") + "\n"
    a, b = run(text)["records"]
    assert a["claim_revision"] == b["claim_revision"] and a["occurrence"] != b["occurrence"]
    assert text[slice(*b["occurrence"])] == claim
    assert {link["relation"] for link in a["links"]} == {"supports", "contradicts", "qualifies", "context"}
    assert len(a["links"][1]["targets"]) == 2 and a["semantic_review"] == "unreviewed"


def test_missing_table_conflict_and_embedded_examples():
    out = run("```md\n" + report() + "\n```\n" + SENTENCE)
    assert {"missing_table", "unmapped_occurrence"} <= set(out["gaps"])
    assert len(out["records"]) == 1
    assert out["records"][0]["draft_arithmetic"] == "match"
    orphan = run(report().replace(SENTENCE, "🧮 另一句话。", 1).replace("40%", "30%"))["records"][-1]
    assert orphan["gaps"] == ["orphan_row"] and orphan["draft_arithmetic"] == "not_applicable"
    assert not orphan["inputs"] and not orphan["findings"]
    assert "claim_conflict" in run(report() + row(calculation="本期=8分钟"))["gaps"]
    assert "table_body_conflict" in run(report(calculation="本期=8分钟"))["gaps"]
    text = report("🧮 " + SENTENCE, locator="S1 第5行 `8`")
    [r] = run(text)["records"]
    assert text[slice(*r["inputs"]["current"])] == "6"
    assert r["links"][0]["quote_check"] == "exact"
    assert "quote_mismatch" in run(report(locator="S1 第5行 `6`"))["gaps"]
    for locator in ("S1 第6行", "S0 第5行", "S1 line 0", "S99"):
        assert "locator_conflict" in run(report(locator=locator))["gaps"]


def test_budget_counts_linked_or_numerical_sentences_only():
    md = "Background. " * 130 + report()
    out = run(md)
    [item] = out["records"]
    assert not out["gaps"] and md[slice(*item["occurrence"])] == SENTENCE
    assert len(parse("1%。" * 128)[0]) == 128
    with pytest.raises(OverflowError):
        parse("1%。" * 129)
    with pytest.raises(OverflowError):
        parse("Note. " * 129 + report("Note.", kind="inference"))


@pytest.mark.parametrize("locator,conflict", [("S1 第6行", False), ("S2 第5行", True), ("S1 第5行", False)])
def test_numerical_support_and_counterevidence_remain_separate(locator, conflict):
    md = report() + row(relation="contradicts", locator=locator)
    data = evidence((WEEKLY, [ROW, dict(ROW, line=6)]), (WEEKLY.replace("| 8 |", "| 6 |"), [ROW]))
    live = []
    [r] = run(md, data, live)["records"]
    assert not r["gaps"] and r["source_match"] == "matched"
    assert r["draft_arithmetic"] == "match" and r["source_arithmetic"] == "mismatch"
    assert len(r["bindings"]) == 1 and live[0]["source"] == "-20"
    assert live[0]["unit"] == "min" and md[slice(*live[0]["occurrence"])] == SENTENCE
    assert r["links"][1]["targets"] and r["links"][1]["relation"] == "contradicts"
    assert ("counterevidence_conflict" in r["findings"]) == conflict
    assert r["links"][1].get("conflicting_inputs", []) == (["current"] if conflict else [])
    [alone] = run(report(relation="contradicts"), data)["records"]
    assert "missing_evidence" in alone["gaps"] and alone["source_arithmetic"] == "not_checkable"


def test_weak_or_incomplete_context_cannot_establish_revision():
    for ev, sources in [evidence((WEEKLY, [dict(ROW, context=False)])), evidence()]:
        if len(ev.fragments) > 2:
            ev = replace(
                ev,
                fragments=tuple(
                    replace(f, read_basis="window_correlated") if f.role == "unit" else f for f in ev.fragments
                ),
            )
        [r] = run(data=(ev, sources))["records"]
        assert r["source_arithmetic"] == "not_checkable" and r["draft_arithmetic"] == "match"
        assert not r["findings"] and not r["bindings"]
    ev, sources = evidence()
    with pytest.raises(ValueError):
        run(data=(ev, {"source0": "other"}))
    with pytest.raises(ValueError):
        run(data=(replace(ev, fragments=(replace(ev.fragments[0], access_ref=("bob",)),)), sources))


def test_ambiguity_cannot_be_broken_by_report_value_or_copied_quote():
    data = evidence((WEEKLY, [ROW]), (WEEKLY.replace("| 8 |", "| 6 |"), [ROW]))
    [r] = run(report(locator="weekly.md 第5行 `6`"), data)["records"]
    assert r["source_match"] == "ambiguous" and r["source_arithmetic"] == "not_checkable"
    assert len(r["bindings"]) == 2
    [r] = run(report(locator="S2 第5行"), data)["records"]
    assert r["source_arithmetic"] == "match"


def test_cross_passage_and_revision():
    a = "甲组第1周平均响应时间为10分钟。"
    b = "甲组第2周平均响应时间为8分钟。"
    lines = [{"kind": "text", "line": 1, "end_line": 2}]
    ev, _ = evidence((a + "\n" + b, lines))
    pair = candidates(ev, scope_for(METRIC))[0][0]
    assert pair.inputs() == Inputs("10", "8", "min", "min")
    ev, _ = evidence((a, [{"kind": "text", "line": 1}]), (b, [{"kind": "text", "line": 1}]))
    assert not candidates(ev, scope_for(METRIC))[0]


def test_stage_a_explicit_prose_and_dated_table_are_different_scopes():
    text = "For Team A, the mean build duration was 10 minutes in the week before the AI coding tool was introduced and 8 minutes in the following week."
    ev, _ = evidence((text, [{"kind": "text", "line": 1}]))
    pair = candidates(ev, scope_for("Team A; mean build duration; before; after; minutes"))[0][0]
    assert pair.inputs() == Inputs("10", "8", "min", "min")
    ev, _ = census()
    scope = scope_for("US; resident population; April 1, 2010; April 1, 2020; people")
    [pair], _ = candidates(ev, scope)
    assert compute(Statement(PERCENT, "7.4"), pair.inputs()).status == "match"
    assert compute(Statement(DIFFERENCE, "22,703,743"), pair.inputs()).status == "match"
    [r] = population()
    assert r["draft_arithmetic"] == r["source_arithmetic"] == "match" and not r["gaps"]
    assert not candidates(ev, replace(scope, metric="apportionment population"))[0]


def census():
    table = """Geography: the 50 states and the District of Columbia. Measure: resident population on Census Day.

| Census Day | People |
| --- | ---: |
| April 1, 2010 | 308,745,538 |
| April 1, 2020 | 331,449,281 |"""
    return evidence((table, [{"kind": "text", "line": 1, "end_line": 6}]))


def population(sentence="US resident population grew 7.4%.", qualifier=""):
    return run(
        report(
            sentence,
            metric="US; resident population; April 1, 2010; April 1, 2020; people",
            locator="S1",
            calculation=f"baseline=308,745,538 people{qualifier}; current=331,449,281 people; change=7.4%",
        ),
        census(),
    )["records"]


@pytest.mark.parametrize(
    "subject",
    ["Meanwhile the census showed resident population", "US nonresident population", "US resident populations"],
)
def test_scope_requires_complete_words(subject):
    [r] = population(f"{subject} grew 7.4%.")
    assert "scope_unconfirmed" in r["gaps"] and not r["bindings"]


@pytest.mark.parametrize(
    "period,valid",
    [
        ("between 2000 and 2020", False),
        ("in 2010–2020", True),
        ("from 2010 to 2020", True),
        ("from 2000 to 2020", False),
        ("in 2020–2010", False),
        ("from April 2, 2010 to April 1, 2020", False),
        ("from April 1, 2010 to April 1, 2020", True),
        ("from March 2010 to April 2020", False),
        ("from 2010-04-01 to 2020-04-02", False),
        ("2010年4月1日至2020年4月1日", True),
        ("2010年4月1日至2020年5月1日", False),
    ],
)
def test_only_scope_periods_may_supply_the_source(period, valid):
    [r] = population(f"US resident population grew 7.4% {period}.")
    assert r["source_arithmetic"] == ("match" if valid else "not_checkable")
    assert ("period_conflict" in r["gaps"]) != valid


@pytest.mark.parametrize("qualifier", [" * 2", " per household", "/household", " + 15", " net"])
def test_calculation_fields_must_end_after_the_value_and_unit(qualifier):
    [r] = population(qualifier=qualifier)
    assert "unit_conflict" in r["gaps"] and not r["findings"]
    assert r["draft_arithmetic"] == r["source_arithmetic"] == "not_checkable"


@pytest.mark.parametrize("cell", ["change=-40% * 2", "difference=4 minutes per hour"])
def test_calculation_result_rejects_trailing_expressions(cell):
    [r] = run(report(calculation=cell))["records"]
    assert r["draft_arithmetic"] == r["source_arithmetic"] == "not_checkable"
    assert not r["findings"]


def test_dependency_changes_do_not_reuse_checks(monkeypatch):
    before = run()
    assert run() == before
    for other in [
        run(report(SENTENCE.replace("40%", "40.0%"))),
        run(data=evidence((WEEKLY.replace("| 8 |", "| 7 |"), [ROW]))),
    ]:
        assert before["records"][0]["check_revision"] != other["records"][0]["check_revision"]
    monkeypatch.setattr(checks, "RULES", "v2")
    assert before["dependency"] != run()["dependency"]


@pytest.mark.parametrize(
    "change",
    [
        {"next": ["pending"]},
        {"interrupts": ["interrupt"]},
        {"checkpoint_id": None},
        {"values": {"messages": [{"type": "ai", "id": "different", "content": "final"}]}},
        {"values": {"messages": [{"type": "ai", "id": "m", "content": "changed"}]}},
    ],
)
def test_idle_matching_checkpoint_required(change):
    msg = {"type": "ai", "id": "m", "content": "final"}
    with pytest.raises(Unconfirmed):
        confirm({"values": {"messages": [msg]}, "next": [], "checkpoint_id": "id"} | change, msg, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["valid", "hidden", "length", "tool", "scope", "cursor", "revoked", "stop", "unknown", "unauthorized"]
)
async def test_reader_requires_complete_run_and_last_reply(mode):
    msg = {"type": "ai", "id": "m", "content": "final"}
    state = {"values": {"messages": [msg]}, "next": [], "checkpoint_id": "id"}
    change = {
        "hidden": {"additional_kwargs": {"hide_from_ui": True}},
        "length": {"response_metadata": {"finish_reason": "length"}},
        "tool": {"tool_calls": [1]},
    }.get(mode, {})
    reader, runs = AsyncMock(), AsyncMock()
    status = SimpleNamespace(
        thread_id="thread", run_id="run", stop_reason="user" if mode == "stop" else None, status="success"
    )
    runs.get.return_value = None if mode == "unauthorized" else status
    reader.get_run_status.return_value = None if mode == "revoked" else status

    def event(seq, data):
        return SimpleNamespace(
            thread_id="thread",
            run_id="other" if mode == "scope" else "run",
            event_type="llm.ai.response",
            seq=seq,
            content=data,
        )

    reader.list_run_events.side_effect = [
        SimpleNamespace(items=[event(1, msg)], has_more=True, next_after_seq=9 if mode == "cursor" else 1),
        SimpleNamespace(items=[event(4, msg | change)], has_more=False),
    ]
    pending = read_report(reader if mode != "unknown" else None, runs, "thread", "run", state)
    if mode == "valid":
        assert (await pending).seq == 4
    else:
        with pytest.raises(Unconfirmed):
            await pending
        if mode == "unauthorized":
            reader.get_run_status.assert_not_called()
            reader.list_run_events.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [2048, 2049])
async def test_journal_uses_large_pages_with_the_same_total_budget(size):
    msg = {"type": "ai", "id": "m", "content": "final"}
    state = {"values": {"messages": [msg]}, "next": [], "checkpoint_id": "id"}
    reader, runs = AsyncMock(), AsyncMock()
    scope = {"thread_id": "thread", "run_id": "run"}
    runs.get.return_value = reader.get_run_status.return_value = SimpleNamespace(
        **scope, status="success", stop_reason=None
    )

    def page(*, after_seq, limit, **ids):
        start = after_seq or 0
        end = min(size, start + limit)
        items = [
            SimpleNamespace(**ids, seq=i, event_type="llm.ai.response" if i == size else "other", content=msg)
            for i in range(start + 1, end + 1)
        ]
        return SimpleNamespace(items=items, has_more=end < size, next_after_seq=end)

    reader.list_run_events.side_effect = page
    pending = read_report(reader, runs, "thread", "run", state)
    if size == 2048:
        assert (await pending).seq == size
    else:
        with pytest.raises(Unconfirmed, match="over_budget"):
            await pending
    assert [call.kwargs["limit"] for call in reader.list_run_events.await_args_list] == [2000, 48]


def test_arrow_and_calculation_cell_use_real_offsets():
    for sentence, calculation in [
        ("甲组平均响应时间 10 → 6，下降40%。", ""),
        ("甲组平均响应时间下降40%。", "基准=10分钟，本期=6分钟，百分比变化=−40%"),
    ]:
        markdown = report(sentence, calculation=calculation)
        [r] = run(markdown)["records"]
        assert r["draft_arithmetic"] == "match" and "current_miscopied" in r["findings"]
        assert markdown[slice(*r["inputs"]["current"])] == "6"
        assert markdown[slice(*r["inputs"]["claimed"])] == "40"


def test_explicit_difference_and_direction():
    [r] = run(report("甲组平均响应时间由第1周的10分钟降至第2周的8分钟，减少2分钟。"))["records"]
    assert r["draft_arithmetic"] == r["source_arithmetic"] == "match"
    [r] = run(report("甲组平均响应时间由第1周的10分钟降至第2周的8分钟，增加2分钟。"))["records"]
    assert r["draft_arithmetic"] == r["source_arithmetic"] == "mismatch"
    text = report("甲组平均响应时间减少2分钟，由第1周的10分钟降至第2周的8分钟。")
    [r] = run(text)["records"]
    assert r["draft_arithmetic"] == "match" and text[slice(*r["inputs"]["claimed"])] == "2"


def test_non_calculation_only_links_authorized_material():
    sentence = "The communication claim is disputed."
    text = "January note. The aircraft remained in communication.\nDecember note. Several possible sequences."
    data = evidence((text, [{"kind": "text", "line": 1, "end_line": 2}]))
    first = row(sentence, kind="inference", locator="S1 line 1", relation="contradicts")
    second = row(sentence, kind="inference", locator="S1 line 2", relation="qualifies")
    [r] = run("\n".join((sentence, HEADER, first, second)), data)["records"]
    assert r["links"][0]["targets"] != r["links"][1]["targets"]
    assert r["semantic_review"] == "unreviewed"
    assert r["draft_arithmetic"] == r["source_arithmetic"] == "not_applicable"


@pytest.mark.parametrize("current,rate,findings", [(6, 40, {"current_miscopied", "source_disagrees"}), (8, 20, set())])
def test_stage_a_report_in_english(current, rate, findings):
    text = "For Team A, the mean build duration was 10 minutes in the week before the AI coding tool was introduced and 8 minutes in the following week."
    data = evidence((text, [{"kind": "text", "line": 1}]))
    sentence = f"Team A's mean build duration went from 10 minutes to {current} minutes, down {rate}%."
    [record] = run(
        report(sentence, metric="Team A; mean build duration; before; after; minutes", locator="S1 line 1"), data
    )["records"]
    assert set(record["findings"]) == findings and not record["gaps"]
    assert record["semantic_review"] == "unreviewed"
    unrelated = sentence.replace("mean build duration", "productivity score")
    [record] = run(
        report(unrelated, metric="Team A; mean build duration; before; after; minutes", locator="S1 line 1"), data
    )["records"]
    assert record["source_arithmetic"] == "not_checkable" and not record["bindings"]


def test_cannot_compare_minutes_and_kilograms():
    [r] = run(
        report(
            "Team A's mean build duration changed from 10 minutes to 8 kilograms, down 20%.",
            metric="Team A; mean build duration; before; after; minutes",
            locator="S1",
        )
    )["records"]
    assert "unit_conflict" in r["gaps"] and not r["findings"]


@pytest.mark.parametrize(
    "phrase",
    [
        "fell to 8 minutes from 10 minutes, down 20%",
        "decreased from 10 minutes to 8 minutes, a reduction of 20%",
        "fell to 8 minutes, down from 10 minutes, a decrease of 20%",
        "went from 10 minutes to 8 minutes, a 20% reduction",
        "went from 10 minutes to 8 minutes, a 20% drop",
        "went from 10 minutes to 8 minutes, a 20% decrease",
        "went from 10 minutes to 8 minutes, down approximately 20%",
        "was 8 minutes after, compared with 10 minutes before, a decline of 20%",
        "fell to 8 minutes from 10 minutes, a reduction of 2 minutes",
    ],
)
def test_roles_and_declines_use_the_report_wording(phrase):
    text = "For Team A, the mean build duration was 10 minutes in the week before the AI coding tool was introduced and 8 minutes in the following week."
    data = evidence((text, [{"kind": "text", "line": 1}]))
    sentence = f"Team A mean build duration {phrase}."
    md = report(sentence, metric="Team A; mean build duration; before; after; minutes", locator="S1 line 1")
    [result] = run(md, data)["records"]
    assert not result["gaps"] and not result["findings"]
    assert result["draft_arithmetic"] == result["source_arithmetic"] == "match"
    assert result["operand_comparison"] == {"baseline": "match", "current": "match"}
    assert md[slice(*result["inputs"]["baseline"])] == "10"
    assert md[slice(*result["inputs"]["current"])] == "8"


@pytest.mark.parametrize("direction", ["降幅为", "下降了约"])
def test_explicit_chinese_declines(direction):
    [r] = run(report(f"甲组平均响应时间由第1周的10分钟降至第2周的8分钟，{direction}20%。"))["records"]
    assert r["draft_arithmetic"] == r["source_arithmetic"] == "match" and not r["gaps"]


@pytest.mark.parametrize(
    "phrase,reason",
    [
        ("from 10 minutes per hour to 8 minutes, down 20%", "unit_conflict"),
        ("from 10 minutes to 8 minutes/hour, down 20%", "unit_conflict"),
        ("from 10 minutes to 8 minutes * 2, down 20%", "unit_conflict"),
        ("from 10 minutes to 8 minutes, changed 20%", "direction_unconfirmed"),
        ("from 10 minutes to 8 minutes, a substantial cut of 20%", "direction_unconfirmed"),
    ],
)
def test_unclear_units_and_unsigned_rates_are_not_errors(phrase, reason):
    [r] = run(report(f"甲组平均响应时间 {phrase}."))["records"]
    assert reason in r["gaps"] and not r["findings"]
    assert r["draft_arithmetic"] == r["source_arithmetic"] == "not_checkable"


def test_role_resolution_never_uses_the_source_to_pick_an_order():
    sentence = "甲组平均响应时间第2周为6分钟，第1周为10分钟，下降40%。"
    [record] = run(report(sentence))["records"]
    assert record["draft_arithmetic"] == "match" and "current_miscopied" in record["findings"]
    assert sentence[slice(*record["inputs"]["current"])] == "6"
    for body in ("8分钟、10分钟，下降20%。", "由第2周的8分钟降至第1周的10分钟，下降20%。"):
        [r] = run(report("甲组平均响应时间" + body))["records"]
        assert r["draft_arithmetic"] == "not_checkable" and not r["findings"]
        assert set(r["gaps"]) & {"ambiguous_inputs", "period_conflict"}


@pytest.mark.parametrize(
    "body, cell, conflict",
    [
        ("20", "−20.0", False),
        ("20.00", "-20", False),
        ("20", "-20.5", False),
        ("20", "-19.5", False),
        ("20.0", "-20.05001", True),
        ("20", "-20.51", True),
        ("20", "+20.0", True),
        ("20", "-21", True),
    ],
)
def test_table_agreement_uses_shared_precision_without_changing_the_report(body, cell, conflict):
    sentence = f"甲组平均响应时间由第1周的10分钟降至第2周的8分钟，下降{body}%。"
    markdown = report(sentence, calculation=f"baseline=10 minutes; current=8 minutes; change={cell}%")
    [r] = run(markdown)["records"]
    assert r["precision"] == len(body.partition(".")[2])
    assert markdown[slice(*r["inputs"]["claimed"])] == body
    assert ("table_body_conflict" in r["gaps"]) == conflict
    assert r["draft_arithmetic"] == "match" and not r["findings"]
    assert r["source_arithmetic"] == ("not_checkable" if conflict else "match")


@pytest.mark.parametrize(
    "cell,gap",
    [
        ("difference=2 minutes", ""),
        ("difference=2.0 minutes", ""),
        ("a reduction of 2 minutes", ""),
        ("an increase of 2 minutes", "table_body_conflict"),
        ("difference=3 minutes", "table_body_conflict"),
        ("difference=-2 minutes", "table_body_conflict"),
        ("difference=2 kilograms", "unit_conflict"),
    ],
)
def test_absolute_difference_compares_magnitude_and_direction_separately(cell, gap):
    text = "For Team A, the mean build duration was 10 minutes in the week before the AI coding tool was introduced and 8 minutes in the following week."
    sentence = "Team A mean build duration decreased from 10 minutes to 8 minutes, a reduction of 2 minutes."
    md = report(
        sentence,
        metric="Team A; mean build duration; before; after; minutes",
        locator="S1 line 1",
        calculation=f"baseline=10 minutes; current=8 minutes; {cell}",
    )
    live = []
    [r] = run(md, evidence((text, [{"kind": "text", "line": 1}])), live)["records"]
    assert not r["findings"]
    if gap:
        assert gap in r["gaps"] and r["source_arithmetic"] == "not_checkable" and not live
    else:
        assert not r["gaps"] and r["draft_arithmetic"] == r["source_arithmetic"] == "match"
        assert r["operand_comparison"] == {"baseline": "match", "current": "match"}
        assert (live[0]["draft"], live[0]["source"], live[0]["unit"]) == ("2", "2", "min")
        assert r["inputs"]["claimed"][0] == sentence.index("2 minutes")
