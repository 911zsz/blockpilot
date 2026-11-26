"use strict";

(() => {
  const { api, feedback, $ } = window.panel;
  const view = { page: "", timer: 0, players: null, playerFilter: "", backups: null, instance: "", files: null, path: "",
    editing: null };
  const TEXT = /\.(txt|json5?|toml|ya?ml|properties|cfg|conf|ini|js|mcmeta|log|md|csv|snbt|zs|sh|xml|lang|mcfunction|html)$/i;
  const REASONS = { "手动备份": "manual", "定时备份": "scheduled", "回档前自动备份": "safety" };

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
  const size = (bytes) => (!Number.isFinite(bytes) ? "计算中" : bytes >= 2 ** 30 ? `${(bytes / 2 ** 30).toFixed(1)} GB`
    : bytes >= 2 ** 20 ? `${(bytes / 2 ** 20).toFixed(1)} MB` : bytes >= 1024 ? `${Math.round(bytes / 1024)} KB` : `${bytes} B`);
  const when = (seconds) => (seconds ? new Date(seconds * 1000).toLocaleString("zh-CN", { hour12: false, year: "numeric",
    month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" }) : "—");
  const ago = (seconds) => {
    if (!seconds) return "从未";
    const delta = Date.now() / 1000 - seconds;
    if (delta < 90) return "刚刚";
    if (delta < 3600) return `${Math.round(delta / 60)} 分钟前`;
    if (delta < 86400) return `${Math.round(delta / 3600)} 小时前`;
    if (delta < 86400 * 30) return `${Math.round(delta / 86400)} 天前`;
    return when(seconds);
  };
  const button = (text, onclick, kind = "secondary", disabled = false) =>
    el("button", { type: "button", class: `${kind} small`, text, onclick, disabled: disabled || null });

  function confirmAction({ title, text, ok = "确认", danger = false, reason = null, value = "" }) {
    const dialog = $("confirm-dialog");
    $("confirm-heading").textContent = title;
    $("confirm-text").textContent = text;
    $("confirm-ok").textContent = ok;
    $("confirm-ok").className = danger ? "secondary danger" : "primary";
    $("confirm-reason-label").hidden = !reason;
    if (reason) $("confirm-reason-label").firstChild.textContent = reason;
    $("confirm-reason").value = value;
    feedback("confirm-feedback");
    dialog.showModal();
    return new Promise((resolve) => {
      const done = (result) => {
        dialog.removeEventListener("close", closed);
        $("confirm-form").removeEventListener("submit", submitted);
        resolve(result);
      };
      const closed = () => done(null);
      const submitted = (event) => {
        event.preventDefault();
        const result = { reason: $("confirm-reason").value.trim() };
        dialog.removeEventListener("close", closed);
        dialog.close();
        done(result);
      };
      dialog.addEventListener("close", closed);
      $("confirm-form").addEventListener("submit", submitted);
    });
  }
  $("confirm-dialog").querySelector("[data-close]").addEventListener("click", () => $("confirm-dialog").close());

  async function act(feedbackId, request, success) {
    feedback(feedbackId);
    try {
      const result = await request();
      if (success) feedback(feedbackId, typeof success === "function" ? success(result) : success, true);
      await refresh(true);
      return result;
    } catch (error) {
      feedback(feedbackId, error.message);
      return null;
    }
  }

  function playerAction(action, player) {
    return act("players-feedback", () => api("/api/players/action", { action, name: player?.name || "", reason: player?.reason }),
      (result) => (result.output ? `已执行 ${result.command}：${result.output.slice(0, 160)}` : `已执行 ${result.command}`));
  }

  async function confirmPlayer(action, player, title, text, options = {}) {
    const answer = await confirmAction({ title, text, ...options });
    if (answer) playerAction(action, { ...player, reason: answer.reason });
  }

  function renderPlayers(data) {
    const running = data.running;
    const online = data.players.filter((item) => item.online).length;
    const whitelisted = data.players.filter((item) => item.whitelisted).length;
    $("players-summary").textContent = `${online} 人在线 · 白名单 ${whitelisted} 人 · 正版验证${data.onlineMode ? "已开启" : "已关闭"}`
      + ` · 最多 ${data.maxPlayers || "—"} 人${running ? "" : " · 服务器未运行，暂时只能查看"}`;
    $("whitelist-toggle").checked = data.whitelist;
    $("whitelist-toggle").disabled = !running;
    $("player-add").querySelector("button").disabled = !running;
    const search = $("players-search").value.trim().toLowerCase();
    const filter = view.playerFilter;
    const rows = data.players.filter((item) => (!search || item.name.toLowerCase().includes(search))
      && (!filter || (filter === "op" ? item.op : item[filter])));
    $("players-table").tBodies[0].replaceChildren(...(rows.length ? rows.map((player) => {
      const badges = [player.whitelisted ? el("span", { class: "pill", "data-level": "ok", text: "白名单" }) : null,
        player.op ? el("span", { class: "pill", "data-level": "info", text: `OP ${player.op}` }) : null,
        player.banned ? el("span", { class: "pill", "data-level": "bad", text: "已封禁", title: player.banReason || "" }) : null];
      const actions = [
        player.whitelisted
          ? button("移出白名单", () => confirmPlayer("whitelist-remove", player, "移出白名单", `${player.name} 之后将无法进入服务器${player.online ? "（当前在线不会被踢出）" : ""}。`), "secondary", !running)
          : button("加入白名单", () => playerAction("whitelist-add", player), "secondary", !running),
        player.op ? button("取消 OP", () => confirmPlayer("deop", player, "取消管理员", `取消 ${player.name} 的管理员权限？`), "secondary", !running)
          : button("设为 OP", () => confirmPlayer("op", player, "设为管理员", `${player.name} 将获得管理员权限，可以使用作弊和管理命令。`), "secondary", !running),
        player.online ? button("踢出", () => confirmPlayer("kick", player, `踢出 ${player.name}`, "玩家会立即断开，可以重新进入。",
          { reason: "原因（可选）", ok: "踢出", danger: true }), "secondary danger", !running) : null,
        player.banned ? button("解封", () => playerAction("pardon", player), "secondary", !running)
          : button("封禁", () => confirmPlayer("ban", player, `封禁 ${player.name}`, "封禁后玩家无法进入，直到解封。",
            { reason: "原因（可选）", ok: "封禁", danger: true }), "secondary danger", !running),
      ];
      return el("tr", {},
        el("td", {}, el("div", { class: "who" }, el("span", { class: "avatar", text: player.name.slice(0, 1).toUpperCase() }),
          el("div", {}, el("strong", { text: player.name }), el("span", { class: "mono caption", text: player.uuid || "" })))),
        el("td", {}, player.online ? el("span", { class: "pill", "data-level": "ok",
          text: `在线${player.ping != null ? ` · ${player.ping} ms` : ""}` }) : el("span", { class: "caption", text: "离线" })),
        el("td", {}, el("div", { class: "pills" }, ...badges)),
        el("td", { class: "caption", text: player.online && player.since ? `已在线 ${ago(player.since).replace("前", "")}`
          : player.lastSeen ? ago(player.lastSeen) : "面板启用前" }),
        el("td", { class: "actions-col" }, el("div", { class: "row-actions" }, ...actions)));
    }) : [el("tr", {}, el("td", { colspan: "5", class: "empty-note", text: "没有符合条件的玩家" }))]));
  }

  function renderBackupBanner(job) {
    const banner = $("backup-banner");
    const fresh = job.finished && Date.now() / 1000 - job.finished < 300;
    banner.hidden = !(job.running || fresh) || job.instance !== view.instance;
    if (banner.hidden) return;
    const label = job.kind === "restore" ? "回档" : "备份";
    banner.dataset.level = job.error ? "bad" : job.running ? "info" : "ok";
    banner.replaceChildren(el("strong", { text: job.error ? `${label}失败` : job.running ? `正在${label}「${job.name}」` : `${label}完成` }),
      el("span", { text: job.error || (job.running ? job.step : job.kind === "restore"
        ? `已回档到 ${job.backup}，回档前的存档保存为 ${job.safety || "—"}` : `新备份 ${job.backup || ""}`) }),
      job.running ? el("span", { class: "spinner" }) : null);
  }

  function renderBackups(data) {
    view.backups = data;
    view.instance = data.instance;
    const select = $("backups-instance");
    const key = JSON.stringify(data.instances);
    if (select.dataset.key !== key) {
      select.dataset.key = key;
      select.replaceChildren(...data.instances.map((item) => new Option(item.name, item.id)));
    }
    select.value = data.instance;
    renderBackupBanner(data.job || {});
    const busy = Boolean(data.job?.running);
    $("backup-now").disabled = busy;
    const interval = $("schedule-interval");
    if (!interval.options.length) {
      interval.replaceChildren(...data.intervals.map((hours) => new Option(hours ? `每 ${hours} 小时` : "关闭", hours)));
      $("schedule-keep").replaceChildren(...[3, 5, 8, 12, 20, 30].map((count) => new Option(`最近 ${count} 份`, count)));
    }
    if (!$("schedule-form").contains(document.activeElement)) {
      interval.value = String(data.schedule.interval);
      $("schedule-keep").value = String(data.schedule.keep);
    }
    const latest = data.backups[0];
    $("schedule-meta").textContent = data.schedule.interval ? `每 ${data.schedule.interval} 小时 · 保留 ${data.schedule.keep} 份` : "已关闭";
    $("backup-facts").replaceChildren(...[["备份目录", data.folder], ["磁盘剩余", size(data.diskFree)],
      ["备份数量", `${data.backups.length} 份`], ["上次备份", latest ? `${ago(latest.created)}（${latest.reason}）` : "还没有备份"]]
      .flatMap(([term, value]) => [el("dt", { text: term }), el("dd", { text: value })]));
    $("backups-count").textContent = "大小为逻辑大小，APFS 克隆之间共享未改动的数据";
    $("backups-table").tBodies[0].replaceChildren(...(data.backups.length ? data.backups.map((item) => el("tr", {},
      el("td", {}, el("strong", { text: when(item.created) }), el("div", { class: "caption", text: ago(item.created) })),
      el("td", {}, el("span", { class: "pill", "data-kind": REASONS[item.reason] || "manual", text: item.reason })),
      el("td", {}, el("div", { text: item.worlds.join("、") }), el("div", { class: "caption",
        text: [item.note, item.hot ? `运行中热备份${item.players ? `，${item.players} 人在线` : ""}` : "停服时备份", item.mc]
          .filter(Boolean).join(" · ") })),
      el("td", { class: "caption", text: size(item.size) }),
      el("td", { class: "actions-col" }, el("div", { class: "row-actions" },
        button("回档", () => restoreBackup(item), "secondary", busy),
        button("删除", () => deleteBackup(item), "secondary danger", busy)))))
      : [el("tr", {}, el("td", { colspan: "5", class: "empty-note", text: "还没有备份，点击“立即备份”创建第一份" }))]));
  }

  async function restoreBackup(item) {
    const answer = await confirmAction({ title: `回档到 ${when(item.created)}`, danger: true, ok: "开始回档",
      text: `「${view.backups.name}」的世界会恢复到这份备份，之后的进度会丢失。服务器运行中时会通知玩家、关闭服务器，替换存档后重新启动。回档前会自动再备份一次当前存档，可以随时撤销。` });
    if (answer) act("backups-feedback", () => api("/api/backups/restore", { instance: view.instance, backup: item.id, notify: 10 }));
  }

  async function deleteBackup(item) {
    const answer = await confirmAction({ title: "删除备份", danger: true, ok: "删除",
      text: `永久删除 ${when(item.created)} 的${item.reason}？这个操作无法撤销。` });
    if (answer) act("backups-feedback", () => api("/api/backups/delete", { instance: view.instance, backup: item.id }), "已删除备份");
  }

  function crumbs(path) {
    const parts = path ? path.split("/") : [];
    const nodes = [el("button", { type: "button", class: "crumb", text: "服务器根目录", onclick: () => openDir("") })];
    parts.forEach((part, index) => {
      nodes.push(el("span", { class: "caption", text: "/" }),
        el("button", { type: "button", class: "crumb", text: part, onclick: () => openDir(parts.slice(0, index + 1).join("/")) }));
    });
    $("files-path").replaceChildren(...nodes);
  }

  function join(name) {
    return view.path ? `${view.path}/${name}` : name;
  }

  function renderFiles(data) {
    view.files = data;
    crumbs(data.path);
    for (const chip of $("files-shortcuts").querySelectorAll("button")) {
      chip.setAttribute("aria-pressed", String(chip.dataset.path === data.path));
    }
    const search = $("files-search").value.trim().toLowerCase();
    const entries = data.entries.filter((item) => !search || item.name.toLowerCase().includes(search));
    const jarFolder = ["mods", "plugins"].includes(data.path.split("/").pop());
    const rows = [];
    if (data.path) rows.push(el("tr", { class: "clickable", onclick: () => openDir(data.path.split("/").slice(0, -1).join("/")) },
      el("td", { colspan: "4" }, el("span", { class: "file-icon", "data-kind": "up", text: "↑" }), " 上一级")));
    for (const item of entries) {
      const path = join(item.name);
      const disabled = item.name.endsWith(".jar.disabled");
      const jar = jarFolder && (item.name.endsWith(".jar") || disabled);
      const text = !item.dir && TEXT.test(item.name) && item.size < 4 * 2 ** 20;
      const kind = item.dir ? "dir" : jar ? "jar" : text ? "text" : "file";
      const actions = [
        text ? button(item.name.endsWith(".log") ? "查看" : "编辑", () => openEditor(path, item)) : null,
        jar ? button(disabled ? "启用" : "停用", () => act("files-feedback", () => api("/api/files/toggle", { path }),
          (result) => `${disabled ? "已启用" : "已停用"} ${item.name}${result.restartNeeded ? "，重启服务器后生效" : ""}`)) : null,
        !item.dir ? el("a", { class: "secondary small", href: `/api/files/download?path=${encodeURIComponent(path)}`,
          download: item.name, text: "下载" }) : null,
        button("删除", () => deletePath(path, item), "secondary danger"),
      ];
      rows.push(el("tr", { class: item.dir || text ? "clickable" : null, "data-disabled": disabled || null },
        el("td", { onclick: item.dir ? () => openDir(path) : text ? () => openEditor(path, item) : null },
          el("span", { class: "file-icon", "data-kind": kind, text: { dir: "▸", jar: "J", text: "T", file: "·" }[kind] }),
          el("span", { class: "file-name", text: item.name }), disabled ? el("span", { class: "pill", "data-level": "unknown", text: "已停用" }) : null),
        el("td", { class: "caption", text: item.dir ? "—" : size(item.size) }),
        el("td", { class: "caption", text: when(item.modified) }),
        el("td", { class: "actions-col" }, el("div", { class: "row-actions" }, ...actions))));
    }
    if (!entries.length) rows.push(el("tr", {}, el("td", { colspan: "4", class: "empty-note", text: search ? "没有匹配的文件" : "空文件夹" })));
    $("files-table").tBodies[0].replaceChildren(...rows);
    const jars = data.entries.filter((item) => item.name.endsWith(".jar")).length;
    const off = data.entries.filter((item) => item.name.endsWith(".jar.disabled")).length;
    $("files-meta").textContent = `${data.root}${data.path ? `/${data.path}` : ""} · ${data.total} 项`
      + (jarFolder ? ` · 启用 ${jars} 个，停用 ${off} 个` : "") + (data.total > data.entries.length ? `，只显示前 ${data.entries.length} 项` : "");
  }

  async function openDir(path) {
    view.path = path;
    $("files-search").value = "";
    feedback("files-feedback");
    try {
      renderFiles(await api(`/api/files?path=${encodeURIComponent(path)}`));
    } catch (error) {
      feedback("files-feedback", error.message);
      if (path) openDir("");
    }
  }

  async function openEditor(path, item) {
    const readonly = item.name.endsWith(".log");
    view.editing = { path, readonly };
    $("editor-heading").textContent = item.name;
    $("editor-text").value = "读取中…";
    $("editor-text").readOnly = true;
    $("editor-save").hidden = readonly;
    feedback("editor-feedback");
    $("editor-dialog").showModal();
    try {
      let offset = 0;
      let text = "";
      for (let page = 0; page < 32 && offset != null; page += 1) {
        const result = await api(`/api/files/read?path=${encodeURIComponent(path)}&offset=${offset}`);
        text += result.text;
        offset = result.next_offset;
      }
      $("editor-text").value = text;
      const truncated = offset != null;
      $("editor-text").readOnly = readonly || truncated;
      $("editor-save").hidden = readonly || truncated;
      $("editor-note").textContent = truncated ? "文件超过 2 MB，只显示开头部分，不能在这里编辑。"
        : readonly ? "日志文件只读。" : "敏感字段会显示为 [已隐藏]，保留这个占位符即可保留原值。保存前会自动保存旧版本。";
    } catch (error) {
      $("editor-text").value = "";
      feedback("editor-feedback", error.message);
    }
  }

  async function deletePath(path, item) {
    const answer = await confirmAction({ title: `删除 ${item.name}`, danger: true, ok: "移入回收目录",
      text: `${item.dir ? "文件夹" : "文件"}会移到面板的回收目录，需要时可以在 Finder 中找回。` });
    if (answer) act("files-feedback", () => api("/api/files/delete", { path }), `已删除 ${item.name}`);
  }

  function upload(file, overwrite = false) {
    return new Promise((resolve, reject) => {
      const request = new XMLHttpRequest();
      request.open("POST", `/api/files/upload?path=${encodeURIComponent(join(file.name))}${overwrite ? "&overwrite=1" : ""}`);
      request.setRequestHeader("Content-Type", "application/octet-stream");
      request.upload.addEventListener("progress", (event) => {
        if (event.lengthComputable) showUpload(file.name, event.loaded / event.total);
      });
      request.addEventListener("load", () => {
        let body = {};
        try { body = JSON.parse(request.responseText); } catch { /* keep empty */ }
        if (request.status === 409 && !overwrite) resolve("exists");
        else if (request.status >= 400) reject(new Error(body.error || "上传失败"));
        else resolve("done");
      });
      request.addEventListener("error", () => reject(new Error("上传连接中断")));
      request.send(file);
    });
  }

  function showUpload(name, ratio) {
    const banner = $("upload-banner");
    banner.hidden = false;
    banner.dataset.level = "info";
    const bar = el("span", { class: "bar-track" }, el("span", { class: "bar-fill" }));
    bar.firstChild.style.width = `${Math.round(ratio * 100)}%`;
    banner.replaceChildren(el("strong", { text: `正在上传 ${name}` }), bar);
  }

  async function uploadAll(files) {
    const done = [];
    try {
      for (const file of files) {
        showUpload(file.name, 0);
        let result = await upload(file);
        if (result === "exists") {
          const answer = await confirmAction({ title: "覆盖文件", text: `${file.name} 已存在，要覆盖吗？`, ok: "覆盖", danger: true });
          if (!answer) continue;
          result = await upload(file, true);
        }
        done.push(file.name);
      }
      feedback("files-feedback", done.length ? `已上传 ${done.join("、")}` : "", true);
    } catch (error) {
      feedback("files-feedback", error.message);
    } finally {
      $("upload-banner").hidden = true;
      $("files-upload").value = "";
      openDir(view.path);
    }
  }

  async function refresh(force = false) {
    clearTimeout(view.timer);
    const page = location.hash.slice(1);
    if (!["players", "backups", "files"].includes(page)) return;
    if (!document.hidden) {
      try {
        if (page === "players") renderPlayers(view.players = await api("/api/players"));
        if (page === "backups") renderBackups(await api(`/api/backups${view.instance ? `?instance=${encodeURIComponent(view.instance)}` : ""}`));
        if (page === "files" && force) await openDir(view.path);
      } catch (error) {
        feedback(`${page}-feedback`, error.message);
      }
    }
    if (page !== "files") view.timer = setTimeout(refresh, page === "backups" && view.backups?.job?.running ? 1500 : 5000);
  }

  $("players-search").addEventListener("input", () => view.players && renderPlayers(view.players));
  $("players-filter").addEventListener("click", (event) => {
    const chip = event.target.closest("button[data-filter]");
    if (!chip) return;
    view.playerFilter = chip.dataset.filter;
    for (const item of $("players-filter").querySelectorAll("button")) item.setAttribute("aria-pressed", String(item === chip));
    if (view.players) renderPlayers(view.players);
  });
  $("player-add").addEventListener("submit", async (event) => {
    event.preventDefault();
    const name = $("player-add-name").value.trim();
    if (await playerAction("whitelist-add", { name })) $("player-add-name").value = "";
  });
  $("whitelist-toggle").addEventListener("change", async (event) => {
    const enable = event.target.checked;
    event.target.checked = !enable;
    if (!enable && !await confirmAction({ title: "关闭白名单", danger: true, ok: "关闭白名单",
      text: `关闭后任何知道地址的人都能进入服务器${view.players?.onlineMode ? "" : "。当前没有开启正版验证，别人还可以冒用任意玩家名"}。` })) return;
    playerAction(enable ? "whitelist-on" : "whitelist-off");
  });
  $("backups-instance").addEventListener("change", () => { view.instance = $("backups-instance").value; refresh(); });
  $("backup-now").addEventListener("click", async () => {
    const answer = await confirmAction({ title: `备份「${view.backups?.name || ""}」`, ok: "开始备份", reason: "备注（可选）",
      text: "服务器运行时会暂停自动保存几秒并写盘，然后克隆世界存档。" });
    if (answer) act("backups-feedback", () => api("/api/backups/create", { instance: view.instance, note: answer.reason }));
  });
  $("schedule-form").addEventListener("submit", (event) => {
    event.preventDefault();
    act("backups-feedback", () => api("/api/backups/schedule", { instance: view.instance,
      interval: Number($("schedule-interval").value), keep: Number($("schedule-keep").value) }), "已保存定时备份设置");
  });
  $("files-shortcuts").addEventListener("click", (event) => {
    const chip = event.target.closest("button[data-path]");
    if (chip) openDir(chip.dataset.path);
  });
  $("files-search").addEventListener("input", () => view.files && renderFiles(view.files));
  $("files-upload").addEventListener("change", (event) => uploadAll([...event.target.files]));
  $("editor-cancel").addEventListener("click", () => $("editor-dialog").close());
  $("editor-save").addEventListener("click", async () => {
    const save = $("editor-save");
    save.disabled = true;
    feedback("editor-feedback");
    try {
      const result = await api("/api/files/write", { path: view.editing.path, text: $("editor-text").value });
      $("editor-dialog").close();
      feedback("files-feedback", `已保存 ${result.updated}${result.savedPrevious ? "，旧版本已保留" : ""}`, true);
      openDir(view.path);
    } catch (error) {
      feedback("editor-feedback", error.message);
    } finally {
      save.disabled = false;
    }
  });
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });

  window.manageView = {
    show: (page) => {
      view.page = page;
      if (page === "files") openDir(view.path);
      refresh();
    },
  };
  const initial = location.hash.slice(1);
  if (["players", "backups", "files"].includes(initial)) window.manageView.show(initial);
})();
