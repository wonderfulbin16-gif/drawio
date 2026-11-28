(() => {
  "use strict";

  const editorPath = "/index.html";
  const usesLegacyEditor = () => {
    const url = new URL(location.href);
    const editorParams = [
      "mode", "lightbox", "embed", "embedInline", "url", "open", "create", "edit",
      "ui", "lang", "dark", "layers", "nav", "highlight", "page", "chrome",
      "viewbox", "configure", "proto", "plugins", "splash", "pwa", "offline", "desc"
    ];

    if (!/^#(?:[ARLUEGDHMSTWPV].+|create=.+|_CONFIG_.+)/.test(url.hash)
        && !editorParams.some(name => url.searchParams.has(name))) {
      return false;
    }

    location.replace(editorPath + url.search + url.hash);
    return true;
  };

  if (usesLegacyEditor()) return;

  const byId = id => document.getElementById(id);
  const ui = {
    shell: byId("app-shell"),
    startup: byId("startup"),
    startupMessage: byId("startup-message"),
    retryStartup: byId("retry-startup"),
    login: byId("login"),
    loginForm: byId("login-form"),
    password: byId("password"),
    loginSubmit: byId("login-submit"),
    loginError: byId("login-error"),
    logout: byId("logout"),
    library: byId("library"),
    libraryHeading: byId("library-heading"),
    libraryFeedback: byId("library-feedback"),
    placeholder: byId("library-placeholder"),
    table: byId("library-table"),
    rows: byId("diagram-list"),
    retryLibrary: byId("retry-library"),
    newButton: byId("new-button"),
    importButton: byId("import-button"),
    importFile: byId("import-file"),
    createDialog: byId("create-dialog"),
    createForm: byId("create-form"),
    createError: byId("create-error"),
    diagramName: byId("diagram-name"),
    createCancel: byId("create-cancel"),
    createSubmit: byId("create-submit"),
    editor: byId("editor"),
    editorTitle: byId("editor-title"),
    editorStatus: byId("editor-status"),
    editorFeedback: byId("editor-feedback"),
    editorError: byId("editor-error"),
    editorCanvas: byId("editor-canvas"),
    retryEditor: byId("retry-editor"),
    reauthenticate: byId("reauthenticate"),
    downloadRecovery: byId("download-recovery"),
    back: byId("back"),
    saveReturn: byId("save-return")
  };

  const editorSrc = editorPath + "?embed=1&proto=json&spin=1&noExitBtn=1&saveAndExit=0&lang=zh";
  const previewSrc = editorSrc + "&chrome=0&lightbox=1&noSaveBtn=1&noExport=1&noPrint=1&target=blank";
  const blankXml = '<mxGraphModel><root><mxCell id="0"/><mxCell id="1" parent="0"/></root></mxGraphModel>';
  const maxNameLength = 160;
  const maxXmlBytes = 8 * 1024 * 1024;
  const errors = {
    invalid_credentials: "访问密码有误，请重试。",
    unauthorized: "登录已过期，请重新登录。",
    not_configured: "图纸库尚未配置。",
    database_unavailable: "图纸库暂时无法读取，请稍后重试。",
    rate_limited: "尝试次数过多，请稍后再试。",
    version_conflict: "另一台设备或标签页已保存了更新版本。请先下载当前图纸，再返回图纸库打开最新版本。",
    not_found: "找不到这张图纸。",
    invalid_xml: "图纸文件无法读取，请选择有效的 .drawio 文件。",
    invalid_name: "请输入 1 至 160 个字符的图纸名称。",
    payload_too_large: "图纸文件太大，无法保存。",
    network: "无法连接图纸库，请检查网络后重试。"
  };

  let authenticated = false;
  let editor = null;
  let libraryRequest = 0;
  let exportRequest = 0;
  let libraryBusy = false;

  const dateFormat = new Intl.DateTimeFormat("zh-CN", {
    year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
    hourCycle: "h23"
  });

  async function api(path, method = "GET", body, headers = {}) {
    const options = {method, credentials: "same-origin", cache: "no-store", headers};
    if (typeof AbortSignal.timeout === "function") options.signal = AbortSignal.timeout(45000);
    if (body !== undefined) {
      options.headers = {...headers, "Content-Type": "application/json"};
      options.body = JSON.stringify(body);
    }

    let response;
    try {
      response = await fetch("/api" + path, options);
    } catch {
      throw {code: "network"};
    }

    const result = await response.json().catch(() => null);
    if (!response.ok || result == null) {
      throw {status: response.status, code: result?.error};
    }

    return result;
  }

  function messageFor(error, fallback) {
    return Object.hasOwn(errors, error.code) ? errors[error.code] : fallback;
  }

  function setMessage(node, message = "") {
    node.textContent = message;
    node.hidden = !message;
  }

  function setLibraryFeedback(message = "", isStatus = false) {
    ui.libraryFeedback.classList.toggle("feedback-status", isStatus);
    setMessage(ui.libraryFeedback, message);
  }

  function showView(view) {
    ui.shell.hidden = view === ui.editor;
    ui.logout.hidden = view !== ui.library;
    for (const section of [ui.startup, ui.login, ui.library, ui.editor]) {
      section.hidden = section !== view;
    }
  }

  function showLogin(message = "") {
    authenticated = false;
    showView(ui.login);
    setMessage(ui.loginError, message);
    ui.password.focus();
  }

  async function connect() {
    showView(ui.startup);
    setMessage(ui.startupMessage, "正在连接图纸库…");
    ui.retryStartup.hidden = true;

    try {
      const session = await api("/session");
      if (!session.configured) {
        setMessage(ui.startupMessage, errors.not_configured);
        return;
      }

      if (!session.authenticated) {
        showLogin();
        return;
      }

      authenticated = true;
      route();
    } catch (error) {
      setMessage(ui.startupMessage, messageFor(error, "图纸库连接失败，请重试。"));
      ui.retryStartup.hidden = false;
    }
  }

  function currentDiagram() {
    const query = new URLSearchParams(location.search);
    return {id: query.get("diagram"), preview: query.get("view") === "1"};
  }

  function sameDiagram(route, state) {
    return route.id === state?.id && route.preview === state?.preview;
  }

  function diagramUrl(id, preview = false) {
    return "/?diagram=" + encodeURIComponent(id) + (preview ? "&view=1" : "");
  }

  function route() {
    if (!authenticated) return;

    const {id, preview} = currentDiagram();
    if (id) {
      if (!sameDiagram({id, preview}, editor)) void openEditor(id, {preview});
    } else {
      clearEditor();
      void loadLibrary();
    }
  }

  function navigateToDiagram(id, {file, preview = false} = {}) {
    history.pushState({fromLibrary: true}, "", diagramUrl(id, preview));
    void openEditor(id, {file, preview});
  }

  function diagramLink(file, preview) {
    const link = document.createElement("a");
    const label = preview ? "浏览" : "打开";
    link.className = preview ? "button" : "button button-quiet";
    link.href = diagramUrl(file.id, preview);
    link.textContent = label;
    link.setAttribute("aria-label", label + " " + file.name);
    link.addEventListener("click", event => {
      if (event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      if (!libraryBusy) navigateToDiagram(file.id, {preview});
    });
    return link;
  }

  function setLibraryBusy(busy) {
    libraryBusy = busy;
    ui.newButton.disabled = busy;
    ui.importButton.disabled = busy;
    ui.logout.disabled = busy;
    ui.retryLibrary.disabled = busy;
    ui.rows.inert = busy;
  }

  async function refreshAfterDelete(message, isStatus = false) {
    if (ui.library.hidden) return;
    await loadLibrary();
    if (!ui.library.hidden) setLibraryFeedback(message, isStatus);
  }

  async function deleteDiagram(file) {
    if (libraryBusy || !window.confirm(`永久删除“${file.name}”？删除后无法恢复。`)) return;

    setLibraryBusy(true);
    ui.libraryHeading.focus();
    setLibraryFeedback("正在删除图纸…", true);
    try {
      const result = await api("/diagrams/" + encodeURIComponent(file.id), "DELETE", undefined, {
        "If-Match": `"${file.version}"`
      });
      if (result.deleted !== true) throw new Error("Unexpected delete response");
      await refreshAfterDelete(`已删除“${file.name}”。`, true);
    } catch (error) {
      if (ui.library.hidden) return;
      if (error.status === 401) {
        showLogin(errors.unauthorized);
      } else if (error.status === 404) {
        await refreshAfterDelete("这张图纸已不存在。", true);
      } else if (error.status === 412) {
        await refreshAfterDelete("这张图纸已被更新，请核对最新版本后再删除。");
      } else {
        setLibraryFeedback(messageFor(error, "无法删除图纸，请重试。"));
      }
    } finally {
      setLibraryBusy(false);
    }
  }

  function renderRows(files) {
    const rows = files.map(file => {
      const row = document.createElement("tr");
      const name = row.insertCell();
      const updated = row.insertCell();
      const controls = row.insertCell();
      const actions = document.createElement("div");
      const remove = document.createElement("button");
      const date = new Date(file.updatedAt);

      name.textContent = file.name;
      if (Number.isNaN(date.getTime())) {
        updated.textContent = "未知";
      } else {
        const time = document.createElement("time");
        time.dateTime = date.toISOString();
        time.textContent = dateFormat.format(date);
        updated.append(time);
      }

      remove.type = "button";
      remove.className = "button button-quiet button-danger";
      remove.textContent = "删除";
      remove.setAttribute("aria-label", "删除 " + file.name);
      remove.addEventListener("click", () => deleteDiagram(file));
      actions.className = "file-actions";
      actions.append(remove, diagramLink(file, true), diagramLink(file, false));
      controls.append(actions);
      return row;
    });

    ui.rows.replaceChildren(...rows);
  }

  async function loadLibrary(focus = false) {
    const request = ++libraryRequest;
    showView(ui.library);
    if (focus) ui.libraryHeading.focus();
    setLibraryFeedback();
    setMessage(ui.placeholder, "正在读取图纸…");
    ui.table.hidden = true;
    ui.retryLibrary.hidden = true;

    try {
      const files = await api("/diagrams");
      if (request !== libraryRequest || ui.library.hidden) return;

      renderRows(files);
      ui.table.hidden = files.length === 0;
      setMessage(ui.placeholder, files.length ? "" : "还没有图纸。可以新建图纸或导入 .drawio 文件。");
    } catch (error) {
      if (request !== libraryRequest || ui.library.hidden) return;
      if (error.status === 401) {
        showLogin(errors.unauthorized);
        return;
      }

      setMessage(ui.placeholder, messageFor(error, "无法读取图纸，请重试。"));
      ui.retryLibrary.hidden = false;
    }
  }

  function clearEditor() {
    if (!editor) return;

    clearTimeout(editor.timer);
    ui.editorCanvas.replaceChildren();
    editor = null;
  }

  function renderEditor(state) {
    const pending = Boolean(state.operation);
    const error = state.error;
    ui.saveReturn.hidden = state.preview;
    ui.saveReturn.disabled = pending || !state.ready;
    ui.back.disabled = pending;
    if (state.frame) state.frame.inert = pending;
    ui.editorStatus.textContent = pending ? "正在保存…"
      : !state.ready ? (error ? "打开失败" : "正在打开…")
      : state.preview ? "只读浏览"
      : state.dirty ? "有未保存的修改" : "已保存";
    ui.editorFeedback.hidden = !error;
    setMessage(ui.editorError, error?.message);
    ui.retryEditor.hidden = state.ready;
    ui.reauthenticate.hidden = error?.code !== "unauthorized";
    ui.downloadRecovery.hidden = !state.latestXml;
  }

  async function openEditor(id, {file, preview = false} = {}) {
    clearEditor();
    const state = {
      id, preview, fromLibrary: history.state?.fromLibrary === true,
      file: null, frame: null, initialized: false, ready: false, dirty: false,
      latestXml: null, operation: null, error: null, timer: null
    };
    editor = state;
    showView(ui.editor);
    ui.editor.setAttribute("aria-label", preview ? "图纸浏览" : "图纸编辑器");
    ui.editorTitle.textContent = preview ? "浏览图纸" : "打开图纸";
    ui.editorTitle.removeAttribute("title");
    ui.editorTitle.focus();
    renderEditor(state);

    try {
      state.file = file ?? await api("/diagrams/" + encodeURIComponent(id));
      if (editor !== state) return;

      ui.editorTitle.textContent = state.file.name;
      ui.editorTitle.title = state.file.name;
      const frame = document.createElement("iframe");
      frame.title = preview ? "draw.io 图纸浏览" : "draw.io 图纸编辑器";
      frame.referrerPolicy = "same-origin";
      frame.src = preview ? previewSrc : editorSrc;
      state.frame = frame;
      ui.editorCanvas.append(frame);
      state.timer = setTimeout(() => {
        state.error = {message: "图纸加载超时，请重试。"};
        renderEditor(state);
      }, 30000);
    } catch (error) {
      if (editor !== state) return;
      if (error.status === 401) {
        clearEditor();
        showLogin(errors.unauthorized);
        return;
      }

      state.error = {message: messageFor(error, "无法打开图纸，请重试。")};
      renderEditor(state);
    }
  }

  function sendToEditor(state, message) {
    state.frame.contentWindow.postMessage(JSON.stringify(message), location.origin);
  }

  function canLeaveEditor(state) {
    if (!state || state.operation) return !state;
    return !state.dirty || window.confirm("当前图纸有未保存的修改。要放弃修改并返回吗？");
  }

  function returnToLibrary(state) {
    const useHistory = state.fromLibrary && sameDiagram(currentDiagram(), state);
    clearEditor();
    if (useHistory) {
      history.back();
    } else {
      history.replaceState(null, "", "/");
      void loadLibrary(true);
    }
  }

  function requestSaveAndReturn(state) {
    if (!state?.ready || state.preview || state.operation) return;

    const requestId = ++exportRequest;
    state.operation = {requestId};
    state.error = null;
    renderEditor(state);

    state.timer = setTimeout(() => {
      state.operation = null;
      state.error = {message: "未能从编辑器读取图纸，请再试一次。"};
      renderEditor(state);
    }, 10000);
    sendToEditor(state, {action: "export", format: "xml", requestId});
  }

  async function saveDiagram(state, xml, exit) {
    state.operation = {saving: true};
    state.latestXml = xml;
    state.dirty = true;
    state.error = null;
    renderEditor(state);

    try {
      const saved = await api("/diagrams/" + encodeURIComponent(state.id), "PUT", {
        xml,
        version: state.file.version
      });

      if (editor !== state) return;
      state.file = saved;
      state.dirty = state.latestXml !== xml;
      state.operation = null;
      if (exit && !state.dirty) {
        returnToLibrary(state);
      } else {
        sendToEditor(state, {action: "status", message: state.dirty ? "有未保存的修改" : "已保存",
          modified: state.dirty});
        renderEditor(state);
      }
    } catch (error) {
      if (editor !== state) return;
      state.operation = null;
      const code = error.status === 401 ? "unauthorized" : error.status === 409 ? "version_conflict" : error.code;
      state.error = {
        code,
        message: messageFor({code}, "图纸保存失败，请重试。")
      };
      sendToEditor(state, {action: "status", message: "保存失败", modified: true});
      renderEditor(state);
    }
  }

  window.addEventListener("message", event => {
    const state = editor;
    if (!state?.frame || event.origin !== location.origin
        || event.source !== state.frame.contentWindow || typeof event.data !== "string") return;

    let message;
    try {
      message = JSON.parse(event.data);
    } catch {
      return;
    }

    if (message?.event === "init" && !state.initialized) {
      state.initialized = true;
      sendToEditor(state, {
        action: "load", xml: state.file.xml, title: state.file.name,
        autosave: state.preview ? 0 : 1, readOnly: state.preview || undefined
      });
      return;
    }

    if (!state.initialized) return;
    if (message?.event === "load" && !state.ready) {
      clearTimeout(state.timer);
      state.ready = true;
      state.error = null;
      renderEditor(state);
      return;
    }

    if (!state.ready || state.preview) return;
    switch (message?.event) {
      case "autosave":
        // draw.io provides a snapshot on changes. Write only on an explicit save.
        if (typeof message.xml !== "string" || !message.xml) return;
        state.latestXml = message.xml;
        state.dirty = message.xml !== state.file.xml;
        renderEditor(state);
        break;
      case "save":
        if (!state.operation && typeof message.xml === "string" && message.xml) {
          void saveDiagram(state, message.xml, message.exit === true);
        }
        break;
      case "export":
        if (state.operation?.requestId === undefined || message.format !== "xml"
            || message.message?.requestId !== state.operation.requestId) return;
        clearTimeout(state.timer);
        if (typeof message.xml === "string" && message.xml) {
          void saveDiagram(state, message.xml, true);
        } else {
          state.operation = null;
          state.error = {message: "未能从编辑器读取图纸，请再试一次。"};
          renderEditor(state);
        }
        break;
      case "exit":
        state.dirty ||= message.modified === true;
        if (canLeaveEditor(state)) returnToLibrary(state);
        break;
    }
  });

  window.addEventListener("popstate", () => {
    if (usesLegacyEditor()) return;
    if (editor && !sameDiagram(currentDiagram(), editor) && !canLeaveEditor(editor)) {
      history.pushState({fromLibrary: editor.fromLibrary}, "", diagramUrl(editor.id, editor.preview));
      return;
    }
    route();
  });

  window.addEventListener("hashchange", usesLegacyEditor);
  window.addEventListener("beforeunload", event => {
    if (!editor?.dirty && !editor?.operation) return;
    event.preventDefault();
    event.returnValue = true;
  });

  ui.loginForm.addEventListener("submit", async event => {
    event.preventDefault();
    if (ui.loginSubmit.disabled) return;

    setMessage(ui.loginError);
    ui.loginSubmit.disabled = true;
    ui.loginSubmit.textContent = "正在登录…";
    const password = ui.password.value;
    ui.password.value = "";

    try {
      const session = await api("/login", "POST", {password});
      if (!session.authenticated) throw {code: "invalid_credentials"};
      authenticated = true;
      route();
    } catch (error) {
      showLogin(messageFor(error, "登录失败，请重试。"));
    } finally {
      ui.loginSubmit.disabled = false;
      ui.loginSubmit.textContent = "登录";
    }
  });

  ui.logout.addEventListener("click", async () => {
    setLibraryBusy(true);
    try {
      await api("/logout", "POST");
      ui.rows.replaceChildren();
      showLogin();
    } catch (error) {
      setLibraryFeedback(messageFor(error, "退出登录失败，请重试。"));
    } finally {
      setLibraryBusy(false);
    }
  });

  ui.retryStartup.addEventListener("click", connect);
  ui.retryLibrary.addEventListener("click", () => loadLibrary());
  ui.back.addEventListener("click", () => {
    if (editor && canLeaveEditor(editor)) returnToLibrary(editor);
  });
  ui.saveReturn.addEventListener("click", () => requestSaveAndReturn(editor));
  ui.retryEditor.addEventListener("click", () => {
    if (editor) void openEditor(editor.id, {file: editor.file, preview: editor.preview});
  });

  ui.downloadRecovery.addEventListener("click", () => {
    if (!editor?.latestXml) return;
    const link = document.createElement("a");
    const url = URL.createObjectURL(new Blob([editor.latestXml], {type: "application/xml"}));
    link.href = url;
    link.download = editor.file.name.replace(/\.drawio$/i, "") + ".drawio";
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30000);
  });

  ui.newButton.addEventListener("click", () => {
    ui.createForm.reset();
    setMessage(ui.createError);
    ui.createDialog.showModal();
  });
  ui.createCancel.addEventListener("click", () => ui.createDialog.close());
  ui.createDialog.addEventListener("cancel", event => {
    if (libraryBusy) event.preventDefault();
  });
  ui.createForm.addEventListener("submit", async event => {
    event.preventDefault();
    const name = ui.diagramName.value.trim();
    if (!name || Array.from(name).length > maxNameLength) {
      setMessage(ui.createError, errors.invalid_name);
      return;
    }
    if (libraryBusy) return;

    setLibraryBusy(true);
    ui.createCancel.disabled = true;
    ui.createSubmit.disabled = true;
    ui.createSubmit.textContent = "正在创建…";
    setMessage(ui.createError);

    try {
      const file = await api("/diagrams", "POST", {name, xml: blankXml});
      ui.createDialog.close();
      navigateToDiagram(file.id, {file});
    } catch (error) {
      if (error.status === 401) {
        ui.createDialog.close();
        showLogin(errors.unauthorized);
      } else {
        setMessage(ui.createError, messageFor(error, "无法创建图纸，请重试。"));
      }
    } finally {
      setLibraryBusy(false);
      ui.createCancel.disabled = false;
      ui.createSubmit.disabled = false;
      ui.createSubmit.textContent = "创建并打开";
    }
  });

  ui.importButton.addEventListener("click", () => ui.importFile.click());
  ui.importFile.addEventListener("change", async () => {
    const imported = ui.importFile.files[0];
    ui.importFile.value = "";
    if (!imported || libraryBusy) return;
    if (!/\.drawio$/i.test(imported.name)) {
      setLibraryFeedback("请选择 .drawio 文件。");
      return;
    }
    if (imported.size > maxXmlBytes) {
      setLibraryFeedback(errors.payload_too_large);
      return;
    }

    const basename = imported.name.replace(/\.drawio$/i, "").trim();
    const name = Array.from(basename || "导入的图纸").slice(0, maxNameLength).join("");
    setLibraryBusy(true);
    ui.importButton.textContent = "正在导入…";
    setLibraryFeedback();

    try {
      const xml = await imported.text();
      const file = await api("/diagrams", "POST", {name, xml});
      navigateToDiagram(file.id, {file});
    } catch (error) {
      if (error.status === 401) {
        showLogin(errors.unauthorized);
      } else {
        setLibraryFeedback(messageFor(error, "导入失败，请重试。"));
      }
    } finally {
      ui.importButton.textContent = "导入 .drawio";
      setLibraryBusy(false);
    }
  });

  void connect();
})();
