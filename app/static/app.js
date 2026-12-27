"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const state = { user: null, csrf: "", config: {}, mode: "login", page: 1, pageSize: 15, query: "", files: [], total: 0, loading: false, uploading: false, recovery: [], selected: null, loadSequence: 0 };
  const icons = { document: "file", image: "image" };
  const dates = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", year: "numeric" });
  let searchTimer;
  let dragDepth = 0;

  function svg(name) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    node.classList.add("icon");
    node.setAttribute("aria-hidden", "true");
    const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", `#i-${name}`);
    node.append(use);
    return node;
  }

  function bytes(value) {
    const size = Number(value) || 0;
    if (size === 0) return "0 B";
    const unit = Math.min(Math.floor(Math.log(size) / Math.log(1024)), 3);
    return `${Number((size / (1024 ** unit)).toFixed(unit > 0 ? 1 : 0))} ${["B", "KiB", "MiB", "GiB"][unit]}`;
  }

  function message(error) {
    return error?.message || "Something went wrong. Please try again.";
  }

  function toast(text, error = false) {
    const node = document.createElement("div");
    node.className = `toast${error ? " error" : ""}`;
    const content = document.createElement("span");
    content.textContent = text;
    const close = document.createElement("button");
    close.type = "button";
    close.className = "icon-button";
    close.setAttribute("aria-label", "Dismiss notification");
    close.append(svg("close"));
    close.addEventListener("click", () => node.remove());
    node.append(svg(error ? "close" : "check"), content, close);
    $("toast-container").append(node);
    window.setTimeout(() => node.remove(), error ? 10000 : 5500);
  }

  function setError(id, text) {
    $(id).textContent = text;
    $(id).hidden = !text;
  }

  function applySession(data) {
    state.user = data.user;
    state.csrf = data.csrf_token;
    state.config = data.config || state.config;
    $("boot-screen").hidden = true;
    $("auth-view").hidden = Boolean(state.user);
    $("app-view").hidden = !state.user;
    if (state.user) {
      $("account-email").textContent = state.user.email;
      $("account-email").title = state.user.email;
      $("account-avatar").textContent = state.user.email.slice(0, 1).toUpperCase();
      $("upload-limit").textContent = `Up to ${bytes(state.config.max_file_size_bytes || 20 * 1024 * 1024)} per file`;
      $("storage-mode-label").textContent = state.config.storage_backend === "local" ? "Local development storage" : "Private cloud storage";
    } else {
      state.loadSequence += 1;
      state.files = [];
      state.recovery = [];
      state.selected = null;
      $("upload-panel").hidden = true;
      $("rename-dialog").close();
      $("delete-dialog").close();
    }
  }

  async function session() {
    const response = await fetch("/api/auth/session", { credentials: "same-origin", cache: "no-store" });
    if (!response.ok) throw new Error("CloudBox is not available right now. Please refresh in a moment.");
    const data = await response.json();
    applySession(data);
    return data;
  }

  async function api(path, options = {}) {
    const method = options.method || "GET";
    const headers = new Headers(options.headers || {});
    if (method !== "GET" && method !== "HEAD") headers.set("X-CSRF-Token", state.csrf);
    if (options.body !== undefined) headers.set("Content-Type", "application/json");
    let response;
    try {
      response = await fetch(path, { ...options, method, headers, credentials: "same-origin", cache: "no-store", body: options.body === undefined ? undefined : JSON.stringify(options.body) });
    } catch {
      throw new Error("Could not connect to CloudBox. Check your connection and try again.");
    }
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      const detail = typeof data.detail === "string" ? data.detail : null;
      const error = new Error(data.error?.message || detail || `The request could not be completed (${response.status}).`);
      error.status = response.status;
      error.code = data.error?.code;
      if (response.status === 401 && state.user) {
        await session().catch(() => {});
        error.message = "Your session has expired. Please sign in again.";
      }
      if (response.status === 403 && /csrf/i.test(`${error.code} ${error.message}`)) {
        await session().catch(() => {});
        error.message = "Your security token was refreshed. Please try that action again.";
      }
      throw error;
    }
    return response.status === 204 ? null : response.json();
  }

  function authMode(mode) {
    state.mode = mode;
    const registering = mode === "register";
    $("login-tab").classList.toggle("active", !registering);
    $("register-tab").classList.toggle("active", registering);
    $("login-tab").setAttribute("aria-pressed", String(!registering));
    $("register-tab").setAttribute("aria-pressed", String(registering));
    $("auth-title").textContent = registering ? "Make yourself at home." : "Welcome back.";
    $("auth-description").textContent = registering ? "A fresh space for your files starts here." : "Sign in and pick up where you left off.";
    $("auth-submit").querySelector("span").textContent = registering ? "Create your account" : "Sign in";
    $("password").autocomplete = registering ? "new-password" : "current-password";
    $("password").minLength = registering ? 10 : 1;
    $("password").placeholder = registering ? "Create a strong password" : "Your password";
    $("password-help").hidden = !registering;
    setError("auth-error", "");
  }

  async function authenticate(event) {
    event.preventDefault();
    const button = $("auth-submit");
    button.disabled = true;
    button.querySelector("span").textContent = state.mode === "register" ? "Creating your space…" : "Signing in…";
    setError("auth-error", "");
    try {
      const data = await api(`/api/auth/${state.mode}`, { method: "POST", body: { email: $("email").value.trim(), password: $("password").value } });
      applySession(data);
      $("password").value = "";
      state.page = 1;
      state.query = "";
      $("search").value = "";
      await loadFiles();
    } catch (error) {
      setError("auth-error", message(error));
    } finally {
      button.disabled = false;
      button.querySelector("span").textContent = state.mode === "register" ? "Create your account" : "Sign in";
    }
  }

  function fileKind(file) {
    const extension = file.name.includes(".") ? file.name.split(".").pop().slice(0, 12).toUpperCase() : "FILE";
    const image = file.content_type?.startsWith("image/");
    return { extension, icon: image ? icons.image : icons.document, color: image ? "coral" : extension === "PDF" ? "purple" : "blue" };
  }

  function actionButton(icon, label, onClick, disabled = false, className = "") {
    const button = document.createElement("button");
    button.type = "button";
    button.className = `icon-button ${className}`;
    button.title = label;
    button.setAttribute("aria-label", label);
    button.disabled = disabled;
    button.append(svg(icon));
    button.addEventListener("click", onClick);
    return button;
  }

  function renderFile(file) {
    const row = document.createElement("tr");
    const kind = fileKind(file);
    const cell = document.createElement("td");
    const group = document.createElement("div");
    group.className = "file-cell";
    const badge = document.createElement("span");
    badge.className = `file-badge ${kind.color}`;
    badge.append(svg(kind.icon));
    const names = document.createElement("div");
    names.className = "file-name-wrap";
    const name = document.createElement("span");
    name.className = "file-name";
    name.textContent = file.name;
    name.title = file.name;
    const meta = document.createElement("span");
    meta.className = "file-kind";
    meta.textContent = `${kind.extension} · ${bytes(file.size_bytes)}`;
    names.append(name, meta);
    group.append(badge, names);
    cell.append(group);
    const size = document.createElement("td");
    size.textContent = bytes(file.size_bytes);
    const date = document.createElement("td");
    date.textContent = dates.format(new Date(file.created_at));
    const statusCell = document.createElement("td");
    const status = document.createElement(file.status === "PENDING" ? "button" : "span");
    status.className = `status-badge ${file.status.toLowerCase()}`;
    status.textContent = ({ READY: "Ready", PENDING: "Pending", DELETING: "Deleting" })[file.status] || file.status;
    if (file.status === "PENDING") {
      status.type = "button";
      status.title = "Check whether this upload is complete";
      status.setAttribute("aria-label", `Retry completion for ${file.name}`);
      status.addEventListener("click", () => completeFile(file, status));
    }
    statusCell.append(status);
    const actionsCell = document.createElement("td");
    const actions = document.createElement("div");
    actions.className = "file-actions";
    actions.append(actionButton("download", `Download ${file.name}`, (event) => download(file, event.currentTarget), file.status !== "READY"), actionButton("edit", `Rename ${file.name}`, () => openRename(file), file.status === "DELETING"), actionButton("trash", `Delete ${file.name}`, () => openDelete(file), file.status === "DELETING", "delete-file"));
    actionsCell.append(actions);
    row.append(cell, size, date, statusCell, actionsCell);
    return row;
  }

  async function loadFiles() {
    if (!state.user) return;
    const sequence = ++state.loadSequence;
    state.loading = true;
    $("files-loading").hidden = false;
    $("files-empty").hidden = true;
    $("files-table-wrap").hidden = true;
    $("pagination").hidden = true;
    $("refresh-button").disabled = true;
    setError("library-error", "");
    try {
      const params = new URLSearchParams({ q: state.query, page: String(state.page), page_size: String(state.pageSize) });
      const data = await api(`/api/files?${params}`);
      if (sequence !== state.loadSequence) return;
      if (data.items.length === 0 && state.page > 1) {
        state.page -= 1;
        await loadFiles();
        return;
      }
      state.files = data.items;
      state.total = data.total;
      $("files-body").replaceChildren(...data.items.map(renderFile));
      $("files-table-wrap").hidden = data.items.length === 0;
      $("files-empty").hidden = data.items.length > 0;
      $("empty-title").textContent = state.query ? "No files by that name." : "A clean slate, just for you.";
      $("empty-description").textContent = state.query ? "Try a different search, or give your files a fresh name." : "Upload your first file and make yourself at home.";
      $("empty-upload-button").hidden = Boolean(state.query);
      $("library-count").textContent = `${data.total} ${data.total === 1 ? "file" : "files"}`;
      const accountCount = data.account_total_count ?? ((data.ready_count || 0) + (data.pending_count || 0));
      $("stat-files").textContent = String(accountCount);
      $("stat-storage").textContent = bytes(data.total_bytes);
      $("stat-pending").textContent = String(data.pending_count || 0);
      $("nav-file-count").textContent = String(accountCount);
      $("pagination").hidden = data.total <= state.pageSize;
      $("page-description").textContent = `${(state.page - 1) * state.pageSize + 1}–${Math.min(state.page * state.pageSize, data.total)} of ${data.total} files`;
      $("previous-page").disabled = state.page === 1;
      $("next-page").disabled = state.page * state.pageSize >= data.total;
    } catch (error) {
      if (sequence === state.loadSequence) setError("library-error", message(error));
    } finally {
      if (sequence === state.loadSequence) {
        state.loading = false;
        $("files-loading").hidden = true;
        $("refresh-button").disabled = false;
      }
    }
  }

  function transfer(file, upload, onProgress) {
    return new Promise((resolve, reject) => {
      const url = new URL(upload.url, window.location.origin);
      const local = upload.method === "PUT";
      if (local && url.origin !== window.location.origin) {
        reject(new Error("CloudBox returned an unexpected upload destination."));
        return;
      }
      const request = new XMLHttpRequest();
      request.open(upload.method, url.href);
      request.timeout = 180000;
      request.withCredentials = local;
      request.upload.addEventListener("progress", (event) => {
        if (event.lengthComputable) onProgress(Math.min(99, Math.round(event.loaded / event.total * 100)));
      });
      request.onload = () => {
        if (request.status >= 200 && request.status < 300) resolve();
        else {
          let errorMessage = "The upload could not be completed. Please try again.";
          try { errorMessage = JSON.parse(request.responseText).error?.message || errorMessage; } catch { /* S3 returns XML; do not expose raw storage responses. */ }
          reject(new Error(errorMessage));
        }
      };
      request.onerror = () => reject(new Error("Upload interrupted. Check your connection and try again."));
      request.ontimeout = () => reject(new Error("The upload timed out. Please try again."));
      if (local) {
        Object.entries(upload.headers || {}).forEach(([key, value]) => request.setRequestHeader(key, value));
        request.setRequestHeader("X-CSRF-Token", state.csrf);
        request.send(file);
      } else {
        const form = new FormData();
        Object.entries(upload.fields || {}).forEach(([key, value]) => form.append(key, value));
        form.append("file", file);
        request.send(form);
      }
    });
  }

  function setProgress(percent, title, detail) {
    $("upload-panel").hidden = false;
    $("upload-progress").value = percent;
    $("upload-percent").textContent = `${percent}%`;
    $("upload-title").textContent = title;
    $("upload-detail").textContent = detail;
  }

  function updateRecovery() {
    $("upload-recovery").hidden = state.recovery.length === 0;
    $("retry-complete-button").textContent = state.recovery.length > 1 ? `Retry ${state.recovery.length} completions` : "Retry completion";
  }

  async function uploadFiles(files) {
    if (!state.user) return;
    if (state.uploading) {
      toast("An upload is already in progress. Please wait before adding more files.");
      return;
    }
    if (!files.length) return;
    state.uploading = true;
    window.clearTimeout(searchTimer);
    state.page = 1;
    state.query = "";
    $("search").value = "";
    document.querySelectorAll(".upload-trigger").forEach((button) => { button.disabled = true; });
    let completed = 0;
    let failed = 0;
    for (let index = 0; index < files.length; index += 1) {
      const file = files[index];
      const label = `${file.name} · ${bytes(file.size)}${files.length > 1 ? ` · ${index + 1} of ${files.length}` : ""}`;
      if (file.size > state.config.max_file_size_bytes) {
        failed += 1;
        toast(`${file.name} exceeds the ${bytes(state.config.max_file_size_bytes)} file limit.`, true);
        continue;
      }
      let record;
      let transferred = false;
      try {
        setProgress(0, "Getting your file ready…", label);
        const data = await api("/api/files/uploads", { method: "POST", body: { name: file.name, size_bytes: file.size, content_type: file.type || "application/octet-stream" } });
        record = data.file;
        await transfer(file, data.upload, (percent) => setProgress(percent, "Uploading your file…", label));
        transferred = true;
        setProgress(99, "Making sure everything arrived…", label);
        await api(`/api/files/${record.id}/complete`, { method: "POST", body: {} });
        completed += 1;
        setProgress(100, "Your file is right at home.", label);
      } catch (error) {
        failed += 1;
        toast(`${file.name}: ${message(error)}`, true);
        if (transferred && record) {
          state.recovery.push(record);
          updateRecovery();
        }
      }
      if (!state.user) break;
      await loadFiles();
    }
    state.uploading = false;
    $("file-input").value = "";
    document.querySelectorAll(".upload-trigger").forEach((button) => { button.disabled = false; });
    if (completed) toast(`${completed === 1 ? "Your file is" : `${completed} files are`} ready in your library.`);
    if (state.recovery.length) {
      $("upload-title").textContent = "Some uploads need one more step.";
      $("upload-detail").textContent = "Retry completion below, or remove an incomplete upload from your library.";
      updateRecovery();
    } else if (failed && !completed) {
      $("upload-title").textContent = "Your upload didn’t finish.";
      $("upload-detail").textContent = "You can try the upload again. Remove any pending entry you no longer need.";
      $("upload-percent").textContent = "";
    } else {
      window.setTimeout(() => { if (!state.uploading && !state.recovery.length) $("upload-panel").hidden = true; }, 2200);
    }
  }

  async function retryCompletion() {
    const button = $("retry-complete-button");
    button.disabled = true;
    const remaining = [];
    for (const file of state.recovery) {
      try {
        await api(`/api/files/${file.id}/complete`, { method: "POST", body: {} });
        toast(`${file.name} is ready.`);
      } catch (error) {
        if (error.status !== 404) remaining.push(file);
        toast(`${file.name}: ${message(error)}`, true);
      }
    }
    state.recovery = remaining;
    button.disabled = false;
    updateRecovery();
    if (!remaining.length) $("upload-panel").hidden = true;
    await loadFiles();
  }

  async function completeFile(file, button) {
    button.disabled = true;
    try {
      await api(`/api/files/${file.id}/complete`, { method: "POST", body: {} });
      state.recovery = state.recovery.filter((item) => item.id !== file.id);
      updateRecovery();
      if (!state.recovery.length && !state.uploading) $("upload-panel").hidden = true;
      toast(`${file.name} is ready.`);
      await loadFiles();
    } catch (error) {
      toast(message(error), true);
    } finally {
      button.disabled = false;
    }
  }

  async function download(file, button) {
    button.disabled = true;
    try {
      const result = await api(`/api/files/${file.id}/download`, { method: "POST", body: {} });
      const url = new URL(result.url, window.location.origin);
      if (!["http:", "https:"].includes(url.protocol)) throw new Error("The download link is not valid.");
      const anchor = document.createElement("a");
      anchor.href = url.href;
      anchor.download = file.name;
      anchor.rel = "noopener";
      document.body.append(anchor);
      anchor.click();
      anchor.remove();
    } catch (error) {
      toast(message(error), true);
    } finally {
      button.disabled = file.status !== "READY";
    }
  }

  function openRename(file) {
    state.selected = file;
    $("rename-input").value = file.name;
    setError("rename-error", "");
    $("rename-dialog").showModal();
    $("rename-input").focus();
    $("rename-input").select();
  }

  function openDelete(file) {
    state.selected = file;
    $("delete-name").textContent = file.name;
    setError("delete-error", "");
    $("delete-dialog").showModal();
    $("delete-dialog").querySelector(".modal-actions .modal-cancel").focus();
  }

  async function renameFile(event) {
    event.preventDefault();
    if (!state.selected) return;
    const name = $("rename-input").value.trim();
    if (!name) { setError("rename-error", "Please enter a file name."); return; }
    $("rename-submit").disabled = true;
    try {
      await api(`/api/files/${state.selected.id}`, { method: "PATCH", body: { name } });
      $("rename-dialog").close();
      toast("A new name, same great file.");
      await loadFiles();
    } catch (error) {
      setError("rename-error", message(error));
    } finally {
      $("rename-submit").disabled = false;
    }
  }

  async function deleteFile(event) {
    event.preventDefault();
    if (!state.selected) return;
    const file = state.selected;
    $("delete-submit").disabled = true;
    try {
      const result = await api(`/api/files/${file.id}`, { method: "DELETE" });
      $("delete-dialog").close();
      state.recovery = state.recovery.filter((item) => item.id !== file.id);
      updateRecovery();
      toast(result ? "Deletion is queued. CloudBox will retry automatically." : "File deleted. A little more breathing room.");
      await loadFiles();
    } catch (error) {
      setError("delete-error", message(error));
    } finally {
      $("delete-submit").disabled = false;
    }
  }

  $("login-tab").addEventListener("click", () => authMode("login"));
  $("register-tab").addEventListener("click", () => authMode("register"));
  $("auth-form").addEventListener("submit", authenticate);
  $("logout-button").addEventListener("click", async () => {
    if (state.uploading) { toast("Please wait for the current upload to finish before signing out."); return; }
    $("logout-button").disabled = true;
    try {
      const data = await api("/api/auth/logout", { method: "POST", body: {} });
      applySession(data);
      state.recovery = [];
      $("upload-panel").hidden = true;
      authMode("login");
      toast("You’re signed out. See you soon.");
    } catch (error) { toast(message(error), true); }
    finally { $("logout-button").disabled = false; }
  });
  document.querySelectorAll(".upload-trigger").forEach((button) => button.addEventListener("click", () => $("file-input").click()));
  $("file-input").addEventListener("change", (event) => uploadFiles(Array.from(event.target.files)));
  $("drop-zone").addEventListener("dragenter", (event) => { event.preventDefault(); dragDepth += 1; $("drop-zone").classList.add("dragging"); });
  $("drop-zone").addEventListener("dragover", (event) => { event.preventDefault(); event.dataTransfer.dropEffect = state.uploading ? "none" : "copy"; });
  $("drop-zone").addEventListener("dragleave", () => { dragDepth -= 1; if (dragDepth <= 0) $("drop-zone").classList.remove("dragging"); });
  $("drop-zone").addEventListener("drop", (event) => { event.preventDefault(); dragDepth = 0; $("drop-zone").classList.remove("dragging"); uploadFiles(Array.from(event.dataTransfer.files)); });
  window.addEventListener("dragover", (event) => event.preventDefault());
  window.addEventListener("drop", (event) => event.preventDefault());
  $("search").addEventListener("input", () => {
    window.clearTimeout(searchTimer);
    searchTimer = window.setTimeout(() => { state.query = $("search").value.trim(); state.page = 1; loadFiles(); }, 250);
  });
  $("refresh-button").addEventListener("click", loadFiles);
  $("all-files-nav").addEventListener("click", () => { state.query = ""; state.page = 1; $("search").value = ""; loadFiles(); });
  $("previous-page").addEventListener("click", () => { if (state.page > 1) { state.page -= 1; loadFiles(); } });
  $("next-page").addEventListener("click", () => { if (state.page * state.pageSize < state.total) { state.page += 1; loadFiles(); } });
  $("rename-form").addEventListener("submit", renameFile);
  $("delete-form").addEventListener("submit", deleteFile);
  $("retry-complete-button").addEventListener("click", retryCompletion);
  document.querySelectorAll(".modal-cancel").forEach((button) => button.addEventListener("click", () => button.closest("dialog").close()));
  window.addEventListener("beforeunload", (event) => { if (state.uploading) { event.preventDefault(); event.returnValue = ""; } });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && state.user && !state.uploading && !state.loading) loadFiles();
  });
  window.setInterval(() => {
    const unsettled = state.files.some((file) => file.status === "PENDING" || file.status === "DELETING");
    if (unsettled && state.user && !state.uploading && !state.loading && !document.hidden) loadFiles();
  }, 15000);

  session().then(() => { if (state.user) return loadFiles(); return undefined; }).catch((error) => {
    $("boot-screen").hidden = true;
    $("auth-view").hidden = false;
    setError("auth-error", message(error));
  });
})();
