"""Write a self-contained, offline reader for a readable run dataset or archive.

Only the Python standard library is needed. Records are embedded as escaped JSON,
never as executable HTML; the reader renders untrusted values through textContent.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import tempfile

_HEAD = r'''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'nonce-__NONCE__'; style-src 'unsafe-inline'; connect-src 'none'; img-src 'none'; font-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'">
<title>Run 数据集阅读器</title>
<style>
:root{color-scheme:light;--ink:#172b39;--muted:#526777;--line:#d5e0e6;--paper:#fff;--accent:#006d77;--soft:#edf6f6}
*{box-sizing:border-box}body{margin:0;background:#f3f6f8;color:var(--ink);font:15px/1.6 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1180px;margin:0 auto;padding:24px 20px 60px}h1{font-size:27px;line-height:1.25;margin:0 0 8px;overflow-wrap:anywhere}h2{font-size:20px;margin:0 0 12px}h3{font-size:16px;margin:16px 0 8px}
p{margin:8px 0}button,input,select{font:inherit}button{border:1px solid var(--line);background:var(--paper);color:var(--ink);padding:6px 12px;border-radius:6px;cursor:pointer}button:hover{background:var(--soft)}button:disabled{cursor:default;opacity:.45}button:focus-visible,summary:focus-visible,input:focus-visible,select:focus-visible{outline:3px solid #3aa8af;outline-offset:2px}
button.primary{background:var(--accent);color:white;border-color:var(--accent)}input,select{padding:8px;border:1px solid var(--line);border-radius:6px;min-width:0;background:white;color:var(--ink)}label{display:flex;gap:6px;flex-direction:column}.search-label{flex:1;min-width:220px}.controls,.toolbar,.pager{display:flex;align-items:center;gap:8px;flex-wrap:wrap}.controls{align-items:end;margin:14px 0}.pager{margin:12px 0}.muted,.source,.count{color:var(--muted);font-size:13px}.source{overflow-wrap:anywhere}.count{margin-left:auto}
nav{display:flex;gap:7px;flex-wrap:wrap;margin:18px 0}nav button[aria-selected="true"]{background:var(--ink);color:white;border-color:var(--ink)}.panel{background:var(--paper);border:1px solid var(--line);border-radius:10px;padding:18px}.panel[hidden]{display:none}.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px;margin:16px 0}.stat{padding:12px;background:white;border:1px solid var(--line);border-radius:8px}.stat strong{display:block;font-size:23px}.stat span{color:var(--muted);font-size:13px}
details{border:1px solid var(--line);border-radius:7px;margin:8px 0;background:white}details>summary{padding:9px 12px;cursor:pointer;overflow-wrap:anywhere;font-weight:600}details[open]>summary{border-bottom:1px solid var(--line);background:#f7fafb}.detail-body{padding:10px 12px;min-width:0}details.message>summary{font-weight:400}.message[data-role="assistant"]{border-left:4px solid #397c84}.message[data-role="user"]{border-left:4px solid #b28631}.message[data-role="tool"]{border-left:4px solid #8572b6}.message[data-role="system"]{border-left:4px solid #6d7981}
.badge{display:inline-block;padding:1px 7px;border-radius:4px;background:var(--soft);font-size:12px;margin-right:8px}.snippet{color:var(--muted);font-size:13px;font-weight:400}.empty{padding:14px;color:var(--muted)}pre{font:13px/1.55 ui-monospace,SFMono-Regular,Consolas,monospace;white-space:pre-wrap;overflow-wrap:anywhere;tab-size:2;background:#f5f8fa;border:1px solid #e1e8ed;border-radius:5px;padding:12px;margin:8px 0;max-height:65vh;overflow:auto}.warning{background:#fff6df;border:1px solid #ebd397;padding:10px 12px;border-radius:6px}.field-name{font-size:13px;font-weight:600;margin-top:8px}.notice{border-left:3px solid var(--accent);padding-left:10px}.toolbar{margin:6px 0}.raw-preview{max-height:55vh}.diagnostic{border-left:4px solid #bb8730}
@media(max-width:600px){main{padding:14px 10px 40px}.panel{padding:12px}.detail-body{padding:8px}.stats{grid-template-columns:repeat(2,1fr)}h1{font-size:23px}nav button{padding:5px 9px}}
</style>
</head>
<body>
<main>
<header>
<h1 id="heading">Run 数据集阅读器</h1>
<p class="muted">离线数据集 · 按窗口阅读完整对话、模型调用与评分 · 大内容按需展开</p>
<div class="toolbar"><button id="download-all" class="primary" type="button">下载完整 JSON</button><span id="schema-label" class="muted"></span></div>
<div id="stats" class="stats"></div>
</header>
<nav id="navigation" aria-label="内容分区"></nav>
<div id="panels"></div>
<noscript><p class="warning">请启用浏览器 JavaScript 以阅读轨迹。所有代码与数据均包含在本文件中，无需网络。</p></noscript>
</main>
<script id="run-data" type="application/json">'''


_TAIL = r'''</script>
<script nonce="__NONCE__">
"use strict";
(() => {
  const rawJSON = document.getElementById("run-data").textContent;
  const list = value => Array.isArray(value) ? value : [];
  const object = value => value !== null && typeof value === "object" && !Array.isArray(value);
  const has = (value, key) => value != null && Object.prototype.hasOwnProperty.call(value, key);

  let payload;
  let dataset = false;
  try {
    payload = JSON.parse(rawJSON);
    if (!object(payload)) throw new Error("运行数据必须是 JSON 对象");
    dataset = payload.format === "sortinostreet.run_dataset";
    if (!dataset && payload.format !== "sortinostreet.run_export") {
      throw new Error("不支持的运行数据格式");
    }
    if (typeof payload.run_id !== "string" || !payload.run_id.trim()) {
      throw new Error("运行数据缺少有效的 run_id");
    }
    if (!object(dataset ? payload.run : payload.run_card)) {
      throw new Error(dataset ? "数据集缺少 run 对象" : "归档缺少 run_card 对象");
    }
    if (dataset && !object(payload.tools)) throw new Error("数据集缺少 tools 对象");
    if (!Array.isArray(payload.windows) || payload.windows.some(window =>
      !object(window) || typeof window.window_id !== "string" || !window.window_id.trim() ||
      !Array.isArray(window.attempts) || window.attempts.some(attempt =>
        !object(attempt) || typeof attempt.attempt_id !== "string" || !attempt.attempt_id.trim() ||
        !(dataset ? Array.isArray(attempt.messages) : object(attempt.record))))) {
      throw new Error("运行数据的 windows / attempts 结构不完整");
    }
  } catch (error) {
    const failure = document.createElement("p");
    failure.className = "warning";
    failure.textContent = "无法解析嵌入的 JSON：" + String(error);
    document.getElementById("panels").append(failure);
    return;
  }
  const windows = list(payload.windows);
  const scored = dataset
    ? windows.flatMap(window => list(window.evaluations)).concat(list(payload.unmatched_evaluations))
    : list(payload.scored_windows);
  const traces = new Map(scored.map(item => [dataset ? item.evaluation_id : item.trace_id, item]));
  const evaluationWindows = new Map();
  const evaluationLinksByAttempt = new Map();
  if (dataset) {
    for (const window of windows) {
      for (const evaluation of list(window.evaluations)) evaluationWindows.set(evaluation, window);
    }
    for (const evaluation of scored) {
      for (const link of invocationLinks(evaluation.conversation_matches)) {
        if (!evaluationLinksByAttempt.has(link.attempt_id)) evaluationLinksByAttempt.set(link.attempt_id, []);
        evaluationLinksByAttempt.get(link.attempt_id).push({...link, evaluation_id: evaluation.evaluation_id});
      }
    }
  }
  const PAGE = 25;
  const TEXT_CHUNK = 16000;
  const runName = String(payload.run_id == null ? "未命名 run" : payload.run_id);
  const fileStem = (runName.replace(/[^A-Za-z0-9_.-]+/g, "_").slice(0, 100) || "run");

  function el(tag, text, className) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = String(text);
    if (className) node.className = className;
    return node;
  }
  function button(label, action, className) {
    const node = el("button", label, className);
    node.type = "button";
    node.addEventListener("click", action);
    return node;
  }
  function empty(container, message = "没有记录") {
    container.append(el("p", message, "empty"));
  }
  function download(text, filename, mime = "application/json;charset=utf-8") {
    const url = URL.createObjectURL(new Blob([text], {type: mime}));
    const link = el("a");
    link.href = url;
    link.download = filename;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30000);
  }
  function jsonText(value) {
    const encoded = JSON.stringify(value, null, 2);
    return encoded === undefined ? "undefined" : encoded;
  }
  function describe(value) {
    if (Array.isArray(value)) return value.length + " 项";
    if (object(value)) return Object.keys(value).length + " 个字段";
    if (typeof value === "string") return value.length.toLocaleString() + " 字符";
    return String(value);
  }
  function snippet(value, limit = 140) {
    if (typeof value !== "string") return describe(value);
    return value.replace(/\s+/g, " ").slice(0, limit) + (value.length > limit ? " …" : "");
  }
  function sourceLabel(source) {
    if (typeof source === "string") return source;
    if (!object(source)) return "来源未标注";
    const path = source.path || source.file || source.relative_path || source.source_id;
    const line = source.line == null ? (source.line_number == null ? source.line_start : source.line_number) : source.line;
    const range = source.line_end == null || source.line_end === line ? "" : "–" + String(source.line_end);
    if (path) return String(path) + (line == null ? "" : ":" + String(line) + range);
    return snippet(JSON.stringify(source), 180);
  }
  function lazy(label, render, className) {
    const details = el("details", undefined, className);
    details.append(el("summary", label));
    let loaded = false;
    details.addEventListener("toggle", () => {
      if (!details.open || loaded) return;
      loaded = true;
      const body = el("div", undefined, "detail-body");
      details.append(body);
      try { render(body); }
      catch (error) { body.append(el("p", "显示此项时发生错误：" + String(error), "warning")); }
    });
    return details;
  }

  // A large string never becomes thousands of message nodes or one giant text layout.
  function textPager(container, value, filename = "field.txt") {
    const text = String(value);
    const pages = Math.max(1, Math.ceil(text.length / TEXT_CHUNK));
    let page = 0;
    const controls = el("div", undefined, "pager");
    const prev = button("上一段", () => { page--; paint(); });
    const next = button("下一段", () => { page++; paint(); });
    const position = el("span", "", "muted");
    controls.append(prev, position, next, button("下载此文本", () => download(text, filename, "text/plain;charset=utf-8")));
    const pre = el("pre", "", "raw-preview");
    container.append(controls, pre);
    function paint() {
      pre.textContent = text.slice(page * TEXT_CHUNK, (page + 1) * TEXT_CHUNK);
      position.textContent = "第 " + (page + 1) + "/" + pages + " 段 · 共 " + text.length.toLocaleString() + " 字符";
      prev.disabled = page === 0;
      next.disabled = page === pages - 1;
      pre.scrollTop = 0;
    }
    paint();
  }
  function collection(container, items, render, pageSize = PAGE, afterPaint) {
    if (!items.length) { empty(container); return; }
    let page = 0;
    const pages = Math.ceil(items.length / pageSize);
    const controls = el("div", undefined, "pager");
    const prev = button("上一页", () => { page--; paint(); });
    const next = button("下一页", () => { page++; paint(); });
    const status = el("span", "", "muted");
    controls.append(prev, status, next);
    const body = el("div");
    container.append(controls, body);
    function paint() {
      body.replaceChildren();
      const start = page * pageSize;
      const end = Math.min(start + pageSize, items.length);
      const fragment = document.createDocumentFragment();
      for (let index = start; index < end; index++) fragment.append(render(items[index], index));
      body.append(fragment);
      status.textContent = (start + 1) + "–" + end + " / " + items.length.toLocaleString();
      prev.disabled = page === 0;
      next.disabled = page === pages - 1;
      if (afterPaint) afterPaint(body);
    }
    paint();
  }
  function rawView(label, value) {
    return lazy(label, body => {
      body.append(button("下载此 JSON", () => download(jsonText(value), fileStem + "-record.json")));
      textPager(body, jsonText(value), fileStem + "-record.json");
    });
  }
  function jsonDetails(label, value) {
    return lazy(label + " · " + describe(value), body => {
      if (Array.isArray(value)) {
        body.append(rawView("查看整个数组的 JSON 文本", value));
        collection(body, value, (item, index) => jsonDetails("[" + index + "]", item));
      } else if (object(value)) {
        body.append(rawView("查看完整 JSON 文本", value));
        collection(body, Object.entries(value), ([key, item]) => jsonDetails(key, item), 40);
      } else if (typeof value === "string") {
        textPager(body, value);
      } else {
        body.append(el("pre", String(value)));
      }
    });
  }
  function wrapperDetails(label, wrapper) {
    return lazy(label, body => {
      if (!object(wrapper)) { body.append(jsonDetails("记录", wrapper)); return; }
      if (has(wrapper, "source")) {
        body.append(el("p", sourceLabel(wrapper.source), "source"), jsonDetails("完整来源", wrapper.source));
      }
      for (const [key, value] of Object.entries(wrapper)) {
        if (key !== "source") body.append(jsonDetails(key, value));
      }
      body.append(rawView("完整记录 JSON", wrapper));
    });
  }
  function messageNode(message, index, calls = [], final = false) {
    const role = object(message) ? String(message.role || "未标注 role") : "非对象消息";
    const content = object(message) ? message.content : message;
    const details = lazy("", body => {
      body.append(el("p", "role: " + role, "field-name"));
      if (object(message) && has(message, "content")) {
        body.append(el("p", role === "tool" ? "工具返回 · content" : "content", "field-name"));
        if (typeof message.content === "string") textPager(body, message.content, fileStem + "-message-" + index + ".txt");
        else body.append(jsonDetails("content", message.content));
      }
      if (object(message)) {
        for (const [key, value] of Object.entries(message)) {
          if (key === "role" || key === "content") continue;
          const prefix = /reasoning|thinking/i.test(key) ? "推理字段 · " : /tool_calls|function_call/.test(key) ? "工具调用 · " : "";
          body.append(jsonDetails(prefix + key, value));
        }
      }
      if (calls.length) body.append(lazy("此消息的模型调用元数据 · " + calls.length, target => {
        collection(target, calls, callNode);
      }));
      body.append(rawView("完整消息 JSON（所有字段）", message));
    }, "message");
    details.dataset.role = role;
    details.firstElementChild.append(el("span", "#" + (index + 1) + " " + role + (final ? " · 最终回复" : ""), "badge"),
      el("span", "message_index=" + index + " · " + snippet(content), "snippet"));
    return details;
  }
  function callNode(call, index) {
    const messageIndex = object(call) && has(call, "message_index") ? call.message_index : null;
    const title = "模型调用 " + (index + 1) + (messageIndex === null ? "" : " · message_index=" + messageIndex + "（消息 #" + (messageIndex + 1) + "）");
    return wrapperDetails(title + " · " + sourceLabel(call.source), call);
  }
  function windowCoordinate(window) {
    if (!dataset) return object(window.coordinate) ? window.coordinate : {};
    return Object.fromEntries(["turn", "as_of", "phase", "session_date", "intraday_seq"]
      .filter(key => has(window, key)).map(key => [key, window[key]]));
  }
  function availableTools(names) {
    return lazy("可用工具 available_tools · " + names.length + " 项（原始顺序）", body => {
      body.append(jsonDetails("有序工具名", names));
      collection(body, names, (name, index) => {
        const definitions = object(payload.tools) ? payload.tools : {};
        if (has(definitions, name)) return jsonDetails("#" + (index + 1) + " " + name + " · 完整工具定义", definitions[name]);
        return el("p", "#" + (index + 1) + " " + name + "：全局 tools 中未找到定义。", "warning");
      });
    });
  }
  function invocationLinks(value) {
    return list(value).filter(link => object(link) && link.match === "invocation_id");
  }
  function matchSummary(links) {
    return links.length ? links.length + " 条精确关联" : "没有关联记录";
  }
  function matchNode(label, link, render) {
    return lazy(label + " · invocation_id 唯一匹配", body => {
      body.append(jsonDetails("关联记录", link));
      if (render) render(body);
    });
  }
  function traceNode(trace, index) {
    const record = dataset ? trace : object(trace.record) ? trace.record : {};
    const id = dataset ? trace.evaluation_id : trace.trace_id;
    const title = String(id == null ? "评分记录 " + (index + 1) : id);
    const links = invocationLinks(dataset ? trace.conversation_matches : trace.conversation_candidates);
    const window = evaluationWindows.get(trace);
    const turn = has(record, "turn") ? record.turn : window ? window.turn : null;
    return lazy(title + " · turn=" + String(turn == null ? "—" : turn) + " · " + matchSummary(links), body => {
      body.append(el("p", sourceLabel(trace.source), "source"));
      if (window) body.append(jsonDetails("所属窗口坐标 · " + window.window_id, windowCoordinate(window)));
      const reason = dataset ? trace.unmatched_reason : trace.reason;
      if (reason) body.append(el("p", "未关联原因：" + reason, "notice"));
      collection(body, links, link => matchNode(String(link.attempt_id), link));
      for (const key of ["net_equity", "reward", "cost", "orders", "fills", "corporate_actions", "rejects"]) {
        if (has(record, key)) body.append(jsonDetails(key, record[key]));
      }
      if (dataset && links.length) body.append(el("p", "重复的决策理由和订单可在关联对话的 messages 和 decision 中查看。", "notice"));
      body.append(jsonDetails("完整评分 / 订单 / 成交记录", record));
      body.append(rawView(dataset ? "完整 evaluation JSON" : "完整 trace JSON", trace));
    });
  }
  function attemptNode(attempt, index) {
    const record = dataset ? attempt : object(attempt.record) ? attempt.record : {};
    const messages = list(record.messages);
    const calls = list(dataset ? attempt.model_calls : attempt.llm_calls);
    const attemptName = String(attempt.attempt_id == null ? index + 1 : attempt.attempt_id);
    const links = dataset ? list(evaluationLinksByAttempt.get(attempt.attempt_id)) : invocationLinks(attempt.trace_links);
    return lazy("Attempt " + attemptName + " · " + messages.length + " 条消息 · " + calls.length + " 条模型调用记录", body => {
      body.append(el("p", sourceLabel(attempt.source), "source"));
      body.append(jsonDetails(dataset ? "metadata" : "meta_info", dataset ? attempt.metadata : record.meta_info));
      const toolbar = el("div", undefined, "toolbar");
      const messageArea = el("div");
      toolbar.append(button("展开当前页消息", () => messageArea.querySelectorAll("details.message").forEach(node => { node.open = true; })),
                     button("折叠当前页消息", () => messageArea.querySelectorAll("details.message").forEach(node => { node.open = false; })));
      body.append(el("h3", "按 role 阅读消息"), toolbar, messageArea);
      collection(messageArea, messages, (message, i) => messageNode(message, i,
        dataset ? calls.filter(call => call.message_index === i) : [], dataset && attempt.final_message_index === i), 15);
      body.append(dataset ? availableTools(list(attempt.available_tools)) : jsonDetails("工具定义 tools", record.tools),
        jsonDetails(dataset ? "决策 decision" : "执行结果 outcome", dataset ? attempt.decision : record.outcome));
      if (dataset && has(attempt, "final_message_index")) {
        body.append(el("p", "final_message_index=" + attempt.final_message_index + "，对应消息 #" + (attempt.final_message_index + 1) + "。", "notice"));
        if (Number.isSafeInteger(attempt.final_message_index) && has(messages, attempt.final_message_index)) {
          body.append(lazy("阅读最终回复", target => target.append(messageNode(messages[attempt.final_message_index], attempt.final_message_index,
            calls.filter(call => call.message_index === attempt.final_message_index), true))));
        }
      }
      body.append(lazy("逐次模型调用元数据 · " + calls.length, target => {
        collection(target, calls, callNode);
      }));
      body.append(lazy("评分记录匹配 · " + matchSummary(links), target => {
        collection(target, links, (link, i) => matchNode(String(dataset ? link.evaluation_id : link.trace_id), link, body => {
          const id = dataset ? link.evaluation_id : link.trace_id;
          if (traces.has(id)) body.append(traceNode(traces.get(id), i));
          else body.append(el("p", "未找到对应评分记录；原始关联信息保留如上。", "muted"));
        }));
      }));
      for (const [key, value] of Object.entries(record)) {
        const shown = dataset ? ["attempt_id", "metadata", "available_tools", "messages", "model_calls", "decision", "final_message_index"]
          : ["meta_info", "messages", "tools", "outcome"];
        if (!shown.includes(key)) body.append(jsonDetails(key, value));
      }
      body.append(rawView("完整 attempt JSON", attempt));
    });
  }
  function windowNode(window, index) {
    const coordinate = windowCoordinate(window);
    const title = [String(window.window_id == null ? "窗口 " + (index + 1) : window.window_id),
      "phase=" + String(coordinate.phase == null ? "—" : coordinate.phase),
      "as_of=" + String(coordinate.as_of == null ? "—" : coordinate.as_of),
      "turn=" + String(coordinate.turn == null ? "—" : coordinate.turn)].join(" · ");
    return lazy(title + " · " + list(window.attempts).length + " attempts" + (dataset ? " · " + list(window.evaluations).length + " evaluations" : ""), body => {
      body.append(jsonDetails("完整窗口坐标", coordinate));
      body.append(el("p", "按导出顺序展示全部 attempts。", "muted"));
      collection(body, list(window.attempts), attemptNode, 10);
      if (dataset) {
        body.append(el("h3", "窗口评分、订单与成交"));
        collection(body, list(window.evaluations), traceNode);
        for (const [key, value] of Object.entries(window)) {
          if (!["window_id", "turn", "as_of", "phase", "session_date", "intraday_seq", "attempts", "evaluations"].includes(key)) body.append(jsonDetails(key, value));
        }
      }
      body.append(rawView("完整窗口 JSON", window));
    }, "window");
  }

  document.getElementById("heading").textContent = runName;
  document.title = runName + " · 数据集阅读器";
  document.getElementById("schema-label").textContent = payload.format
    + (dataset ? " · 下载保留原始数据集 JSON" : " · 下载保留原始归档 JSON");
  document.getElementById("download-all").addEventListener("click", () => download(rawJSON, fileStem + ".json"));
  const statValues = [["窗口", windows.length], ["Attempts", windows.reduce((sum, item) => sum + list(item.attempts).length, 0)],
    ["评分记录", scored.length], [dataset ? "运行事件" : "诊断", list(dataset ? payload.run_events : payload.diagnostics).length]];
  for (const [label, value] of statValues) {
    const card = el("div", undefined, "stat");
    card.append(el("strong", value.toLocaleString()), el("span", label));
    document.getElementById("stats").append(card);
  }

  const sections = [];
  function section(id, label, render) {
    const panel = el("section", undefined, "panel");
    panel.id = "panel-" + id;
    panel.hidden = true;
    panel.setAttribute("aria-label", label);
    let rendered = false;
    const tab = button(label, () => {
      for (const other of sections) { other.panel.hidden = true; other.tab.setAttribute("aria-selected", "false"); }
      panel.hidden = false;
      tab.setAttribute("aria-selected", "true");
      if (!rendered) { rendered = true; render(panel); }
    });
    tab.setAttribute("aria-controls", panel.id);
    tab.setAttribute("aria-selected", "false");
    sections.push({panel, tab});
    document.getElementById("navigation").append(tab);
    document.getElementById("panels").append(panel);
    return tab;
  }

  const firstTab = section("windows", "窗口与消息", panel => {
    panel.append(el("h2", "窗口与消息"));
    const controls = el("div", undefined, "controls");
    const searchLabel = el("label", "搜索窗口全文（含 messages、工具参数和返回值）", "search-label");
    const search = el("input");
    search.type = "search";
    search.placeholder = "输入关键词；清空以显示所有窗口";
    searchLabel.append(search);
    const phaseLabel = el("label", "Phase");
    const phase = el("select");
    const phases = [...new Set(windows.map(item => String(windowCoordinate(item).phase == null ? "" : windowCoordinate(item).phase)))].sort();
    const all = el("option", "全部 phase"); all.value = "all"; phase.append(all);
    phases.forEach((value, index) => { const option = el("option", value || "（未标注）"); option.value = String(index); phase.append(option); });
    phaseLabel.append(phase);
    controls.append(searchLabel, phaseLabel);
    const status = el("p", "", "muted");
    status.setAttribute("role", "status");
    status.setAttribute("aria-live", "polite");
    const results = el("div");
    panel.append(controls, status, results);
    let generation = 0;
    let timer;
    async function filter() {
      const ticket = ++generation;
      const query = search.value.toLocaleLowerCase().trim();
      const selected = phase.value === "all" ? null : phases[Number(phase.value)];
      const found = [];
      status.textContent = query ? "正在搜索窗口全文…" : "正在筛选…";
      // Yield between batches, so a long run stays responsive while searching.
      for (let index = 0; index < windows.length; index++) {
        if (ticket !== generation) return;
        const item = windows[index];
        const itemPhase = String(windowCoordinate(item).phase == null ? "" : windowCoordinate(item).phase);
        if ((selected === null || selected === itemPhase) && (!query || JSON.stringify(item).toLocaleLowerCase().includes(query))) found.push(item);
        if (query && index % 20 === 19) await new Promise(resolve => setTimeout(resolve, 0));
      }
      if (ticket !== generation) return;
      results.replaceChildren();
      status.textContent = "匹配 " + found.length.toLocaleString() + " / " + windows.length.toLocaleString() + " 个窗口；每页最多 " + PAGE + " 个。";
      collection(results, found, windowNode);
    }
    search.addEventListener("input", () => { generation++; clearTimeout(timer); timer = setTimeout(filter, 250); });
    phase.addEventListener("change", () => { clearTimeout(timer); filter(); });
    filter();
  });

  section("overview", "模型与配置", panel => {
    panel.append(el("h2", "模型、配置与运行分段"));
    const card = object(dataset ? payload.run : payload.run_card) ? (dataset ? payload.run : payload.run_card) : {};
    panel.append(jsonDetails("模型信息 llm", card.llm), jsonDetails("完整配置 config", card.config),
      jsonDetails("Harness manifest", card.harness_manifest), jsonDetails(dataset ? "完整运行元数据 run" : "完整 run_card", card),
      jsonDetails(dataset ? "统计 statistics" : "Summary", dataset ? payload.statistics : payload.summary));
    if (dataset) panel.append(jsonDetails("历史配置 previous_configurations", payload.previous_configurations),
      jsonDetails("完整工具定义 tools（按名称）", payload.tools));
    panel.append(lazy("Segments · " + list(payload.segments).length, body => {
      collection(body, list(payload.segments), (item, i) => wrapperDetails("Segment " + (i + 1) + " · " + sourceLabel(item.source), item));
    }));
    const diagnostics = list(dataset ? payload.limitations : payload.diagnostics);
    panel.append(lazy((dataset ? "数据限制 limitations" : "Diagnostics") + " · " + diagnostics.length, body => {
      collection(body, diagnostics, (item, i) => {
        const details = wrapperDetails(String(item.code || "诊断 " + (i + 1)) + " · " + String(item.message || ""), item);
        details.classList.add("diagnostic");
        return details;
      });
    }));
  });
  section("scored", "评分与成交", panel => {
    panel.append(el("h2", "评分、订单与成交"));
    if (dataset) {
      collection(panel, windows.filter(window => list(window.evaluations).length), window => lazy(
        String(window.window_id) + " · as_of=" + String(window.as_of == null ? "—" : window.as_of) + " · " + list(window.evaluations).length + " evaluations",
        body => {
          body.append(jsonDetails("窗口坐标", windowCoordinate(window)));
          collection(body, list(window.evaluations), traceNode);
        }));
      panel.append(lazy("未匹配窗口的评分 unmatched_evaluations · " + list(payload.unmatched_evaluations).length, body => {
        collection(body, list(payload.unmatched_evaluations), traceNode);
      }));
    } else collection(panel, scored, traceNode);
  });
  section("calls", "未匹配调用", panel => {
    panel.append(el("h2", "未匹配的模型调用"));
    if (dataset) panel.append(el("p", "未能唯一对应到已保存 assistant 消息的响应保留在这里，可展开阅读全部响应内容及元数据。", "notice"));
    collection(panel, list(dataset ? payload.unmatched_calls : payload.unmatched_llm_calls), (item, i) => wrapperDetails("调用 " + (i + 1) + " · " + String(item.unmatched_reason || item.reason || "原因未标注"), item));
  });
  if (dataset) section("partial", "未完成交互", panel => {
    panel.append(el("h2", "未完成交互的日志片段"),
      el("p", "这些片段保留未完成交互中的日志内容，可能是截断输出；请结合来源及相邻调用记录阅读。", "notice"));
    collection(panel, list(payload.partial_interactions), (item, i) => wrapperDetails(
      "片段 " + (i + 1) + " · " + sourceLabel(item.source), item));
  });
  section("artifacts", dataset ? "执行事件与来源" : "账户与附件", panel => {
    if (dataset) {
      panel.append(el("h2", "执行事件与数据来源"), el("p", "评分记录以外保留的执行事件可在此查看；成交结果也可在各窗口的 evaluations 中阅读。", "notice"));
      collection(panel, list(payload.execution_events), (item, i) => wrapperDetails("执行事件 " + (i + 1), item));
      panel.append(jsonDetails("来源与处理说明 provenance", payload.provenance));
    } else {
      panel.append(el("h2", "账户、账本、checkpoint 与来源"));
      for (const [key, value] of Object.entries(object(payload.artifacts) ? payload.artifacts : {})) panel.append(jsonDetails(key, value));
      panel.append(jsonDetails("完整 artifacts", payload.artifacts), jsonDetails("Sources", payload.sources));
    }
  });
  section("logs", dataset ? "运行事件" : "运行日志", panel => {
    if (dataset) {
      panel.append(el("h2", "异常、重试与恢复事件"), el("p", "run_events 保留异常及运行生命周期记录，多行错误详情随事件展开。", "notice"));
      collection(panel, list(payload.run_events), (item, i) => wrapperDetails(
        [String(item.timestamp || "事件 " + (i + 1)), String(item.level || ""), snippet(item.message || "")].filter(Boolean).join(" · "), item));
    } else {
      panel.append(el("h2", "Runtime logs"));
      collection(panel, list(payload.runtime_logs), (item, index) => lazy(sourceLabel(item.source), body => {
        body.append(jsonDetails("来源", item.source));
        textPager(body, item.text == null ? "" : item.text, fileStem + "-runtime-" + (index + 1) + ".log");
        body.append(rawView("完整日志记录 JSON", item));
      }));
    }
  });
  section("raw", "完整原始 JSON", panel => {
    const notice = "这里按字符分段显示嵌入的完整 JSON。下载直接使用原始 JSON 文本，保留所有字段和数值。";
    panel.append(el("h2", "完整原始 JSON"), el("p", notice, "notice"));
    panel.append(button("下载完整 JSON", () => download(rawJSON, fileStem + ".json"), "primary"));
    panel.append(lazy("分段查看完整 JSON", body => textPager(body, rawJSON, fileStem + ".json")));
    const standard = new Set(dataset
      ? ["format", "run_id", "run", "previous_configurations", "segments", "tools", "windows", "unmatched_calls", "unmatched_evaluations", "partial_interactions", "execution_events", "run_events", "statistics", "limitations", "provenance"]
      : ["format", "run_id", "summary", "run_card", "segments", "windows", "scored_windows", "unmatched_llm_calls", "artifacts", "runtime_logs", "sources", "diagnostics"]);
    for (const [key, value] of Object.entries(payload)) {
      if (!standard.has(key)) panel.append(jsonDetails("其他字段 · " + key, value));
    }
  });
  firstTab.click();
})();
</script>
</body>
</html>
'''


def write_html(payload: dict, destination: Path) -> None:
    """Atomically write an offline HTML reader without changing the export payload.

    Escaping every ``<`` prevents an embedded string from ending the JSON script
    element, including mixed-case ``</script>`` attacks. No record is interpolated
    into the executable JavaScript, HTML attributes, CSS, or an HTML rendering sink.
    The reader displays plain run datasets and archives. Full JSON downloads
    use the original embedded text, preserving the schema and large integer values.
    """
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    nonce = secrets.token_urlsafe(24)
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", errors="backslashreplace", newline="\n", prefix=".run-viewer-",
            suffix=".html", dir=destination.parent, delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(_HEAD.replace("__NONCE__", nonce))
            for chunk in encoder.iterencode(payload):
                stream.write(chunk.replace("&", "\\u0026").replace("<", "\\u003c")
                             .replace(">", "\\u003e").replace("\u2028", "\\u2028")
                             .replace("\u2029", "\\u2029"))
            stream.write(_TAIL.replace("__NONCE__", nonce))
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
