// Local preview and one outstanding consent-bound batch. No local storage.
const LIMIT = 2 * 1024 * 1024;
const CHUNK = 128 * 1024;

function encode(bytes) {
  let raw = "";
  for (let i = 0; i < bytes.length; i += 8192)
    raw += String.fromCharCode(...bytes.subarray(i, i + 8192));
  return btoa(raw);
}

function selectedRange(preview, table, context) {
  const { value, selectionStart: start, selectionEnd: end } = preview;
  const prefix = value.slice(0, start);
  const line = 1 + (prefix.match(/\n/g) || []).length;
  if (table) return { kind: "table", line, context };
  if (start === end) return { kind: "text", line };
  const slice = value.slice(start, end).replace(/\n$/, "");
  const breaks = (slice.match(/\n/g) || []).length;
  if (breaks) return { kind: "text", line, end_line: line + breaks };
  const first =
    Array.from(prefix.slice(prefix.lastIndexOf("\n") + 1)).length + 1;
  return {
    kind: "text",
    line,
    start_column: first,
    end_column: first + Array.from(slice).length,
  };
}

export function uploads(root, context, t, live, changed) {
  const get = (s) => root.querySelector(s);
  const box = get("#upload");
  const files = get("#files");
  const slots = get("#slots");
  let items = [],
    generation = 0,
    discarding = Promise.resolve(),
    pending;
  const note = get("#upload-note");
  const abort = get("#abort-upload");
  let stopped = false;
  abort.onclick = () => {
    stopped = true;
    abort.disabled = true;
  };
  const call = async (name, payload) => context.callBackend(name, payload);
  const active = () => get("#use-files").checked;
  function resetPending() {
    const prior = pending;
    pending = undefined;
    if (prior)
      discarding = call("discard_upload", { batch_id: prior.batch_id }).catch(
        () => {},
      );
  }
  function rejected(error) {
    // The pinned host wraps HTTP failures in a plain Error. An ambiguous
    // transport failure must retry the same batch and idempotency key.
    const status =
      error?.status ??
      error?.message?.match(/^Plugin action unavailable \((\d+)\)$/)?.[1];
    if ([404, 409, 410, 422, 429].includes(Number(status))) resetPending();
  }
  function edit() {
    resetPending();
    get("[name=opt]").checked = false;
    changed();
  }
  function render(item, index) {
    const field = document.createElement("fieldset");
    field.innerHTML = `
      <legend></legend>
      <textarea readonly wrap="off" rows="8"></textarea>
      <small>${t("Place the cursor on a line or select a phrase. Multiline selections retain whole lines.", "将光标放到目标行，或选择短语。跨行选择会保留整行。")}</small>
      <label><input type="checkbox" class="derived"> ${t("Converted Markdown · cite this text only", "转换后的 Markdown · 仅引用转换文本")}</label>
      <label><input type="checkbox" class="context" checked> ${t("Include table title, row name, headers and separator", "一并保留表格标题、行名、表头和分隔行信息")}</label>
      <button type="button" class="text">${t("Add text", "选取文字")}</button>
      <button type="button" class="table">${t("Add table row", "选取表格行")}</button>
      <ul></ul>`;
    slots.append(field);
    const find = (s) => field.querySelector(s);
    find("legend").textContent = `${index + 1} · ${item.name}`;
    const preview = find("textarea");
    preview.setAttribute("aria-label", item.name);
    preview.value = item.text;
    const md = item.type === "md";
    find(".table").hidden = !md;
    find(".derived").parentElement.hidden = !md;
    find(".context").parentElement.hidden = !md;
    find(".derived").onchange = (e) => {
      item.derived = e.target.checked;
      edit();
    };
    const updateList = () => {
      const list = find("ul");
      list.replaceChildren();
      for (const sel of item.selections) {
        const li = document.createElement("li");
        const range = sel.end_line ? `–${sel.end_line}` : "";
        const columns = sel.start_column
          ? ` [${sel.start_column}, ${sel.end_column})`
          : "";
        const type =
          sel.kind === "table"
            ? sel.context
              ? t("table row with context", "含上下文的表格行")
              : t("row only · missing context", "仅数据行 · 缺少上下文")
            : t("text", "文本");
        li.textContent = `${type} · ${t("line", "行")} ${sel.line}${range}${columns} `;
        const remove = document.createElement("button");
        remove.type = "button";
        remove.textContent = t("Remove", "移除");
        remove.onclick = () => {
          item.selections = item.selections.filter((v) => v !== sel);
          updateList();
          edit();
        };
        li.append(remove);
        list.append(li);
      }
    };
    for (const kind of ["text", "table"]) {
      find("." + kind).onclick = () => {
        const selection = selectedRange(
          preview,
          kind === "table",
          find(".context").checked,
        );
        const existing = item.selections.findIndex((v) =>
          kind === "table"
            ? v.kind === "table" && v.line === selection.line
            : JSON.stringify(v) === JSON.stringify(selection),
        );
        if (existing < 0) item.selections.push(selection);
        else item.selections[existing] = selection;
        updateList();
        edit();
      };
    }
  }
  function clear() {
    stopped = false;
    generation++;
    items = [];
    slots.replaceChildren();
    files.value = "";
    note.textContent = "";
    resetPending();
  }
  get("#use-files").onchange = () => {
    box.hidden = !active();
    get("#sample").hidden = active();
    if (!active()) clear();
    edit();
  };
  files.onchange = async () => {
    const revision = ++generation;
    items = [];
    slots.replaceChildren();
    note.textContent = "";
    edit();
    try {
      const batch = Array.from(files.files);
      if (batch.length > 4) throw new Error();
      const loaded = [];
      for (const file of batch) {
        if (
          !file.size ||
          file.size > LIMIT ||
          !/\.(txt|md)$/i.test(file.name) ||
          /[\/\\\x00-\x1f]/.test(file.name)
        )
          throw new Error();
        const bytes = new Uint8Array(await file.arrayBuffer());
        if (!live() || revision !== generation) return;
        // Retain U+FEFF so its column matches the host's UTF-8 decoder.
        const text = new TextDecoder("utf-8", {
          fatal: true,
          ignoreBOM: true,
        }).decode(bytes);
        if (!text.trim() || /\r(?!\n)|\0/.test(text)) throw new Error();
        loaded.push({
          name: file.name,
          bytes,
          text,
          type: file.name.split(".").pop().toLowerCase(),
          derived: false,
          selections: [],
        });
      }
      items = loaded;
      items.forEach(render);
      changed();
    } catch {
      if (live() && revision === generation)
        note.textContent = t(
          "Choose up to four nonempty UTF-8 .txt or .md files, each up to 2 MiB.",
          "请选择 1 至 4 个非空 UTF-8 文本或 Markdown 文件，每个不超过 2 MiB。",
        );
    }
  };
  async function transfer(request) {
    stopped = false;
    abort.disabled = false;
    abort.hidden = false;
    function check() {
      if (stopped || !live()) throw Error("Upload stopped");
    }
    try {
      if (!pending) {
        await discarding;
        check();
        const batch = await call("begin_upload", {
          request_id: request,
          opt_in: true,
          files: items.map(({ type, bytes, derived, selections }) => ({
            type,
            size: bytes.length,
            derived,
            selections,
          })),
        });
        pending = { ...batch, next: items.map(() => 0) };
      }
      const batch = pending;
      if (!batch.sealed) {
        for (const [i, item] of items.entries()) {
          for (let j = batch.next[i]; j * CHUNK < item.bytes.length; j++) {
            check();
            note.textContent = t(
              `Sending file ${i + 1}, chunk ${j + 1}`,
              `正在发送第 ${i + 1} 份文件的第 ${j + 1} 块`,
            );
            const result = await call("append_upload_chunk", {
              batch_id: batch.batch_id,
              source_id: batch.source_ids[i],
              index: j,
              data: encode(item.bytes.subarray(j * CHUNK, (j + 1) * CHUNK)),
            });
            batch.next[i] = result.next_index;
          }
        }
        check();
        await call("seal_upload", { batch_id: batch.batch_id });
        batch.sealed = true;
      }
      check();
      note.textContent = "";
      return batch.batch_id;
    } catch (error) {
      if (stopped || !live()) {
        resetPending();
        note.textContent = "";
      } else
        note.textContent = t(
          "Retry with the selected files or adjust your selections.",
          "可使用已选文件重试，或调整选区。",
        );
      throw error;
    } finally {
      abort.hidden = true;
    }
  }
  function lock(disabled) {
    box.disabled = disabled;
    get("#use-files").disabled = disabled;
  }
  return {
    active,
    aborted: () => stopped && active(),
    ready: () =>
      items.length > 0 && items.every((i) => i.selections.length > 0),
    transfer,
    clear,
    resetPending,
    lock,
    rejected,
    accepted: () => {
      pending = undefined;
      clear();
    },
  };
}
