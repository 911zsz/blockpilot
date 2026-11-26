"use strict";

(() => {
  const { api, feedback, applyServerStatus, statusLost, duration, $ } = window.panel;
  const view = {
    live: null, range: 600, metric: "mspt", history: null, historyAt: 0, loadingHistory: false, timer: 0,
    eventKinds: "", extraEvents: null, entityDimension: "", stackKey: "", stackShown: "", hover: null, geometry: null,
    stacksPolling: false,
  };
  const COLOR = { ok: "#2f9e44", info: "#1c7ed6", warn: "#e8890c", bad: "#d6336c", unknown: "#9a9a9a" };
  const LEVEL_TEXT = { ok: "正常", info: "提示", warn: "注意", bad: "异常", unknown: "等待数据" };
  const AREA_TEXT = { server: "服务端", network: "网络", system: "系统" };
  const KIND_TEXT = { lag: "卡顿", gc: "GC", network: "网络", tunnel: "隧道", player: "玩家", error: "错误",
    server: "启停", diagnosis: "快照", profiler: "Spark" };
  const MARKED_KINDS = new Set(["lag", "gc", "network", "tunnel", "server", "diagnosis"]);
  const METRICS = {
    mspt: { unit: "ms", min: 60, threshold: 50, thresholdLabel: "50 ms 预算",
      series: [["mspt", "平均 MSPT", "#1677ff"], ["p95", "P95", "#f59f00"], ["p99", "P99", "#e03131"]] },
    tps: { unit: "", max: 20, series: [["tps", "TPS", "#2f9e44"]] },
    main: { unit: "%", min: 110, threshold: 100, thresholdLabel: "单核满载",
      series: [["main", "主线程", "#7048e8"], ["cpu", "Java 进程（多核累加）", "#adb5bd"]] },
    ping: { unit: "ms", min: 120,
      series: [["ping", "玩家延迟中位数", "#1677ff"], ["pingMax", "玩家最高延迟", "#e03131"], ["probe", "公网探测", "#0ca678"]] },
    gc: { unit: "ms", min: 20, bars: true,
      series: [["gc", "GC 停顿", "#e8590c"], ["sp", "安全点停顿", "#ced4da"]] },
    heap: { unit: "GiB", div: 2 ** 30, min: 1,
      series: [["heap", "堆已用", "#1677ff"], ["old", "老年代", "#7048e8"], ["heapC", "堆已分配", "#adb5bd"]] },
    sys: { unit: "%", min: 100, max: 100,
      series: [["sys", "整机 CPU", "#1677ff"], ["memFree", "可用内存", "#2f9e44"]] },
    players: { unit: "", min: 4, step: true, series: [["players", "在线玩家", "#1677ff"]] },
  };

  function el(tag, props = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(props)) {
      if (value == null || value === false) continue;
      if (key === "class") node.className = value;
      else if (key === "text") node.textContent = value;
      else if (key === "css") Object.assign(node.style, value);
      else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
      else node.setAttribute(key, value === true ? "" : value);
    }
    node.append(...children.flat().filter((child) => child != null && child !== false));
    return node;
  }

  const fixed = (value, digits = 1) => (Number.isFinite(value) ? value.toFixed(digits) : "—");
  const gib = (bytes, digits = 1) => (Number.isFinite(bytes) ? (bytes / 2 ** 30).toFixed(digits) : "—");
  const clock = (seconds) => new Date(seconds * 1000).toLocaleTimeString("zh-CN", { hour12: false });
  const stamp = (seconds) => {
    const date = new Date(seconds * 1000);
    const today = new Date().toDateString() === date.toDateString();
    return today ? clock(seconds) : date.toLocaleString("zh-CN", { hour12: false, month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit" });
  };
  const ago = (seconds) => {
    const delta = Math.max(0, Date.now() / 1000 - seconds);
    if (delta < 60) return `${Math.round(delta)} 秒前`;
    if (delta < 3600) return `${Math.round(delta / 60)} 分钟前`;
    return `${Math.round(delta / 3600)} 小时前`;
  };
  const worst = (...levels) => levels.reduce((a, b) => (["ok", "unknown", "info", "warn", "bad"].indexOf(b) >
    ["ok", "unknown", "info", "warn", "bad"].indexOf(a) ? b : a), "ok");

  function setLevel(node, level) {
    node.dataset.level = level || "unknown";
  }

  function canvasContext(canvas) {
    const box = canvas.getBoundingClientRect();
    if (box.width < 20 || box.height < 16) return null;
    const ratio = window.devicePixelRatio || 1;
    canvas.width = Math.round(box.width * ratio);
    canvas.height = Math.round(box.height * ratio);
    const context = canvas.getContext("2d");
    context.scale(ratio, ratio);
    return { context, width: box.width, height: box.height };
  }

  function sparkline(canvas, values, color, { min = 0, max } = {}) {
    const frame = canvasContext(canvas);
    if (!frame) return;
    const { context, width, height } = frame;
    const finite = values.filter(Number.isFinite);
    if (finite.length < 2) return;
    const top = Math.max(max ?? -Infinity, ...finite) * 1.05 || 1;
    const bottom = Math.min(min, ...finite);
    const x = (index) => (index / (values.length - 1)) * width;
    const y = (value) => height - 2 - ((value - bottom) / (top - bottom || 1)) * (height - 4);
    context.beginPath();
    let open = false;
    values.forEach((value, index) => {
      if (!Number.isFinite(value)) { open = false; return; }
      if (open) context.lineTo(x(index), y(value));
      else context.moveTo(x(index), y(value));
      open = true;
    });
    context.strokeStyle = color;
    context.lineWidth = 1.4;
    context.stroke();
  }

  function kpi(name, level, value, unit, note, values, color, scale) {
    const card = document.querySelector(`[data-kpi="${name}"]`);
    setLevel(card, level);
    const strong = card.querySelector("strong");
    strong.textContent = value;
    if (unit) strong.append(el("em", { text: unit }));
    card.querySelector("small").textContent = note;
    sparkline(card.querySelector("canvas"), values || [], color || COLOR[level] || COLOR.info, scale);
  }

  function renderVerdict(live) {
    const diagnosis = live.diagnosis || {};
    const box = $("verdict");
    setLevel(box, diagnosis.level);
    $("verdict-headline").textContent = diagnosis.headline || "正在收集数据";
    $("verdict-time").textContent = diagnosis.t ? `${ago(diagnosis.t)}更新` : "等待采样";
    $("verdict-hint").textContent = diagnosis.hint || "";
    $("verdict-hint").hidden = !diagnosis.hint;
    for (const lane of document.querySelectorAll("[data-lane]")) {
      const level = diagnosis.lanes?.[lane.dataset.lane] || "unknown";
      setLevel(lane, level);
      lane.querySelector("strong").textContent = LEVEL_TEXT[level] || level;
    }
    const findings = (diagnosis.findings || []).slice(0, 8);
    $("findings").hidden = !findings.length;
    $("findings").replaceChildren(...findings.map((item) => el("li", { "data-level": item.level },
      el("span", { class: "tag", text: AREA_TEXT[item.area] || item.area }),
      el("div", {}, el("strong", { text: item.title }), item.detail ? el("p", { text: item.detail }) : null))));
    const jobs = live.jobs || {};
    const stacks = jobs.stacks || {};
    $("run-stacks").disabled = Boolean(stacks.running) || !live.metrics?.running;
    $("run-stacks").textContent = stacks.running ? `采样中 ${stacks.samples || 0}` : "卡顿快照";
    $("run-stacks-inline").disabled = $("run-stacks").disabled;
    const spark = jobs.spark || {};
    $("run-spark").disabled = Boolean(spark.running) || !live.metrics?.ready;
    $("run-spark").textContent = spark.running ? "Spark 采样中…" : "Spark 深度分析";
    if (spark.url) {
      const area = $("diagnose-feedback");
      if (area.dataset.url !== spark.url) {
        area.dataset.url = spark.url;
        area.replaceChildren("Spark 报告已生成：", el("a", { href: spark.url, target: "_blank", rel: "noopener noreferrer",
          text: spark.url }));
        area.hidden = false;
        area.classList.add("good");
      }
    } else if (spark.error && $("diagnose-feedback").dataset.error !== spark.error) {
      $("diagnose-feedback").dataset.error = spark.error;
      feedback("diagnose-feedback", `Spark：${spark.error}`);
    }
  }

  function renderKpis(live) {
    const point = live.point || {};
    const spark = live.spark || {};
    const metrics = live.metrics || {};
    const tps = point.tps;
    kpi("tps", !Number.isFinite(tps) ? "unknown" : tps >= 19.5 ? "ok" : tps >= 18 ? "warn" : "bad",
      fixed(tps, tps >= 19.95 ? 0 : 1), "", live.tick?.state === "frozen" ? "游戏已冻结" : "目标 20",
      spark.tps, COLOR.ok, { min: 0, max: 20 });
    const mspt = point.mspt;
    const msptLevel = !Number.isFinite(mspt) ? "unknown" : mspt > 50 ? "bad" : (mspt > 40 || point.p95 > 50) ? "warn" : "ok";
    kpi("mspt", msptLevel, fixed(mspt), " ms",
      Number.isFinite(point.p95) ? `P95 ${fixed(point.p95, 0)} · P99 ${fixed(point.p99, 0)} ms` : "预算 50 ms",
      spark.mspt, "#1677ff", { min: 0, max: 50 });
    const main = point.main;
    const groups = live.threads?.groups || [];
    const worker = groups.filter((item) => item.name !== "主线程").reduce((sum, item) => sum + item.cpu, 0);
    kpi("main", !Number.isFinite(main) ? "unknown" : main >= 90 ? "bad" : main >= 70 ? "warn" : "ok", fixed(main, 0), "%",
      Number.isFinite(point.cpu) ? `Java 进程 ${fixed(point.cpu, 0)}% · 其他线程 ${fixed(worker, 0)}%` : "—",
      spark.main, "#7048e8", { min: 0, max: 100 });
    const ping = live.ping?.now;
    const pingFresh = ping && Date.now() / 1000 - live.ping.t < 120;
    const online = metrics.online ?? 0;
    const pingLevel = !metrics.ready ? "unknown" : !online || !pingFresh ? "ok"
      : ping[3] >= 1000 ? "bad" : ping[3] >= 300 || ping[1] >= 150 ? "warn" : "ok";
    kpi("players", pingLevel, metrics.ready ? String(online) : "—", metrics.max ? ` / ${metrics.max}` : "",
      online && pingFresh ? `延迟 ${ping[1]} ms · 最高 ${ping[3]} ms` : online ? "等待延迟采样" : "无人在线",
      spark.ping, "#1677ff", { min: 0 });
    const jvm = live.jvm || {};
    const oldShare = jvm.heapMax ? jvm.oldUsed / jvm.heapMax : NaN;
    kpi("heap", !Number.isFinite(oldShare) ? "unknown" : oldShare >= 0.85 ? "bad" : oldShare >= 0.75 ? "warn" : "ok",
      gib(point.heap), ` / ${gib(jvm.heapMax, 0)} GiB`,
      Number.isFinite(point.gc) ? `老年代 ${(oldShare * 100).toFixed(0)}% · GC ${fixed(point.gc, 0)} ms/2s` : "—",
      (spark.heap || []).map((value) => (value == null ? null : value / 2 ** 30)), "#1677ff", { min: 0 });
    const network = live.network || {};
    const probe = (network.probes || []).at(-1);
    const probeLevel = network.frpc === false ? "bad" : !probe ? "unknown" : !probe.ok ? "bad"
      : probe.ms > 300 ? "warn" : "ok";
    kpi("probe", probeLevel, network.frpc === false ? "离线" : probe?.ok ? String(probe.ms) : probe ? "失败" : "—",
      probe?.ok ? " ms" : "", network.address ? `${network.address} · ${probe ? ago(probe.t) : "等待探测"}` : "未配置公网地址",
      spark.probe, "#0ca678", { min: 0 });
  }

  function chartNote(def) {
    const legend = def.series.map(([, label, color]) => el("span", { class: "legend" },
      el("i", { css: { background: color } }), label));
    if (def.threshold) legend.push(el("span", { class: "legend dashed" }, el("i"), def.thresholdLabel));
    $("chart-legend").replaceChildren(...legend);
    const step = view.history?.step;
    $("chart-note").textContent = !view.history ? "加载中" : view.range > 3600
      ? `每 ${Math.max(1, Math.round(step / 60))} 分钟一个点，取区间峰值` : `每 ${step || 2} 秒一个点`;
  }

  function drawChart() {
    const canvas = $("chart");
    const frame = canvasContext(canvas);
    if (!frame) return;
    const { context: ctx, width, height } = frame;
    const def = METRICS[view.metric];
    chartNote(def);
    const points = view.history?.points || [];
    const divide = def.div || 1;
    const series = def.series.map(([key, label, color]) => ({ key, label, color,
      values: points.map((point) => (point[key] == null ? null : point[key] / divide)) }));
    let threshold = def.threshold;
    if (view.metric === "heap" && view.live?.jvm?.heapMax) threshold = view.live.jvm.heapMax / 2 ** 30;
    let max = def.min || 1;
    for (const item of series) for (const value of item.values) if (Number.isFinite(value)) max = Math.max(max, value * 1.05);
    if (threshold) max = Math.max(max, threshold * 1.05);
    if (def.max) max = def.max;
    else {
      const magnitude = 10 ** Math.floor(Math.log10(max / 4));
      max = [1, 2, 2.5, 5, 10].map((factor) => factor * magnitude * 4).find((value) => value >= max);
    }
    const end = Date.now() / 1000;
    const start = end - view.range;
    const left = 48;
    const right = width - 10;
    const top = 14;
    const bottom = height - 24;
    const x = (t) => left + ((t - start) / (end - start)) * (right - left);
    const y = (value) => bottom - (value / max) * (bottom - top);
    ctx.font = "11px -apple-system, BlinkMacSystemFont, sans-serif";
    ctx.textBaseline = "middle";
    for (let step = 0; step <= 4; step += 1) {
      const value = max * step / 4;
      ctx.strokeStyle = "#ececec";
      ctx.beginPath();
      ctx.moveTo(left, y(value));
      ctx.lineTo(right, y(value));
      ctx.stroke();
      ctx.fillStyle = "#777";
      ctx.textAlign = "right";
      ctx.fillText(value >= 10 || value === 0 ? value.toFixed(0) : value.toFixed(1), left - 6, y(value));
    }
    ctx.textAlign = "center";
    ctx.textBaseline = "alphabetic";
    for (let step = 0; step <= 4; step += 1) {
      const t = start + (end - start) * step / 4;
      const date = new Date(t * 1000);
      const label = view.range > 86400
        ? `${date.getMonth() + 1}/${date.getDate()} ${String(date.getHours()).padStart(2, "0")}:00`
        : date.toLocaleTimeString("zh-CN", { hour12: false, hour: "2-digit", minute: "2-digit" });
      ctx.fillStyle = "#777";
      ctx.fillText(label, Math.min(right - 22, Math.max(left + 22, x(t))), height - 6);
    }
    const events = (view.history?.events || []).filter((item) => MARKED_KINDS.has(item.kind) && item.t >= start);
    for (const item of events) {
      const position = x(item.t);
      ctx.strokeStyle = (COLOR[item.level] || COLOR.info) + "55";
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(position, top);
      ctx.lineTo(position, bottom);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = COLOR[item.level] || COLOR.info;
      ctx.beginPath();
      ctx.moveTo(position - 4, top - 6);
      ctx.lineTo(position + 4, top - 6);
      ctx.lineTo(position, top);
      ctx.fill();
    }
    if (threshold && threshold <= max) {
      ctx.strokeStyle = "#e03131aa";
      ctx.setLineDash([6, 4]);
      ctx.beginPath();
      ctx.moveTo(left, y(threshold));
      ctx.lineTo(right, y(threshold));
      ctx.stroke();
      ctx.setLineDash([]);
    }
    const gap = (view.history?.step || 2) * 3.5;
    if (!points.length) {
      ctx.fillStyle = "#888";
      ctx.textAlign = "center";
      ctx.fillText(view.history ? "这段时间没有采样数据" : "正在加载", (left + right) / 2, (top + bottom) / 2);
    }
    for (const item of [...series].reverse()) {
      ctx.strokeStyle = item.color;
      ctx.fillStyle = item.color;
      ctx.lineWidth = item === series[0] ? 1.9 : 1.3;
      if (def.bars) {
        const barWidth = Math.max(1, (right - left) / Math.max(points.length, 60) * 0.8);
        points.forEach((point, index) => {
          const value = item.values[index];
          if (Number.isFinite(value) && value > 0) ctx.fillRect(x(point.t) - barWidth / 2, y(value), barWidth, bottom - y(value));
        });
        continue;
      }
      ctx.beginPath();
      let previous = null;
      points.forEach((point, index) => {
        const value = item.values[index];
        if (!Number.isFinite(value)) { previous = null; return; }
        const px = x(point.t);
        const py = y(value);
        if (previous && point.t - previous.t <= gap) {
          if (def.step) ctx.lineTo(px, y(previous.value));
          ctx.lineTo(px, py);
        } else ctx.moveTo(px, py);
        previous = { t: point.t, value };
      });
      ctx.stroke();
    }
    view.geometry = { left, right, top, bottom, start, end, x, y, points, series, events, def };
    if (view.hover != null) {
      const point = points[view.hover];
      if (point) {
        ctx.strokeStyle = "#333a";
        ctx.beginPath();
        ctx.moveTo(x(point.t), top);
        ctx.lineTo(x(point.t), bottom);
        ctx.stroke();
        for (const item of series) {
          const value = item.values[view.hover];
          if (!Number.isFinite(value)) continue;
          ctx.fillStyle = item.color;
          ctx.beginPath();
          ctx.arc(x(point.t), y(value), 3, 0, Math.PI * 2);
          ctx.fill();
        }
      }
    }
  }

  function chartHover(event) {
    const geometry = view.geometry;
    if (!geometry || !geometry.points.length) return;
    const box = $("chart").getBoundingClientRect();
    const px = event.clientX - box.left;
    if (px < geometry.left || px > geometry.right) { chartLeave(); return; }
    const t = geometry.start + ((px - geometry.left) / (geometry.right - geometry.left)) * (geometry.end - geometry.start);
    let best = 0;
    geometry.points.forEach((point, index) => {
      if (Math.abs(point.t - t) < Math.abs(geometry.points[best].t - t)) best = index;
    });
    view.hover = best;
    drawChart();
    const point = geometry.points[best];
    const unit = geometry.def.unit ? ` ${geometry.def.unit}` : "";
    const rows = geometry.series.map((item) => el("div", {}, el("i", { css: { background: item.color } }),
      `${item.label}：${Number.isFinite(item.values[best]) ? fixed(item.values[best], item.values[best] >= 100 ? 0 : 1) + unit : "—"}`));
    const span = Math.max(view.history.step * 1.5, view.range / 120);
    const nearby = geometry.events.filter((item) => Math.abs(item.t - point.t) <= span).slice(0, 3)
      .map((item) => el("div", { class: "tip-event", "data-level": item.level }, `${clock(item.t)} ${item.title}`));
    const tip = $("chart-tip");
    tip.replaceChildren(el("strong", { text: stamp(point.t) }), ...rows, ...nearby);
    tip.hidden = false;
    const left = geometry.x(point.t) + 14;
    tip.style.left = `${Math.min(left, box.width - tip.offsetWidth - 6)}px`;
    tip.style.top = "10px";
  }

  function chartLeave() {
    view.hover = null;
    $("chart-tip").hidden = true;
    drawChart();
  }

  async function loadHistory(force = false) {
    const freshness = view.range <= 3600 ? 4000 : 60000;
    if (view.loadingHistory || (!force && Date.now() - view.historyAt < freshness)) return;
    view.loadingHistory = true;
    const range = view.range;
    try {
      const result = await api(`/api/history?range=${range}`);
      if (range === view.range) {
        view.history = result;
        view.historyAt = Date.now();
        if (view.hover == null) drawChart();
      }
    } catch (error) {
      $("chart-note").textContent = error.message;
    } finally {
      view.loadingHistory = false;
    }
  }

  function bar(label, value, share, level, title) {
    const fill = el("span", { class: "bar-fill", "data-level": level || "info" });
    fill.style.width = `${Math.max(0.8, Math.min(100, share))}%`;
    return el("div", { class: "bar-row", title: title || null },
      el("span", { class: "bar-label", text: label }), el("span", { class: "bar-track" }, fill),
      el("span", { class: "bar-value", text: value }));
  }

  function renderDimensions(live) {
    const dims = live.dimensions || {};
    const rows = dims.rows || [];
    const overall = dims.overall;
    if (!rows.length) return;
    $("dims-meta").textContent = `合计 ${fixed(overall?.ms)} ms/tick · ${ago(dims.t)}`;
    const total = overall?.ms || rows.reduce((sum, row) => sum + row.ms, 0) || 1;
    const scale = Math.max(rows[0].ms, 5);
    const visible = rows.slice(0, 8);
    const rest = rows.slice(8);
    const nodes = visible.map((row) => {
      const share = row.ms / total;
      const level = row.ms >= 25 ? "bad" : share >= 0.4 && row.ms >= 8 ? "warn" : "info";
      return bar(row.name, `${fixed(row.ms, row.ms >= 10 ? 1 : 2)} ms · ${(share * 100).toFixed(0)}%`,
        (row.ms / scale) * 100, level, row.id ? `${row.name}（${row.id}）TPS ${row.tps}` : `TPS ${row.tps}`);
    });
    if (rest.length) {
      nodes.push(el("p", { class: "caption bar-rest",
        text: `其余 ${rest.length} 个维度合计 ${fixed(rest.reduce((sum, row) => sum + row.ms, 0), 2)} ms` }));
    }
    $("dims").replaceChildren(...nodes);
  }

  function renderThreads(live) {
    const threads = live.threads || {};
    const groups = threads.groups || [];
    if (!groups.length) return;
    $("threads-meta").textContent = `${threads.count} 个线程 · 1 核 = 100%`;
    const scale = Math.max(100, ...groups.map((item) => item.cpu));
    const nodes = groups.filter((item) => item.cpu >= 0.1 || item.name === "主线程").map((item) =>
      bar(item.name, `${fixed(item.cpu, item.cpu >= 10 ? 0 : 1)}%`, (item.cpu / scale) * 100,
        item.name === "主线程" ? (item.cpu >= 90 ? "bad" : item.cpu >= 70 ? "warn" : "main") : "info"));
    const top = (threads.top || []).filter((item) => item.cpu >= 1).slice(0, 5);
    if (top.length) {
      nodes.push(el("p", { class: "caption bar-rest", text: "最忙的线程：" +
        top.map((item) => `${item.name} ${fixed(item.cpu, 0)}%`).join(" · ") }));
    }
    $("threads").replaceChildren(...nodes);
  }

  function dimensionName(id) {
    const row = (view.live?.dimensions?.rows || []).find((item) => item.id === id);
    return row ? row.name : id;
  }

  function entityRows(result) {
    const rows = result.rows || [];
    if (!rows.length) return [el("p", { class: "empty-note", text: result.message || "没有找到实体" })];
    const scale = Math.max(...rows.map((row) => row.count), 1);
    return rows.slice(0, 14).map((row) => {
      if (row.chunk) {
        return bar(`区块 ${row.chunk[0]}, ${row.chunk[1]}`, `${row.count} 个`, (row.count / scale) * 100,
          row.count >= 100 ? "warn" : "info", `方块坐标约 x=${row.block[0]} z=${row.block[1]}`);
      }
      const heavy = ["minecraft:item", "minecraft:experience_orb"].includes(row.type) && row.count >= 200;
      return bar(row.type, String(row.count), (row.count / scale) * 100, heavy ? "warn" : "info");
    });
  }

  function renderEntities(live) {
    const lists = live.entities || [];
    if (!lists.length) return;
    const select = $("entity-dimension");
    const options = lists.map((item) => [item.dimension, `${dimensionName(item.dimension)} · ${item.total} 个`]);
    const key = JSON.stringify(options);
    if (select.dataset.key !== key) {
      select.dataset.key = key;
      const current = view.entityDimension || select.value;
      select.replaceChildren(...options.map(([value, label]) => new Option(label, value)));
      select.value = options.some(([value]) => value === current) ? current : options[0][0];
      view.entityDimension = select.value;
    }
    const result = lists.find((item) => item.dimension === select.value) || lists[0];
    const rendered = JSON.stringify([result.t, result.dimension]);
    if ($("entities").dataset.key === rendered) return;
    $("entities").dataset.key = rendered;
    $("entities").replaceChildren(el("p", { class: "caption", text: `共 ${result.total} 个实体 · ${ago(result.t)}采样` }),
      ...entityRows(result));
  }

  function renderPlayers(live) {
    const players = live.players || [];
    const now = Date.now() / 1000;
    const ping = live.ping || {};
    $("ping-meta").textContent = ping.now && now - ping.t < 180
      ? `中位数 ${ping.now[1]} ms · 15 分钟最高 ${ping.recent?.[3] ?? "—"} ms` : "";
    $("players").replaceChildren(...(players.length ? players.map((player) => {
      const fresh = player.ping != null && now - player.pingAt < 180;
      const level = !fresh ? "unknown" : player.ping >= 300 ? "bad" : player.ping >= 150 ? "warn" : "ok";
      return el("div", { class: "player" }, el("span", { class: "avatar", text: player.name.slice(0, 1).toUpperCase() }),
        el("span", { class: "player-name", text: player.name }),
        el("span", { class: "caption", text: player.since ? `在线 ${duration(now - player.since)}` : "" }),
        el("span", { class: "ping", "data-level": level, text: fresh ? `${player.ping} ms` : "—" }));
    }) : [el("p", { class: "empty-note", text: "当前没有玩家在线" })]));
    const network = live.network || {};
    const probe = (network.probes || []).at(-1);
    const route = network.route;
    const facts = [
      ["公网地址", network.address || "未发现"],
      ["frpc 进程", network.frpc == null ? "检测中" : network.frpc ? "运行中" : "未运行"],
      ["frpc 线路", route ? `${route.outbound === "DIRECT" ? "直连" : `代理 ${route.outbound}`}${route.rule ? ` · ${route.rule}` : ""}`
        : "未经过本机代理或未检测到"],
      ["最近探测", probe ? (probe.ok ? `${probe.ms} ms · ${ago(probe.t)}` : `失败 · ${ago(probe.t)}`) : "等待探测"],
      ["隧道日志", network.logReadable === false ? "macOS 隐私保护阻止读取，不影响探测" : network.logReadable ? "已接入" : "未找到"],
    ];
    $("network-facts").replaceChildren(...facts.flatMap(([term, value]) => [el("dt", { text: term }), el("dd", { text: value })]));
    $("probe-strip").replaceChildren(...(network.probes || []).map((item) => {
      const cell = el("span", { title: `${clock(item.t)} ${item.ok ? `${item.ms} ms` : `失败 ${item.error || ""}`}`,
        "data-level": !item.ok ? "bad" : item.ms > 300 ? "warn" : "ok" });
      cell.style.height = `${item.ok ? Math.max(18, Math.min(100, item.ms / 3)) : 100}%`;
      return cell;
    }));
    const log = (network.log || []).slice(-6);
    $("tunnel-log").replaceChildren(...log.map((item) => el("div", { "data-level": item.level },
      el("time", { text: clock(item.t) }), el("span", { text: item.text }))));
  }

  function renderEvents(live) {
    const list = view.extraEvents || live.events || [];
    const kinds = view.eventKinds ? view.eventKinds.split(" ") : null;
    const visible = list.filter((item) => !kinds || kinds.includes(item.kind)).slice(-80).reverse();
    const key = JSON.stringify([view.eventKinds, visible.length, visible[0]?.t, visible[0]?.title]);
    if ($("events").dataset.key === key) return;
    $("events").dataset.key = key;
    $("events").replaceChildren(...(visible.length ? visible.map((item) => el("li", { "data-level": item.level },
      el("time", { text: stamp(item.t) }), el("span", { class: "tag", text: KIND_TEXT[item.kind] || item.kind }),
      el("div", {}, el("strong", { text: item.title }), item.detail ? el("p", { text: item.detail }) : null)))
      : [el("li", { class: "empty-note", text: "这一类暂无事件" })]));
  }

  function meter(label, used, total, text, levels = [0.75, 0.9]) {
    const share = total ? used / total : 0;
    const fill = el("span", { class: "bar-fill", "data-level": share >= levels[1] ? "bad" : share >= levels[0] ? "warn" : "ok" });
    fill.style.width = `${Math.max(0.5, Math.min(100, share * 100))}%`;
    return el("div", { class: "meter" }, el("div", { class: "meter-head" }, el("span", { text: label }),
      el("span", { class: "caption", text })), el("span", { class: "bar-track" }, fill));
  }

  function renderResources(live) {
    const jvm = live.jvm || {};
    const system = live.system || {};
    const point = live.point || {};
    const meters = [];
    if (jvm.heapMax) {
      meters.push(meter("Java 堆", point.heap, jvm.heapMax, `${gib(point.heap)} / ${gib(jvm.heapMax, 0)} GiB（已分配 ${gib(point.heapC)}）`));
      meters.push(meter("老年代", jvm.oldUsed, jvm.heapMax, `${gib(jvm.oldUsed)} GiB · GC 后仍存活的数据`, [0.75, 0.85]));
    }
    if (system.memory && point.rss) meters.push(meter("Java 常驻内存", point.rss, system.memory, `${gib(point.rss)} / ${gib(system.memory, 0)} GiB 物理内存`, [0.7, 0.85]));
    if (Number.isFinite(system.memFree)) meters.push(meter("Mac 内存占用", 100 - system.memFree, 100, `可用 ${system.memFree}%`, [0.8, 0.92]));
    if (system.diskTotal) meters.push(meter("磁盘", system.diskTotal - system.diskFree, system.diskTotal, `剩余 ${gib(system.diskFree, 0)} GiB`, [0.85, 0.95]));
    $("meters").replaceChildren(...meters);
    const pressure = { 1: "正常", 2: "偏高", 4: "严重" }[system.pressure] || "—";
    const collectors = (jvm.collectors || []).map((item) => `${item.name.replace(/ pauses$/, "")} ${item.count} 次 / ${(item.ms / 1000).toFixed(1)} s`);
    const facts = [
      ["内存压力", pressure],
      ["交换空间", system.swapUsed ? `${gib(system.swapUsed)} GiB` : "未使用"],
      ["系统负载", system.load ? `${system.load.join(" / ")}（${system.cores} 核）` : "—"],
      ["整机 CPU", Number.isFinite(point.sys) ? `${fixed(point.sys, 0)}%` : "—"],
      ["GC 累计", collectors.join("；") || "—"],
      ["最近 GC 原因", jvm.lastCause || "—"],
      ["Java 线程", jvm.threads ?? "—"],
    ];
    $("system-facts").replaceChildren(...facts.flatMap(([term, value]) => [el("dt", { text: term }), el("dd", { text: String(value) })]));
    const rcon = live.rcon || {};
    $("sampling-mode").textContent = rcon.state === "connected" ? "RCON 采样" : "控制台采样";
    $("sampling-mode").title = rcon.detail || "";
  }

  function renderStackResult(result) {
    if (!result) return [el("p", { class: "empty-note", text: "还没有卡顿快照。服务器卡顿时点击“卡顿快照”。" })];
    const head = el("div", { class: "stack-summary" },
      el("div", {}, el("span", { class: "caption", text: "主线程忙碌" }), el("strong", { text: `${fixed(result.busyPct, 0)}%` })),
      el("div", {}, el("span", { class: "caption", text: "采样期间 MSPT" }), el("strong", { text: result.mspt != null ? `${fixed(result.mspt)} ms` : "—" })),
      el("div", {}, el("span", { class: "caption", text: "主线程 CPU" }), el("strong", { text: result.main != null ? `${fixed(result.main, 0)}%` : "—" })),
      el("div", {}, el("span", { class: "caption", text: "样本" }), el("strong", { text: `${result.samples}` }),
        el("span", { class: "caption", text: ` · tick ${result.tickSamples} · 任务 ${result.taskSamples} · 空闲 ${result.idleSamples}` })),
      el("div", {}, el("span", { class: "caption", text: "时间" }), el("strong", { text: stamp(result.created) }),
        el("span", { class: "caption", text: ` · ${result.seconds} 秒` })));
    const categories = el("section", {}, el("h3", { text: "时间花在哪类逻辑" }),
      ...(result.categories.length ? result.categories.map((item) => bar(item.name, `${fixed(item.pct, 0)}%`, item.pct,
        item.pct >= 50 ? "warn" : "info")) : [el("p", { class: "empty-note", text: "主线程基本空闲，tick 没有压力" })]));
    const mods = el("section", {}, el("h3", { text: "涉及的模组" }),
      el("p", { class: "caption", text: "直接：调用栈最内层属于该模组的比例；出现：该模组出现在调用栈中的比例。监控类模组（如 observable）出现比例高不代表它是原因。" }),
      el("table", { class: "mini-table" }, el("thead", {}, el("tr", {}, el("th", { text: "模组" }), el("th", { text: "直接" }), el("th", { text: "出现" }))),
        el("tbody", {}, ...(result.mods.length ? result.mods.map((item) => el("tr", {}, el("td", { text: item.mod }),
          el("td", { text: `${fixed(item.selfPct, 0)}%` }), el("td", { text: `${fixed(item.pct, 0)}%` })))
          : [el("tr", {}, el("td", { colspan: "3", text: "只有原版和 NeoForge 代码" }))]))));
    const methods = el("section", {}, el("h3", { text: "最常见的方法" }),
      el("ol", { class: "method-list" }, ...result.methods.slice(0, 8).map((item) => el("li", {},
        el("code", { text: item.frame }), el("span", { class: "caption", text: ` ${item.mod || ""} · ${fixed(item.pct, 0)}%` })))));
    const stacks = el("section", { class: "stack-paths" }, el("h3", { text: "最常见的调用链" }),
      ...result.stacks.map((item) => el("details", {}, el("summary", {}, `${fixed(item.pct, 0)}% · ${item.frames[0] || "?"}`),
        el("pre", { text: item.frames.join("\n") }))));
    return [head, el("div", { class: "stack-grid" }, categories, mods, methods), stacks];
  }

  async function refreshStacks(force = false) {
    const job = view.live?.jobs?.stacks || {};
    const key = JSON.stringify([job.id, job.running, job.resultId, job.error]);
    if (!force && key === view.stackKey) return;
    view.stackKey = key;
    try {
      const data = await api("/api/stacks");
      const history = data.history || [];
      const select = $("stacks-history");
      const current = select.value;
      select.replaceChildren(...(history.length ? history.map((item) => new Option(
        `${stamp(item.created)} · 忙碌 ${fixed(item.busyPct, 0)}% · ${item.top}`, item.id)) : [new Option("暂无历史快照", "")]));
      if (data.job?.running) {
        $("stacks-body").replaceChildren(el("div", { class: "progress" },
          el("strong", { text: `正在采样主线程调用栈… 已采 ${data.job.samples || 0} 个样本` }),
          el("span", { class: "caption", text: `共 ${data.job.seconds} 秒，期间每次采样有毫秒级停顿` })));
        return;
      }
      if (data.job?.error) feedback("diagnose-feedback", `卡顿快照：${data.job.error}`);
      const shown = current && current !== data.result?.id && history.some((item) => item.id === current) ? current : data.result?.id;
      if (shown) select.value = shown;
      if (shown && shown !== data.result?.id) await showStack(shown);
      else if (view.stackShown !== data.result?.id || force) {
        view.stackShown = data.result?.id || "";
        $("stacks-body").replaceChildren(...renderStackResult(data.result));
      }
    } catch (error) {
      feedback("diagnose-feedback", error.message);
    }
  }

  async function showStack(id) {
    if (!id || id === view.stackShown) return;
    try {
      const result = await api(`/api/stacks/${id}`);
      view.stackShown = id;
      $("stacks-body").replaceChildren(...renderStackResult(result));
    } catch (error) {
      feedback("diagnose-feedback", error.message);
    }
  }

  async function startStacks(seconds = 10) {
    feedback("diagnose-feedback");
    try {
      await api("/api/diagnose/stacks", { seconds });
      $("stacks-card").scrollIntoView({ behavior: "smooth", block: "start" });
      view.stackKey = "";
      setTimeout(tick, 400);
    } catch (error) {
      feedback("diagnose-feedback", error.message);
    }
  }

  function render(live) {
    view.live = live;
    applyServerStatus(live.metrics);
    renderVerdict(live);
    renderKpis(live);
    renderDimensions(live);
    renderThreads(live);
    renderEntities(live);
    renderPlayers(live);
    renderEvents(live);
    renderResources(live);
    refreshStacks();
  }

  async function tick() {
    clearTimeout(view.timer);
    if (location.hash && location.hash !== "#overview") return;
    if (!document.hidden) {
      try {
        render(await api("/api/live"));
      } catch (error) {
        statusLost();
        $("verdict-headline").textContent = "面板连接中断，正在重试";
        setLevel($("verdict"), "unknown");
      }
      loadHistory();
    }
    view.timer = setTimeout(tick, view.live?.jobs?.stacks?.running ? 1000 : 2000);
  }

  function pressed(container, button) {
    for (const item of container.querySelectorAll("button")) item.setAttribute("aria-pressed", String(item === button));
  }

  $("chart-metric").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-metric]");
    if (!button) return;
    view.metric = button.dataset.metric;
    pressed($("chart-metric"), button);
    view.hover = null;
    drawChart();
  });
  $("chart-range").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-range]");
    if (!button) return;
    view.range = Number(button.dataset.range);
    pressed($("chart-range"), button);
    view.history = null;
    view.hover = null;
    drawChart();
    loadHistory(true);
  });
  $("chart").addEventListener("mousemove", chartHover);
  $("chart").addEventListener("mouseleave", chartLeave);
  new ResizeObserver(() => { drawChart(); if (view.live) renderKpis(view.live); }).observe($("plot"));
  $("event-filter").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-kind]");
    if (!button) return;
    view.eventKinds = button.dataset.kind;
    pressed($("event-filter"), button);
    if (view.live) renderEvents(view.live);
  });
  $("events-more").addEventListener("click", async () => {
    try {
      const { events } = await api("/api/events?minutes=1440");
      view.extraEvents = events;
      $("events-more").hidden = true;
      $("events").dataset.key = "";
      if (view.live) renderEvents(view.live);
    } catch (error) {
      feedback("diagnose-feedback", error.message);
    }
  });
  $("entity-dimension").addEventListener("change", () => {
    view.entityDimension = $("entity-dimension").value;
    $("entities").dataset.key = "";
    if (view.live) renderEntities(view.live);
  });
  $("entity-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = event.currentTarget.querySelector("button");
    const area = $("entity-result");
    button.disabled = true;
    area.hidden = false;
    area.replaceChildren(el("p", { class: "caption", text: "查询中…" }));
    try {
      const result = await api("/api/entities", { dimension: $("entity-query-dimension").value.trim(),
        filter: $("entity-query-filter").value.trim() });
      area.replaceChildren(el("p", { class: "caption", text:
        `${dimensionName(result.dimension)} · ${result.filter === "*" ? "全部类型" : result.filter} · 共 ${result.total ?? "—"} 个` }),
        ...entityRows(result));
    } catch (error) {
      area.replaceChildren(el("p", { class: "feedback", text: error.message }));
    } finally {
      button.disabled = false;
    }
  });
  $("stacks-history").addEventListener("change", () => showStack($("stacks-history").value));
  $("run-stacks").addEventListener("click", () => startStacks(10));
  $("run-stacks-inline").addEventListener("click", () => startStacks(Number($("stacks-seconds").value)));
  $("run-spark").addEventListener("click", () => {
    feedback("spark-feedback");
    $("spark-dialog").showModal();
  });
  $("spark-dialog").querySelectorAll("[data-spark]").forEach((button) => {
    button.addEventListener("click", async () => {
      try {
        const job = await api("/api/diagnose/spark", { mode: button.dataset.spark });
        $("spark-dialog").close();
        delete $("diagnose-feedback").dataset.url;
        delete $("diagnose-feedback").dataset.error;
        feedback("diagnose-feedback", `Spark 已开始采样，约 ${job.seconds} 秒后在这里显示报告链接。`, true);
      } catch (error) {
        feedback("spark-feedback", error.message);
      }
    });
  });
  $("ask-agent").addEventListener("click", () => {
    setTimeout(() => {
      const input = $("message");
      input.value = "诊断服务器现在卡不卡。先分清是服务端 tick、网络穿透还是客户端的问题，再定位具体原因，给出依据和处理建议。";
      input.dispatchEvent(new Event("input"));
      input.focus();
    }, 50);
  });
  document.addEventListener("visibilitychange", () => { if (!document.hidden) tick(); });

  window.monitorView = { show: () => { view.historyAt = 0; tick(); } };
  if (!location.hash || location.hash === "#overview") tick();
})();
