"use strict";

(() => {
  const { api, feedback, applyServerStatus, statusLost, $ } = window.panel;
  const view = { data: null, timer: 0, type: "paper", catalogs: {}, target: null, importable: null };
  const DEFAULT_NAMES = { paper: "小游戏服", fabric: "Fabric 服", vanilla: "原版服", neoforge: "模组服" };

  function el(tag, props = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(props)) {
      if (value == null || value === false) continue;
      if (key === "class") node.className = value;
      else if (key === "text") node.textContent = value;
      else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
      else node.setAttribute(key, value === true ? "" : value);
    }
    node.append(...children.flat().filter((child) => child != null && child !== false));
    return node;
  }

  const size = (bytes) => (Number.isFinite(bytes) ? (bytes >= 2 ** 30 ? `${(bytes / 2 ** 30).toFixed(1)} GB`
    : `${Math.max(1, Math.round(bytes / 2 ** 20))} MB`) : "计算中");
  const when = (seconds) => (seconds ? new Date(seconds * 1000).toLocaleString("zh-CN", { hour12: false, month: "2-digit",
    day: "2-digit", hour: "2-digit", minute: "2-digit" }) : "从未");
  const visible = () => location.hash === "#servers";

  function memoryOptions(select, preferred) {
    const total = view.data?.memory || 16;
    const options = [];
    for (let gb = 1; gb <= Math.min(14, total - 2); gb += gb < 4 ? 1 : 2) options.push(gb);
    if (preferred && !options.includes(preferred)) options.push(preferred);
    options.sort((a, b) => a - b);
    select.replaceChildren(...options.map((gb) => new Option(`${gb} GB${gb > total / 2 ? "（较大，注意与系统共用内存）" : ""}`, gb)));
    select.value = String(preferred || 4);
  }

  function stateOf(entry) {
    if (entry.status === "installing") return ["installing", "安装中"];
    if (entry.status === "failed") return ["failed", "安装失败"];
    if (entry.running) return ["running", "运行中"];
    if (entry.active) return ["active", "当前服务器 · 已停止"];
    return ["stopped", "已停止"];
  }

  function card(entry) {
    const [state, text] = stateOf(entry);
    const busy = Boolean(view.data.jobs.switch?.running);
    const actions = [];
    if (entry.status === "ready" && !entry.running) {
      actions.push(el("button", { class: "primary", type: "button", disabled: busy || null,
        text: entry.active ? "启动" : "切换到这里", onclick: () => openSwitch(entry) }));
    }
    if (entry.running) actions.push(el("span", { class: "caption current-note", text: "玩家正在使用这个服务器" }));
    if (entry.status === "ready") actions.push(el("button", { class: "secondary", type: "button", text: "设置", onclick: () => openSettings(entry) }));
    if (!entry.protected && !entry.active && entry.status !== "installing") {
      actions.push(el("button", { class: "secondary danger", type: "button", text: "删除", onclick: () => openDelete(entry) }));
    }
    const memory = entry.memory ? `内存 ${entry.memory} GB` : "内存见 user_jvm_args.txt";
    return el("article", { class: "server-card", "data-state": state },
      el("header", {}, el("span", { class: "type-badge", "data-type": entry.type, text: entry.label || entry.type }),
        el("span", { class: "state-chip", text })),
      el("h3", { text: entry.name }),
      el("p", { class: "caption", text: [memory, `占用 ${size(entry.size)}`, entry.javaMajor ? `Java ${entry.javaMajor}` : null]
        .filter(Boolean).join(" · ") }),
      el("p", { class: "caption", text: `上次启动 ${when(entry.lastStarted)}${entry.protected ? " · 受保护" : ""}` }),
      entry.error ? el("p", { class: "feedback", text: entry.error }) : null,
      el("p", { class: "path", title: entry.path, text: entry.path }),
      el("div", { class: "card-actions" }, ...actions));
  }

  function renderJobs(jobs) {
    const install = jobs.install || {};
    const banner = $("install-banner");
    const recent = install.finished && Date.now() / 1000 - install.finished < 600;
    banner.hidden = !(install.running || recent);
    if (!banner.hidden) {
      const percent = install.total ? Math.min(100, install.done / install.total * 100) : null;
      const bar = el("span", { class: "bar-track" }, el("span", { class: "bar-fill" }));
      bar.firstChild.style.width = `${percent ?? (install.running ? 8 : 100)}%`;
      banner.dataset.level = install.error ? "bad" : install.running ? "info" : "ok";
      banner.replaceChildren(
        el("strong", { text: install.error ? `「${install.name}」安装失败` : install.running ? `正在安装「${install.name}」`
          : `「${install.name}」安装完成` }),
        el("span", { text: install.error || install.step || "" }),
        install.running ? bar : null,
        percent != null && install.running ? el("span", { class: "caption",
          text: `${size(install.done)} / ${size(install.total)}` }) : null,
        install.log?.length ? el("details", {}, el("summary", { text: "安装日志" }), el("pre", { text: install.log.join("\n") })) : null);
    }
    const change = jobs.switch || {};
    const switchBanner = $("switch-banner");
    const fresh = change.finished && Date.now() / 1000 - change.finished < 300;
    switchBanner.hidden = !(change.running || fresh);
    if (!switchBanner.hidden) {
      switchBanner.dataset.level = change.error ? "bad" : change.running ? "info" : "ok";
      switchBanner.replaceChildren(el("strong", { text: change.error ? "切换未完成" : change.running ? "正在切换服务器" : "切换完成" }),
        el("span", { text: change.error || change.step || "" }), change.running ? el("span", { class: "spinner" }) : null);
    }
  }

  function render(data) {
    view.data = data;
    renderJobs(data.jobs);
    const items = [...data.instances].sort((a, b) => Number(b.active) - Number(a.active) || a.created - b.created);
    $("server-grid").replaceChildren(...items.map(card));
    $("new-server").disabled = Boolean(data.jobs.install?.running);
  }

  async function refresh() {
    clearTimeout(view.timer);
    const running = view.data?.jobs?.install?.running || view.data?.jobs?.switch?.running;
    if (!visible() && !running) return;
    if (!document.hidden) {
      try {
        const [data, status, live] = await Promise.all([api("/api/instances"), api("/api/status"),
          view.address ? null : api("/api/live").catch(() => null)]);
        render(data);
        applyServerStatus(status.metrics);
        if (live?.network?.address) {
          view.address = live.network.address;
          $("public-address").textContent = view.address;
        }
      } catch (error) {
        statusLost();
        feedback("servers-feedback", error.message);
      }
    }
    view.timer = setTimeout(refresh, running ? 1500 : 3000);
  }

  function closeOnCancel(dialog) {
    dialog.querySelectorAll("[data-close]").forEach((button) => button.addEventListener("click", () => dialog.close()));
  }

  function renderTypes() {
    const types = view.data?.types || {};
    const field = $("install-types");
    field.replaceChildren(el("legend", { text: "服务端类型" }), ...Object.entries(types).map(([id, item]) =>
      el("label", { class: "type-option" },
        el("input", { type: "radio", name: "install-type", value: id, checked: id === view.type || null,
          onchange: () => chooseType(id) }),
        el("strong", { text: item.label }), el("span", { class: "caption", text: item.summary }))));
  }

  async function chooseType(type) {
    view.type = type;
    const select = $("install-version");
    const name = $("install-name");
    if (!name.dataset.edited) name.value = DEFAULT_NAMES[type] || "新服务器";
    memoryOptions($("install-memory"), view.data?.types?.[type]?.memory || 4);
    select.replaceChildren(new Option("加载版本列表…", ""));
    select.disabled = true;
    $("install-java").textContent = "";
    try {
      view.catalogs[type] = view.catalogs[type] || (await api(`/api/instances/catalog?type=${type}`)).versions;
      if (view.type !== type) return;
      select.replaceChildren(...view.catalogs[type].slice(0, 120).map((item) => {
        const option = new Option(item.loader ? `${item.id}（NeoForge ${item.loader}）` : item.id, item.id);
        if (item.loader) option.dataset.loader = item.loader;
        return option;
      }));
      select.disabled = false;
      chooseVersion();
    } catch (error) {
      select.replaceChildren(new Option("无法加载版本", ""));
      feedback("install-feedback", error.message);
    }
  }

  async function chooseVersion() {
    const version = $("install-version").value;
    if (!version) return;
    $("install-java").textContent = "正在确认需要的 Java 版本…";
    try {
      const need = await api(`/api/instances/requirements?version=${encodeURIComponent(version)}`);
      if ($("install-version").value !== version) return;
      $("install-java").textContent = need.installed ? `需要 Java ${need.java}，本机已安装。`
        : `需要 Java ${need.java}，安装时会自动下载 Azul Zulu JRE（约 40 到 60 MB）。`;
    } catch (error) {
      $("install-java").textContent = error.message;
    }
  }

  function openInstall() {
    feedback("install-feedback");
    $("install-name").dataset.edited = "";
    $("install-eula").checked = false;
    $("install-activate").checked = false;
    renderTypes();
    chooseType(view.type);
    $("install-dialog").showModal();
  }

  async function openImport() {
    feedback("import-feedback");
    $("import-root").textContent = view.data?.folder || "instances";
    $("import-eula").checked = false;
    memoryOptions($("import-memory"), 4);
    $("import-folder").replaceChildren(new Option("读取中…", ""));
    $("import-dialog").showModal();
    try {
      const { folders, javas } = await api("/api/instances/importable");
      view.importable = folders;
      $("import-folder").replaceChildren(...(folders.length ? folders.map((item) => new Option(item.folder, item.folder))
        : [new Option("instances 目录里没有可导入的文件夹", "")]));
      const majors = [...new Set([...javas, 8, 17, 21, 25])].sort((a, b) => a - b);
      $("import-java").replaceChildren(...majors.map((major) => new Option(`Java ${major}${javas.includes(major) ? "（已安装）" : "（未安装）"}`, major)));
      $("import-java").value = javas.includes(21) ? "21" : String(javas[0] || 21);
      describeImport();
    } catch (error) {
      feedback("import-feedback", error.message);
    }
  }

  function describeImport() {
    const item = (view.importable || []).find((entry) => entry.folder === $("import-folder").value);
    if (!item) { $("import-detected").textContent = ""; return; }
    if (!$("import-name").dataset.edited) $("import-name").value = item.folder.slice(0, 40);
    $("import-detected").textContent = item.type
      ? `识别为 ${item.type}${item.mc ? ` ${item.mc}` : ""}${item.jar ? `，启动文件 ${item.jar}` : ""}${item.loader ? `，加载器 ${item.loader}` : ""}`
      : "没有找到服务端 jar 或 Forge/NeoForge 启动参数，无法导入。";
  }

  function openSwitch(entry) {
    view.target = entry;
    const current = view.data.instances.find((item) => item.active);
    const players = window.panel.$("server-state").classList.contains("online");
    $("switch-heading").textContent = entry.active ? `启动「${entry.name}」` : `切换到「${entry.name}」`;
    $("switch-text").textContent = entry.active ? "启动当前服务器。"
      : current?.running ? `将通知在线玩家，保存世界并关闭「${current.name}」，再启动「${entry.name}」。玩家需要用原地址重新进入，「${current.name}」的世界会完整保留，随时可以切回。`
        : `「${current?.name || "当前服务器"}」没有运行，将直接启动「${entry.name}」。`;
    $("switch-notify").closest("label").hidden = entry.active || !current?.running || !players;
    feedback("switch-feedback");
    $("switch-dialog").showModal();
  }

  function openSettings(entry) {
    view.target = entry;
    $("settings-heading").textContent = `设置「${entry.name}」`;
    $("settings-name").value = entry.name;
    memoryOptions($("settings-memory"), entry.memory || 4);
    $("settings-online").checked = false;
    $("settings-online").indeterminate = true;
    $("settings-online").dataset.touched = "";
    $("settings-note").textContent = entry.running ? "内存和正版验证在下次启动这个服务器时生效。" : "设置在下次启动这个服务器时生效。";
    feedback("settings-feedback");
    $("settings-dialog").showModal();
  }

  function openDelete(entry) {
    view.target = entry;
    $("delete-text").textContent = `「${entry.name}」的文件夹会移到 instances/.trash，确认无误后可以在 Finder 中彻底删除。`;
    $("delete-confirm").value = "";
    $("delete-confirm").placeholder = entry.name;
    feedback("delete-feedback");
    $("delete-dialog").showModal();
  }

  async function submit(event, id, request, done) {
    event.preventDefault();
    const button = event.currentTarget.querySelector("button[type=submit]");
    button.disabled = true;
    feedback(id);
    try {
      await done(await request());
      view.timer && clearTimeout(view.timer);
      refresh();
    } catch (error) {
      feedback(id, error.message);
    } finally {
      button.disabled = false;
    }
  }

  $("install-form").addEventListener("submit", (event) => submit(event, "install-feedback", () => {
    const option = $("install-version").selectedOptions[0];
    return api("/api/instances/install", {
      type: view.type, version: $("install-version").value, loader: option?.dataset.loader || null,
      name: $("install-name").value.trim(), memory: Number($("install-memory").value), online: $("install-online").checked,
      eula: $("install-eula").checked, activate: $("install-activate").checked });
  }, () => $("install-dialog").close()));
  $("import-form").addEventListener("submit", (event) => submit(event, "import-feedback", () => api("/api/instances/import", {
    folder: $("import-folder").value, name: $("import-name").value.trim(), java: Number($("import-java").value),
    memory: Number($("import-memory").value), eula: $("import-eula").checked }), () => $("import-dialog").close()));
  $("switch-form").addEventListener("submit", (event) => submit(event, "switch-feedback", () => api("/api/instances/switch", {
    id: view.target.id, notify: Number($("switch-notify").value) }), () => $("switch-dialog").close()));
  $("settings-form").addEventListener("submit", (event) => submit(event, "settings-feedback", () => {
    const body = { id: view.target.id, name: $("settings-name").value.trim(), memory: Number($("settings-memory").value) };
    if ($("settings-online").dataset.touched) body.online = $("settings-online").checked;
    return api("/api/instances/update", body);
  }, () => $("settings-dialog").close()));
  $("delete-form").addEventListener("submit", (event) => submit(event, "delete-feedback", () => api("/api/instances/delete", {
    id: view.target.id, confirm: $("delete-confirm").value }), (result) => {
    $("delete-dialog").close();
    feedback("servers-feedback", `已移到 ${result.trash}`, true);
  }));
  $("settings-online").addEventListener("change", () => { $("settings-online").dataset.touched = "1"; });
  $("install-version").addEventListener("change", chooseVersion);
  $("install-name").addEventListener("input", () => { $("install-name").dataset.edited = "1"; });
  $("import-name").addEventListener("input", () => { $("import-name").dataset.edited = "1"; });
  $("import-folder").addEventListener("change", describeImport);
  $("new-server").addEventListener("click", openInstall);
  $("import-server").addEventListener("click", openImport);
  ["install-dialog", "import-dialog", "switch-dialog", "settings-dialog", "delete-dialog"].forEach((id) => closeOnCancel($(id)));
  document.addEventListener("visibilitychange", () => { if (!document.hidden && visible()) refresh(); });

  window.serversView = { show: refresh };
  if (visible()) refresh();
})();
