"use strict";

const $ = (id) => document.getElementById(id);
const state = { view: "overview", lines: [], flags: [], catalog: [], chats: [],
  chat: "", messages: [], job: "", busy: false, tui: "", server: {}, lifecycle: false, commands: [] };
const emptyView = $("messages").firstElementChild.cloneNode(true);
const narrowAgentLayout = window.matchMedia("(max-width: 740px)");
const efforts = { off: "关闭", minimal: "极低", low: "低", medium: "中", high: "高", xhigh: "很高", max: "最高", ultra: "最高" };

async function api(path, data) {
  const response = await fetch(path, data === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data),
  });
  const result = await response.json();
  if (response.status === 401) location.replace("/login");
  if (!response.ok) throw new Error(result.error || "请求未完成");
  return result;
}

function feedback(id, text = "", good = false) {
  const element = $(id);
  element.textContent = text;
  element.hidden = !text;
  element.classList.toggle("good", good);
}

function duration(seconds) {
  if (!Number.isFinite(seconds)) return "";
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor(seconds % 86400 / 3600);
  const minutes = Math.floor(seconds % 3600 / 60);
  if (days) return `${days} 天 ${hours} 小时`;
  if (hours) return `${hours} 小时 ${minutes} 分`;
  return `${minutes} 分钟`;
}

function setSidebar(open) {
  $("chat-sidebar").classList.toggle("is-open", open);
  $("sidebar-scrim").hidden = !open;
  $("toggle-sidebar").setAttribute("aria-expanded", String(open));
}

function nearMessageEnd(area) {
  return area.scrollHeight - area.scrollTop - area.clientHeight < 85;
}

function sizeMobileMessage() {
  if (!narrowAgentLayout.matches || state.view !== "agent") return;
  const input = $("message");
  const area = $("messages");
  const atBottom = nearMessageEnd(area);
  input.style.removeProperty("height");
  if (input.value) input.style.height = `${input.scrollHeight}px`;
  if (atBottom) area.scrollTop = area.scrollHeight;
}

function syncAgentViewport() {
  if (state.view !== "agent") return;
  const viewport = window.visualViewport;
  const useVisibleViewport = narrowAgentLayout.matches && viewport && Math.abs(viewport.scale - 1) < .01;
  const height = useVisibleViewport ? `${Math.floor(viewport.height)}px` : "";
  const top = useVisibleViewport ? `${Math.round(viewport.offsetTop)}px` : "";
  const { style } = document.body;
  if (style.getPropertyValue("--agent-viewport-height") === height && style.getPropertyValue("--agent-viewport-top") === top) return;
  const area = $("messages");
  const atBottom = nearMessageEnd(area);
  style.setProperty("--agent-viewport-height", height);
  style.setProperty("--agent-viewport-top", top);
  if (atBottom) area.scrollTop = area.scrollHeight;
}

function showView() {
  const requested = location.hash.slice(1);
  const pages = { overview: "实时监控", console: "实例控制台", players: "玩家", backups: "世界备份", files: "文件",
    servers: "服务器管理" };
  const view = requested in pages || requested === "agent" ? requested : "overview";
  state.view = view;
  $("server-view").hidden = view === "agent";
  $("server-view").classList.toggle("console-layout", view === "console");
  $("agent-view").hidden = view !== "agent";
  document.body.classList.toggle("agent-active", view === "agent");
  for (const page of Object.keys(pages)) $(`${page}-view`).hidden = view !== page;
  $("switch-link").hidden = view === "servers";
  $("breadcrumb-view").textContent = pages[view] || "";
  document.querySelector(`.site-nav [data-view="${view}"]`)?.scrollIntoView({ block: "nearest", inline: "nearest" });
  document.querySelectorAll("[data-view]").forEach((link) => {
    if (link.dataset.view === view) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  });
  if (view !== "agent") setSidebar(false);
  if (view === "overview") window.monitorView?.show();
  if (view === "servers") window.serversView?.show();
  if (["players", "backups", "files"].includes(view)) window.manageView?.show(view);
  if (view === "console") refreshLogs(true);
  if (view === "agent") {
    syncAgentViewport();
    sizeMobileMessage();
    refreshCatalog();
    refreshChats();
    refreshHistory();
  }
}

function updateLifecycle() {
  const permissions = "当前面板账号缺少启动系统服务的权限";
  const { time, running, stale, canStart } = state.server;
  for (const [name, allowed] of [["start", !running && canStart], ["restart", running && canStart],
    ["stop", running]]) {
    const button = $(`${name}-server`);
    button.disabled = state.lifecycle || !time || Boolean(stale) || !allowed;
    button.title = time && name !== "stop" && !canStart ? permissions : "";
  }
  $("start-server").hidden = !time || Boolean(running);
  $("restart-server").hidden = Boolean(time && !running);
  $("stop-server").hidden = Boolean(time && !running);
}

function applyServerStatus(m) {
  if (!m || !m.time) return;
  state.server = m;
  updateLifecycle();
  const status = $("server-state");
  status.classList.toggle("online", Boolean(m.ready && !m.stale));
  status.classList.toggle("offline", !m.running);
  status.lastElementChild.textContent = m.stale ? "采样暂不可用" : m.ready ? "在线" : m.running ? "启动中" : "离线";
  if (m.instance?.name) {
    $("instance-name").textContent = m.instance.name;
    document.title = `${m.instance.name} · BlockPilot`;
  }
  $("version").textContent = m.version ? `版本 ${m.version}` : "";
  $("version").hidden = !m.version;
  $("uptime").textContent = m.uptimeSeconds ? `已运行 ${duration(m.uptimeSeconds)}` : "";
  $("uptime").hidden = !m.uptimeSeconds;
}

function statusLost() {
  state.server = { ...state.server, stale: true };
  updateLifecycle();
  $("server-state").lastElementChild.textContent = "连接中断";
  $("server-state").classList.remove("online");
}

async function refreshStatus(force = false) {
  if (!force && ["overview", "servers", "players"].includes(state.view) && !document.hidden) return;
  try {
    const { metrics } = await api("/api/status");
    applyServerStatus(metrics);
  } catch {
    statusLost();
  }
}

function applyLogFilter() {
  const box = $("log-text");
  const text = $("log-search").value.toLowerCase();
  const level = $("log-level").value;
  const hideMonitor = $("hide-monitor").checked;
  const visible = state.lines.filter((line, index) => line.toLowerCase().includes(text)
    && (!level || line.includes(`/${level}]`)) && !(hideMonitor && state.flags[index]));
  const nodes = visible.map((line) => {
    const span = document.createElement("span");
    span.textContent = line + "\n";
    if (line.includes("/WARN]")) span.className = "log-warn";
    if (line.includes("/ERROR]")) span.className = "log-error";
    return span;
  });
  box.replaceChildren(...(nodes.length ? nodes : [document.createTextNode("没有符合条件的日志")]));
  if ($("pause-log").getAttribute("aria-pressed") !== "true") box.scrollTop = box.scrollHeight;
}

async function refreshLogs(force = false) {
  if (state.view !== "console" || document.hidden ||
      (!force && $("pause-log").getAttribute("aria-pressed") === "true")) return;
  try {
    const { lines, monitor } = await api("/api/logs?lines=320");
    if (JSON.stringify(lines) !== JSON.stringify(state.lines) || force) {
      state.lines = lines;
      state.flags = monitor || [];
      applyLogFilter();
    }
  } catch {
    $("log-text").textContent = "日志连接中断，正在重试…";
  }
}

function replaceOptions(element, options, preferred) {
  element.replaceChildren(...options.map(({ id, label }) => new Option(label, id)));
  if (options.some((option) => option.id === preferred)) element.value = preferred;
}

function updateComposer() {
  $("provider").disabled = Boolean(state.chat) || state.busy;
  $("model").disabled = state.busy || !$("model").value;
  $("effort").disabled = state.busy || !$("effort").value;
  $("send-chat").disabled = state.busy || !$("model").value;
  $("chat-history").querySelectorAll("button").forEach((button) => { button.disabled = state.busy; });
  $("new-chat").disabled = state.busy;
}

function chooseEfforts(preferred) {
  const item = state.catalog.find((model) => model.id === $("model").value && model.provider === $("provider").value);
  const options = item?.efforts.map((id) => ({ id, label: `思考 · ${efforts[id] || id}` })) ||
    [{ id: "", label: "思考强度" }];
  replaceOptions($("effort"), options, preferred || item?.defaultEffort);
  updateComposer();
}

function chooseModels(preferred, effort) {
  const provider = $("provider").value;
  const models = state.catalog.filter((item) => item.provider === provider);
  replaceOptions($("model"), models.length ? models : [{ id: "", label: "需要登录" }], preferred);
  $("provider-note").textContent = ["openai", "openai-codex"].includes(provider)
    ? "连接 ChatGPT 订阅后即可使用 GPT。" : "在本机配置此后端的 API 密钥后即可使用。";
  $("model-notice").hidden = Boolean(models.length);
  $("copy-login").textContent = "复制登录命令";
  chooseEfforts(effort);
}

async function refreshCatalog() {
  try {
    const { models, providers, defaultSelection } = await api("/api/models");
    if (JSON.stringify(models) === JSON.stringify(state.catalog) &&
        JSON.stringify(defaultSelection) === JSON.stringify(state.defaultSelection) && state.catalogLoaded) return;
    const useDefault = !state.catalogLoaded && !state.chat && defaultSelection;
    let selected = $("provider").value || "openai";
    if (useDefault) selected = defaultSelection.provider;
    else if (!state.catalogLoaded && !models.some((item) => item.provider === selected)) {
      selected = models.find((item) => ["openai", "openai-codex"].includes(item.provider))?.provider
        || models[0]?.provider || selected;
    }
    const model = useDefault ? defaultSelection.model : $("model").value;
    const effort = useDefault ? defaultSelection.effort : $("effort").value;
    state.catalog = models;
    state.defaultSelection = defaultSelection;
    state.catalogLoaded = true;
    const options = providers.filter((item) => ["openai", "deepseek", selected].includes(item.id)
      || models.some((model) => model.provider === item.id));
    replaceOptions($("provider"), options.map(({ id, label }) => ({
      id, label: label.replace(/^GPT · /, "").replace(/ (?:订阅|API)$/, ""),
    })), selected);
    chooseModels(model, effort);
  } catch (error) {
    $("provider-note").textContent = error.message;
    $("model-notice").hidden = false;
  }
}

function inlineText(parent, text) {
  for (const part of text.split(/(`[^`\n]+`|\*\*[^*\n]+\*\*)/g)) {
    if (part.startsWith("`") && part.endsWith("`") || part.startsWith("**") && part.endsWith("**")) {
      const code = part.startsWith("`");
      const element = document.createElement(code ? "code" : "strong");
      element.textContent = code ? part.slice(1, -1) : part.slice(2, -2);
      parent.append(element);
    } else if (part) parent.append(document.createTextNode(part));
  }
}

function renderAssistant(parent, text) {
  const blocks = text.split(/^```[^\n]*\n?/gm);
  for (const [index, block] of blocks.entries()) {
    if (index % 2) {
      const pre = document.createElement("pre");
      const code = document.createElement("code");
      code.textContent = block.trimEnd();
      pre.append(code);
      parent.append(pre);
      continue;
    }
    let list;
    let paragraph;
    for (const line of block.split("\n")) {
      if (!line.trim()) { paragraph = null; list = null; continue; }
      const title = line.match(/^#{1,6}\s+(.+)/);
      const item = line.match(/^\s*(?:([-*])|(\d+)\.)\s+(.+)/);
      if (title) {
        paragraph = null;
        list = null;
        const heading = document.createElement("h3");
        inlineText(heading, title[1]);
        parent.append(heading);
      } else if (item) {
        paragraph = null;
        const tag = item[2] ? "ol" : "ul";
        if (!list || list.localName !== tag) {
          list = document.createElement(tag);
          parent.append(list);
        }
        const entry = document.createElement("li");
        inlineText(entry, item[3]);
        list.append(entry);
      } else {
        list = null;
        if (!paragraph) {
          paragraph = document.createElement("p");
          parent.append(paragraph);
        } else paragraph.append(document.createTextNode("\n"));
        inlineText(paragraph, line);
      }
    }
  }
}

function renderMessages(messages) {
  const area = $("messages");
  const key = JSON.stringify([state.chat, messages]);
  if (area.dataset.content === key) return;
  area.dataset.content = key;
  const atBottom = nearMessageEnd(area);
  const empty = !state.chat && !messages.length;
  $("agent-body").classList.toggle("is-empty", empty);
  $("prompts").hidden = !empty;
  if (!messages.length) {
    if (!empty) { area.replaceChildren(); return; }
    area.replaceChildren(emptyView.cloneNode(true));
    return;
  }
  area.replaceChildren(...messages.map(({ role, text }) => {
    const bubble = document.createElement("article");
    bubble.className = `bubble ${role === "user" ? "user" : "assistant"}`;
    if (role === "user") bubble.textContent = text;
    else renderAssistant(bubble, text);
    return bubble;
  }));
  if (atBottom || state.busy) area.scrollTop = area.scrollHeight;
}

function renderChats() {
  const search = $("chat-search").value.trim().toLowerCase();
  const visible = state.chats.filter((chat) => chat.title.toLowerCase().includes(search));
  $("chat-history").replaceChildren(...visible.map((chat) => {
    const item = document.createElement("div");
    item.setAttribute("role", "listitem");
    const button = document.createElement("button");
    button.type = "button";
    button.className = "chat-entry";
    button.textContent = chat.title;
    button.title = chat.title;
    button.disabled = state.busy;
    if (chat.id === state.chat) button.setAttribute("aria-current", "true");
    button.addEventListener("click", () => {
      openChat(chat.id);
      setSidebar(false);
    });
    item.append(button);
    return item;
  }));
  if (!visible.length) {
    const empty = document.createElement("p");
    empty.textContent = search ? "没有匹配的会话" : "暂无会话";
    $("chat-history").append(empty);
  }
}

async function refreshChats() {
  try {
    const { chats } = await api("/api/chats");
    if (JSON.stringify(chats) !== JSON.stringify(state.chats) || !$("chat-history").childElementCount) {
      state.chats = chats;
      renderChats();
    }
  } catch (error) {
    feedback("chat-feedback", error.message);
  }
}

async function openChat(id) {
  state.chat = id;
  state.job = "";
  state.busy = false;
  state.tui = "";
  state.messages = [];
  $("copy-tui").hidden = true;
  $("agent-heading").textContent = "MC Agent";
  renderChats();
  feedback("chat-feedback");
  renderMessages([]);
  updateComposer();
  if (!id) {
    if (state.defaultSelection) {
      const { provider, model, effort } = state.defaultSelection;
      $("provider").value = provider;
      chooseModels(model, effort);
    }
    return;
  }
  try {
    const chat = await api(`/api/chat/${id}`);
    if (state.chat !== id) return;
    $("agent-heading").textContent = chat.title || "MC Agent";
    $("provider").value = chat.provider;
    chooseModels(chat.model, chat.effort);
    state.messages = chat.messages;
    state.job = chat.job || "";
    state.busy = Boolean(state.job);
    state.tui = chat.tui;
    $("copy-tui").hidden = !state.tui;
    renderMessages(state.messages);
    updateComposer();
  } catch (error) { feedback("chat-feedback", error.message); }
}

async function refreshHistory() {
  if (state.view !== "agent" || document.hidden || state.busy || !state.chat) return;
  const id = state.chat;
  try {
    const chat = await api(`/api/chat/${id}`);
    if (state.chat !== id || state.busy) return;
    state.messages = chat.messages;
    state.job = chat.job || "";
    state.busy = Boolean(state.job);
    renderMessages(state.messages);
    updateComposer();
  } catch (error) {
    feedback("chat-feedback", error.message);
  }
}

async function pollJob() {
  const id = state.job;
  if (!id || state.polling) return;
  state.polling = true;
  try {
    const turn = await api(`/api/turn/${id}`);
    if (state.job !== id) return;
    renderMessages([...state.messages, { role: "user", text: turn.message },
      { role: "assistant", text: turn.text || (turn.finished ? "回合已结束" : "处理中…") }]);
    if (turn.finished) {
      const chatId = state.chat;
      await refreshChats();
      await openChat(chatId);
      feedback("chat-feedback", turn.error || "");
      await refreshDeletions();
    }
  } catch (error) {
    feedback("chat-feedback", error.message);
  } finally {
    state.polling = false;
  }
}

async function refreshDeletions() {
  try {
    const { deletions } = await api("/api/deletions");
    const area = $("deletions");
    $("approval-count").textContent = deletions.length;
    $("approval-count").hidden = !deletions.length;
    const key = JSON.stringify(deletions);
    if (area.dataset.content === key) return;
    area.dataset.content = key;
    area.hidden = !deletions.length;
    const title = document.createElement("h2");
    title.textContent = "等待确认的删除";
    area.replaceChildren(title, ...deletions.map((request) => {
      const entry = document.createElement("div");
      entry.className = "deletion-item";
      const path = document.createElement("code");
      path.textContent = request.path;
      entry.append(path, document.createTextNode(request.reason ? ` · ${request.reason}` : ""));
      for (const allow of [true, false]) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "secondary";
        button.textContent = allow ? "确认移入回收目录" : "拒绝";
        button.addEventListener("click", async () => {
          const buttons = entry.querySelectorAll("button");
          buttons.forEach((item) => { item.disabled = true; });
          try {
            await api("/api/deletions/review", { id: request.id, allow });
            await refreshDeletions();
          } catch (error) {
            feedback("chat-feedback", error.message);
            buttons.forEach((item) => { item.disabled = false; });
          }
        });
        entry.append(button);
      }
      return entry;
    }));
  } catch (error) { feedback("chat-feedback", error.message); }
}

window.addEventListener("hashchange", showView);
window.addEventListener("resize", syncAgentViewport);
window.addEventListener("resize", sizeMobileMessage);
window.visualViewport?.addEventListener("resize", syncAgentViewport);
window.visualViewport?.addEventListener("scroll", syncAgentViewport);
narrowAgentLayout.addEventListener("change", () => {
  if (!narrowAgentLayout.matches) $("message").style.removeProperty("height");
});
$("cloud-logout").addEventListener("click", async (event) => {
  event.currentTarget.disabled = true;
  try {
    await api("/api/cloud-logout", {});
    location.replace("/login");
  } catch {
    $("cloud-logout").disabled = false;
  }
});
api("/api/access").then(({ cloud }) => { $("cloud-logout").hidden = !cloud; }).catch(() => {});
$("pause-log").addEventListener("click", () => {
  const button = $("pause-log");
  const pause = button.getAttribute("aria-pressed") !== "true";
  button.setAttribute("aria-pressed", String(pause));
  button.textContent = pause ? "恢复滚动" : "暂停滚动";
  if (!pause) refreshLogs(true);
});
$("log-search").addEventListener("input", applyLogFilter);
$("log-level").addEventListener("change", applyLogFilter);
$("hide-monitor").addEventListener("change", applyLogFilter);
for (const action of ["start", "restart", "stop"]) {
  $(`${action}-server`).addEventListener("click", async () => {
    if (action === "stop" && !window.confirm("关闭 Minecraft 服务器？")) return;
    state.lifecycle = true;
    updateLifecycle();
    feedback("instance-feedback", "正在处理实例操作…");
    try {
      await api("/api/lifecycle", { action });
      feedback("instance-feedback", "已提交实例操作", true);
      await refreshStatus(true);
    } catch (error) {
      feedback("instance-feedback", error.message);
    } finally {
      state.lifecycle = false;
      updateLifecycle();
    }
  });
}

let commandIndex = 0;
let commandDraft = "";
$("command").addEventListener("keydown", (event) => {
  if (!["ArrowUp", "ArrowDown"].includes(event.key) || !state.commands.length) return;
  event.preventDefault();
  if (commandIndex === state.commands.length) commandDraft = event.target.value;
  commandIndex = Math.min(state.commands.length, Math.max(0, commandIndex + (event.key === "ArrowUp" ? -1 : 1)));
  event.target.value = state.commands[commandIndex] ?? commandDraft;
});
$("console-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = event.currentTarget.querySelector("button");
  const input = $("command");
  button.disabled = true;
  try {
    await api("/api/console", { command: input.value });
    state.commands = [...state.commands, input.value].slice(-40);
    commandIndex = state.commands.length;
    commandDraft = "";
    feedback("console-feedback", "已发送，执行结果见日志", true);
    input.value = "";
    setTimeout(refreshLogs, 650);
  } catch (error) {
    feedback("console-feedback", error.message);
  } finally {
    button.disabled = false;
  }
});
$("provider").addEventListener("change", () => chooseModels());
$("model").addEventListener("change", () => chooseEfforts());
$("chat-search").addEventListener("input", renderChats);
$("toggle-sidebar").addEventListener("click", () => setSidebar(true));
$("close-sidebar").addEventListener("click", () => setSidebar(false));
$("sidebar-scrim").addEventListener("click", () => setSidebar(false));
window.addEventListener("keydown", (event) => { if (event.key === "Escape") setSidebar(false); });
$("new-chat").addEventListener("click", () => {
  openChat("");
  setSidebar(false);
  $("message").focus();
});
$("sidebar-login").addEventListener("click", () => {
  setSidebar(false);
  feedback("login-feedback");
  $("login-dialog").showModal();
});
async function copyLogin(provider, feedbackId) {
  const command = `mc-panel-pi login ${provider}`;
  try {
    await navigator.clipboard.writeText(command);
    feedback(feedbackId, "已复制，请在运行面板的 Mac 终端执行。", true);
  } catch {
    feedback(feedbackId, command);
  }
}
$("copy-login").addEventListener("click", () => copyLogin($("provider").value, "chat-feedback"));
$("login-dialog").querySelectorAll("[data-login]").forEach((button) => {
  button.addEventListener("click", () => copyLogin(button.dataset.login, "login-feedback"));
});
$("copy-tui").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(state.tui);
    feedback("chat-feedback", "已复制 Pi TUI 命令", true);
  } catch {
    feedback("chat-feedback", state.tui);
  }
});
$("prompts").addEventListener("click", (event) => {
  if (!event.target.dataset.prompt) return;
  $("message").value = event.target.dataset.prompt;
  sizeMobileMessage();
  $("message").focus();
});
$("message").addEventListener("input", sizeMobileMessage);
$("message").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && !$("send-chat").disabled) {
    event.preventDefault();
    $("chat-form").requestSubmit();
  }
});
$("chat-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (state.busy) return;
  const input = $("message");
  const text = input.value.trim();
  if (!text) return;
  state.busy = true;
  updateComposer();
  feedback("chat-feedback");
  try {
    const turn = await api("/api/turn", {
      message: text, chat: state.chat || null, provider: $("provider").value,
      model: $("model").value, effort: $("effort").value,
    });
    state.chat = turn.chat;
    state.job = turn.id;
    input.value = "";
    sizeMobileMessage();
    refreshChats();
    pollJob();
  } catch (error) {
    state.busy = false;
    updateComposer();
    feedback("chat-feedback", error.message);
  }
});

window.panel = { api, feedback, applyServerStatus, statusLost, duration, $ };
showView();
updateComposer();
renderMessages([]);
refreshStatus(true);
refreshLogs(true);
refreshDeletions();
setInterval(refreshStatus, 5000);
setInterval(refreshLogs, 2500);
setInterval(() => { if (state.view === "agent") refreshCatalog(); }, 15000);
setInterval(refreshHistory, 7500);
setInterval(refreshDeletions, 4000);
setInterval(pollJob, 550);
