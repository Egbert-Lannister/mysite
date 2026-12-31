(() => {
  "use strict";
  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

  function debounce(fn, delay) {
    let timer;
    return (...args) => { clearTimeout(timer); timer = setTimeout(() => fn(...args), delay); };
  }

  function csrfToken(form) {
    return form?.querySelector("input[name='csrfmiddlewaretoken']")?.value || "";
  }

  function showStatus(element, message, isError = false) {
    if (!element) return;
    element.textContent = message;
    element.dataset.error = isError ? "true" : "false";
    element.style.color = isError ? "var(--admin-danger)" : "";
  }

  // These custom forms intentionally have no Unfold file-path text input.
  // Mark them before Unfold's window-load handler attaches its listener;
  // native file selection and the dropzone below still work normally.
  $$("form[data-workflow-form] input[type='file']").forEach((input) => { input.hasChangeListener = true; });

  function formatBytes(bytes) {
    const size = Number(bytes || 0);
    if (!size) return "";
    if (size >= 1024 * 1024) return `${(size / (1024 * 1024)).toFixed(2)} MB`;
    return `${Math.max(1, Math.round(size / 1024))} KB`;
  }

  const dropzone = $("#drop-zone");
  const fileInput = $("#file-input");
  const fileName = $("#file-name");
  if (dropzone && fileInput) {
    const defaultLabel = fileName?.textContent || "点击选择文件或拖拽到此处";
    const updateName = () => {
      if (!fileName) return;
      const selected = fileInput.files && fileInput.files[0];
      if (!selected) {
        fileName.textContent = defaultLabel;
        return;
      }
      const sizeText = formatBytes(selected.size);
      fileName.textContent = sizeText ? `${selected.name}（${sizeText}）` : selected.name;
    };
    fileInput.addEventListener("change", updateName);
    ["dragenter", "dragover", "dragleave", "drop"].forEach((name) => dropzone.addEventListener(name, (event) => {
      event.preventDefault(); event.stopPropagation();
      dropzone.classList.toggle("dragging", name === "dragenter" || name === "dragover");
    }));
    dropzone.addEventListener("drop", (event) => {
      if (event.dataTransfer?.files?.length) {
        try { fileInput.files = event.dataTransfer.files; updateName(); }
        catch (_) { fileName.textContent = "请点击选择文件（此浏览器不支持拖放赋值）"; }
      }
    });
  }

  const form = $("[data-workflow-form], #post_form, #project_form");
  if (form) {
    form.addEventListener("submit", (event) => {
      if (event.defaultPrevented) return;
      if (form.dataset.submitting === "true") { event.preventDefault(); return; }
      form.dataset.submitting = "true";
      const submitter = event.submitter;
      if (submitter?.dataset.action) {
        let action = form.querySelector("input[data-action-value]");
        if (!action) {
          action = document.createElement("input"); action.type = "hidden"; action.name = "action"; action.dataset.actionValue = "true";
          form.appendChild(action);
        }
        action.value = submitter.dataset.action;
      }
      requestAnimationFrame(() => {
        $$("button[type='submit']", form).forEach((button) => { button.disabled = true; });
        if (submitter) {
          submitter.disabled = false;
          submitter.dataset.originalText = submitter.textContent;
          submitter.textContent = submitter.dataset.pendingLabel || "处理中…";
        }
      });
    });
  }

  // Debounced draft autosave for the upload preview forms.
  const AUTOSAVE_DELAY = 1600;
  const AUTOSAVE_RETRY_DELAY = 5000;
  function collectAutosaveFields(autosaveForm) {
    const snapshot = new Map();
    for (const field of autosaveForm.elements) {
      const name = field.name;
      if (!name || field.disabled || field.tagName === "BUTTON") continue;
      if (["file", "submit", "button", "reset", "image"].includes(field.type)) continue;
      if (["action", "csrfmiddlewaretoken", "_draft_revision", "project_featured_present"].includes(name)) continue;
      if (name.startsWith("new_media_")) continue; // Used only by the add-media action.
      if (field.type === "radio" && !field.checked) continue;
      snapshot.set(name, field.type === "checkbox" ? (field.checked ? "1" : "0") : field.value);
    }
    return snapshot;
  }

  $$("form[data-autosave-url]").forEach((autosaveForm) => {
    const endpoint = autosaveForm.dataset.autosaveUrl;
    const statusEl = autosaveForm.querySelector("[data-autosave-status]") || $("[data-autosave-status]");
    const confirmed = collectAutosaveFields(autosaveForm);
    const token = confirmed.get("editor_token");
    const revisionField = autosaveForm.querySelector("input[name='_draft_revision']");
    let revision = autosaveForm.dataset.autosaveRevision;
    if (autosaveForm.dataset.emptyDraftDate && confirmed.has("date")) confirmed.set("date", "");
    let verified = null;
    let uncertain = new Map();
    let inFlight = null;
    let pendingSubmit = null;
    let timer;
    let version = 0;
    let beaconVersion = -1;
    let dirty = false;
    let disabled = false;
    let manual = false;
    let continueUrl = null;
    let conflict = false;

    function setRevision(next) {
      revision = next;
      if (revisionField) revisionField.value = next;
    }

    autosaveForm.addEventListener("draft-asset-saved", ({ detail }) => {
      // Inline uploads change the row version but no editable fields.
      if (revision === detail.previous_revision) setRevision(detail.updated_at);
    });

    function scheduleAutosave(delay = AUTOSAVE_DELAY) {
      if (disabled || !endpoint) return;
      clearTimeout(timer);
      showStatus(statusEl, "有未保存更改…");
      timer = setTimeout(runAutosave, delay);
    }

    function changes() {
      const fields = collectAutosaveFields(autosaveForm);
      fields.delete("editor_token");
      for (const [name, value] of fields) {
        // A lost reply may have committed even if the user has since undone
        // the edit. Reassert that field until a response confirms its value.
        if (confirmed.get(name) === value && !uncertain.has(name) && !inFlight?.has(name)) {
          fields.delete(name);
        }
      }
      return fields;
    }

    function requestBody(fields, pending, leaving = false) {
      const body = new URLSearchParams(fields);
      body.set("editor_token", token);
      // After a conflict only the fields returned by the server were checked.
      // Force a check before editing another field from the older snapshot.
      const needsCheck = verified && [...fields.keys()].some(name => !verified.has(name));
      body.set("_autosave_revision", needsCheck ? "check" : revision);
      const supersedes = pending.size && [...fields].some(([name, value]) => pending.get(name) !== value);
      if (supersedes || (leaving && needsCheck)) {
        const previous = {};
        for (const name of fields.keys()) {
          previous[name] = (pending.get(name) ?? confirmed.get(name) ?? "").trim();
        }
        body.set("_autosave_previous", JSON.stringify(previous));
      }
      return body;
    }

    function canRetry(fields, values) {
      if (!values) return false;
      for (const [name, value] of fields) {
        const remote = values[name];
        if (remote === undefined || (remote !== confirmed.get(name)?.trim() &&
            remote !== value.trim() && remote !== uncertain.get(name)?.trim())) return false;
      }
      return true;
    }

    function saved(message) {
      dirty = false;
      showStatus(statusEl, message);
      if (continueUrl) window.location.assign(continueUrl);
    }

    async function runAutosave() {
      if (disabled || inFlight || autosaveForm.dataset.submitting === "true" || !endpoint) return;
      clearTimeout(timer);
      const csrf = csrfToken(autosaveForm);
      if (!csrf || !token || !revision) {
        showStatus(statusEl, "无法自动保存，请先复制更改并重新打开草稿", true);
        return;
      }
      const fields = changes();
      const isManual = manual;
      manual = false;
      if (!fields.size) {
        saved("没有未保存更改");
        return;
      }
      const sentVersion = version;
      let acknowledged = false;
      inFlight = fields;
      showStatus(statusEl, isManual ? "正在保存草稿…" : "正在自动保存…");
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), 30000);
      try {
        const response = await fetch(endpoint, {
          method: "POST",
          credentials: "same-origin",
          headers: {
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "X-CSRFToken": csrf,
            "X-Requested-With": "XMLHttpRequest",
          },
          body: requestBody(fields, uncertain),
          signal: controller.signal,
        });
        const payload = await response.json();
        if (disabled) return;
        if (response.status === 409 && payload.updated_at && canRetry(fields, payload.values)) {
          if (revision !== payload.updated_at || !verified) verified = new Set();
          setRevision(payload.updated_at);
          for (const [name, value] of fields) {
            verified.add(name);
            const remote = payload.values[name];
            if (remote === value.trim()) confirmed.set(name, value);
            else if (remote === uncertain.get(name)?.trim()) confirmed.set(name, uncertain.get(name));
          }
          uncertain.clear();
          manual ||= isManual;
          scheduleAutosave(300);
          return;
        }
        if (response.status === 404 || response.status === 409) {
          disabled = true;
          conflict = true;
          clearTimeout(timer);
          const reason = response.status === 404 ? "草稿已失效" : "草稿更改冲突";
          showStatus(statusEl, reason + "，请先复制本页更改，再重新打开草稿核对", true);
          return;
        }
        if (!response.ok || !payload.ok || !payload.updated_at) throw new Error("save failed");
        setRevision(payload.updated_at);
        acknowledged = true;
        if (payload.rebased) verified = new Set(fields.keys());
        for (const [name, value] of fields) confirmed.set(name, value);
        if (beaconVersion <= sentVersion) uncertain.clear();
        dirty = sentVersion !== version;
        if (dirty) {
          scheduleAutosave(manual ? 0 : 600);
        } else {
          const prefix = isManual ? "已快捷保存" : "已自动保存";
          saved((prefix + " " + (payload.saved_at || "")).trim());
        }
      } catch (_) {
        if (disabled) return;
        continueUrl = null;
        if (beaconVersion <= sentVersion) uncertain = fields;
        showStatus(statusEl, "自动保存失败，稍后重试…", true);
        clearTimeout(timer);
        timer = setTimeout(runAutosave, AUTOSAVE_RETRY_DELAY);
      } finally {
        clearTimeout(timeout);
        inFlight = null;
        // Only replay the exact action after this save succeeded. A later
        // automatic retry must never unexpectedly publish the page.
        if (pendingSubmit) {
          const { submitter } = pendingSubmit;
          pendingSubmit = null;
          if (acknowledged) autosaveForm.requestSubmit(submitter || undefined);
          else if (!conflict) showStatus(statusEl, "提交未执行，请在保存成功后重新提交", true);
        }
      }
    }

    function edited(event) {
      pendingSubmit = null;
      if (disabled || event.target?.type === "file") return;
      continueUrl = null;
      version += 1;
      dirty = true;
      scheduleAutosave();
    }

    autosaveForm._triggerManualAutosave = () => {
      if (disabled) return;
      pendingSubmit = null;
      continueUrl = null;
      manual = true;
      dirty = true;
      version += 1;
      runAutosave();
    };

    function flushAutosaveBeacon() {
      if (disabled || !dirty || beaconVersion === version || !endpoint || !revision ||
          autosaveForm.dataset.submitting === "true") return;
      const csrf = csrfToken(autosaveForm);
      if (!csrf || !navigator.sendBeacon) return;
      const fields = changes();
      if (!fields.size) return;
      const body = requestBody(fields, inFlight || uncertain, true);
      body.set("csrfmiddlewaretoken", csrf);
      // Queueing is not an acknowledgement. Reconcile on return, including
      // edits restored from the browser's back/forward cache.
      if (navigator.sendBeacon(endpoint, body)) {
        clearTimeout(timer);
        beaconVersion = version;
        uncertain = fields;
      }
    }

    autosaveForm.addEventListener("input", edited, true);
    autosaveForm.addEventListener("change", edited, true);
    // A large Markdown field can exceed the browser's beacon quota. When
    // navigation is explicit, wait for a real acknowledgement first.
    autosaveForm.querySelector("[data-continue-later]")?.addEventListener("click", (event) => {
      if (!dirty || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      if (conflict && window.confirm("本页更改未保存。已复制需要保留的内容，确定离开吗？")) return;
      event.preventDefault();
      if (disabled) return;
      pendingSubmit = null;
      continueUrl = event.currentTarget.href;
      runAutosave();
    });
    autosaveForm.addEventListener("submit", (event) => {
      if (event.defaultPrevented) return;
      if (conflict) {
        event.preventDefault();
        return;
      }
      if (inFlight) {
        event.preventDefault();
        continueUrl = null;
        pendingSubmit = { submitter: event.submitter };
        showStatus(statusEl, "正在等待自动保存完成后提交…");
        return;
      }
      // A normal publish/media action submits the whole form, including
      // fields a successful partial merge may not have checked.
      if (verified && !window.confirm("草稿在其他地方有更新。继续提交会使用本页全部内容，可能覆盖其他更改。确定继续吗？")) {
        event.preventDefault();
        return;
      }
      disabled = true;
      clearTimeout(timer);
    }, true);
    window.addEventListener("pagehide", () => {
      pendingSubmit = null;
      flushAutosaveBeacon();
    });
    window.addEventListener("pageshow", (event) => {
      if (event.persisted && dirty) scheduleAutosave(0);
    });
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "hidden") flushAutosaveBeacon();
      else if (dirty) scheduleAutosave(0);
    });
  });

  $$("[data-preview-root]").forEach((root) => {
    const field = root.dataset.previewField || "content";
    const textarea = $(`#id_${field}`, root) || $("#id_content", root);
    const preview = $("[data-preview-output]", root) || $("#markdown-preview", root);
    const status = $("[data-preview-status]", root) || $("#preview-status", root);
    const refresh = $("[data-preview-refresh]", root) || $("#preview-refresh", root);
    const endpoint = root.dataset.previewUrl;
    const ownerForm = root.closest("form") || form;
    const editorToken = ownerForm?.querySelector("input[name='editor_token']")?.value || "";
    let controller;
    let version = 0;
    const maxChars = Number(root.dataset.maxChars || 100000);

    async function updatePreview() {
      if (!textarea || !preview || !endpoint) return;
      if (textarea.value.length > maxChars) {
        showStatus(status, `内容超过 ${maxChars} 字符，请缩短后预览`, true);
        return;
      }
      controller?.abort();
      controller = new AbortController();
      const current = ++version;
      showStatus(status, "正在同步…");
      const timeout = setTimeout(() => controller.abort(), 15000);
      const body = new URLSearchParams({ content: textarea.value });
      if (editorToken) body.set("editor_token", editorToken);
      try {
        const response = await fetch(endpoint, {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8", "X-CSRFToken": csrfToken(ownerForm), "X-Requested-With": "XMLHttpRequest" },
          body,
          signal: controller.signal,
        });
        const payload = await response.json();
        if (current !== version) return;
        if (!response.ok || !payload.ok) throw new Error(payload.error || "预览失败");
        preview.innerHTML = payload.html;
        if (window.renderMathInElement) {
          window.renderMathInElement(preview, {
            delimiters: [
              { left: "$$", right: "$$", display: true },
              { left: "\\[", right: "\\]", display: true },
              { left: "\\(", right: "\\)", display: false },
              { left: "$", right: "$", display: false },
            ],
            throwOnError: false,
            ignoredTags: ["script", "noscript", "style", "textarea", "pre", "code"]
          });
        }
        $$("table", preview).forEach((table) => {
          if (table.parentElement.classList.contains("table-scroll")) return;
          const isGallery = table.classList.contains("image-grid-table");
          const wrap = document.createElement("div"); wrap.className = `table-scroll${isGallery ? " image-grid-wrap" : ""}`; table.parentNode.insertBefore(wrap, table); wrap.appendChild(table);
        });
        showStatus(status, "已同步");
      } catch (error) {
        if (error.name === "AbortError") return;
        showStatus(status, error.message || "预览失败", true);
      } finally { clearTimeout(timeout); }
    }
    textarea?.addEventListener("input", debounce(updatePreview, 900));
    refresh?.addEventListener("click", updatePreview);
  });

  const titleInput = $("#id_title");
  const contentInput = $("#id_content");
  async function generate(kind) {
    const output = kind === "tags" ? $("#id_tags") : $("#id_description");
    const status = $(`#${kind}-status`);
    if (!contentInput?.value.trim()) { showStatus(status, "请先填写正文", true); return; }
    showStatus(status, "生成中…");
    try {
      const config = $("[data-preview-root]");
      const endpoint = kind === "tags" ? config?.dataset.tagsUrl : config?.dataset.summaryUrl;
      const response = await fetch(endpoint, { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8", "X-CSRFToken": csrfToken(form) }, body: new URLSearchParams({ title: titleInput?.value || "", content: contentInput.value, count: "3" }) });
      const payload = await response.json();
      if (!response.ok || !payload.ok) throw new Error(payload.error || "生成失败");
      if (kind === "tags") output.value = payload.tags.join(", ");
      else output.value = payload.summary;
      output.dispatchEvent(new Event("input", { bubbles: true }));
      showStatus(status, "已生成，请核对后保存");
    } catch (error) { showStatus(status, error.message || "生成失败", true); }
  }
  $("#generate-tags")?.addEventListener("click", () => generate("tags"));
  $("#generate-summary")?.addEventListener("click", () => generate("summary"));

  if (window.flatpickr) {
    $$("input[data-datetime]").forEach((input) => window.flatpickr(input, { enableTime: true, enableSeconds: true, dateFormat: "Y-m-d H:i:S", allowInput: true, time_24hr: true }));
  }

  // ---------------------------------------------------------------------------
  // In-browser tab fullscreen (viewport focus mode inside current browser tab)
  // ---------------------------------------------------------------------------
  let activeFullscreenScope = null;
  let lastTriggerButton = null;

  function syncAutosaveMirrors() {
    const primary = $("[data-autosave-status]");
    if (!primary) return;
    const text = primary.textContent || "";
    const isError = primary.dataset.error === "true";
    $$("[data-autosave-mirror]").forEach((el) => {
      el.textContent = text;
      el.style.color = isError ? "var(--admin-danger)" : "";
    });
  }

  const primaryAutosave = $("[data-autosave-status]");
  if (primaryAutosave) {
    const autosaveObserver = new MutationObserver(syncAutosaveMirrors);
    autosaveObserver.observe(primaryAutosave, {
      childList: true,
      characterData: true,
      subtree: true,
      attributes: true,
      attributeFilter: ["data-error"],
    });
    syncAutosaveMirrors();
  }

  function updateScopeLayout(scope, mode) {
    if (!scope) return;
    scope.dataset.fsLayout = mode;
    $$("[data-fs-mode]", scope).forEach((btn) => {
      const active = btn.dataset.fsMode === mode;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-pressed", active ? "true" : "false");
    });
  }

  function setToggleState(scope, isFullscreen) {
    $$("[data-tab-fullscreen-toggle]", scope).forEach((btn) => {
      btn.setAttribute("aria-pressed", isFullscreen ? "true" : "false");
      btn.textContent = isFullscreen
        ? (btn.dataset.exitLabel || "退出全屏 (Esc)")
        : (btn.dataset.enterLabel || "标签页全屏");
      btn.classList.toggle("workflow-button-primary", isFullscreen && btn.classList.contains("workflow-button"));
    });
  }

  function exitTabFullscreen(restoreFocus = true) {
    if (!activeFullscreenScope) return;
    const scope = activeFullscreenScope;
    scope.classList.remove("is-tab-fullscreen");
    setToggleState(scope, false);
    activeFullscreenScope = null;
    document.documentElement.classList.remove("has-tab-fullscreen");
    if (restoreFocus && lastTriggerButton && lastTriggerButton.isConnected) {
      lastTriggerButton.focus();
    }
    lastTriggerButton = null;
  }

  function enterTabFullscreen(scope, triggerButton) {
    if (!scope) return;
    if (activeFullscreenScope && activeFullscreenScope !== scope) {
      exitTabFullscreen(false);
    }
    activeFullscreenScope = scope;
    lastTriggerButton = triggerButton || null;
    scope.classList.add("is-tab-fullscreen");
    document.documentElement.classList.add("has-tab-fullscreen");
    setToggleState(scope, true);
    syncAutosaveMirrors();
    window.dispatchEvent(new Event("resize"));
  }

  function toggleTabFullscreen(scope, triggerButton) {
    if (!scope) return;
    if (activeFullscreenScope === scope) {
      exitTabFullscreen(true);
    } else {
      enterTabFullscreen(scope, triggerButton);
    }
  }

  document.addEventListener("click", (event) => {
    const modeBtn = event.target.closest("[data-fs-mode]");
    if (modeBtn) {
      const scope = modeBtn.closest("[data-tab-fullscreen-scope]");
      if (scope) {
        event.preventDefault();
        updateScopeLayout(scope, modeBtn.dataset.fsMode || "split");
        window.dispatchEvent(new Event("resize"));
      }
      return;
    }
    const toggleBtn = event.target.closest("[data-tab-fullscreen-toggle]");
    if (toggleBtn) {
      const scope = toggleBtn.closest("[data-tab-fullscreen-scope], .atomic-markdown-shell");
      if (scope) {
        event.preventDefault();
        toggleTabFullscreen(scope, toggleBtn);
      }
    }
  });

  document.addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey && event.key.toLowerCase() === "s") {
      const autosaveTarget = $("form[data-autosave-url]");
      if (autosaveTarget && typeof autosaveTarget._triggerManualAutosave === "function") {
        event.preventDefault();
        autosaveTarget._triggerManualAutosave();
        return;
      }
      const adminEditForm = $("#post_form, #project_form, #series_form");
      if (adminEditForm) {
        const continueBtn = adminEditForm.querySelector("button[name='_continue'], input[name='_continue'], button[name='_save'], input[name='_save']");
        if (continueBtn) {
          event.preventDefault();
          if (typeof adminEditForm.requestSubmit === "function") {
            adminEditForm.requestSubmit(continueBtn);
          } else {
            continueBtn.click();
          }
          return;
        }
      }
    }
    if (event.key === "Escape" && activeFullscreenScope) {
      // Let gallery caption inputs handle Escape first to cancel caption edit.
      if (event.target && event.target.classList && event.target.classList.contains("cm-atomic-gallery-caption")) {
        return;
      }
      event.preventDefault();
      exitTabFullscreen(true);
      return;
    }
    if (event.altKey && event.shiftKey && event.key.toLowerCase() === "f") {
      const target = document.activeElement;
      const scope =
        activeFullscreenScope ||
        target?.closest?.("[data-tab-fullscreen-scope], .atomic-markdown-shell") ||
        $("[data-tab-fullscreen-scope]");
      if (scope) {
        event.preventDefault();
        const btn = scope.querySelector("[data-tab-fullscreen-toggle]");
        toggleTabFullscreen(scope, btn);
      }
    }
  });

  // For standalone Atomic Editors not inside a preview workspace (e.g., ProjectAdmin's
  // Method / Experiments / Conclusion fields), attach a tab-fullscreen button directly
  // to the editor toolbar once React mounts it.
  function attachStandaloneEditorFullscreen() {
    $$(".atomic-markdown-shell").forEach((shell) => {
      if (shell.closest("[data-tab-fullscreen-scope]")) return;
      const toolbar = shell.querySelector(".atomic-markdown-toolbar");
      if (!toolbar || toolbar.querySelector("[data-tab-fullscreen-toggle]")) return;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "atomic-shell-fs-btn";
      btn.dataset.tabFullscreenToggle = "true";
      btn.dataset.enterLabel = "标签页全屏";
      btn.dataset.exitLabel = "退出全屏 (Esc)";
      btn.setAttribute("aria-pressed", "false");
      btn.title = "在浏览器标签页内全屏编辑（Alt+Shift+F / Esc 退出）";
      btn.textContent = "标签页全屏";
      toolbar.appendChild(btn);
    });
  }

  // Attach a draggable vertical divider between editor and preview columns in split grids.
  function attachSplitResizers() {
    $$("[data-tab-fullscreen-scope]").forEach((scope) => {
      const grid = scope.querySelector(".workflow-editor-grid, .post-md-preview-wrap");
      if (!grid || grid.classList.contains("has-split-resizer")) return;
      const leftPane = grid.querySelector("[data-fs-editor-pane], .post-md-editor-col");
      const rightPane = grid.querySelector("[data-fs-preview-pane], .post-md-preview-pane");
      if (!leftPane || !rightPane) return;

      const resizer = document.createElement("div");
      resizer.className = "tab-fs-resizer";
      resizer.setAttribute("role", "separator");
      resizer.setAttribute("aria-orientation", "vertical");
      resizer.setAttribute("aria-label", "拖动调整左右分屏宽度");
      resizer.title = "左右拖动调整 Markdown 与预览宽度（双击恢复 50:50）";
      grid.insertBefore(resizer, rightPane);
      grid.classList.add("has-split-resizer");

      resizer.addEventListener("dblclick", (event) => {
        event.preventDefault();
        grid.style.removeProperty("--fs-left-fr");
        grid.style.removeProperty("--fs-right-fr");
        window.dispatchEvent(new Event("resize"));
      });

      resizer.addEventListener("pointerdown", (event) => {
        if (event.button !== 0) return;
        event.preventDefault();
        resizer.classList.add("is-dragging");
        try { resizer.setPointerCapture(event.pointerId); } catch (_) {}

        const onMove = (moveEvent) => {
          const rect = grid.getBoundingClientRect();
          if (rect.width <= 120) return;
          const ratio = Math.max(0.22, Math.min(0.78, (moveEvent.clientX - rect.left) / rect.width));
          grid.style.setProperty("--fs-left-fr", `${(ratio * 100).toFixed(2)}fr`);
          grid.style.setProperty("--fs-right-fr", `${((1 - ratio) * 100).toFixed(2)}fr`);
        };

        const finish = () => {
          resizer.classList.remove("is-dragging");
          resizer.removeEventListener("pointermove", onMove);
          resizer.removeEventListener("pointerup", finish);
          resizer.removeEventListener("pointercancel", finish);
          window.dispatchEvent(new Event("resize"));
        };

        resizer.addEventListener("pointermove", onMove);
        resizer.addEventListener("pointerup", finish);
        resizer.addEventListener("pointercancel", finish);
      });
    });
  }

  attachSplitResizers();
  attachStandaloneEditorFullscreen();
  let fsAttachFrame = 0;
  const bodyObserver = new MutationObserver(() => {
    if (fsAttachFrame) return;
    fsAttachFrame = requestAnimationFrame(() => {
      fsAttachFrame = 0;
      attachSplitResizers();
      attachStandaloneEditorFullscreen();
    });
  });
  if (document.body) {
    bodyObserver.observe(document.body, { childList: true, subtree: true });
  }
})();
