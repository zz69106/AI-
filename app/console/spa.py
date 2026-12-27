"""单页应用：所有样式与脚本内联，不引 CDN（本机可能没有外网）。

页面本身是静态 HTML，不含任何业务数据；数据一律经 ``/api/*`` 拉取，
所以同一个页面既能显示登录表单，也能显示看板。
"""

PAGE_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>本机看板 · AI 自动开票</title>
<style>
  :root {
    --bg: #f5f6f8; --card: #ffffff; --line: #e3e6ea; --text: #1d2129;
    --muted: #6b7280; --accent: #2563eb; --accent-weak: #e8efff;
    --ok: #15803d; --warn: #b45309; --bad: #b91c1c;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--text);
    font: 14px/1.5 -apple-system, "Segoe UI", "Microsoft YaHei", "PingFang SC", sans-serif;
  }
  header {
    display: flex; align-items: center; justify-content: space-between; gap: 12px;
    padding: 12px 18px; background: #111827; color: #f9fafb;
  }
  header .brand { font-weight: 600; letter-spacing: .3px; }
  header .right { display: flex; align-items: center; gap: 8px; }
  main { padding: 18px; max-width: 1400px; margin: 0 auto; }
  h1, h2, h3 { margin: 0; font-weight: 600; }
  h2 { font-size: 16px; }
  h3 { font-size: 14px; }
  .muted { color: var(--muted); }
  .small { font-size: 12px; }
  .hidden { display: none !important; }
  .card {
    background: var(--card); border: 1px solid var(--line); border-radius: 10px;
    padding: 14px 16px; margin-bottom: 14px;
  }
  .card.login { max-width: 460px; margin: 8vh auto; }
  .row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .grow { flex: 1 1 auto; }
  button {
    font: inherit; border: 1px solid var(--accent); background: var(--accent); color: #fff;
    padding: 6px 12px; border-radius: 8px; cursor: pointer;
  }
  button:disabled { opacity: .55; cursor: default; }
  button.ghost { background: transparent; color: #f9fafb; border-color: #4b5563; }
  button.ghost.dark { color: var(--text); border-color: var(--line); }
  button.link { background: transparent; color: var(--accent); border-color: transparent; padding: 2px 6px; }
  input, select, textarea {
    font: inherit; padding: 6px 8px; border: 1px solid var(--line); border-radius: 8px;
    background: #fff; color: var(--text); max-width: 100%;
  }
  input[type=password], input[type=text] { min-width: 220px; }
  textarea { min-width: 320px; min-height: 72px; }
  nav#tabs { display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 14px; }
  nav#tabs button {
    background: #fff; color: var(--text); border-color: var(--line);
  }
  nav#tabs button.active { background: var(--accent-weak); border-color: var(--accent); color: var(--accent); }
  .badge {
    display: inline-block; padding: 1px 8px; border-radius: 999px; font-size: 12px;
    background: #eef1f5; color: #374151;
  }
  .badge.required { background: #fff4e5; color: var(--warn); }
  .badge.ok { background: #e7f6ec; color: var(--ok); }
  .badge.bad { background: #fdecec; color: var(--bad); }
  .state-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)); gap: 12px; }
  .state-card { background: #fff; border: 1px solid var(--line); border-radius: 10px; padding: 10px 12px; }
  .state-card.required { border-color: #f3c58a; box-shadow: 0 0 0 1px #fdf0dc inset; }
  .state-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 8px; }
  .task {
    border-top: 1px dashed var(--line); padding: 8px 0; font-size: 13px;
  }
  .task:first-of-type { border-top: 0; }
  .task .line1 { display: flex; gap: 8px; flex-wrap: wrap; align-items: baseline; }
  .task .amount { font-variant-numeric: tabular-nums; font-weight: 600; }
  .task .meta { color: var(--muted); font-size: 12px; }
  .task .ops { display: flex; gap: 4px; flex-wrap: wrap; margin-top: 4px; }
  .todo-group { margin-bottom: 16px; }
  .empty { color: var(--muted); font-size: 12px; padding: 4px 0; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 7px 8px; border-bottom: 1px solid var(--line); vertical-align: top; }
  th { color: var(--muted); font-weight: 500; white-space: nowrap; }
  /* 会话绑定表：固定列宽，长消息只在本列内省略，不挤占「已绑定单位」与操作按钮。 */
  table.bindings { table-layout: fixed; }
  table.bindings .session-name, table.bindings .msg-preview {
    display: block; max-width: 100%; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  table.bindings .msg-time { color: var(--muted); font-size: 12px; white-space: nowrap; }
  tr.clickable { cursor: pointer; }
  tr.clickable:hover { background: #fafbfc; }
  pre.detail { margin: 4px 0 0; padding: 8px; background: #f7f8fa; border-radius: 6px;
    white-space: pre-wrap; word-break: break-all; font-size: 12px; }
  .metrics { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 12px; }
  .metric { background: #fff; border: 1px solid var(--line); border-radius: 10px; padding: 12px; }
  .metric .k { color: var(--muted); font-size: 12px; }
  .metric .v { font-size: 18px; font-weight: 600; margin-top: 4px; word-break: break-all; }
  .alert { border-left: 3px solid var(--warn); padding: 6px 10px; background: #fffaf2; border-radius: 6px; margin-bottom: 6px; }
  .alert.block { border-color: var(--bad); background: #fff5f5; }
  .notice { margin: 0 0 12px; padding: 8px 12px; border-radius: 8px; background: var(--accent-weak); color: #1e3a8a; }
  .notice.error { background: #fdecec; color: var(--bad); }
  .notice.warn { background: #fff7ed; color: #9a3412; }
  .mono {
    font-family: "Cascadia Mono", "Consolas", "SFMono-Regular", Menlo, monospace;
    font-size: 12.5px; letter-spacing: .2px;
  }
  .secret-cell { display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }
  button.link.danger { color: var(--bad); }
  .session-pick { display: flex; flex-direction: column; gap: 6px; max-height: 46vh; overflow: auto; padding-right: 4px; }
  dialog { border: 0; border-radius: 12px; padding: 0; box-shadow: 0 20px 50px rgba(0,0,0,.25); max-width: 560px; width: 92vw; }
  dialog::backdrop { background: rgba(15,23,42,.45); }
  dialog .dlg-body { padding: 16px; }
  dialog .dlg-foot { display: flex; justify-content: flex-end; gap: 8px; padding: 12px 16px; border-top: 1px solid var(--line); }
  .field { margin-bottom: 10px; }
  .field label { display: block; font-size: 12px; color: var(--muted); margin-bottom: 4px; }
  .field input, .field select, .field textarea { width: 100%; }
  code { background: #f1f3f6; padding: 1px 5px; border-radius: 4px; }
</style>
</head>
<body>
<header>
  <div class="brand">AI 自动开票 · 本机看板</div>
  <div class="right">
    <span id="who" class="small muted"></span>
    <button id="refresh" class="ghost">刷新</button>
    <button id="logout" class="ghost hidden">退出</button>
  </div>
</header>
<main>
  <div id="notice" class="notice hidden"></div>

  <section id="login" class="card login hidden">
    <h2>输入启动时打印的一次性口令</h2>
    <p class="muted small">口令打印在看板进程的控制台（stdout），并同时保存到 <code>var\\console-token.txt</code>（每次启动覆盖，仅本机可读）。</p>
    <p class="muted small" style="color: var(--warn)">不要在此窗口按 Ctrl+C 复制文字，用鼠标选中后点右键复制；Ctrl+C 会关闭看板进程，浏览器随后会报 “Failed to fetch”。</p>
    <form id="loginForm" class="row">
      <input id="token" type="password" autocomplete="one-time-code" autocapitalize="off" autocorrect="off" spellcheck="false" placeholder="一次性口令" autofocus>
      <button type="submit">登录</button>
    </form>
    <p id="loginMsg" class="small" style="color: var(--bad)"></p>
  </section>

  <section id="app" class="hidden">
    <nav id="tabs">
      <button data-tab="board" class="active">任务看板</button>
      <button data-tab="todo">待办队列</button>
      <button data-tab="ledger">台账</button>
      <button data-tab="orgs">单位库</button>
      <button data-tab="bindings">会话绑定</button>
      <button data-tab="health">备份健康</button>
      <button data-tab="audit">审计查询</button>
    </nav>
    <div id="view"></div>
  </section>
</main>

<dialog id="reconcileDialog">
  <form method="dialog">
    <div class="dlg-body">
      <h2>UNKNOWN 人工对账</h2>
      <p class="muted small" id="reconcileTask"></p>
      <div class="field">
        <label for="reconcileConclusion">结论</label>
        <select id="reconcileConclusion">
          <option value="SUCCEEDED">已成功（SUCCEEDED）</option>
          <option value="FAILED_FINAL">最终失败（FAILED_FINAL）</option>
        </select>
      </div>
      <div class="field">
        <label for="reconcileEvidence">对账依据（必填：税局流水号 / 查询结果 / 截图编号）</label>
        <textarea id="reconcileEvidence" placeholder="例：电子税务局查询截图 20261227-001，发票号 2444xxxx"></textarea>
      </div>
      <p class="muted small">只有 UNKNOWN 能落定；落定后进入终态，不可再改。</p>
    </div>
    <div class="dlg-foot">
      <button value="cancel" class="ghost dark">取消</button>
      <button type="button" id="reconcileSubmit">提交对账</button>
    </div>
  </form>
</dialog>

<dialog id="backfillDialog">
  <form method="dialog">
    <div class="dlg-body">
      <h2>补录发票产物</h2>
      <p class="muted small" id="backfillTask"></p>
      <div class="field">
        <label for="backfillPdf">PDF（必选）</label>
        <input id="backfillPdf" type="file" accept="application/pdf,.pdf">
      </div>
      <div class="field">
        <label for="backfillOfd">OFD（可选）</label>
        <input id="backfillOfd" type="file" accept=".ofd">
      </div>
      <div class="field">
        <label for="backfillXml">XML（可选）</label>
        <input id="backfillXml" type="file" accept=".xml,application/xml">
      </div>
      <p class="muted small">补录走既有存档服务：只接受 SUCCEEDED 且 archive_state=PENDING 的任务，不覆盖已有产物。</p>
    </div>
    <div class="dlg-foot">
      <button value="cancel" class="ghost dark">取消</button>
      <button type="button" id="backfillSubmit">上传补录</button>
    </div>
  </form>
</dialog>

<dialog id="bindingDialog">
  <div class="dlg-body">
    <h2>会话绑定</h2>
    <p class="muted small" id="bindingTarget"></p>
    <p class="muted small" id="bindingTargetId"></p>
    <p class="notice" id="bindingNote"></p>
    <div class="field">
      <label>可用的开票主体（可多选；取消勾选并保存即解除）</label>
      <div id="bindingOrgs" class="row" style="align-items:flex-start;flex-direction:column;gap:6px"></div>
    </div>
    <div class="field">
      <label>当前绑定</label>
      <div id="bindingCurrent" class="row"></div>
    </div>
    <p class="muted small" id="bindingHint"></p>
  </div>
  <div class="dlg-foot">
    <button type="button" id="bindingScopeAll" class="ghost dark hidden">全绑定（内部管理群）</button>
    <button type="button" id="bindingClear" class="ghost dark">清空全部</button>
    <button type="button" id="bindingClose" class="ghost dark">关闭</button>
    <button type="button" id="bindingSave">保存</button>
  </div>
</dialog>

<dialog id="orgDialog">
  <div class="dlg-body">
    <h2 id="orgDialogTitle">新增单位</h2>
    <p class="muted small" id="orgDialogHint"></p>
    <div class="field">
      <label for="orgName">企业名称</label>
      <input id="orgName" maxlength="120" placeholder="营业执照上的企业全称">
    </div>
    <div class="field">
      <label for="orgTaxNo">统一社会信用代码 / 税号</label>
      <input id="orgTaxNo" class="mono" maxlength="20" autocapitalize="off" autocorrect="off" spellcheck="false" placeholder="18 位统一社会信用代码">
    </div>
    <div class="field">
      <label for="orgPhone">登录手机号</label>
      <input id="orgPhone" inputmode="tel" maxlength="32" placeholder="登录柠檬云 / 电子税务局的手机号">
    </div>
    <div class="field">
      <label for="orgPassword">登录密码</label>
      <input id="orgPassword" type="password" maxlength="256" autocomplete="new-password" spellcheck="false">
    </div>
    <div class="field">
      <label for="orgDefaultType">默认票种</label>
      <select id="orgDefaultType">
        <option value="">不指定（按任务）</option>
        <option value="数电普票">数电普票</option>
        <option value="数电专票">数电专票</option>
      </select>
    </div>
    <p class="muted small" id="orgCryptoNote"></p>
    <p class="muted small">密码只存密文；审计只记「修改了密码」，不记内容。编辑时税号不可改。</p>
  </div>
  <div class="dlg-foot">
    <button type="button" id="orgCancel" class="ghost dark">取消</button>
    <button type="button" id="orgSave">保存</button>
  </div>
</dialog>

<dialog id="orgSessionsDialog">
  <div class="dlg-body">
    <h2>绑定会话</h2>
    <p class="muted small" id="orgSessionsTarget"></p>
    <div class="field">
      <label>勾选这个单位可以被哪些群 / 单聊使用（可多选；取消勾选并保存即解绑）</label>
      <div id="orgSessionsList" class="session-pick"></div>
    </div>
    <p class="muted small" id="orgSessionsHint">与「会话绑定」页写同一张表：这里保存后，去会话页刷新即可看到该单位。</p>
  </div>
  <div class="dlg-foot">
    <button type="button" id="orgSessionsClose" class="ghost dark">取消</button>
    <button type="button" id="orgSessionsSave">保存</button>
  </div>
</dialog>

<dialog id="scopeAllDialog">
  <div class="dlg-body">
    <h2>全绑定（scope=all）二次确认</h2>
    <p class="muted small">全绑定表示这个群可以选用本机构当前<strong>全部生效中的开票主体</strong>。</p>
    <p class="muted small">仅限内部管理群。它只是「范围放开」，不等于给人授权：没有被授权的人依旧不能开。若本群已有按主体绑定，需先「清空全部」再设置。</p>
    <label class="row"><input id="scopeAllConfirm" type="checkbox"> 我确认这是内部管理群，并理解上述含义</label>
  </div>
  <div class="dlg-foot">
    <button type="button" id="scopeAllCancel" class="ghost dark">取消</button>
    <button type="button" id="scopeAllSubmit">确认全绑定</button>
  </div>
</dialog>

<dialog id="aliasDialog">
  <div class="dlg-body">
    <h2>会话别名</h2>
    <p class="muted small" id="aliasTarget"></p>
    <div class="field">
      <label for="aliasInput">显示名（只存本机看板库，不改企微群名）</label>
      <input id="aliasInput" type="text" maxlength="60" placeholder="例：杭州甲公司开票群">
    </div>
    <p class="muted small" id="aliasHint"></p>
  </div>
  <div class="dlg-foot">
    <button type="button" id="aliasReset" class="ghost dark">恢复默认</button>
    <button type="button" id="aliasCancel" class="ghost dark">取消</button>
    <button type="button" id="aliasSave">保存别名</button>
  </div>
</dialog>

<script>
(function () {
  "use strict";

  var meta = null;
  var tab = "board";
  var loginState = { authenticated: false };
  var loginBusy = false;
  var pendingTaskId = null;
  var bindingsData = null;
  var bindingContext = null;
  var orgsData = null;
  var orgEditing = null;
  var orgContext = null;
  var aliasContext = null;
  var filters = {
    ledger: { state: "", since: "", until: "", limit: "50" },
    audit: { taskId: "", action: "", since: "", until: "", limit: "100" }
  };

  var $ = function (sel) { return document.querySelector(sel); };

  function el(tag, attrs) {
    var node = document.createElement(tag);
    var children = Array.prototype.slice.call(arguments, 2);
    if (attrs) {
      Object.keys(attrs).forEach(function (key) {
        var value = attrs[key];
        if (value === null || value === undefined) return;
        if (key === "class") node.className = value;
        else if (key === "text") node.textContent = value;
        else if (key.indexOf("on") === 0) node.addEventListener(key.slice(2), value);
        else node.setAttribute(key, value);
      });
    }
    function append(child) {
      if (child === null || child === undefined) return;
      if (Array.isArray(child)) { child.forEach(append); return; }
      node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
    }
    children.forEach(append);
    return node;
  }

  function showNotice(message, isError) {
    var box = $("#notice");
    if (!message) { box.className = "notice hidden"; box.textContent = ""; return; }
    box.textContent = message;
    box.className = "notice" + (isError ? " error" : "");
  }

  function friendlyError(error) {
    var message = error && error.message ? String(error.message) : String(error || "");
    // 看板进程被 Ctrl+C 杀掉或端口没起来时，fetch 只会给 TypeError: Failed to fetch。
    if (/Failed to fetch|NetworkError|Load failed|Network request failed/i.test(message)) {
      return "看板服务可能已停止，请重新运行 start-invoice.cmd 后刷新本页。";
    }
    return message || "未知错误";
  }

  function api(path, options) {
    options = options || {};
    var init = { method: options.method || "GET", credentials: "same-origin", headers: {} };
    if (options.body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(options.body);
    }
    return fetch(path, init).catch(function (error) {
      var offline = new Error(friendlyError(error));
      offline.offline = true;
      offline.status = 0;
      offline.unauthorized = false;
      throw offline;
    }).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (data) {
        if (!res.ok) {
          var message = (data && data.error && data.error.message) || ("HTTP " + res.status);
          var error = new Error(message);
          error.status = res.status;
          error.unauthorized = res.status === 401;
          if (error.unauthorized) {
            loginState.authenticated = false;
            showLogin();
          }
          throw error;
        }
        return data;
      });
    });
  }

  function post(path, body) { return api(path, { method: "POST", body: body }); }

  function stateLabel(state) {
    if (!meta) return state;
    var found = null;
    meta.states.forEach(function (item) { if (item.state === state) found = item; });
    return found ? found.label : state;
  }

  function duration(seconds) {
    seconds = Math.max(0, Math.floor(seconds || 0));
    if (seconds < 60) return seconds + " 秒";
    var minutes = Math.floor(seconds / 60);
    if (minutes < 60) return minutes + " 分钟";
    var hours = Math.floor(minutes / 60);
    if (hours < 24) return hours + " 小时 " + (minutes % 60) + " 分";
    return Math.floor(hours / 24) + " 天 " + (hours % 24) + " 小时";
  }

  function ageSpan(iso) {
    var node = el("span", { class: "age", "data-since": iso || "", text: "—" });
    return node;
  }

  function tick() {
    var now = Date.now();
    document.querySelectorAll("[data-since]").forEach(function (node) {
      var since = node.getAttribute("data-since");
      if (!since) return;
      var parsed = Date.parse(since);
      if (isNaN(parsed)) return;
      node.textContent = duration((now - parsed) / 1000) + (node.getAttribute("data-suffix") || "");
    });
  }

  function fmtTime(iso) {
    if (!iso) return "—";
    var date = new Date(iso);
    return isNaN(date.getTime()) ? iso : date.toLocaleString("zh-CN", { hour12: false });
  }

  // 相对时间（「3 分钟前」），悬停用 title 显示绝对时间；由 tick() 每秒自增。
  function relSpan(iso) {
    var label = "—";
    if (iso) {
      var parsed = Date.parse(iso);
      label = isNaN(parsed) ? iso : duration((Date.now() - parsed) / 1000) + "前";
    }
    return el("span", {
      class: "age", "data-since": iso || "", "data-suffix": "前",
      title: fmtTime(iso), text: label
    });
  }

  function actionButton(name, taskId) {
    if (name === "resend_pdf") return el("button", { class: "link", text: "重发 PDF", onclick: function () { resend(taskId); } });
    if (name === "regenerate_short_link") return el("button", { class: "link", text: "重生成短链", onclick: function () { shortLink(taskId); } });
    if (name === "reconcile_unknown") return el("button", { class: "link", text: "确认对账", onclick: function () { openReconcile(taskId); } });
    if (name === "backfill") return el("button", { class: "link", text: "补录产物", onclick: function () { openBackfill(taskId); } });
    return null;
  }

  function taskCard(task, withHint) {
    var ops = el("div", { class: "ops" });
    (task.actions || []).forEach(function (name) {
      var button = actionButton(name, task.task_id);
      if (button) ops.appendChild(button);
    });
    var line1 = el("div", { class: "line1" },
      el("span", { class: "amount", text: task.amount_display }),
      el("span", { text: task.buyer_name }),
      el("span", { class: "badge", text: "尾号 " + task.task_tail6 }),
      task.invoice_no ? el("span", { class: "badge ok", text: task.invoice_no }) : null
    );
    var metaLine = el("div", { class: "meta" },
      "停留 ", ageSpan(task.state_since),
      task.seller_name ? " · 销方 " + task.seller_name : "",
      task.archive_state && task.archive_state !== "PENDING" ? " · 存档 " + task.archive_state : "",
      task.expire_at ? " · 期限 " + fmtTime(task.expire_at) : "",
      task.last_error_code ? " · " + task.last_error_code : ""
    );
    return el("div", { class: "task" }, line1,
      withHint && task.hint ? el("div", { class: "meta", text: task.hint }) : null,
      metaLine,
      ops.childNodes.length ? ops : null
    );
  }

  // --- 视图 -----------------------------------------------------------------

  function renderBoard(data) {
    var view = $("#view");
    view.innerHTML = "";
    view.appendChild(el("div", { class: "row", style: "margin-bottom:12px" },
      el("h2", { text: "任务看板" }),
      el("span", { class: "muted small", text: "按状态分组；停留时长从进入当前状态算起" })
    ));
    var grid = el("div", { class: "state-grid" });
    data.states.forEach(function (group) {
      var card = el("div", { class: "state-card" + (group.required ? " required" : "") });
      card.appendChild(el("div", { class: "state-head" },
        el("div", { class: "row" },
          el("h3", { text: group.label }),
          el("span", { class: "badge", text: group.state }),
          group.required ? el("span", { class: "badge required", text: "必须关注" }) : null
        ),
        el("span", { class: "badge" + (group.count ? "" : " muted"), text: String(group.count) })
      ));
      if (!group.tasks.length) {
        card.appendChild(el("div", { class: "empty", text: "无任务" }));
      } else {
        group.tasks.forEach(function (task) { card.appendChild(taskCard(task, false)); });
        if (group.truncated) card.appendChild(el("div", { class: "empty", text: "只显示前 " + group.tasks.length + " 条，去台账看全部" }));
      }
      grid.appendChild(card);
    });
    view.appendChild(grid);
    tick();
  }

  function renderTodo(data) {
    var view = $("#view");
    view.innerHTML = "";
    view.appendChild(el("div", { class: "row", style: "margin-bottom:12px" },
      el("h2", { text: "待办队列" }),
      el("span", { class: "muted small", text: "共 " + data.total + " 项；只列需要人处理的任务" })
    ));
    data.groups.forEach(function (group) {
      var box = el("div", { class: "card todo-group" });
      box.appendChild(el("div", { class: "state-head" },
        el("div", { class: "row" },
          el("h3", { text: group.title }),
          el("span", { class: "badge", text: String(group.items.length) })
        ),
        el("span", { class: "muted small", text: group.description })
      ));
      if (!group.items.length) {
        box.appendChild(el("div", { class: "empty", text: "无待办" }));
      } else {
        group.items.forEach(function (task) { box.appendChild(taskCard(task, true)); });
      }
      view.appendChild(box);
    });
    tick();
  }

  function renderLedger(data) {
    var view = $("#view");
    view.innerHTML = "";
    var stateOptions = el("option", { value: "", text: "全部状态" });
    var select = el("select", { id: "ledgerState" }, stateOptions);
    (meta ? meta.states : []).forEach(function (item) {
      select.appendChild(el("option", { value: item.state, text: item.label + "（" + item.state + "）" }));
    });
    select.value = filters.ledger.state;
    var since = el("input", { id: "ledgerSince", type: "datetime-local", value: filters.ledger.since });
    var until = el("input", { id: "ledgerUntil", type: "datetime-local", value: filters.ledger.until });
    var limit = el("input", { id: "ledgerLimit", type: "number", min: "1", max: "500", value: filters.ledger.limit, style: "width:90px" });
    var form = el("form", { class: "row", style: "margin-bottom:10px" },
      select, since, until, limit,
      el("button", { type: "submit", text: "筛选" }),
      el("span", { class: "muted small", text: "共 " + data.total + " 条，显示 " + data.items.length + " 条" })
    );
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      filters.ledger = {
        state: select.value,
        since: since.value,
        until: until.value,
        limit: limit.value || "50"
      };
      loadLedger();
    });
    view.appendChild(el("div", { class: "card" },
      el("div", { class: "row", style: "margin-bottom:10px" },
        el("h2", { text: "台账" }),
        el("span", { class: "muted small", text: "最近任务，可按状态与创建时间筛选" })
      ),
      form,
      ledgerTable(data.items)
    ));
    tick();
  }

  function renderOrgs(data) {
    orgsData = data;
    var view = $("#view");
    view.innerHTML = "";
    view.appendChild(el("div", { class: "row", style: "margin-bottom:12px" },
      el("h2", { text: "单位库" }),
      el("span", { class: "muted small", text: "单位 ↔ 会话双向管理；两边写同一张绑定表" }),
      el("span", { class: "grow" }),
      el("button", { text: "新增单位", onclick: function () { openOrgDialog(null); } })
    ));
    view.appendChild(el("div", { class: "notice", text: data.note }));
    if (data.crypto) {
      var cryptoClass = data.crypto.dpapi ? "muted small" : "notice warn";
      view.appendChild(el("div", { class: cryptoClass, text: data.crypto.note }));
    }
    if (!data.orgs.length) {
      view.appendChild(el("div", { class: "empty", text: "还没有单位；点右上角「新增单位」把第一家企业接进来。" }));
      return;
    }

    var head = el("tr", null, ["企业名称", "税号", "登录手机号", "密码", "已绑定的会话", "状态", "操作"].map(function (text) {
      return el("th", { text: text });
    }));
    var body = el("tbody");
    data.orgs.forEach(function (org) {
      var pwdCell = el("td");
      if (org.has_password) {
        var shown = false;
        var pwdText = el("span", { class: "mono", text: "••••••" });
        var toggle = el("button", {
          class: "link",
          text: "显示",
          onclick: function () {
            if (shown) {
              pwdText.textContent = "••••••";
              toggle.textContent = "显示";
              shown = false;
              return;
            }
            post("/api/orgs/reveal-password", { org_id: org.org_id }).then(function (res) {
              pwdText.textContent = res.result.password;
              toggle.textContent = "隐藏";
              shown = true;
            }).catch(function (error) {
              pwdText.textContent = "••••••";
              toggle.textContent = "显示";
              shown = false;
              showNotice((error && error.message) || "密码解密失败", true);
            });
          }
        });
        pwdCell.appendChild(el("span", { class: "secret-cell" }, pwdText, toggle));
      } else {
        pwdCell.appendChild(el("span", { class: "muted small", text: "未设置" }));
      }

      var boundNames = (org.bound_sessions || []).map(function (session) { return session.name; });
      var ops = el("td", { class: "row" },
        el("button", { class: "link", text: "编辑", onclick: function () { openOrgDialog(org); } }),
        el("button", { class: "link", text: "绑定会话", onclick: function () { openOrgSessions(org); } }),
        el("button", {
          class: "link",
          text: org.enabled ? "停用" : "启用",
          onclick: function () { toggleOrgStatus(org); }
        }),
        el("button", { class: "link danger", text: "删除", onclick: function () { deleteOrg(org); } })
      );
      body.appendChild(el("tr", null,
        el("td", null, el("strong", { text: org.seller_name })),
        el("td", null, el("span", { class: "mono", text: org.seller_tax_no })),
        el("td", null, el("span", { class: "mono", text: org.login_phone || "—" })),
        pwdCell,
        el("td", null, el("span", {
          class: boundNames.length ? "" : "muted small",
          text: boundNames.length ? boundNames.join("、") : "未绑定",
          title: boundNames.length ? (org.bound_sessions || []).map(function (session) {
            return session.name + "（" + (session.chat_type === "group" ? "群" : "单聊") + "）";
          }).join("、") : ""
        })),
        el("td", null, el("span", {
          class: "badge " + (org.enabled ? "ok" : "bad"),
          text: org.enabled ? "启用" : "停用"
        })),
        ops
      ));
    });
    view.appendChild(el("table", null, el("thead", null, head), body));
  }

  function openOrgDialog(org) {
    orgEditing = org || null;
    $("#orgDialogTitle").textContent = org ? "编辑单位" : "新增单位";
    $("#orgDialogHint").textContent = org
      ? "税号与 org_id 写入后不可变；密码留空表示不修改。"
      : "税号会过 GB 32100 校验位；密码只存密文。";
    $("#orgName").value = org ? org.seller_name : "";
    $("#orgTaxNo").value = org ? org.seller_tax_no : "";
    $("#orgTaxNo").disabled = !!org;
    $("#orgPhone").value = org ? org.login_phone : "";
    $("#orgPassword").value = "";
    $("#orgPassword").placeholder = org && org.has_password
      ? "留空表示不修改（已有密码）"
      : "可留空，稍后再设置";
    $("#orgDefaultType").value = org && org.default_invoice_type ? org.default_invoice_type : "";
    $("#orgCryptoNote").textContent = orgsData && orgsData.crypto ? orgsData.crypto.note : "";
    $("#orgDialog").showModal();
  }

  function saveOrg() {
    var org = orgEditing;
    var payload = {
      org_id: org ? org.org_id : "",
      seller_name: $("#orgName").value.trim(),
      seller_tax_no: org ? org.seller_tax_no : $("#orgTaxNo").value.trim(),
      login_phone: $("#orgPhone").value.trim(),
      password: $("#orgPassword").value,
      default_invoice_type: $("#orgDefaultType").value
    };
    if (!payload.seller_name) { window.alert("企业名称不能为空"); return; }
    if (!org && !payload.seller_tax_no) { window.alert("新增单位必须填税号"); return; }
    post("/api/orgs/save", payload).then(function (res) {
      $("#orgDialog").close();
      showNotice((org ? "已保存单位：" : "已新增单位：") + res.result.seller_name +
        (payload.password ? "（密码已加密保存）" : ""));
      loadOrgs();
    }).catch(showError);
  }

  function toggleOrgStatus(org) {
    var disabling = !!org.enabled;
    var next = disabling ? "inactive" : "active";
    var word = disabling ? "停用" : "启用";
    var extra = disabling ? "停用后聊天侧不能再选它，已有绑定关系会保留。" : "启用后原绑定关系立即恢复可用。";
    if (!window.confirm("确定" + word + "「" + org.seller_name + "」？" + extra)) return;
    post("/api/orgs/status", { org_id: org.org_id, status: next }).then(function () {
      showNotice("已" + word + "：" + org.seller_name);
      loadOrgs();
    }).catch(showError);
  }

  function deleteOrg(org) {
    var count = org.bound_count || 0;
    var prompt = count
      ? "该单位绑定了 " + count + " 个会话，确定删除？"
      : "确定删除单位「" + org.seller_name + "」？删除后不可恢复。";
    if (!window.confirm(prompt)) return;
    post("/api/orgs/delete", { org_id: org.org_id, confirm: true }).then(function (res) {
      showNotice("已删除单位：" + org.seller_name +
        (res.result.disabled_bindings ? "（同时解除 " + res.result.disabled_bindings + " 个会话绑定）" : ""));
      loadOrgs();
    }).catch(showError);
  }

  function openOrgSessions(org) {
    orgContext = org;
    $("#orgSessionsTarget").textContent = "单位：" + org.seller_name;
    var box = $("#orgSessionsList");
    box.innerHTML = "";
    var sessions = (orgsData && orgsData.sessions) || [];
    if (!sessions.length) {
      box.appendChild(el("div", { class: "empty", text: "系统还没有见过任何会话；先在群里或单聊发一条消息。" }));
    }
    sessions.forEach(function (session) {
      var bound = (session.bindings || []).some(function (item) { return item.org_id === org.org_id; });
      var input = el("input", { type: "checkbox" });
      input.checked = bound;
      input.setAttribute("data-chat-type", session.chat_type);
      input.setAttribute("data-chat-id", session.chat_type === "group" ? (session.chat_id || "") : "");
      input.setAttribute("data-user-id", session.chat_type === "single" ? (session.user_id || "") : "");
      if (session.scope === "all") input.disabled = true;
      box.appendChild(el("label", { class: "row", style: "align-items:flex-start;gap:8px" },
        input,
        el("span", { class: "row" },
          el("span", { text: session.name }),
          el("span", { class: "badge", text: session.chat_type === "group" ? "群" : "单聊" }),
          session.scope === "all" ? el("span", { class: "badge required", text: "全绑定（不可单独绑定）" }) : null
        )
      ));
    });
    $("#orgSessionsDialog").showModal();
  }

  function saveOrgSessions() {
    if (!orgContext) return;
    var sessions = [];
    document.querySelectorAll("#orgSessionsList input[type=checkbox]").forEach(function (input) {
      if (!input.checked) return;
      sessions.push({
        chat_type: input.getAttribute("data-chat-type"),
        chat_id: input.getAttribute("data-chat-id"),
        user_id: input.getAttribute("data-user-id")
      });
    });
    post("/api/orgs/bind-sessions", { org_id: orgContext.org_id, sessions: sessions }).then(function (res) {
      $("#orgSessionsDialog").close();
      var parts = [];
      if (res.result.added.length) parts.push("新增 " + res.result.added.length + " 个");
      if (res.result.removed.length) parts.push("解除 " + res.result.removed.length + " 个");
      showNotice("已保存「" + orgContext.seller_name + "」的会话绑定" +
        (parts.length ? "（" + parts.join("，") + "）" : "") +
        "；去「会话绑定」页刷新即可看到一致结果。");
      loadOrgs();
    }).catch(showError);
  }

  function renderBindings(data) {
    bindingsData = data;
    var view = $("#view");
    view.innerHTML = "";
    view.appendChild(el("div", { class: "row", style: "margin-bottom:12px" },
      el("h2", { text: "会话绑定" }),
      el("span", { class: "muted small", text: "按最近活跃倒序；会话名优先显示别名，没有别名显示「未命名群 / 单聊 · 尾号」，小字是完整 chat_id / user_id 供排查" })
    ));
    view.appendChild(el("div", { class: "notice", text: data.note }));
    if (!data.sessions.length) {
      view.appendChild(el("div", { class: "empty", text: "系统还没有见过任何会话；等群里或单聊有人说话后再来看。" }));
      return;
    }
    var head = el("tr", null, ["会话（显示名 / 完整 ID）", "类型", "最近活跃", "最近消息", "当前绑定的主体", "操作"].map(function (text) {
      return el("th", { text: text });
    }));
    var cols = el("colgroup", null,
      el("col", { style: "width:18%" }),
      el("col", { style: "width:56px" }),
      el("col", { style: "width:116px" }),
      el("col", { style: "width:26%" }),
      el("col"),
      el("col", { style: "width:64px" })
    );
    var body = el("tbody");
    data.sessions.forEach(function (session) {
      var badgeClass = session.scope === "all" ? "badge required" : (session.scope === "org" ? "badge ok" : "badge");
      var open = function (event) {
        if (event) event.stopPropagation();
        openBindingDialog(session);
      };
      var rename = function (event) {
        if (event) event.stopPropagation();
        openAliasDialog(session);
      };
      var last = session.last_message || {};
      var preview = last.preview || "（暂无消息）";
      var nameCell = el("td", null,
        el("div", { class: "row", style: "gap:6px" },
          el("span", { class: "session-name", title: session.name, text: session.name }),
          session.name_source === "alias" ? el("span", { class: "badge ok", text: "别名" }) : null,
          session.name_source === "last_message" ? el("span", { class: "badge", text: "最近消息" }) : null
        ),
        el("div", { class: "muted small", text: (session.chat_type === "group" ? "chat_id " : "user_id ") + session.display_id })
      );
      var row = el("tr", { class: "clickable" },
        nameCell,
        el("td", null, el("span", { class: "badge", text: session.chat_type === "group" ? "群" : "单聊" })),
        el("td", { text: fmtTime(session.last_active_at) }),
        el("td", null,
          el("span", { class: "msg-preview", title: preview, text: preview }),
          el("div", { class: "msg-time" }, relSpan(last.at))
        ),
        el("td", null, el("span", { class: badgeClass, text: session.bound_label })),
        el("td", null,
          el("button", { class: "link", text: "改名", onclick: rename }),
          el("button", { class: "link", text: "管理", onclick: open })
        )
      );
      row.addEventListener("click", open);
      body.appendChild(row);
    });
    view.appendChild(el("table", { class: "bindings" }, cols, el("thead", null, head), body));
  }

  function targetPayload(context, extra) {
    var payload = { chat_type: context.chat_type };
    if (context.chat_type === "group") payload.chat_id = context.chat_id;
    else payload.user_id = context.user_id;
    Object.keys(extra || {}).forEach(function (key) { payload[key] = extra[key]; });
    return payload;
  }

  function bindingPayload(extra) {
    return targetPayload(bindingContext, extra);
  }

  function openAliasDialog(session) {
    aliasContext = session;
    $("#aliasTarget").textContent =
      (session.chat_type === "group" ? "群：" : "单聊：") + session.name +
      "（" + (session.chat_type === "group" ? "chat_id " : "user_id ") + session.display_id + "）";
    $("#aliasInput").value = session.alias || "";
    $("#aliasHint").textContent = session.name_source === "alias"
      ? "当前显示的是别名。别名只存本机看板库，不改企微群名；可以改名或恢复默认。"
      : "还没有别名：当前显示「" + session.name + "」。别名只存本机看板库，不改企微群名。";
    $("#aliasDialog").showModal();
  }

  function saveAlias() {
    if (!aliasContext) return;
    var alias = ($("#aliasInput").value || "").trim();
    if (!alias) {
      window.alert("别名不能为空；要恢复默认展示请点「恢复默认」。");
      return;
    }
    post("/api/chat-bindings/alias", targetPayload(aliasContext, { alias: alias })).then(function () {
      $("#aliasDialog").close();
      showNotice("已保存会话别名，列表已更新。");
      return loadBindings();
    }).catch(showError);
  }

  function resetAlias() {
    if (!aliasContext) return;
    post("/api/chat-bindings/alias-clear", targetPayload(aliasContext, {})).then(function () {
      $("#aliasDialog").close();
      showNotice("已恢复默认展示（未命名群 / 单聊 · 尾号）。");
      return loadBindings();
    }).catch(showError);
  }

  function openBindingDialog(session) {
    bindingContext = session;
    $("#bindingTarget").textContent =
      (session.chat_type === "group" ? "群：" : "单聊：") + session.name;
    $("#bindingTargetId").textContent =
      (session.chat_type === "group" ? "chat_id " : "user_id ") + session.display_id;
    $("#bindingNote").textContent = bindingsData ? bindingsData.note : "";
    var selected = {};
    (session.bindings || []).forEach(function (item) { selected[item.org_id] = true; });

    var orgBox = $("#bindingOrgs");
    orgBox.innerHTML = "";
    var orgs = (bindingsData && bindingsData.orgs) || [];
    if (!orgs.length) {
      orgBox.appendChild(el("div", { class: "empty", text: "还没有生效中的开票主体；先在主体清单里添加。" }));
    }
    orgs.forEach(function (org) {
      var input = el("input", { type: "checkbox", value: org.org_id });
      input.checked = !!selected[org.org_id];
      if (session.scope === "all") input.disabled = true;
      orgBox.appendChild(el("label", { class: "row" }, input, el("span", { text: org.seller_name })));
    });

    var current = $("#bindingCurrent");
    current.innerHTML = "";
    if (session.scope === "all") {
      current.appendChild(el("span", { class: "badge required", text: "全绑定（所有生效主体）" }));
    } else if (!(session.bindings || []).length) {
      current.appendChild(el("span", { class: "muted small", text: "未绑定" }));
    } else {
      session.bindings.forEach(function (item) {
        current.appendChild(el("span", { class: "row" },
          el("span", { class: "badge ok", text: item.seller_name }),
          el("button", { class: "link", text: "解绑", onclick: function () { removeBinding(item.org_id); } })
        ));
      });
    }

    $("#bindingScopeAll").classList.toggle("hidden", session.chat_type !== "group");
    $("#bindingHint").textContent = session.scope === "all"
      ? "当前为全绑定；要改回按主体绑定，请先「清空全部」。"
      : "保存后立即生效；会话绑定只是范围，人员仍需被授权才能开。";
    $("#bindingDialog").showModal();
  }

  function reloadBindings(reopen) {
    return api("/api/chat-bindings").then(function (data) {
      renderBindings(data);
      if (!reopen || !bindingContext) return;
      var match = null;
      data.sessions.forEach(function (session) {
        if (session.chat_type === bindingContext.chat_type && session.session_key === bindingContext.session_key) match = session;
      });
      if (match) openBindingDialog(match);
      else $("#bindingDialog").close();
    });
  }

  function saveBinding() {
    if (!bindingContext) return;
    var orgIds = [];
    document.querySelectorAll("#bindingOrgs input[type=checkbox]").forEach(function (input) {
      if (input.checked) orgIds.push(input.value);
    });
    if (!orgIds.length) {
      window.alert("请至少勾选一个主体；要全部解除请用「清空全部」。");
      return;
    }
    post("/api/chat-bindings/save", bindingPayload({ org_ids: orgIds })).then(function () {
      showNotice("已保存会话绑定，立即生效。");
      return reloadBindings(true);
    }).catch(showError);
  }

  function removeBinding(orgId) {
    if (!bindingContext) return;
    if (!window.confirm("解除这个主体在本会话的绑定？其他主体不受影响。")) return;
    post("/api/chat-bindings/remove", bindingPayload({ org_id: orgId })).then(function () {
      showNotice("已解绑该主体。");
      return reloadBindings(true);
    }).catch(showError);
  }

  function clearBinding() {
    if (!bindingContext) return;
    if (!window.confirm("清空这个会话的全部绑定（含全绑定）？人员授权不受影响。")) return;
    post("/api/chat-bindings/clear", bindingPayload({})).then(function () {
      showNotice("已清空该会话的全部绑定。");
      return reloadBindings(true);
    }).catch(showError);
  }

  function openScopeAll() {
    $("#scopeAllConfirm").checked = false;
    $("#scopeAllDialog").showModal();
  }

  function submitScopeAll() {
    if (!bindingContext) return;
    if (!$("#scopeAllConfirm").checked) {
      window.alert("请先勾选确认：这是内部管理群。");
      return;
    }
    post("/api/chat-bindings/scope-all", bindingPayload({ confirm: true })).then(function () {
      $("#scopeAllDialog").close();
      showNotice("已设置全绑定（scope=all）。");
      return reloadBindings(true);
    }).catch(function (error) {
      $("#scopeAllDialog").close();
      showError(error);
    });
  }

  function ledgerTable(items) {
    if (!items.length) return el("div", { class: "empty", text: "没有匹配的任务" });
    var head = el("tr", null,
      ["创建时间", "尾号", "状态", "购方", "销方", "金额", "存档", "发票号", "停留", "可用动作"].map(function (text) {
        return el("th", { text: text });
      })
    );
    var body = el("tbody");
    items.forEach(function (task) {
      var ops = el("td");
      (task.actions || []).forEach(function (name) {
        var button = actionButton(name, task.task_id);
        if (button) ops.appendChild(button);
      });
      var row = el("tr", { class: "clickable" },
        el("td", { text: fmtTime(task.created_at) }),
        el("td", { text: task.task_tail6 }),
        el("td", { text: stateLabel(task.state) + "（" + task.state + "）" }),
        el("td", { text: task.buyer_name }),
        el("td", { text: task.seller_name || "—" }),
        el("td", { text: task.amount_display }),
        el("td", { text: task.archive_state || "—" }),
        el("td", { text: task.invoice_no || "—" }),
        el("td", null, ageSpan(task.state_since)),
        ops
      );
      row.addEventListener("click", function (event) {
        if (event.target.closest("button")) return;
        showTask(task.task_id);
      });
      body.appendChild(row);
    });
    return el("table", null, el("thead", null, head), body);
  }

  function metric(key, value, extraClass) {
    return el("div", { class: "metric" },
      el("div", { class: "k", text: key }),
      el("div", { class: "v" + (extraClass ? " " + extraClass : ""), text: value })
    );
  }

  function renderHealth(data) {
    var view = $("#view");
    view.innerHTML = "";
    var last = data.last_backup;
    var metrics = el("div", { class: "metrics" },
      metric("最后一次成功备份", last ? fmtTime(last.finished_at) : "从未成功备份",
        last ? "" : "muted"),
      metric("最近可读校验时间", data.last_verified_readable_at ? fmtTime(data.last_verified_readable_at) : "—"),
      metric("备份新鲜度", data.backup_stage + (data.backup_age_days === null ? "" : "（" + data.backup_age_days + " 天前）")),
      metric("冻结阈值", data.freeze_after_days + " 天")
    );
    data.disks.forEach(function (disk) {
      var text = disk.free_pct === null ? "不可读" : (disk.free_pct + "% · " + Math.round((disk.free_bytes || 0) / (1024 * 1024 * 1024) * 10) / 10 + " GB");
      metrics.appendChild(metric("磁盘余量 " + disk.path, text));
    });
    metrics.appendChild(metric("完整性自检", data.integrity_ok === null ? "—" : (data.integrity_ok ? "通过" : "失败")));
    metrics.appendChild(metric("接单开关", (data.runtime_flags.accept_new_orders === "1" ? "开启" : "关闭") +
      " · 冻结重发 " + (data.runtime_flags.freeze_resend === "1" ? "开" : "关")));

    var alerts = el("div", { class: "card" },
      el("div", { class: "row", style: "margin-bottom:8px" },
        el("h2", { text: "最近告警" }),
        el("span", { class: "badge", text: String(data.alerts.length) })
      )
    );
    if (!data.alerts.length) {
      alerts.appendChild(el("div", { class: "empty", text: "无告警" }));
    } else {
      data.alerts.forEach(function (alert) {
        alerts.appendChild(el("div", { class: "alert" + (alert.severity === "block" ? " block" : "") },
          el("strong", { text: alert.code + " " }),
          el("span", { class: "muted small", text: alert.detail || "" })
        ));
      });
    }

    var runs = el("div", { class: "card" }, el("h2", { text: "最近备份记录" }));
    if (!data.recent_backup_runs.length) {
      runs.appendChild(el("div", { class: "empty", text: "还没有备份记录" }));
    } else {
      var head = el("tr", null, ["#", "类型", "开始", "结束", "状态", "回读校验", "产物"].map(function (text) {
        return el("th", { text: text });
      }));
      var body = el("tbody");
      data.recent_backup_runs.forEach(function (run) {
        body.appendChild(el("tr", null,
          el("td", { text: String(run.id) }),
          el("td", { text: run.kind }),
          el("td", { text: fmtTime(run.started_at) }),
          el("td", { text: fmtTime(run.finished_at) }),
          el("td", { text: run.status }),
          el("td", { text: run.verify_ok === 1 ? "通过" : (run.verify_ok === 0 ? "失败" : "—") }),
          el("td", { text: run.artifact_rel_path || "—" })
        ));
      });
      runs.appendChild(el("table", null, el("thead", null, head), body));
    }

    view.appendChild(el("div", { class: "row", style: "margin-bottom:12px" },
      el("h2", { text: "备份健康" }),
      el("span", { class: "muted small", text: "数据来自 health_snapshot / backup_run，磁盘余量为实时读取" })
    ));
    view.appendChild(metrics);
    view.appendChild(alerts);
    view.appendChild(runs);
  }

  function renderAudit(data) {
    var view = $("#view");
    view.innerHTML = "";
    var input = el("input", { id: "auditTask", type: "text", placeholder: "task_id（可留空）", value: filters.audit.taskId });
    var select = el("select", { id: "auditAction" }, el("option", { value: "", text: "全部事件类型" }));
    (data.actions || []).forEach(function (item) {
      select.appendChild(el("option", { value: item.action, text: item.action + "（" + item.count + "）" }));
    });
    select.value = filters.audit.action;
    var since = el("input", { id: "auditSince", type: "datetime-local", value: filters.audit.since });
    var until = el("input", { id: "auditUntil", type: "datetime-local", value: filters.audit.until });
    var limit = el("input", { id: "auditLimit", type: "number", min: "1", max: "500", value: filters.audit.limit, style: "width:90px" });
    var form = el("form", { class: "row", style: "margin-bottom:10px" },
      input, select, since, until, limit,
      el("button", { type: "submit", text: "查询" }),
      el("span", { class: "muted small", text: "共 " + data.total + " 条，显示 " + data.items.length + " 条" })
    );
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      filters.audit = {
        taskId: input.value.trim(),
        action: select.value,
        since: since.value,
        until: until.value,
        limit: limit.value || "100"
      };
      loadAudit();
    });

    var table;
    if (!data.items.length) {
      table = el("div", { class: "empty", text: "没有匹配的审计事件" });
    } else {
      var head = el("tr", null, ["时间", "事件", "结果", "操作者", "任务", "错误码"].map(function (text) {
        return el("th", { text: text });
      }));
      var body = el("tbody");
      data.items.forEach(function (item) {
        var detail = el("pre", { class: "detail hidden", text: item.detail ? JSON.stringify(item.detail, null, 2) : "（无详情）" });
        var row = el("tr", { class: "clickable" },
          el("td", { text: fmtTime(item.at) }),
          el("td", { text: item.action }),
          el("td", null, el("span", { class: "badge " + (item.outcome === "ok" ? "ok" : "bad"), text: item.outcome })),
          el("td", { text: item.actor }),
          el("td", { text: item.task_id || "—" }),
          el("td", { text: item.error_code || "—" })
        );
        var detailRow = el("tr", { class: "hidden" }, el("td", { colspan: "6" }, detail));
        row.addEventListener("click", function () {
          detailRow.classList.toggle("hidden");
          detail.classList.toggle("hidden");
        });
        body.appendChild(row);
        body.appendChild(detailRow);
      });
      table = el("table", null, el("thead", null, head), body);
    }

    view.appendChild(el("div", { class: "card" },
      el("div", { class: "row", style: "margin-bottom:10px" },
        el("h2", { text: "审计查询" }),
        el("span", { class: "muted small", text: "按 task_id / 时间 / 事件类型查（不写对话正文）" })
      ),
      form,
      table
    ));
  }

  // --- 数据加载 -------------------------------------------------------------

  function loadBoard() { return api("/api/board").then(renderBoard); }
  function loadTodo() { return api("/api/todo").then(renderTodo); }
  function loadHealth() { return api("/api/health").then(renderHealth); }
  function loadBindings() { return api("/api/chat-bindings").then(renderBindings); }
  function loadOrgs() { return api("/api/orgs").then(renderOrgs); }

  function loadLedger() {
    var params = new URLSearchParams();
    var current = filters.ledger;
    if (current.state) params.set("state", current.state);
    if (current.since) params.set("since", new Date(current.since).toISOString());
    if (current.until) params.set("until", new Date(current.until).toISOString());
    params.set("limit", current.limit || "50");
    return api("/api/tasks?" + params.toString()).then(renderLedger);
  }

  function loadAudit() {
    var params = new URLSearchParams();
    var current = filters.audit;
    if (current.taskId) params.set("task_id", current.taskId);
    if (current.action) params.set("action", current.action);
    if (current.since) params.set("since", new Date(current.since).toISOString());
    if (current.until) params.set("until", new Date(current.until).toISOString());
    params.set("limit", current.limit || "100");
    var actionsPromise = api("/api/audit/actions").catch(function () { return { items: [] }; });
    return Promise.all([api("/api/audit?" + params.toString()), actionsPromise]).then(function (results) {
      results[0].actions = results[1].items;
      renderAudit(results[0]);
    });
  }

  function loadTab() {
    showNotice("");
    if (tab === "board") return loadBoard().catch(showError);
    if (tab === "todo") return loadTodo().catch(showError);
    if (tab === "ledger") return loadLedger().catch(showError);
    if (tab === "orgs") return loadOrgs().catch(showError);
    if (tab === "bindings") return loadBindings().catch(showError);
    if (tab === "health") return loadHealth().catch(showError);
    if (tab === "audit") return loadAudit().catch(showError);
    return Promise.resolve();
  }

  function showError(error) {
    if (error && error.unauthorized) return;
    if (error && error.offline) { showNotice(error.message, true); return; }
    showNotice("加载失败：" + (error && error.message ? error.message : error), true);
  }

  // --- 任务详情 -------------------------------------------------------------

  function showTask(taskId) {
    api("/api/tasks/" + encodeURIComponent(taskId)).then(function (data) {
      var task = data.task;
      var lines = [];
      lines.push("任务：" + task.task_id);
      lines.push("状态：" + task.state + "（停留 " + duration(task.age_seconds) + "）");
      lines.push("购方：" + task.buyer_name + "（" + task.buyer_tax_no + "）");
      lines.push("销方：" + (task.seller_name || "—") + (task.org_id ? "（" + task.org_id + "）" : ""));
      lines.push("金额：" + task.amount_display + "　票种：" + task.invoice_type);
      lines.push("存档：" + task.archive_state + "　发票号：" + (task.invoice_no || "—"));
      lines.push("迁移：");
      data.transitions.forEach(function (item) {
        lines.push("  " + item.seq + ". " + (item.from_state || "—") + " → " + item.to_state + "（" + item.event + " / " + item.by + " / " + item.at + "）");
      });
      if (data.archive_objects.length) {
        lines.push("产物：");
        data.archive_objects.forEach(function (obj) {
          lines.push("  " + obj.kind + " " + obj.rel_path + " " + obj.archive_state);
        });
      }
      window.alert(lines.join("\\n"));
    }).catch(showError);
  }

  // --- 动作 -----------------------------------------------------------------

  function resend(taskId) {
    if (!window.confirm("把这条任务的 PDF 重新排入待发送队列？")) return;
    post("/api/actions/resend_pdf", { task_id: taskId }).then(function (data) {
      showNotice("已排入重发队列（" + data.result.payload_ref + "），由业务进程投递。");
    }).catch(showError);
  }

  function shortLink(taskId) {
    post("/api/actions/regenerate_short_link", { task_id: taskId, kind: "pdf" }).then(function (data) {
      var url = data.result.url;
      showNotice("已生成短链（本机可用，7 天有效）：" + url);
      window.prompt("短链（复制）：", url);
    }).catch(showError);
  }

  function openReconcile(taskId) {
    pendingTaskId = taskId;
    $("#reconcileTask").textContent = "任务 " + taskId;
    $("#reconcileEvidence").value = "";
    $("#reconcileDialog").showModal();
  }

  function openBackfill(taskId) {
    pendingTaskId = taskId;
    $("#backfillTask").textContent = "任务 " + taskId;
    ["#backfillPdf", "#backfillOfd", "#backfillXml"].forEach(function (sel) { $(sel).value = ""; });
    $("#backfillDialog").showModal();
  }

  function fileToBase64(file) {
    return new Promise(function (resolve, reject) {
      var reader = new FileReader();
      reader.onload = function () {
        var text = String(reader.result);
        resolve(text.slice(text.indexOf(",") + 1));
      };
      reader.onerror = function () { reject(new Error("读取文件失败")); };
      reader.readAsDataURL(file);
    });
  }

  function bindActions() {
    $("#reconcileSubmit").addEventListener("click", function () {
      var evidence = $("#reconcileEvidence").value.trim();
      if (!evidence) { window.alert("对账依据必填"); return; }
      post("/api/actions/reconcile_unknown", {
        task_id: pendingTaskId,
        conclusion: $("#reconcileConclusion").value,
        evidence: evidence
      }).then(function (data) {
        $("#reconcileDialog").close();
        showNotice("已落定：" + data.result.state);
        loadTab();
      }).catch(showError);
    });

    $("#backfillSubmit").addEventListener("click", function () {
      var pdf = $("#backfillPdf").files[0];
      if (!pdf) { window.alert("PDF 必选"); return; }
      var jobs = [fileToBase64(pdf).then(function (text) { return ["pdf", text]; })];
      var ofd = $("#backfillOfd").files[0];
      if (ofd) jobs.push(fileToBase64(ofd).then(function (text) { return ["ofd", text]; }));
      var xml = $("#backfillXml").files[0];
      if (xml) jobs.push(fileToBase64(xml).then(function (text) { return ["xml", text]; }));
      Promise.all(jobs).then(function (entries) {
        var artifacts = {};
        entries.forEach(function (entry) { artifacts[entry[0]] = entry[1]; });
        return post("/api/actions/backfill", { task_id: pendingTaskId, artifacts: artifacts });
      }).then(function (data) {
        $("#backfillDialog").close();
        showNotice("补录完成：" + data.result.archive_state);
        loadTab();
      }).catch(showError);
    });

    $("#bindingSave").addEventListener("click", saveBinding);
    $("#bindingClear").addEventListener("click", clearBinding);
    $("#bindingClose").addEventListener("click", function () { $("#bindingDialog").close(); });
    $("#bindingScopeAll").addEventListener("click", openScopeAll);
    $("#scopeAllCancel").addEventListener("click", function () { $("#scopeAllDialog").close(); });
    $("#scopeAllSubmit").addEventListener("click", submitScopeAll);
    $("#aliasSave").addEventListener("click", saveAlias);
    $("#aliasReset").addEventListener("click", resetAlias);
    $("#aliasCancel").addEventListener("click", function () { $("#aliasDialog").close(); });

    $("#orgSave").addEventListener("click", saveOrg);
    $("#orgCancel").addEventListener("click", function () { $("#orgDialog").close(); });
    $("#orgSessionsSave").addEventListener("click", saveOrgSessions);
    $("#orgSessionsClose").addEventListener("click", function () { $("#orgSessionsDialog").close(); });

    document.querySelectorAll("#tabs button").forEach(function (button) {
      button.addEventListener("click", function () {
        document.querySelectorAll("#tabs button").forEach(function (other) { other.classList.remove("active"); });
        button.classList.add("active");
        tab = button.getAttribute("data-tab");
        loadTab();
      });
    });

    $("#refresh").addEventListener("click", function () { loadTab(); });
    $("#logout").addEventListener("click", function () {
      api("/api/logout").then(function () { showLogin(); }).catch(function () { showLogin(); });
    });

    $("#loginForm").addEventListener("submit", function (event) {
      event.preventDefault();
      if (loginBusy) return;
      // 终端复制常带首尾空白/换行/零宽字符；统一清理后再提交（服务端也会再清理一次）。
      var token = ($("#token").value || "")
        .replace(/[\u200b-\u200f\ufeff]/g, "")
        .trim();
      $("#token").value = token;
      if (!token) {
        $("#loginMsg").textContent = "请先粘贴终端打印的一次性口令";
        return;
      }
      var button = $("#loginForm button[type=submit]");
      loginBusy = true;
      if (button) button.disabled = true;
      $("#loginMsg").textContent = "";
      post("/api/session", { token: token }).then(function () {
        $("#token").value = "";
        // 再验一次会话：cookie 若被浏览器丢弃，这里会明确报出来，而不是静默弹回登录页。
        return api("/api/session");
      }).then(function (data) {
        if (!data.authenticated) {
          showLogin();
          $("#loginMsg").textContent =
            "登录响应成功但浏览器没有保存会话 cookie（可能被隐私设置或扩展拦截），请允许本站 cookie 后重试。";
          return;
        }
        enterApp();
      }).catch(function (error) {
        $("#loginMsg").textContent = (error && error.message) || "登录失败";
      }).then(function () {
        loginBusy = false;
        if (button) button.disabled = false;
      });
    });
  }

  // --- 登录状态 -------------------------------------------------------------

  function showLogin() {
    loginState.authenticated = false;
    $("#login").classList.remove("hidden");
    $("#app").classList.add("hidden");
    $("#logout").classList.add("hidden");
    $("#who").textContent = "";
    clearInterval(window.__consoleTimer);
    clearInterval(window.__tickTimer);
  }

  function enterApp() {
    loginState.authenticated = true;
    $("#login").classList.add("hidden");
    $("#app").classList.remove("hidden");
    $("#logout").classList.remove("hidden");
    $("#who").textContent = "本机看板 · 只读 + 白名单动作 + 单位库/会话绑定";
    return api("/api/meta").then(function (data) {
      meta = data;
      tab = "board";
      document.querySelectorAll("#tabs button").forEach(function (button) {
        button.classList.toggle("active", button.getAttribute("data-tab") === "board");
      });
      loadTab();
      clearInterval(window.__consoleTimer);
      clearInterval(window.__tickTimer);
      window.__consoleTimer = setInterval(function () {
        // 单位库有「显示密码」的内存态：自动刷新会把已解密的明文重新打码，故该页只手动刷新。
        if (tab !== "orgs") loadTab();
      }, 15000);
      window.__tickTimer = setInterval(tick, 1000);
    }).catch(function (error) {
      if (error && error.unauthorized) {
        showLogin();
        $("#loginMsg").textContent =
          "登录成功但会话未被浏览器接受（cookie 未保存或被拦截），请允许本站 cookie 后重试。";
        return;
      }
      showError(error);
    });
  }

  bindActions();
  tick();
  api("/api/session").then(function (data) {
    if (data.authenticated) enterApp(); else showLogin();
  }).catch(function () { showLogin(); });
})();
</script>
</body>
</html>
"""
