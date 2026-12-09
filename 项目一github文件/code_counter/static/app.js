"use strict";

const token = document.querySelector('meta[name="app-token"]').content;
const uploadLimits = document.getElementById("drop-zone").dataset;
const maxFiles = Number(uploadLimits.maxFiles);
const maxBytes = Number(uploadLimits.maxBytes);
const maxSizeLabel = `${maxBytes / (1024 * 1024)} MiB`;
const resultLabels = document.getElementById("results").dataset;
const extendedNames = JSON.parse(resultLabels.extendedTypes || "{}");
const fileTypeNames = JSON.parse(resultLabels.fileTypes || "{}");
const languageNames = { py: "Python", java: "Java", js: "JavaScript", c: "C", cpp: "C++", "c-cpp": "C/C++ 头文件", cs: "C#", cython: "Cython", ...extendedNames };
const languageColors = ["#60d8b7", "#8d9ff0", "#f0c783", "#e48bb9", "#68b9e8", "#a9d27b", "#e39078", "#aa89cb"];
const groupNames = { normal: "常规统计", special: "特殊统计（已纳入）", optional: "已统计，未纳入" };
const specialNames = {
  c_continuation: "C/C++ 续行", python_crlf: "Python 字符串 CRLF 续行",
  non_utf8: "非 UTF-8", encoding_unknown: "编码未确认", encoding_override: "逐文件指定编码", jpeg: "JPEG 图片",
};
const encodingNames = { "utf-8": "UTF-8" };
const encodingOptions = [...document.querySelectorAll('input[name="fallback-encoding"]')];
for (const option of encodingOptions) {
  encodingNames[option.value] = option.labels[0].textContent.trim();
}

const el = (id) => document.getElementById(id);
const resultSearchIds = ["special-search", "function-warning-search", "directory-search", "file-search", "issue-search"];
const selected = new Map();
const fileEncodings = new Map();
let currentJobId = null;
let currentHistoryId = null;
let activeRequest = null;
let pollingTimer = null;
let currentReport = null;
let busy = false;
let dropPending = false;
const recentHistoryLimit = 3;
let historyExpanded = false;
let historyRequest = null;
let generation = 0;
let toastTimer = null;

function toast(message, error = false) {
  const node = el("toast");
  node.textContent = message;
  node.classList.toggle("error", error);
  node.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { node.hidden = true; }, 5000);
}

function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`;
}

function button(text, className, action, label) {
  const node = document.createElement("button");
  node.type = "button";
  node.className = className;
  node.textContent = text;
  if (label) node.setAttribute("aria-label", label);
  node.addEventListener("click", action);
  return node;
}

function hasSelectedPath(path) {
  return selected.has(path) || [...selected.keys()].some((entry) =>
    /\.(zip|rar)$/i.test(entry) && path.startsWith(entry.slice(0, -4) + "/"));
}

function renderFileEncodings() {
  const list = el("file-encoding-list");
  list.replaceChildren();
  for (const [path, encoding] of fileEncodings) {
    const item = document.createElement("li");
    const remove = button("移除", "button button-secondary", () => {
      fileEncodings.delete(path);
      renderFileEncodings();
    }, "移除编码设置 " + path);
    remove.disabled = busy;
    item.append(`${path} · ${encodingNames[encoding]}`, remove);
    list.append(item);
  }
  list.hidden = !fileEncodings.size;
}

function prepareFileEncoding(item) {
  const settings = el("file-encoding-settings");
  settings.open = true;
  el("file-encoding-path").value = item.relative_path;
  el("file-encoding-value").value = fileEncodings.get(item.relative_path) || "";
  el("file-encoding-value").focus({ preventScroll: true });
  settings.scrollIntoView({ behavior: "smooth", block: "center" });
}

function refreshQueue() {
  const list = el("selected-list");
  list.replaceChildren();
  const entries = [...selected.entries()].sort(([a], [b]) => a.localeCompare(b));
  let totalBytes = 0;
  for (const [path, file] of entries) {
    totalBytes += file.size;
    const row = document.createElement("div");
    row.className = "selected-item";
    const info = document.createElement("div");
    info.className = "file-info";
    const icon = document.createElement("span");
    icon.className = "file-icon";
    icon.textContent = (path.split(".").at(-1) || "FILE").slice(0, 4).toUpperCase();
    const name = document.createElement("span");
    name.className = "file-name";
    name.textContent = path;
    name.title = path;
    info.append(icon, name);
    const size = document.createElement("span");
    size.className = "file-size";
    size.textContent = formatBytes(file.size);
    const remove = button("×", "remove-file", () => {
      selected.delete(path);
      for (const name of fileEncodings.keys()) {
        if (!hasSelectedPath(name)) fileEncodings.delete(name);
      }
      refreshQueue();
    }, `移除 ${path}`);
    remove.disabled = busy;
    row.append(info, size, remove);
    list.append(row);
  }
  el("selected-count").textContent = String(entries.length);
  el("queue-hint").textContent = dropPending ? "正在读取拖入的文件夹，请稍候…" : entries.length
    ? `已选 ${entries.length} 个文件，合计 ${formatBytes(totalBytes)}。可继续追加或移除。`
    : "尚未选择文件。可多次选择，文件会追加到列表中。";
  const errors = [];
  if (entries.length > maxFiles) errors.push(`文件数量超过 ${maxFiles} 个，请移除部分文件。`);
  if (totalBytes > maxBytes) errors.push(`文件合计超过 ${maxSizeLabel}，请移除部分文件。`);
  el("upload-limit").textContent = errors.join(" ");
  el("upload-limit").hidden = errors.length === 0;
  el("start-button").disabled = busy || dropPending || entries.length === 0 || errors.length > 0;
  el("clear-files").disabled = busy || dropPending || entries.length === 0;
  el("file-encoding-apply").disabled = el("start-button").disabled;
  renderFileEncodings();
}

function addFiles(fileList) {
  if (busy) return;
  let duplicates = 0;
  for (const file of fileList) {
    const path = (file.webkitRelativePath || file.name).replaceAll("\\", "/");
    if (!path || selected.has(path)) { duplicates += 1; continue; }
    selected.set(path, file);
  }
  refreshQueue();
  if (duplicates) toast(`已跳过 ${duplicates} 个路径重复的文件。`);
}

function directoryEntries(directory) {
  const reader = directory.createReader();
  return new Promise((resolve, reject) => {
    const entries = [];
    function readBatch() {
      reader.readEntries((batch) => {
        if (!batch.length) { resolve(entries); return; }
        entries.push(...batch);
        readBatch();
      }, reject);
    }
    readBatch();
  });
}

async function collectDroppedEntry(entry, prefix, files) {
  const path = prefix ? `${prefix}/${entry.name}` : entry.name;
  if (entry.isFile) {
    const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
    files.push({ path, file });
    if (files.length > maxFiles) throw new Error(`一次最多选择 ${maxFiles} 个文件。`);
  } else if (entry.isDirectory) {
    for (const child of await directoryEntries(entry)) await collectDroppedEntry(child, path, files);
  }
}

async function addDroppedItems(items, fallbackFiles) {
  if (busy || dropPending) return;
  const entries = [...items].map((item) => item.webkitGetAsEntry?.()).filter(Boolean);
  if (!entries.length) {
    if (fallbackFiles.length) addFiles(fallbackFiles);
    else toast("浏览器未提供文件夹内容，请点击“选择文件夹”按钮。", true);
    return;
  }
  dropPending = true;
  refreshQueue();
  try {
    const files = [];
    for (const entry of entries) await collectDroppedEntry(entry, "", files);
    if (!files.length) { toast("文件夹中没有可上传的文件。", true); return; }
    const unique = new Map(selected);
    let duplicates = 0;
    for (const { path, file } of files) {
      if (unique.has(path)) duplicates += 1;
      else unique.set(path, file);
    }
    const totalBytes = [...unique.values()].reduce((sum, file) => sum + file.size, 0);
    if (unique.size > maxFiles || totalBytes > maxBytes) {
      toast(`所选文件超过 ${maxFiles} 个或合计 ${maxSizeLabel}，请减少后重试。`, true);
      return;
    }
    for (const { path, file } of files) if (!selected.has(path)) selected.set(path, file);
    if (duplicates) toast(`已跳过 ${duplicates} 个路径重复的文件。`);
  } catch (error) {
    toast(`读取文件夹失败：${error.message || "请使用“选择文件夹”按钮。"}`, true);
  } finally {
    dropPending = false;
    refreshQueue();
  }
}

function setBusy(value) {
  busy = value;
  for (const id of ["single-input", "multiple-input", "folder-input", "archive-input", "pick-single", "pick-multiple", "pick-folder", "pick-archive", "exclude-input", "encoding-input", "include-python-crlf", "include-lambda", "file-encoding-path", "file-encoding-value"]) {
    el(id).disabled = value;
  }
  for (const checkbox of document.querySelectorAll('input[name="language"], input[name="include-category"]')) checkbox.disabled = value;
  refreshEncodingOptions();
  refreshQueue();
}

function refreshEncodingOptions() {
  el("encoding-choices").disabled = busy || el("encoding-input").value !== "select";
}

function resetToStart() {
  generation += 1;
  if (pollingTimer) clearTimeout(pollingTimer);
  pollingTimer = null;
  if (activeRequest) activeRequest.abort();
  activeRequest = null;
  if (currentJobId) {
    fetch(`/api/jobs/${currentJobId}`, { method: "DELETE", headers: { "X-App-Token": token }, keepalive: true }).catch(() => {});
  }
  currentJobId = null;
  currentHistoryId = null;
  currentReport = null;
  el("result-title").textContent = "统计结果";
  selected.clear();
  fileEncodings.clear();
  el("file-encoding-form").reset();
  el("exclude-input").value = "";
  el("encoding-input").value = "skip";
  for (const option of encodingOptions) option.checked = false;
  el("include-python-crlf").checked = false;
  el("include-lambda").checked = false;
  for (const checkbox of document.querySelectorAll('input[name="language"]')) checkbox.checked = true;
  for (const checkbox of document.querySelectorAll('input[name="include-category"]')) checkbox.checked = false;
  for (const id of resultSearchIds) el(id).value = "";
  el("file-sort").value = "path";
  el("progress-panel").hidden = true;
  el("results").hidden = true;
  setBusy(false);
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function showProgress(title, detail, percent = null) {
  el("progress-panel").hidden = false;
  el("progress-title").textContent = title;
  el("progress-detail").textContent = detail;
  const fill = el("progress-fill");
  fill.classList.toggle("indeterminate", percent === null);
  fill.style.width = percent === null ? "32%" : `${Math.max(0, Math.min(100, percent))}%`;
}

function parseExcludes() {
  return el("exclude-input").value.split(/[,\n]/).map((value) => value.trim()).filter(Boolean);
}

function startScan() {
  if (busy || dropPending) return;
  if (selected.size === 0) { toast("请先选择文件或文件夹。", true); return; }
  const totalBytes = [...selected.values()].reduce((sum, file) => sum + file.size, 0);
  if (selected.size > maxFiles || totalBytes > maxBytes) { toast("上传规模超限，请先移除部分文件。", true); return; }
  const languages = [...document.querySelectorAll('input[name="language"]:checked')].map((node) => node.value);
  if (languages.length === 0) { toast("请至少选择一种统计语言。", true); return; }
  const useFallbacks = el("encoding-input").value === "select";
  const fallbackEncodings = useFallbacks ? encodingOptions.filter((input) => input.checked).map((input) => input.value) : [];
  if (useFallbacks && !fallbackEncodings.length) {
    toast("请至少勾选一种备用编码，或切换为未确认编码时跳过。", true);
    encodingOptions[0]?.focus();
    return;
  }
  const excludes = parseExcludes();
  if (excludes.length > 30 || excludes.some((value) => value.length > 200)) {
    toast("排除项最多 30 个，每项不超过 200 字。", true); return;
  }

  generation += 1;
  const ownGeneration = generation;
  if (currentJobId) {
    fetch(`/api/jobs/${currentJobId}`, { method: "DELETE", headers: { "X-App-Token": token }, keepalive: true }).catch(() => {});
    currentJobId = null;
  }
  currentReport = null;
  currentHistoryId = null;
  el("result-title").textContent = "统计结果";
  el("results").hidden = true;
  setBusy(true);
  showProgress("正在上传源码…", `已选择 ${selected.size} 个文件，准备发送到本机服务。`, 0);
  const form = new FormData();
  form.append("config", JSON.stringify({
    languages, excludes, fallback_encodings: fallbackEncodings,
    file_encodings: Object.fromEntries(fileEncodings),
    include_lambda: el("include-lambda").checked,
    include_python_crlf: el("include-python-crlf").checked,
    include_categories: [...document.querySelectorAll('input[name="include-category"]:checked')].map((node) => node.value),
  }));
  for (const [path, file] of selected) {
    form.append("files", file, file.name);
    form.append("paths", path);
  }
  const xhr = new XMLHttpRequest();
  activeRequest = xhr;
  xhr.open("POST", "/api/jobs");
  xhr.setRequestHeader("X-App-Token", token);
  xhr.upload.onprogress = (event) => {
    if (ownGeneration !== generation || !event.lengthComputable) return;
    showProgress("正在上传源码…", `已传输 ${formatBytes(event.loaded)} / ${formatBytes(event.total)}`, (event.loaded / event.total) * 100);
  };
  xhr.onload = () => {
    if (ownGeneration !== generation) return;
    activeRequest = null;
    let body;
    try { body = JSON.parse(xhr.responseText); }
    catch { body = null; }
    if (xhr.status !== 202 || !body?.job_id) {
      setBusy(false);
      el("progress-panel").hidden = true;
      toast(body?.error?.message || "上传失败，请检查本地服务后重试。", true);
      return;
    }
    currentJobId = body.job_id;
    showProgress("正在分析源文件…", "已处理 0 个文件。", null);
    pollJob(ownGeneration);
  };
  xhr.onerror = () => {
    if (ownGeneration !== generation) return;
    activeRequest = null;
    setBusy(false);
    el("progress-panel").hidden = true;
    toast("无法连接本地统计服务，请检查服务是否仍在运行。", true);
  };
  xhr.send(form);
}

async function pollJob(ownGeneration) {
  if (ownGeneration !== generation || !currentJobId) return;
  try {
    const response = await fetch(`/api/jobs/${currentJobId}`, { headers: { "X-App-Token": token }, cache: "no-store" });
    const body = await response.json();
    if (ownGeneration !== generation) return;
    if (!response.ok) throw new Error(body?.error?.message || "无法读取统计进度。");
    if (body.status === "queued" || body.status === "running") {
      const total = body.total_candidates;
      const detail = total > 0
        ? `已处理 ${body.processed} / ${total} 个待扫描文件（${(100 * body.processed / total).toFixed(0)}%）。`
        : "正在检查文件和排除规则…";
      showProgress("正在分析源文件…", detail, total > 0 ? 100 * body.processed / total : null);
      pollingTimer = setTimeout(() => pollJob(ownGeneration), 350);
      return;
    }
    if (body.status === "completed" && body.report) {
      currentReport = body.report;
      currentHistoryId = body.history_id || null;
      setBusy(false);
      el("progress-panel").hidden = true;
      renderReport(body.report);
      el("results").hidden = false;
      el("results").scrollIntoView({ behavior: "smooth", block: "start" });
      loadHistory();
      if (body.history_error) toast(body.history_error, true);
      return;
    }
    if (body.status === "cancelled") { resetToStart(); return; }
    throw new Error(body.error || "统计未能完成。");
  } catch (error) {
    if (ownGeneration !== generation) return;
    setBusy(false);
    el("progress-panel").hidden = true;
    toast(error.message || "统计失败，请重试。", true);
  }
}

function ratio(code, total) { return total ? `${(100 * code / total).toFixed(1)}%` : "—"; }
function normalizeSearchPath(path) {
  return path.replaceAll("\\", "/").replace(/^\.\/(?=.)/, "").toLowerCase();
}

function searchQuery(id) {
  return normalizeSearchPath(el(id).value.trim());
}

function clearResultRows(body) {
  body.replaceChildren();
  body.closest(".result-scroll").scrollTop = 0;
}

function td(value, className = "") {
  const node = document.createElement("td");
  node.textContent = String(value);
  if (className) node.className = className;
  return node;
}
function row(values) {
  const node = document.createElement("tr");
  for (const value of values) node.append(td(value));
  return node;
}
function renderAggregateTable(bodyId, entries, nameForKey, extraColumns = [], emptyMessage = "暂无成功统计的文件") {
  const body = el(bodyId);
  body.replaceChildren();
  for (const [key, aggregate] of entries) {
    body.append(row([nameForKey(key), aggregate.files, aggregate.total, aggregate.blank, aggregate.comment,
      aggregate.code, ratio(aggregate.code, aggregate.total), ...extraColumns.map((render) => render(aggregate, key))]));
  }
  if (!entries.length) {
    const empty = document.createElement("tr");
    const cell = td(emptyMessage);
    cell.colSpan = 7 + extraColumns.length;
    empty.append(cell);
    body.append(empty);
  }
}

function renderLanguageTable(report) {
  const distributions = report.aggregates.function_lengths;
  const scope = el("distribution-scope");
  scope.options[1].disabled = !distributions;
  if (!distributions) scope.value = "file";
  const byFunction = scope.value === "function";
  const scopeHelp = byFunction
    ? "以每个函数定义为样本，从签名到函数体结束。物理行包含代码、纯注释和空白。有效行按源码行分类，签名和独占一行的函数大括号计为代码行。识别不到函数时显示—。"
    : "以每个纳入统计的源码文件为样本，包含零行文件。物理行包含代码、纯注释和空白，有效行只计代码。";
  const lambdaHelp = report.config?.include_lambda === true
    ? "本次函数统计已纳入 Lambda 和匿名 JavaScript 箭头函数。"
    : "本次函数统计采用命名定义，含构造函数及已绑定的 JavaScript 箭头函数。";
  const pythonHelp = byFunction && report.counting_rules?.python_function_range;
  el("language-metrics-help").textContent = [scopeHelp, pythonHelp, lambdaHelp].filter(Boolean).join(" ");
  const entries = Object.entries(report.aggregates.languages)
    .filter(([key]) => !Object.hasOwn(extendedNames, key))
    .sort(([a], [b]) => a.localeCompare(b));
  const source = report.aggregates.source || report.summary;
  el("source-totals").textContent = source.files + " 个文件 · " + source.code.toLocaleString() + " 有效行";
  const label = (key) => languageNames[key] || key;
  const metric = (value) => typeof value === "number"
    ? value.toLocaleString("zh-CN", { maximumFractionDigits: 2 }) : "—";
  const columns = ["max_physical_lines", "min_physical_lines", "mean_physical_lines", "median_physical_lines",
    "max_code_lines", "min_code_lines", "mean_code_lines", "median_code_lines"];
  renderAggregateTable("language-body", entries, label, [
    (item) => item.function_status === "未统计" ? "未统计"
      : metric(item.function_count) + (item.function_count_partial_files ? "*" : ""),
    ...columns.map((key) => (item, language) => metric(byFunction ? distributions[language]?.[key] : item[key])),
  ]);
  const messages = [];
  if (report.summary.function_count === undefined) {
    messages.push("这份历史报告未记录函数个数和行数分布。重新扫描即可查看。");
  } else if (report.summary.max_physical_lines === undefined) {
    messages.push("这份历史报告未记录物理行数分布。重新扫描即可查看。");
  } else if (!distributions) {
    messages.push("这份历史报告未记录函数长度。重新扫描即可切换。");
  }
  const note = el("language-metrics-note");
  note.hidden = messages.length === 0;
  note.textContent = messages.join(" ");
}

function renderFiles() {
  const body = el("files-body");
  clearResultRows(body);
  if (!currentReport) return;
  const query = searchQuery("file-search");
  const order = el("file-sort").value;
  const files = currentReport.files.filter((item) =>
    (!item.category || item.category === "source") && normalizeSearchPath(item.relative_path).includes(query)
  );
  files.sort((a, b) => {
    if (order === "language") return a.language.localeCompare(b.language) || a.relative_path.localeCompare(b.relative_path);
    if (order === "code") return b.code - a.code || a.relative_path.localeCompare(b.relative_path);
    return a.relative_path.localeCompare(b.relative_path);
  });
  for (const item of files) {
    const tr = row([item.relative_path, languageNames[item.language] || item.language, groupNames[item.group] || "—",
      item.total, item.blank, item.comment, item.code, ratio(item.code, item.total), formatFunctionCount(item), ""]);
    appendFunctionDetails(body, tr, item);
  }
  el("files-empty").hidden = files.length !== 0;
}

function renderDirectories() {
  if (!currentReport) return;
  const query = searchQuery("directory-search");
  const matchesByDirectory = new Map();
  const directories = currentReport.aggregates.directories;
  if (query && query !== ".") {
    for (const item of currentReport.files) {
      if (item.group === "optional") continue;
      const path = item.relative_path.replaceAll("\\", "/");
      const slash = path.lastIndexOf("/");
      const match = normalizeSearchPath(path).lastIndexOf(query);
      // A file match must reach the filename, even when the query includes its parent path.
      if (match < 0 || match + query.length <= slash + 1) continue;
      const directory = slash < 0 ? "." : path.slice(0, slash);
      if (!Object.hasOwn(directories, directory)) continue;
      if (!matchesByDirectory.has(directory)) matchesByDirectory.set(directory, []);
      matchesByDirectory.get(directory).push(path);
    }
  }
  const entries = Object.entries(directories)
    .filter(([path]) => matchesByDirectory.has(path) || (query === "." ? path === "." : normalizeSearchPath(path).includes(query)))
    .sort(([a], [b]) => a.localeCompare(b));
  const body = el("directory-body");
  body.closest(".result-scroll").scrollTop = 0;
  renderAggregateTable("directory-body", entries, (key) => key, [],
    query ? "没有匹配的目录或文件。" : "暂无成功统计的文件");
  for (const [index, [path]] of entries.entries()) {
    const matches = matchesByDirectory.get(path);
    if (!matches) continue;
    const list = document.createElement("ul");
    list.className = "directory-file-matches";
    for (const file of matches) {
      const item = document.createElement("li");
      item.textContent = file;
      list.append(item);
    }
    body.rows[index].cells[0].append(list);
  }
}

function detailTable(headers) {
  const wrap = document.createElement("div");
  wrap.className = "table-scroll";
  const table = wrap.appendChild(document.createElement("table"));
  const heading = table.createTHead().insertRow();
  for (const header of headers) {
    const cell = heading.appendChild(document.createElement("th"));
    cell.scope = "col";
    cell.textContent = header;
  }
  return { wrap, body: table.createTBody() };
}

function formatFunctionCount(item) {
  if (item.function_status === "未统计") return "未统计";
  if (typeof item.function_count !== "number") return "—";
  return String(item.function_count) + (item.function_count_partial ? "*" : "");
}

function appendFunctionDetails(body, tr, item) {
  let expanded = null;
  const toggle = button("查看已识别函数", "button button-secondary function-detail-toggle", () => {
    if (expanded) {
      expanded.remove();
      expanded = null;
    } else {
      expanded = document.createElement("tr");
      expanded.className = "function-detail-row";
      const cell = expanded.insertCell();
      cell.colSpan = tr.cells.length;
      if (!Array.isArray(item.functions)) {
        cell.textContent = "这份历史报告未保存逐函数明细，重新统计后可查看。";
      } else if (!item.functions.length) {
        cell.textContent = "未识别到函数。";
      } else {
        const details = detailTable(["函数名", "类型", "起止行", "物理行", "有效行", "识别情况"]);
        details.wrap.className = "function-detail-table";
        for (const fn of item.functions) {
          const range = fn.start_line === fn.end_line ? fn.start_line : `${fn.start_line}–${fn.end_line}`;
          details.body.append(row([fn.name, fn.kind, range, fn.physical_lines, fn.code_lines, fn.status]));
        }
        cell.append(details.wrap);
      }
      tr.after(expanded);
    }
    toggle.setAttribute("aria-expanded", String(Boolean(expanded)));
    toggle.textContent = expanded ? "收起函数明细" : "查看已识别函数";
  });
  toggle.setAttribute("aria-expanded", "false");
  tr.cells[tr.cells.length - 1].replaceChildren(toggle);
  body.append(tr);
}

function renderFunctionWarnings(report) {
  const details = el("function-warnings");
  const affected = Object.entries(report.aggregates.languages)
    .filter(([key, item]) => !Object.hasOwn(extendedNames, key) && item.function_count_partial_files);
  details.open = false;
  details.hidden = affected.length === 0;
  el("function-warning-files").replaceChildren();
  el("function-warning-filter").hidden = true;
  if (details.hidden) return;
  el("function-warning-count").textContent = affected.reduce((sum, [, item]) => sum + item.function_count_partial_files, 0) + " 个文件";
  el("function-warning-languages").textContent = "涉及语言：" + affected.map(([key, item]) =>
    (languageNames[key] || key) + " " + item.function_count_partial_files + " 个").join("、") + "。";
  const select = el("function-warning-language");
  select.replaceChildren(new Option("全部语言", ""));
  for (const [key] of affected) select.add(new Option(languageNames[key] || key, key));
}

function renderFunctionWarningFiles() {
  if (!currentReport || !el("function-warnings").open) return;
  const language = el("function-warning-language").value;
  const query = searchQuery("function-warning-search");
  const files = currentReport.files.filter((item) =>
    item.function_count_partial && item.group !== "optional" && (!language || item.language === language)
    && normalizeSearchPath(item.relative_path).includes(query)
  );
  const container = el("function-warning-files");
  el("function-warning-filter").hidden = false;
  if (!files.length) {
    const message = document.createElement("p");
    message.className = "empty-table";
    message.textContent = query ? "没有匹配的文件。" : "这份报告未保存所选语言的逐文件标记。";
    container.replaceChildren(message);
    return;
  }
  const table = detailTable(["相对路径", "语言", "已识别函数个数", "异常行号与原因", "函数明细"]);
  table.wrap.classList.add("result-scroll", "function-warning-table");
  table.wrap.tabIndex = 0;
  table.wrap.setAttribute("role", "region");
  table.wrap.setAttribute("aria-label", "函数解析提示明细");
  for (const item of files) {
    const reason = item.function_diagnostics?.map(({ line, reason }) =>
      line == null ? reason : `第 ${line} 行 · ${reason}`).join("\n");
    const tr = row([item.relative_path, languageNames[item.language] || item.language,
      formatFunctionCount(item), reason || "未记录具体位置", ""]);
    appendFunctionDetails(table.body, tr, item);
  }
  container.replaceChildren(table.wrap);
}

function renderOtherCategories(report) {
  const categories = report.aggregates.categories;
  const entries = Object.entries(categories || {});
  const region = el("other-categories");
  region.replaceChildren();
  const empty = el("categories-empty");
  empty.hidden = entries.length !== 0;
  empty.textContent = categories ? "本次没有成功统计的其他类型文件。" : "旧历史报告未记录文件类别，重新扫描即可查看。";
  for (const [key, category] of entries) {
    const details = document.createElement("details");
    details.className = "special-details";
    const summary = details.appendChild(document.createElement("summary"));
    summary.textContent = fileTypeNames[key] + " · " + category.totals.files + " 个文件 · "
      + category.totals.code.toLocaleString() + " 有效行 · " + (category.included ? "已纳入总计" : "单独统计");
    const types = detailTable(["文件类型", "文件数", "物理总行", "空行", "纯注释行", "有效行", "函数个数"]);
    for (const [language, item] of Object.entries(category.types)) {
      types.body.append(row([languageNames[language] || language, item.files, item.total, item.blank, item.comment, item.code,
        item.function_status || "未统计"]));
    }
    details.append(types.wrap);
    const files = details.appendChild(document.createElement("details"));
    files.className = "special-details";
    files.appendChild(document.createElement("summary")).textContent = "查看逐文件明细";
    const loadFiles = () => {
      if (!files.open) return;
      files.removeEventListener("toggle", loadFiles);
      const listing = detailTable(["相对路径", "文件类型", "物理总行", "空行", "纯注释行", "有效行", "函数个数"]);
      for (const item of report.files) {
        if (item.category === key) {
          listing.body.append(row([item.relative_path, languageNames[item.language] || item.language,
            item.total, item.blank, item.comment, item.code, item.function_status || "未统计"]));
        }
      }
      files.append(listing.wrap);
    };
    files.addEventListener("toggle", loadFiles);
    region.append(details);
  }
}

function issueCategory(issue) {
  return issue.category || (issue.tags?.includes("jpeg") ? "media" : "unknown");
}

function renderIssues(report, { reset = false } = {}) {
  const issues = [...report.skipped, ...report.failed, ...report.directory_errors.map((message) => ({
    category: "unknown", status: "FAIL", relative_path: "目录", reason_code: "DIRECTORY_ERROR", reason_text: message,
  }))];
  const filter = el("issue-category");
  const query = searchQuery("issue-search");
  if (reset) {
    filter.replaceChildren(new Option("全部类别", ""));
    const counts = new Map();
    for (const issue of issues) {
      const key = issueCategory(issue);
      counts.set(key, (counts.get(key) || 0) + 1);
    }
    for (const [key, count] of counts) filter.add(new Option(fileTypeNames[key] + "（" + count + "）", key));
  }
  const issueBody = el("issues-body");
  clearResultRows(issueBody);
  for (const issue of issues) {
    const key = issueCategory(issue);
    if (filter.value && filter.value !== key) continue;
    if (!normalizeSearchPath(issue.relative_path).includes(query)) continue;
    const item = row([fileTypeNames[key], issue.status === "SKIP" ? "跳过" : "失败",
      issue.relative_path, issue.reason_code, issue.reason_text]);
    item.cells[1].className = issue.status === "SKIP" ? "issue-skip" : "issue-fail";
    issueBody.append(item);
  }
  el("issue-count").textContent = String(issues.length);
  el("issues-empty").hidden = issueBody.childElementCount !== 0;
}

function specialFiles(report) {
  return [...report.files, ...report.skipped].filter((item) => item.tags?.length);
}

function renderSpecialFiles() {
  if (!currentReport?.aggregates.groups) return;
  const tag = el("special-tag").value;
  const encoding = el("special-encoding").value;
  const query = searchQuery("special-search");
  const files = specialFiles(currentReport).filter((item) =>
    (!tag || item.tags.includes(tag))
    && (!encoding || (encoding === "unknown" ? item.tags.includes("encoding_unknown") : item.encoding === encoding))
    && normalizeSearchPath(item.relative_path).includes(query)
  );
  const table = el("special-body");
  clearResultRows(table);
  for (const item of files) {
    const labels = item.tags.map((label) => specialNames[label] || languageNames[item.language] || "扩展语言");
    const encodingLabel = encodingNames[item.encoding] || (item.tags.includes("encoding_unknown") ? "待确认" : "—");
    const lines = item.continuation_lines?.length ? item.continuation_lines : item.python_crlf_lines || [];
    const encodingSource = { user: "（备用）", override: "（逐文件指定）" }[item.encoding_source] || "";
    const tr = row([
      item.relative_path, labels.join("、"),
      encodingLabel + encodingSource,
      item.physical_line_count ?? item.total ?? "—", lines.length || "—", lines.join("、") || "—",
      item.spliced_line_count ?? "—", groupNames[item.group] || item.reason_text || "已跳过", "—",
    ]);
    if (item.tags.some((tag) => ["encoding_unknown", "non_utf8", "encoding_override"].includes(tag))) {
      tr.cells[8].replaceChildren(button("指定编码", "button button-secondary", () => prepareFileEncoding(item),
        "指定编码 " + item.relative_path));
    }
    table.append(tr);
  }
  el("special-empty").hidden = files.length !== 0;
  const cFiles = files.filter((item) => item.tags.includes("c_continuation"));
  const markers = cFiles.reduce((total, item) => total + item.continuation_count, 0);
  el("special-summary").textContent = `当前显示 ${files.length} 个文件。C/C++ 续行涉及 ${cFiles.length} 个文件，${markers} 个物理行带续行标记。`;
}

function renderSpecialPanel(report) {
  const { groups, encodings } = report.aggregates;
  el("special-panel").hidden = !groups;
  if (!groups) return;  // 旧历史报告没有分组数据。
  renderAggregateTable("groups-body", Object.entries(groups), (key) => groupNames[key]);
  renderAggregateTable("encoding-body", Object.entries(encodings), (key) => encodingNames[key] || key);
  const files = specialFiles(report);
  el("special-count").textContent = String(files.length);
  const options = new Set(files.map((item) => item.encoding).filter(Boolean));
  if (files.some((item) => item.tags.includes("encoding_unknown"))) options.add("unknown");
  const select = el("special-encoding");
  select.replaceChildren(new Option("全部编码", ""));
  for (const key of options) select.add(new Option(encodingNames[key] || "待确认", key));
  el("special-tag").value = "";
  renderSpecialFiles();
}

function renderCharts(report) {
  const summary = report.summary;
  el("donut-total").textContent = summary.code.toLocaleString();
  const languageEntries = Object.entries(report.aggregates.languages).filter(([, item]) => item.code > 0);
  languageEntries.sort((a, b) => b[1].code - a[1].code);
  const legend = el("language-legend");
  legend.replaceChildren();
  if (summary.code === 0) {
    el("language-donut").style.background = "var(--surface-alt)";
    const empty = document.createElement("p");
    empty.className = "helper";
    empty.textContent = "暂无可绘制的代码行。";
    legend.append(empty);
  } else {
    let offset = 0;
    const segments = [];
    languageEntries.forEach(([key, aggregate], index) => {
      const end = offset + 100 * aggregate.code / summary.code;
      const color = languageColors[index % languageColors.length];
      segments.push(`${color} ${offset.toFixed(3)}% ${end.toFixed(3)}%`);
      offset = end;
      const item = document.createElement("div");
      item.className = "legend-row";
      const label = document.createElement("span");
      const dot = document.createElement("i");
      dot.className = "legend-dot";
      dot.style.background = color;
      label.append(dot, document.createTextNode(languageNames[key] || key));
      const value = document.createElement("strong");
      value.textContent = `${(100 * aggregate.code / summary.code).toFixed(1)}%`;
      item.append(label, value);
      legend.append(item);
    });
    el("language-donut").style.background = `conic-gradient(${segments.join(", ")})`;
  }
  el("composition-code").textContent = summary.code.toLocaleString();
  el("composition-comment").textContent = summary.comment.toLocaleString();
  el("composition-blank").textContent = summary.blank.toLocaleString();
  const bar = el("composition-bar");
  bar.replaceChildren();
  for (const kind of ["code", "comment", "blank"]) {
    const part = document.createElement("span");
    part.className = kind;
    part.style.width = summary.total ? `${100 * summary[kind] / summary.total}%` : "0%";
    part.title = `${kind}: ${summary[kind]}`;
    bar.append(part);
  }
}

function renderReport(report) {
  const summary = report.summary;
  el("metric-total").textContent = summary.total.toLocaleString();
  el("metric-code").textContent = summary.code.toLocaleString();
  el("metric-comment").textContent = summary.comment.toLocaleString();
  el("metric-blank").textContent = summary.blank.toLocaleString();
  el("metric-ratio").textContent = `代码占比 ${ratio(summary.code, summary.total)}`;
  el("result-meta").textContent = `统计时间：${report.scanned_at.replace("T", " ")} · 按原始物理行统计。`;
  const counted = summary.counted === undefined ? "" : ` · 纳入总计 ${summary.counted}`;
  el("scan-status").textContent = `发现 ${summary.discovered} 个文件 · 成功解析 ${summary.successful}${counted} · 跳过 ${summary.skipped} · 失败 ${summary.failed}`;
  renderSpecialPanel(report);
  renderCharts(report);
  renderLanguageTable(report);
  renderFunctionWarnings(report);
  renderOtherCategories(report);
  renderDirectories();
  renderFiles();
  renderIssues(report, { reset: true });
}

async function downloadReport(format) {
  if ((!currentHistoryId && !currentJobId) || !currentReport) return;
  try {
    const path = currentHistoryId ? `/api/history/${currentHistoryId}/report.${format}` : `/api/jobs/${currentJobId}/report.${format}`;
    const response = await fetch(path, { headers: { "X-App-Token": token }, cache: "no-store" });
    if (!response.ok) {
      const body = await response.json();
      throw new Error(body?.error?.message || "报告下载失败。");
    }
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `code-counter-report.${format}`;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (error) {
    toast(error.message || "报告下载失败。", true);
  }
}

async function loadHistory() {
  historyRequest?.abort();
  const request = new AbortController();
  historyRequest = request;
  const expanded = historyExpanded;
  const toggle = el("history-more");
  const list = el("history-list");
  const empty = el("history-empty");
  toggle.disabled = true;
  list.setAttribute("aria-busy", "true");
  try {
    const items = new Map();
    let offset = 0;
    let total = 0;
    const limit = expanded ? 100 : recentHistoryLimit;
    do {
      const response = await fetch("/api/history?limit=" + limit + "&offset=" + offset, {
        headers: { "X-App-Token": token }, cache: "no-store", signal: request.signal,
      });
      const body = await response.json();
      if (!response.ok) throw new Error(body?.error?.message || "读取历史记录失败。");
      total = body.total;
      for (const item of body.items) items.set(item.id, item);
      offset += body.items.length;
      if (body.items.length < limit) break;
    } while (expanded && offset < total);
    if (request.signal.aborted) return;

    const rows = document.createDocumentFragment();
    for (const item of items.values()) {
      const row = document.createElement("div");
      row.className = "history-row";
      const info = document.createElement("div");
      info.className = "history-info";
      const title = document.createElement("strong");
      title.textContent = item.scanned_at.replace("T", " ");
      const detail = document.createElement("span");
      const { discovered, successful, skipped, failed, code } = item.summary;
      detail.textContent = `上传条目 ${item.selected_files} · 扫描候选 ${discovered ?? "—"} · 成功 ${successful} · 跳过 ${skipped} · 失败 ${failed} · 代码 ${code} 行`;
      info.append(title, detail);
      const actions = document.createElement("div");
      actions.className = "history-actions";
      actions.append(button("查看结果", "button button-secondary", () => viewHistory(item.id)));
      actions.append(button("删除", "button button-secondary", () => removeHistory(item.id)));
      row.append(info, actions);
      rows.append(row);
    }
    list.replaceChildren(rows);
    el("history-count").textContent = String(total);
    empty.textContent = "暂无历史记录。完成一次统计后会自动保存。";
    empty.hidden = items.size > 0;
    toggle.hidden = total <= recentHistoryLimit;
    toggle.textContent = expanded ? "收起历史" : "展开全部历史";
    toggle.setAttribute("aria-expanded", String(expanded));
  } catch (error) {
    if (request.signal.aborted) return;
    historyExpanded = toggle.getAttribute("aria-expanded") === "true";
    if (list.childElementCount === 0) {
      empty.hidden = false;
      empty.textContent = error.message || "读取历史记录失败。";
    } else toast(error.message || "读取历史记录失败。", true);
  } finally {
    if (historyRequest === request) {
      historyRequest = null;
      list.removeAttribute("aria-busy");
      toggle.disabled = false;
    }
  }
}

async function viewHistory(id) {
  try {
    const response = await fetch(`/api/history/${id}`, { headers: { "X-App-Token": token }, cache: "no-store" });
    const body = await response.json();
    if (!response.ok) throw new Error(body?.error?.message || "读取历史记录失败。 ");
    currentReport = body;
    currentHistoryId = id;
    renderReport(body);
    el("result-title").textContent = "历史统计结果";
    el("results").hidden = false;
    el("results").scrollIntoView({ behavior: "smooth", block: "start" });
  } catch (error) { toast(error.message || "读取历史记录失败。", true); }
}

async function removeHistory(id) {
  if (!window.confirm("确定删除这条历史记录吗？删除后无法恢复。")) return;
  try {
    const response = await fetch(`/api/history/${id}`, { method: "DELETE", headers: { "X-App-Token": token } });
    if (!response.ok) {
      const body = await response.json();
      throw new Error(body?.error?.message || "删除历史记录失败。 ");
    }
    if (currentHistoryId === id) {
      currentHistoryId = null;
      currentReport = null;
      el("results").hidden = true;
    }
    await loadHistory();
    toast("历史记录已删除。 ");
  } catch (error) { toast(error.message || "删除历史记录失败。", true); }
}

function setTheme(theme) {
  document.documentElement.dataset.theme = theme;
  el("theme-toggle").innerHTML = theme === "dark" ? "☀ <span>浅色模式</span>" : "☾ <span>深色模式</span>";
  el("theme-toggle").setAttribute("aria-label", theme === "dark" ? "切换浅色主题" : "切换深色主题");
  try { localStorage.setItem("code-counter-theme", theme); } catch {}
}

for (const [buttonId, inputId] of [["pick-single", "single-input"], ["pick-multiple", "multiple-input"], ["pick-folder", "folder-input"], ["pick-archive", "archive-input"]]) {
  el(buttonId).addEventListener("click", () => el(inputId).click());
  el(inputId).addEventListener("change", (event) => { addFiles(event.target.files); event.target.value = ""; });
}
el("drop-zone").addEventListener("click", () => el("multiple-input").click());
el("drop-zone").addEventListener("keydown", (event) => {
  if (event.key === "Enter" || event.key === " ") { event.preventDefault(); el("multiple-input").click(); }
});
for (const eventName of ["dragenter", "dragover"]) el("drop-zone").addEventListener(eventName, (event) => { event.preventDefault(); if (!busy) el("drop-zone").classList.add("dragging"); });
for (const eventName of ["dragleave", "drop"]) el("drop-zone").addEventListener(eventName, (event) => { event.preventDefault(); el("drop-zone").classList.remove("dragging"); });
el("drop-zone").addEventListener("drop", (event) => {
  // 在事件回调内取得目录项；浏览器可能在异步等待后清空 dataTransfer。
  const items = [...(event.dataTransfer?.items || [])];
  const files = [...(event.dataTransfer?.files || [])];
  addDroppedItems(items, files);
});
el("clear-files").addEventListener("click", () => {
  selected.clear();
  fileEncodings.clear();
  el("file-encoding-form").reset();
  refreshQueue();
});
el("file-encoding-form").addEventListener("submit", (event) => {
  event.preventDefault();
  if (el("file-encoding-apply").disabled) return;
  const path = el("file-encoding-path").value.replaceAll("\\", "/");
  if (!hasSelectedPath(path)) {
    toast("当前未选择此文件，请选择对应的原文件或压缩包，并核对相对路径。", true);
    return;
  }
  fileEncodings.set(path, el("file-encoding-value").value);
  renderFileEncodings();
  startScan();
});
el("start-button").addEventListener("click", startScan);
el("cancel-button").addEventListener("click", () => { resetToStart(); toast("已取消统计，请重新选择文件开始。 "); });
el("file-search").addEventListener("input", renderFiles);
el("directory-search").addEventListener("input", renderDirectories);
el("file-sort").addEventListener("change", renderFiles);
el("issue-category").addEventListener("change", () => { if (currentReport) renderIssues(currentReport); });
el("issue-search").addEventListener("input", () => { if (currentReport) renderIssues(currentReport); });
el("distribution-scope").addEventListener("change", () => { if (currentReport) renderLanguageTable(currentReport); });
el("function-warnings").addEventListener("toggle", renderFunctionWarningFiles);
el("function-warning-language").addEventListener("change", renderFunctionWarningFiles);
el("function-warning-search").addEventListener("input", renderFunctionWarningFiles);
el("special-tag").addEventListener("change", renderSpecialFiles);
el("special-encoding").addEventListener("change", renderSpecialFiles);
el("special-search").addEventListener("input", renderSpecialFiles);
el("download-json").addEventListener("click", () => downloadReport("json"));
el("download-csv").addEventListener("click", () => downloadReport("csv"));
el("history-refresh").addEventListener("click", () => loadHistory());
el("history-more").addEventListener("click", () => {
  historyExpanded = !historyExpanded;
  loadHistory();
});
el("encoding-input").addEventListener("change", refreshEncodingOptions);
el("theme-toggle").addEventListener("click", () => setTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark"));
window.addEventListener("pagehide", () => {
  if (currentJobId) fetch(`/api/jobs/${currentJobId}`, { method: "DELETE", headers: { "X-App-Token": token }, keepalive: true }).catch(() => {});
});

try { if (localStorage.getItem("code-counter-theme") === "light") setTheme("light"); } catch {}
refreshQueue();
loadHistory();
