function element(tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
}

// Only status codes and counts can be shown for historical uploads.
export function showChecks(root, data, t) {
  root.replaceChildren();
  if (!data.check_status) return;
  const labels = {
    completed: t("Checks complete", "检查完成"),
    pending: t("Checking report", "正在核验报告"),
    partial: t("Evidence gaps", "存在核验缺口"),
    blocked: t("Check unavailable", "无法核验"),
    failed: t("Check failed", "核验失败"),
    stale: t("Check out of date", "核验已失效"),
    match: t("consistent", "一致"),
    matched: t("located", "已定位"),
    located: t("located", "已定位"),
    ambiguous: t("ambiguous", "有歧义"),
    mismatch: t("inconsistent", "不一致"),
    insufficient: t("insufficient", "依据不足"),
    missing: t("missing", "缺失"),
    not_checkable: t("not checkable", "无法复算"),
    not_applicable: t("not applicable", "不适用"),
    unreviewed: t("unreviewed", "未审"),
    current_miscopied: t("Current value differs", "本期值抄录不符"),
    baseline_miscopied: t("Baseline differs", "基准值抄录不符"),
    source_disagrees: t("Result disagrees with source", "与原文复算结果不符"),
    calculation_error: t("Draft arithmetic error", "稿内计算错误"),
    counterevidence_conflict: t(
      "Counterevidence has different inputs",
      "反驳证据的输入值不同",
    ),
    direction_unconfirmed: t("Change direction unclear", "变化方向不明确"),
    direction_conflict: t("Conflicting change directions", "变化方向不一致"),
    check_failed: t("Check failed", "核验失败"),
    missing_table: t("No candidate table", "没有候选对照表"),
    unmapped_occurrence: t("Unmapped statement", "存在未映射陈述"),
    ambiguous_source: t("Several possible sources", "原文候选不唯一"),
    missing_context: t("Incomplete context", "上下文不完整"),
    weak_revision: t("Insufficient revision evidence", "版本依据不足"),
    report_unconfirmed: t("Unconfirmed answer", "答复未确认"),
    report_changed: t("Report changed", "报告已变更"),
    missing_operand: t("Missing input", "缺少操作数"),
    missing_baseline: t("Missing baseline", "缺少基准值"),
    missing_current: t("Missing current value", "缺少本期值"),
    scope_unconfirmed: t("Scope unclear", "口径不明确"),
    zero_baseline: t("Zero baseline", "基准为零"),
    negative_baseline: t("Negative baseline", "基准为负"),
    unit_conflict: t("Unit conflict", "单位不符"),
    orphan_row: t(
      "Table claim absent from the report",
      "候选论点未出现在正文中",
    ),
    table_body_conflict: t("Table and report disagree", "对照表与正文不一致"),
    ambiguous_claim: t("Several matching claims", "论点候选不唯一"),
    claim_conflict: t(
      "Conflicting rows for one claim",
      "同一论点的候选行互相矛盾",
    ),
    invalid_table: t("Invalid candidate table", "候选表格式有误"),
    quote_mismatch: t("Quotation differs from the source", "引文与原文不一致"),
    locator_conflict: t("Source location disagrees", "来源位置不符"),
    period_conflict: t("Period conflict", "期间不符"),
    subject_conflict: t("Subject conflict", "主体不符"),
    metric_conflict: t("Metric conflict", "指标不符"),
    population_unconfirmed: t("Population unclear", "统计人群不明确"),
    missing_evidence: t("Missing evidence", "缺少证据"),
    no_matching_source: t("No matching source", "找不到对应原文"),
    unsupported_formula: t("Unsupported formula", "不支持的计算方式"),
    ambiguous_inputs: t("Ambiguous inputs", "输入有歧义"),
    restart_gap: t("Check interrupted by restart", "重启中断了核验"),
  };
  const label = (key) => labels[key] || key;
  const counts = (values) =>
    Object.entries(values)
      .map(([k, n]) => `${label(k)} × ${n}`)
      .join(" · ");
  root.append(element("h2", label(data.check_status)));
  const names = {
    source_match: t("Source location", "原文定位"),
    operand_comparison: t("Inputs", "输入比对"),
    draft_arithmetic: t("Draft arithmetic", "报告复算"),
    source_arithmetic: t("Source arithmetic", "原文复算"),
    semantic_review: t("Meaning", "语义审阅"),
  };
  if (data.checks) {
    const list = document.createElement("dl");
    for (const [key, title] of Object.entries(names)) {
      list.append(
        element("dt", title),
        element("dd", counts(data.checks[key]) || "—"),
      );
    }
    root.append(list);
  }
  if (data.findings && Object.keys(data.findings).length)
    root.append(element("strong", counts(data.findings)));
  if (data.live_checks?.length) {
    const list = element("ol", "");
    for (const item of data.live_checks) {
      const [start, end] = item.occurrence;
      const position = t(
        `Report characters ${start + 1}–${end}`,
        `报告第 ${start + 1}–${end} 个字符`,
      );
      const suffix =
        item.operation === "percent_change" ? "%" : ` ${item.unit}`;
      const draft = item.draft == null ? "—" : item.draft + suffix;
      const operands = item.inputs.join(" → ");
      const lines = [...new Set(item.lines)].join(", ");
      const title = t("Source lines", "原文行号");
      list.append(
        element(
          "li",
          `${position} · ${title} ${lines} · ${operands} ${item.unit} · ${names.draft_arithmetic} ${draft} · ${names.source_arithmetic} ${item.source}${suffix}`,
        ),
      );
    }
    list.id = "live-results";
    root.append(
      list,
      element(
        "small",
        t("This live result cannot be reopened.", "仅本次显示，无法重新打开。"),
      ),
    );
  }
  if (data.check_reasons?.length)
    root.append(element("p", data.check_reasons.map(label).join(" · ")));
  root.append(
    element(
      "small",
      t(
        "Counts refer to occurrences. Numerical checks do not verify meaning.",
        "按出现位置统计。数值检查不代表语义已核实。",
      ),
    ),
  );
}

// The public exercise has its own revocable grant, separate from any uploads.
export function practice(root, context, t, live) {
  root.hidden = false;
  const title = element(
    "summary",
    t("Practice resolving ambiguous sources", "练习处理原文歧义"),
  );
  const info = element(
    "p",
    t(
      "Separate public example. The draft says 10 → 6 minutes, down 40%. Both reports cover the same team and weeks.",
      "独立的公开合成样例。报告称从 10 分钟降至 6 分钟，下降 40%。两份周报涉及同一组和相同期间。",
    ),
  );
  const area = document.createElement("div");
  const begin = element("button", t("Start exercise", "开始练习"));
  begin.id = "begin-practice";
  root.append(title, info, begin, area);
  let timer,
    busy = false;
  const show = async (name, body) => {
    if (busy) return;
    busy = true;
    clearTimeout(timer);
    area.replaceChildren();
    begin.disabled = true;
    try {
      const data = await context.callBackend(name, body);
      if (!live()) return;
      if (data.revoked) {
        begin.hidden = false;
        area.append(element("p", t("Access revoked", "访问已撤销")));
        return;
      }
      begin.hidden = true;
      const ref = { review_id: data.review_id };
      const remaining = data.expires_at * 1000 - Date.now();
      if (remaining <= 0) throw Error();
      timer = setTimeout(() => {
        area.replaceChildren();
        begin.hidden = false;
      }, remaining);
      const select = document.createElement("select");
      select.setAttribute("aria-label", t("Source pair", "原文组合"));
      for (const [id, p] of Object.entries(data.candidates)) {
        select.add(new Option(`${id} · ${p.baseline} → ${p.current}`, id));
      }
      if (data.selected) select.value = data.selected;
      const preview = element("p", "");
      preview.id = "preview";
      const confirm = element("button", t("Confirm source", "确认来源"));
      confirm.id = "resolve";
      const revoke = element("button", t("Revoke access", "撤销访问"));
      revoke.id = "revoke";
      const update = () => {
        const pair = data.candidates[select.value];
        preview.textContent = t(
          `Draft ${pair.draft}% · Source ${pair.source}% · Current input differs`,
          `报告复算 ${pair.draft}% · 原文复算 ${pair.source}% · 本期输入不符`,
        );
        confirm.disabled = select.value === data.selected;
      };
      select.onchange = update;
      update();
      confirm.onclick = () =>
        show("resolve_operand", {
          ...ref,
          request_id: crypto.randomUUID(),
          version: data.version,
          candidate: select.value,
          reason: data.selected ? "correct_selection" : "source_confirmed",
        });
      revoke.onclick = () => show("revoke_practice", ref);
      const history = element("ol", "");
      for (const item of data.history)
        history.append(
          element("li", `${item.previous || "—"} → ${item.selected}`),
        );
      area.append(select, preview, confirm, revoke, history);
    } catch {
      if (live()) {
        area.replaceChildren(
          element(
            "p",
            t(
              "Access or choice changed. Restart the exercise.",
              "授权或选择已改变，请重新开始练习。",
            ),
          ),
        );
        begin.hidden = false;
      }
    } finally {
      busy = false;
      begin.disabled = false;
    }
  };
  begin.onclick = () => show("begin_practice", { example: "weekly-v1" });
  return () => {
    clearTimeout(timer);
    area.replaceChildren();
  };
}
