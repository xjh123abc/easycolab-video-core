const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];
const state = { status: null, tool: "compute", tray: "", pendingFile: null, linked: false };
const frame = $("#comfy-canvas");
const run = $("#run-workflow");
const inflight = new Set();

async function call(action, details = {}) {
  const response = await fetch("/_studio/api/action", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ action, ...details }),
  });
  const result = await response.json();
  if (!response.ok || !result.ok) {
    throw Object.assign(new Error(result.message || "操作未完成。"), { errorCode: result.errorCode });
  }
  return result;
}

function report(message, where = state.tool) {
  $("#hint").textContent = message;
  const note = $("#" + where + "-note");
  if (note) {
    note.textContent = message;
    note.hidden = !message;
  }
}

function showTool(name) {
  state.tool = name;
  focusMode(false);
  $$("[data-tool]").forEach((button) => button.setAttribute("aria-pressed", String(button.dataset.tool === name)));
  $$("[data-panel]").forEach((pane) => { pane.hidden = pane.dataset.panel !== name; });
}

function focusMode(active) {
  $(".layout").classList.toggle("focused", active);
  $("#focus-mode").setAttribute("aria-pressed", String(active));
  $("#focus-mode").setAttribute("aria-label", active ? "还原画布" : "最大化画布");
  $("#focus-mode").title = active ? "还原画布" : "最大化画布";
}

function comfy() {
  try {
    const app = frame.contentWindow?.comfyAPI?.app?.app;
    return app?.canvas && app.extensionManager?.spinner === false ? app : null;
  } catch {
    return null;
  }
}

function paintRun() {
  run.disabled = !state.linked || !comfy() || inflight.has("run");
}

function showCanvas(connected, frontend) {
  if (connected && frontend) {
    if (!state.linked) {
      state.linked = true;
      frame.src = "/";
      frame.hidden = false;
      $("#canvas-start").hidden = true;
    }
    paintRun();
    return;
  }
  if (state.linked) frame.removeAttribute("src");
  state.linked = false;
  frame.hidden = true;
  $("#canvas-start").hidden = false;
  $("#canvas-title").textContent = frontend ? "连接云端算力" : "本机画布组件需要安装";
  $("#canvas-help").textContent = frontend
    ? "连接后，在本机 ComfyUI 画布里添加节点、连线和运行工作流。"
    : "请先准备官方 ComfyUI 前端，再打开工作台。";
  $("#connect-canvas").disabled = !frontend || inflight.has("discover") || Boolean(state.status?.autoRunning);
  paintRun();
}

function showCards(snapshot) {
  const list = $("#cloud-cards");
  list.replaceChildren();
  const count = $("#cloud-count");
  count.textContent = snapshot?.loggedIn ? snapshot.count + " 张已分配" : "待查询";
  if (!snapshot?.cards?.length) {
    const row = document.createElement("li");
    row.className = "muted";
    row.textContent = !snapshot ? (state.status?.account?.state === "signed-out"
      ? "登录 Google Colab 后即可查看和申请云卡。" : "刷新查看账号下的云卡。")
      : snapshot.unavailable ? "暂时无法读取，请检查网络后重试。"
      : snapshot.loggedIn ? "当前云卡未分配，或卡型暂未上报。" : "登录 Google Colab 后即可查看和申请云卡。";
    list.append(row);
    return;
  }
  for (const card of snapshot.cards) {
    const row = document.createElement("li");
    const dot = document.createElement("span");
    const label = document.createElement("strong");
    const status = document.createElement("small");
    row.className = "card-item";
    dot.className = "dot";
    label.textContent = card;
    status.textContent = "已分配";
    row.append(dot, label, status);
    list.append(row);
  }
}

function showTools(tools) {
  $("#mcp-tools-panel").hidden = !tools.length;
  $("#mcp-tools-title").textContent = "可用工具 · " + tools.length;
  $("#mcp-tools").replaceChildren(...tools.map((tool) => {
    const row = document.createElement("li");
    row.textContent = tool;
    return row;
  }));
}

function paintQueue() {
  const queue = state.status?.queue;
  $("#queue-count").textContent = queue ? String(queue.running + queue.pending) : "";
  $("#queue-detail").textContent = !state.status?.connected ? "连上云端后，这里显示当前卡的运行队列。"
    : queue ? [state.status.gpu, queue.running + " 个运行中", queue.pending + " 个等待"].join(" · ")
    : "暂时读不到云端队列。请查看 ComfyUI 的队列状态。";
}

function paintStatus(next) {
  const prior = state.status;
  state.status = next;
  const responding = next.connected && Boolean(next.queue);
  document.body.classList.toggle("connected", responding);
  $("#top-state").textContent = responding ? next.gpu + " 已连接"
    : next.connected ? next.gpu + " · 连接待确认" : "云端未连接";
  $("#gpu-label").textContent = responding ? next.gpu + " · ComfyUI"
    : next.connected ? next.gpu + " · 队列暂无响应" : "等待连接";
  showCanvas(next.connected, next.frontend);
  showCards(next.cloud);
  paintQueue();
  $("#heartbeat").textContent = next.heartbeat ? "停止" : "开启";
  $("#heartbeat").dataset.action = next.heartbeat ? "heartbeat-stop" : "heartbeat-start";
  $("#heartbeat-state").textContent = next.heartbeat ? "已开启，后台定期保活" : "未开启";
  $("#allocator").textContent = next.allocator ? "停止" : "启动";
  $("#allocator").dataset.action = next.allocator ? "allocator-stop" : "apply-four";
  const allocation = next.allocationTarget
    ? "后台申请中 · " + (next.allocationCount ?? "—") + " / " + next.allocationTarget + " 张"
    : "后台申请中";
  $("#allocator-state").textContent = next.allocator ? allocation : "未运行";
  if (next.allocationStopped && prior?.allocationStopped !== next.allocationStopped) report(next.allocationStopped, "protection");
  if (next.autoNote && prior?.autoNote !== next.autoNote) report(next.autoNote, "compute");
  if (prior?.autoRunning && !next.autoRunning && next.account?.state === "signed-out") {
    document.dispatchEvent(new CustomEvent("easycolab:request-login"));
  }
  const autoButton = $('[data-action="auto"]');
  autoButton.disabled = next.autoRunning || inflight.has("auto");
  autoButton.querySelector("strong").textContent = next.autoRunning ? "正在自动跑卡…" : "一键自动跑卡";
  $("#mcp-state").textContent = next.mcp.tools.length ? "握手成功 · " + next.mcp.tools.length + " 个工具"
    : next.mcp.available ? "已安装，待检查" : "未找到本机服务";
  $("#sync-state").textContent = next.connected && next.mcp.sync && comfy() ? "已收到当前工作流"
    : next.mcp.extension ? "等待原生画布同步" : "未找到画布扩展";
  $("#read-graph").disabled = !next.connected || !next.mcp.sync || !comfy();
  if (prior?.mcp.tools.join() !== next.mcp.tools.join()) showTools(next.mcp.tools);
}

let refreshing = false;
async function refresh() {
  if (refreshing) return;
  refreshing = true;
  try {
    const response = await fetch("/_studio/api/status", { cache: "no-store" });
    if (!response.ok) throw new Error();
    paintStatus(await response.json());
  } catch {
    $("#hint").textContent = "工作台后台暂时不可达。";
  } finally {
    refreshing = false;
  }
}

async function perform(name, button, details) {
  if (inflight.has(name)) return;
  const where = state.tool;
  inflight.add(name);
  if (button) button.disabled = true;
  try {
    const result = await call(name, details);
    if (result.message) report(result.message, where);
    if (result.tools) showTools(result.tools);
    if (result.config) {
      const field = $("#mcp-config");
      field.value = JSON.stringify(result.config, null, 2);
      try {
        await navigator.clipboard.writeText(field.value);
        report("已复制 MCP 启动配置。", "mcp");
      } catch {
        field.hidden = false;
        field.select();
        report("请复制上方 MCP 启动配置。", "mcp");
      }
    }
    if (result.files) {
      $("#recent-outputs").replaceChildren(...(result.files.length ? result.files : ["这个工作台还没有归档出片。"]).map((file) => {
        const row = document.createElement("li");
        row.textContent = file;
        return row;
      }));
    }
    if (result.cloud) showCards(result.cloud);
  } catch (error) {
    const message = error instanceof SyntaxError ? "工作台没能完成此操作，请重试。" : error.message;
    report(name === "discover" ? message + " 可以使用右侧「一键自动跑卡」。" : message, where);
    if (error.errorCode === "auth-required") {
      document.dispatchEvent(new CustomEvent("easycolab:request-login"));
    }
  } finally {
    inflight.delete(name);
    if (button) button.disabled = false;
    await refresh();
  }
}

function showTray(name) {
  state.tray = name;
  $("#tray").hidden = !name;
  $("#show-queue").setAttribute("aria-expanded", String(name === "queue"));
  $("#show-outputs").setAttribute("aria-expanded", String(name === "outputs"));
  $("#tray-title").textContent = name === "outputs" ? "本机成片" : "运行队列";
  $("#queue-detail").hidden = name !== "queue";
  $("#tray-outputs").hidden = name !== "outputs";
  if (name === "outputs") void perform("outputs");
  if (name === "queue") void refresh();
}

async function importPending() {
  const app = comfy();
  const file = state.pendingFile;
  if (!file || !app || inflight.has("import")) return;
  inflight.add("import");
  state.pendingFile = null;
  try {
    await app.handleFile(file);
    $("#document-title").textContent = file.name;
    $("#hint").textContent = "已交给 ComfyUI 读取。导入结果请看画布提示。";
  } catch {
    $("#hint").textContent = "ComfyUI 没能读取工作流。请查看画布提示或重新导入。";
  } finally {
    inflight.delete("import");
  }
}

$$("[data-tool]").forEach((button) => button.addEventListener("click", () => showTool(button.dataset.tool)));
$$("[data-action]").forEach((button) => button.addEventListener("click", () => void perform(button.dataset.action, button)));
$("#open-compute").addEventListener("click", () => showTool("compute"));
$("#connect-canvas").addEventListener("click", (event) => {
  showTool("compute");
  void perform("discover", event.currentTarget);
});
$("#refresh-cloud").addEventListener("click", (event) => void perform("cloud", event.currentTarget));
$("#focus-mode").addEventListener("click", () => focusMode(!$(".layout").classList.contains("focused")));
$("#show-queue").addEventListener("click", () => showTray(state.tray === "queue" ? "" : "queue"));
$("#show-outputs").addEventListener("click", () => showTray(state.tray === "outputs" ? "" : "outputs"));
$("#close-tray").addEventListener("click", () => showTray(""));
$("#connect-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const access = $("#cloud-access");
  const details = { url: $("#cloud-url").value.trim(), password: access.value };
  access.value = "";
  void perform("connect", event.currentTarget.querySelector("button"), details);
});
$("#open-workflow").addEventListener("click", () => $("#workflow-file").click());
$("#workflow-file").addEventListener("change", async (event) => {
  const file = event.target.files[0];
  event.target.value = "";
  if (!file) return;
  try {
    if (file.size > 25 * 1024 * 1024) throw new Error();
    const graph = JSON.parse(await file.text());
    if (!graph || Array.isArray(graph) || typeof graph !== "object") throw new Error();
    state.pendingFile = file;
    if (!comfy()) $("#hint").textContent = "已选 " + file.name + "。画布就绪后由 ComfyUI 导入。";
    await importPending();
  } catch {
    $("#hint").textContent = "请选择有效的 ComfyUI 工作流 JSON（不超过 25 MB）。";
  }
});
run.addEventListener("click", async () => {
  const app = comfy();
  if (!app || inflight.has("run")) return;
  inflight.add("run");
  paintRun();
  try {
    await app.queuePrompt(0, 1);
    $("#hint").textContent = "已向 ComfyUI 请求运行，请在画布或运行队列查看结果。";
    await refresh();
  } catch {
    $("#hint").textContent = "ComfyUI 未能运行，请检查画布上的报错。";
  } finally {
    inflight.delete("run");
    paintRun();
  }
});

const releaseDialog = $("#release-dialog");
$("#release-open").addEventListener("click", () => {
  releaseDialog.returnValue = "";
  releaseDialog.showModal();
});
releaseDialog.addEventListener("close", () => {
  if (releaseDialog.returnValue === "confirm") void perform("release", $("#release-open"), { confirm: true });
});

frame.addEventListener("load", paintRun);
document.addEventListener("easycolab:account-changed", refresh);
setInterval(() => { paintRun(); void importPending(); }, 500);
setInterval(refresh, 6000);
void refresh();
