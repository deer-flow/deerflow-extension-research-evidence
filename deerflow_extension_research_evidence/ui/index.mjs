const surface = {
  id: "study",
  slot: "page",
  title: "Research evidence",
  navigation: {
    label: "Research evidence",
    labelZh: "研究证据",
    icon: "file-text",
  },
  mount,
};

export default {
  apiVersion: 1,
  module: "research-evidence.v1",
  icon: "file-text",
  surfaces: [surface],
};

function mount(root, context) {
  const zh = context.locale.startsWith("zh");
  const t = (en, cn) => (zh ? cn : en);
  const css = document.createElement("link");
  css.rel = "stylesheet";
  css.href = new URL("./study.css", import.meta.url).href;
  const panel = document.createElement("section");
  // All markup is local. Render actions and user values only through DOM properties.
  panel.innerHTML = `
    <header><span>B1 · ${t("Synthetic sample", "合成样例")}</span>
    <h1>${t("Research evidence", "研究证据")}</h1>
    <p>${t(
      "Use the public sample only. Shared chats can include omitted text. Do not enter private information.",
      "仅使用公开样例。分享会话可能包含被裁掉的文字，请勿输入私有信息。",
    )}</p></header>
    <div id="history" hidden>
      <label for="recent">${t("Recent studies", "最近的研究")}</label>
      <select id="recent"></select>
      <button id="older" hidden>${t("Older studies", "更早的研究")}</button>
      <button id="latest" hidden>${t("Reload recent studies", "重新加载最近的研究")}</button>
    </div>
    <form>
      <fieldset><legend>${t("Quarterly data · Passages to retain", "季度数据 · 选择允许保留的片段")}</legend>
        <label><input type="checkbox" name="passage" value="q1"> ${t("Q1 request count", "第一季度请求数")}</label>
        <label><input type="checkbox" name="passage" value="q2"> ${t("Q2 request count", "第二季度请求数")}</label>
        <label><input type="checkbox" name="passage" value="period"> ${t("Reporting period", "统计周期")}</label>
      </fieldset>
      <label class="question">${t("Research question", "研究问题")}
        <textarea name="question" rows="3" maxlength="4000" required
          placeholder="${t("How did the request count change?", "两个季度的请求数有什么变化？")}"></textarea>
      </label>
      <label><input type="checkbox" name="opt" required> ${t("Enable evidence mapping for this run only", "本次研究启用证据映射")}</label>
      <small>${t(
        "Opens a dedicated thread. Selected excerpts expire after 24 hours.",
        "将新建独立线程。选中的证据片段将在 24 小时后过期。",
      )}</small>
      <button type="submit" disabled>${t("Start research", "开始研究")}</button>
    </form>
    <aside hidden><h2>${t("Capture coverage", "采集覆盖情况")}</h2>
      <output aria-live="polite"></output><p id="reason"></p>
      <small id="expiry"></small>
      <small>${t("Passage capture only. Claims are unverified.", "仅记录可见片段，尚未核验报告主张。")}</small>
      <button id="open" hidden>${t("Open conversation", "查看会话")}</button>
      <button id="cancel" hidden>${t("Cancel research", "取消研究")}</button>
      <button id="delete" hidden>${t("Delete excerpts", "删除片段")}</button>
      <div id="confirm" hidden>
        <p>${t("Permanently delete this study’s excerpts? The conversation and uploads will remain.", "永久删除本次研究的证据片段？会话和上传文件将保留。")}</p>
        <button id="erase">${t("Confirm deletion", "确认删除")}</button>
        <button id="keep">${t("Keep excerpts", "保留片段")}</button>
      </div>
      <button id="refresh" hidden>${t("Refresh status", "刷新状态")}</button>
    </aside>
    <p role="alert"></p>`;
  root.append(css, panel);
  const get = (s) => panel.querySelector(s);
  const form = get("form");
  let study,
    request,
    timer,
    busy = false,
    disposed = false,
    listRevision = 0,
    revision = 0;
  const live = () => !disposed && !context.signal.aborted;
  const selected = () => new FormData(form).getAll("passage");
  function update() {
    get("button[type=submit]").disabled =
      busy ||
      !form.elements.opt.checked ||
      !form.elements.question.value.trim() ||
      !selected().length;
  }
  function failed() {
    get("[role=alert]").textContent = t(
      "Unable to confirm the request. Please retry.",
      "无法确认请求结果，请重试。",
    );
    if (study) get("#refresh").hidden = false;
  }
  const labels = {
    pending: t("Collecting", "采集中"),
    complete: t("Complete", "采集完整"),
    paused: t("Paused", "已暂停"),
    interrupted: t("Interrupted", "已中断"),
    conflict: t("Conflict", "记录冲突"),
    scope_mismatch: t("Outside the selected scope", "超出选择范围"),
    partial_result: t("Partial tool output", "工具仅返回部分结果"),
    store_error: t("Could not save excerpts", "片段未能保存"),
    parse_error: t("Unsupported result", "无法解析工具结果"),
    missing_result_identity: t("Missing message ID", "缺少消息标识"),
    admission_failed: t("Study could not start", "研究启动失败"),
    admission_unknown: t("Run admission uncertain", "运行受理状态待确认"),
    pending_checkpoint: t("Pending graph steps", "仍有待执行步骤"),
    authority_lost: t("Access unavailable", "权限已失效"),
    partial: t("Partial", "部分采集"),
    failed: t("Failed", "采集失败"),
    cancelled: t("Capture cancelled", "采集已取消"),
    deleted: t("Excerpts deleted", "片段已删除"),
    incomplete: t("Incomplete", "采集不完整"),
    over_budget: t("Limit reached", "超出限额"),
    no_match: t("No match", "未匹配"),
    truncated: t("Truncated", "工具结果被截断"),
    missing_selection: t("Missing passage", "缺少选中片段"),
    identity_gap: t("Missing identity", "身份缺失"),
    identity_conflict: t("Identity conflict", "身份冲突"),
    tool_error: t("Tool error", "工具报错"),
    restart_gap: t("Restart during capture", "采集中途重启"),
    unclean_stop: t("Run interrupted or capped", "运行中断或达到上限"),
    unconfirmed: t("Host cancellation unconfirmed", "宿主取消尚未确认"),
    requested: t("Host cancellation requested", "已向宿主请求取消"),
    stopped: t("Run stopped", "运行已停止"),
  };
  const recent = get("#recent");
  const expiry = (item) =>
    new Date(item.expires_at * 1000).toLocaleString(context.locale);
  async function loadRecent(before) {
    const current = ++listRevision;
    try {
      const { items, has_more } = await context.callBackend(
        "list_studies",
        before ? { before } : {},
      );
      if (!live() || current !== listRevision) return;
      get("#history").hidden = !items.length && !before;
      recent.replaceChildren(new Option(t("Choose a study", "选择研究"), ""));
      for (const item of items) {
        const status = labels[item.capture_status] || item.capture_status;
        recent.add(
          new Option(
            `${item.study_id.slice(0, 8)} · ${status} · ${t("Expires", "到期")} ${expiry(item)}`,
            item.study_id,
          ),
        );
      }
      if (items.some((item) => item.study_id === study?.study_id))
        recent.value = study.study_id;
      get("#older").hidden = !has_more;
      get("#older").onclick = () => loadRecent(items.at(-1).study_id);
      get("#latest").hidden = !before;
      recent.onchange = () => {
        const item = items.find((value) => value.study_id === recent.value);
        if (!item) return;
        // Local owner controls remain usable if the host thread has disappeared.
        show(item);
        refresh();
      };
    } catch {
      if (!live() || current !== listRevision) return;
      get("#history").hidden = get("#latest").hidden = false;
    }
  }
  function show(data) {
    study = data;
    const status = labels[data.capture_status] || data.capture_status;
    const running = data.capture_status === "pending";
    const retry =
      data.capture_status === "cancelled" && data.host_cancel !== "stopped";
    get("aside").hidden = false;
    get("output").textContent =
      data.selected_count == null
        ? status
        : `${data.covered_count} / ${data.selected_count} · ${status}`;
    get("#expiry").textContent =
      t("Study expires ", "研究记录到期时间 ") + expiry(data);
    get("#reason").textContent = [
      ...(data.reason_codes || []).filter(
        (code) => code !== data.capture_status,
      ),
      data.host_cancel === "pending"
        ? t("Waiting for host", "等待宿主回执")
        : data.host_cancel,
    ]
      .filter(Boolean)
      .map((code) => labels[code] || code)
      .join(" · ");
    get("#open").hidden = !data.thread_id || !context.openConversation;
    get("#cancel").hidden = !running && !retry;
    get("#cancel").textContent = retry
      ? t("Retry stopping run", "重试停止运行")
      : t("Cancel research", "取消研究");
    get("#delete").hidden = !["complete", "partial"].includes(
      data.capture_status,
    );
    get("#confirm").hidden = true;
    get("#refresh").hidden = !retry;
    busy = running;
    update();
  }
  async function action(name, body) {
    const current = ++revision;
    clearTimeout(timer);
    get("[role=alert]").textContent = "";
    try {
      const data = await context.callBackend(name, body);
      if (!live() || current !== revision) return;
      const changed = study?.capture_status !== data.capture_status;
      show(data);
      if (data.capture_status === "pending" || data.host_cancel === "requested")
        timer = setTimeout(refresh, 1200);
      if (changed || name !== "get_study") loadRecent();
      if (name === "start_study") {
        request = undefined;
        form.elements.opt.checked = false;
        update();
      }
    } catch {
      if (!live() || current !== revision) return;
      if (name === "start_study") {
        busy = false;
        loadRecent();
      }
      if (name === "get_study" && study) {
        get("#refresh").hidden = false;
        get("#open").hidden = true;
        get("[role=alert]").textContent = t(
          "Conversation details are unavailable. You can still manage your local capture.",
          "暂时无法获取会话详情。仍可管理本次研究的本地采集记录。",
        );
      } else failed();
      update();
    } finally {
      if (live() && current === revision) {
        recent.disabled = false;
        get("#cancel").disabled = false;
        get("#erase").disabled = false;
      }
    }
  }
  function refresh() {
    return action("get_study", { study_id: study.study_id });
  }
  form.oninput = () => {
    request = undefined;
    update();
  };
  form.onsubmit = (event) => {
    event.preventDefault();
    if (get("button[type=submit]").disabled) return;
    busy = true;
    recent.disabled = true;
    study = undefined;
    get("aside").hidden = true;
    update();
    request ??= Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) =>
      byte.toString(16).padStart(2, "0"),
    ).join("");
    action("start_study", {
      request_id: request,
      fixture_id: "quarter-v1",
      opt_in: true,
      question: form.elements.question.value.trim(),
      selected: selected(),
    });
  };
  get("#refresh").onclick = refresh;
  get("#cancel").onclick = () => {
    get("#cancel").disabled = true;
    action("cancel_study", { study_id: study.study_id });
  };
  get("#delete").onclick = () => {
    get("#delete").hidden = true;
    get("#confirm").hidden = false;
    get("#keep").focus();
  };
  get("#keep").onclick = () => {
    get("#confirm").hidden = true;
    get("#delete").hidden = false;
  };
  get("#erase").onclick = () => {
    get("#erase").disabled = true;
    action("delete_excerpts", { study_id: study.study_id });
  };
  get("#latest").onclick = () => loadRecent();
  loadRecent();
  get("#open").onclick = async () => {
    try {
      await context.openConversation(study.thread_id);
    } catch {
      if (live()) failed();
    }
  };
  return {
    dispose() {
      disposed = true;
      clearTimeout(timer);
      panel.remove();
      css.remove();
    },
  };
}
