import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { AtomicCodeMirrorEditor } from "@atomic-editor/editor";
import { ATOMIC_CODE_LANGUAGES } from "@atomic-editor/editor/code-languages";
import { EditorView } from "@codemirror/view";
import "@atomic-editor/editor/styles.css";
import "./atomic-editor.css";
import { atomicGallery, mergePayloadsWithStandaloneImage } from "./gallery-extension";

const TARGET_NAMES = [
  "content",
  "project_method",
  "project_experiments",
  "project_conclusion",
];
const CODE_LANGUAGES = ATOMIC_CODE_LANGUAGES;
const EDITOR_EXTENSIONS = [atomicGallery()];
const IMAGE_EXTENSION_RE = /\.(gif|jpe?g|png|webp)$/i;
const MAX_IMAGE_BYTES = 10 * 1024 * 1024;
const DEFAULT_HINT_TEXT = "可拖入/粘贴图片；按住已上传图片拖到另一张左/右侧即可并排同一行";
const sharedUrlToPath = new Map();

function readEditorConfig() {
  const script = document.getElementById("atomic-editor-config");
  if (!script) return { sources: {}, urlToPath: {} };
  try {
    const parsed = JSON.parse(script.textContent || "{}");
    return {
      sources: parsed && typeof parsed.sources === "object" ? parsed.sources : {},
      urlToPath: parsed && typeof parsed.urlToPath === "object" ? parsed.urlToPath : {},
    };
  } catch (_) {
    return { sources: {}, urlToPath: {} };
  }
}

function csrfToken() {
  const field = document.querySelector("input[name=csrfmiddlewaretoken]");
  if (field && field.value) return field.value;
  const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
  return match ? decodeURIComponent(match[1]) : "";
}

function isImageFile(file) {
  if (!file) return false;
  const type = String(file.type || "").toLowerCase();
  return type.startsWith("image/") || IMAGE_EXTENSION_RE.test(String(file.name || ""));
}

function filesFromClipboard(clipboardData) {
  if (!clipboardData) return [];
  if (clipboardData.files && clipboardData.files.length) {
    return Array.from(clipboardData.files);
  }
  if (!clipboardData.items) return [];
  return Array.from(clipboardData.items)
    .filter((item) => item && item.kind === "file")
    .map((item) => item.getAsFile())
    .filter(Boolean);
}

function galleryMarkdown(items) {
  const count = items.length;
  const columns = count <= 3 ? count : count === 4 ? 2 : 3;
  const lines = [`<!-- atomic-gallery:start cols=${columns} -->`];
  for (const item of items) {
    const markdown = String(item.preview_markdown || item.markdown || "").trim();
    const match = /^!\[((?:\\.|[^\]\\])*)\]\((.*)\)$/.exec(markdown);
    if (!match) continue;
    const alt = match[1].replace(/-->/g, "→");
    lines.push(`<!-- ![${alt}](${match[2]}) -->`);
  }
  lines.push("<!-- atomic-gallery:end -->");
  return lines.join("\n");
}

function markGalleryTables(root) {
  if (!root) return;
  root.querySelectorAll(".cm-atomic-table").forEach((wrap) => {
    const table = wrap.querySelector("table");
    if (!table) return;
    const cells = Array.from(table.querySelectorAll("th, td"));
    const onlyImages =
      cells.length > 0 &&
      cells.every(
        (cell) => cell.dataset.hasImage === "true" || cell.textContent.trim() === "",
      );
    if (wrap.classList.contains("atomic-gallery") !== onlyImages) {
      wrap.classList.toggle("atomic-gallery", onlyImages);
    }
  });
}

function usePrefersDark() {
  const [dark, setDark] = useState(
    () => document.documentElement.classList.contains("dark"),
  );
  useEffect(() => {
    const root = document.documentElement;
    const sync = () => setDark(root.classList.contains("dark"));
    const observer = new MutationObserver(sync);
    observer.observe(root, { attributes: true, attributeFilter: ["class"] });
    return () => observer.disconnect();
  }, []);
  return dark;
}

function MountedAtomicEditor({
  textareaId,
  uploadUrl,
  postId,
  editorToken,
  ariaLabel,
  initialMarkdown: initialDisplayMarkdown,
  urlToPath,
}) {
  const handleRef = useRef(null);
  const shellRef = useRef(null);
  const fileInputRef = useRef(null);
  const statusTimerRef = useRef(null);
  const draggingRef = useRef(false);
  useMemo(() => {
    for (const [url, path] of Object.entries(urlToPath || {})) {
      if (url && path) sharedUrlToPath.set(url, path);
    }
  }, [urlToPath]);
  const [dragging, setDragging] = useState(false);
  const [status, setStatus] = useState({
    tone: "info",
    text: DEFAULT_HINT_TEXT,
  });
  const prefersDark = usePrefersDark();
  const initialMarkdown = useMemo(
    () =>
      initialDisplayMarkdown != null
        ? initialDisplayMarkdown
        : document.getElementById(textareaId)?.value || "",
    [initialDisplayMarkdown, textareaId],
  );

  useEffect(() => {
    return () => {
      if (statusTimerRef.current) clearTimeout(statusTimerRef.current);
    };
  }, []);

  useEffect(() => {
    // Turn an image-only Atomic table into a borderless Notion-like gallery
    // without changing the underlying Markdown table representation. The
    // table widget can be recreated by CM6, so re-scan on mutations.
    const shell = shellRef.current;
    if (!shell) return undefined;
    let frame = 0;
    const scan = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => markGalleryTables(shell));
    };
    const observer = new MutationObserver(scan);
    observer.observe(shell, {
      childList: true,
      subtree: true,
      characterData: true,
      attributes: true,
      attributeFilter: ["data-has-image"],
    });
    scan();
    return () => {
      observer.disconnect();
      cancelAnimationFrame(frame);
    };
  }, []);

  const setStatusMessage = useCallback((text, tone = "info", clearAfter = 0) => {
    setStatus({ tone, text });
    if (statusTimerRef.current) clearTimeout(statusTimerRef.current);
    statusTimerRef.current = clearAfter
      ? setTimeout(() => {
          setStatus({
            tone: "info",
            text: DEFAULT_HINT_TEXT,
          });
        }, clearAfter)
      : null;
  }, []);

  const getView = useCallback(() => {
    const dom = handleRef.current?.getContentDOM();
    if (!dom) return null;
    // findFromDOM expects a node inside the editor (or its root). The public
    // handle returns the content DOM, so walk up to the .cm-editor root.
    const root = dom.closest(".cm-editor") || dom;
    return EditorView.findFromDOM(root);
  }, []);

  const onMarkdownChange = useCallback(
    (markdown) => {
      const ta = document.getElementById(textareaId);
      if (!ta) return;
      // The editor displays protected preview URLs for draft assets, while
      // the form/autosave payload must keep raw staging-relative paths.
      let raw = markdown;
      const entries = Array.from(sharedUrlToPath.entries()).sort(
        (a, b) => b[0].length - a[0].length,
      );
      for (const [url, path] of entries) {
        if (url && raw.includes(url)) raw = raw.split(url).join(path);
      }
      if (ta.value === raw) return;
      ta.value = raw;
      // Existing workflow.js listens to input for autosave and the server-side
      // preview; dispatch a bubbling event so both keep working.
      ta.dispatchEvent(new Event("input", { bubbles: true }));
    },
    [textareaId],
  );

  const insertMarkdown = useCallback(
    (items, at = null) => {
      const usable = items.filter((item) =>
        String(item.preview_markdown || item.markdown || "").trim(),
      );
      const markdown =
        usable.length > 1
          ? galleryMarkdown(usable)
          : String(usable[0]?.preview_markdown || usable[0]?.markdown || "").trim();
      if (!markdown) return;
      const ta = document.getElementById(textareaId);
      const view = getView();
      if (!view) {
        if (ta) {
          ta.value = `${ta.value}${ta.value && !ta.value.endsWith("\n") ? "\n\n" : ""}${markdown}\n`;
          ta.dispatchEvent(new Event("input", { bubbles: true }));
        }
        return;
      }
      const doc = view.state.doc;
      let from = at == null ? view.state.selection.main.head : Number(at);
      if (!Number.isFinite(from)) from = view.state.selection.main.head;
      from = Math.max(0, Math.min(from, doc.length));
      const before = doc.sliceString(0, from);
      const after = doc.sliceString(from);
      const leading =
        from === 0 ? "" : before.endsWith("\n\n") ? "" : before.endsWith("\n") ? "\n" : "\n\n";
      const trailing =
        from === doc.length
          ? ""
          : after.startsWith("\n\n")
            ? ""
            : after.startsWith("\n")
              ? "\n"
              : "\n\n";
      const insert = `${leading}${markdown}${trailing}`;
      const anchor = from + leading.length + markdown.length;
      view.dispatch({
        changes: { from, insert },
        selection: { anchor },
      });
      view.focus();
    },
    [getView, textareaId],
  );

  const clearExternalDropTargets = useCallback(() => {
    shellRef.current
      ?.querySelectorAll(".is-drop-left, .is-drop-right")
      .forEach((el) => el.classList.remove("is-drop-left", "is-drop-right"));
  }, []);

  const uploadFiles = useCallback(
    async (files, at = null, dropPlacement = null) => {
      const candidates = Array.from(files || []).filter(isImageFile);
      if (!candidates.length) return false;
      if (!uploadUrl) {
        setStatusMessage("当前页面尚未配置图片上传接口。", "error", 8000);
        return true;
      }
      if (candidates.length > 20) {
        setStatusMessage("一次最多拖入 20 张图片，请分批上传。", "error", 8000);
        return true;
      }
      const oversized = candidates.find((file) => file.size > MAX_IMAGE_BYTES);
      if (oversized) {
        setStatusMessage(`图片「${oversized.name || "剪贴板图片"}」超过 10MB 大小限制。`, "error", 8000);
        return true;
      }
      const uploaded = [];
      const applyUploaded = (items) => {
        if (!items.length) return;
        if (dropPlacement?.kind === "gallery" && dropPlacement.galleryTarget?.isConnected) {
          dropPlacement.galleryTarget.dispatchEvent(
            new CustomEvent("atomic-gallery-append", {
              detail: {
                items,
                side: dropPlacement.side || "right",
                cardIndex: dropPlacement.cardIndex,
              },
            }),
          );
          return;
        }
        if (dropPlacement?.kind === "standalone" && dropPlacement.imageWrap?.isConnected) {
          const view = getView();
          if (view && mergePayloadsWithStandaloneImage(view, dropPlacement.imageWrap, items, dropPlacement.side)) {
            return;
          }
        }
        insertMarkdown(items, at);
      };
      try {
        for (let idx = 0; idx < candidates.length; idx += 1) {
          const file = candidates[idx];
          setStatusMessage(
            candidates.length > 1
              ? `正在上传 ${idx + 1}/${candidates.length} 张图片…`
              : "正在上传图片…",
            "pending",
          );
          const form = new FormData();
          form.append("image", file, file.name || "pasted.png");
          if (postId) form.append("post_id", postId);
          if (editorToken) form.append("editor_token", editorToken);
          const response = await fetch(uploadUrl, {
            method: "POST",
            credentials: "same-origin",
            headers: {
              "X-CSRFToken": csrfToken(),
              "X-Requested-With": "XMLHttpRequest",
            },
            body: form,
          });
          let payload = null;
          try {
            payload = await response.json();
          } catch (_) {
            payload = null;
          }
          if (!response.ok || !payload || !payload.ok) {
            throw new Error(
              (payload && payload.error) || `图片上传失败（HTTP ${response.status}）`,
            );
          }
          if (payload.preview_url && payload.path) {
            sharedUrlToPath.set(payload.preview_url, payload.path);
          }
          uploaded.push(payload);
        }
        applyUploaded(uploaded);
        setStatusMessage(
          uploaded.length > 1 || dropPlacement
            ? "已并排插入图片；可随时按住图片左右拖动调整布局"
            : "已插入 1 张图片；按住图片拖到另一张左/右侧可并排同一行",
          "ok",
          6000,
        );
      } catch (error) {
        if (uploaded.length) {
          applyUploaded(uploaded);
        }
        const suffix = uploaded.length ? `（已插入 ${uploaded.length} 张）` : "";
        setStatusMessage(`图片上传失败：${error.message || error}${suffix}`, "error", 10000);
      }
      return true;
    },
    [editorToken, getView, insertMarkdown, postId, setStatusMessage, uploadUrl],
  );

  const dragHasFiles = (event) => {
    const dataTransfer = event.dataTransfer;
    if (!dataTransfer) return false;
    try {
      return Array.from(dataTransfer.types || []).includes("Files");
    } catch (_) {
      return false;
    }
  };

  const onDragEnterCapture = (event) => {
    if (!dragHasFiles(event)) return;
    event.preventDefault();
    draggingRef.current = true;
    setDragging(true);
  };

  const onDragOverCapture = (event) => {
    if (!dragHasFiles(event)) return;
    event.preventDefault();
    event.stopPropagation();
    event.dataTransfer.dropEffect = "copy";
    clearExternalDropTargets();
    const hit = event.target instanceof Element ? event.target : null;
    const hitCard = hit?.closest(".cm-atomic-gallery-card");
    const hitStandalone = !hitCard ? hit?.closest(".cm-atomic-image") : null;
    const targetEl = hitCard || hitStandalone;
    if (targetEl) {
      const rect = targetEl.getBoundingClientRect();
      const side = event.clientX < rect.left + rect.width / 2 ? "left" : "right";
      targetEl.classList.add(side === "left" ? "is-drop-left" : "is-drop-right");
      if (draggingRef.current) {
        draggingRef.current = false;
        setDragging(false);
      }
    } else if (!draggingRef.current) {
      draggingRef.current = true;
      setDragging(true);
    }
  };

  const onDragLeaveCapture = (event) => {
    if (!dragHasFiles(event)) return;
    const next = event.relatedTarget;
    if (next && shellRef.current && shellRef.current.contains(next)) return;
    clearExternalDropTargets();
    draggingRef.current = false;
    setDragging(false);
  };

  const onDropCapture = (event) => {
    const dataTransfer = event.dataTransfer;
    if (!dataTransfer || !dragHasFiles(event)) return;
    const files = Array.from(dataTransfer.files || []);
    clearExternalDropTargets();
    if (!files.some(isImageFile)) return;
    event.preventDefault();
    event.stopPropagation();
    draggingRef.current = false;
    setDragging(false);
    const hit = event.target instanceof Element ? event.target : null;
    const hitCard = hit?.closest(".cm-atomic-gallery-card");
    const galleryTarget = hit?.closest(".cm-atomic-gallery-block");
    const standaloneTarget = !galleryTarget ? hit?.closest(".cm-atomic-image") : null;

    let dropPlacement = null;
    if (galleryTarget) {
      let side = "right";
      let cardIndex;
      if (hitCard) {
        const rect = hitCard.getBoundingClientRect();
        side = event.clientX < rect.left + rect.width / 2 ? "left" : "right";
        cardIndex = Number.parseInt(hitCard.dataset.index || "0", 10);
      }
      dropPlacement = { kind: "gallery", galleryTarget, side, cardIndex };
    } else if (standaloneTarget) {
      const rect = standaloneTarget.getBoundingClientRect();
      const side = event.clientX < rect.left + rect.width / 2 ? "left" : "right";
      dropPlacement = { kind: "standalone", imageWrap: standaloneTarget, side };
    }

    let at = null;
    if (!dropPlacement) {
      try {
        const view = getView();
        if (view) {
          const pos = view.posAtCoords({ x: event.clientX, y: event.clientY });
          if (typeof pos === "number") at = pos;
        }
      } catch (_) {
        at = null;
      }
    }
    uploadFiles(files, at, dropPlacement);
  };

  const onPasteCapture = (event) => {
    const files = filesFromClipboard(event.clipboardData);
    if (!files.some(isImageFile)) return;
    event.preventDefault();
    event.stopPropagation();
    uploadFiles(files, null);
  };

  const onFileInputChange = (event) => {
    const files = Array.from(event.target.files || []);
    uploadFiles(files, null);
    event.target.value = "";
  };

  const focusEditor = () => {
    if (handleRef.current) handleRef.current.focus();
    else {
      const ta = document.getElementById(textareaId);
      if (ta) ta.focus();
    }
  };

  useEffect(() => {
    const ta = document.getElementById(textareaId);
    if (!ta) return undefined;
    const label = document.querySelector(`label[for="${ta.id}"]`);
    if (!label) return undefined;
    const onClick = (event) => {
      event.preventDefault();
      focusEditor();
    };
    label.addEventListener("click", onClick);
    return () => label.removeEventListener("click", onClick);
  }, [textareaId]);

  useEffect(() => {
    // The editor mounts inside an effect; set the accessible name shortly
    // after the CM6 content DOM exists. The visible label remains in place.
    const timer = setTimeout(() => {
      const dom = handleRef.current?.getContentDOM();
      if (dom) dom.setAttribute("aria-label", ariaLabel || "Markdown 编辑器");
    }, 100);
    return () => clearTimeout(timer);
  }, [ariaLabel]);

  return (
    <div
      ref={shellRef}
      className={`atomic-markdown-shell${dragging ? " is-dragover" : ""}`}
      data-atomic-editor-shell
      data-theme={prefersDark ? undefined : "light"}
      onDragEnterCapture={onDragEnterCapture}
      onDragOverCapture={onDragOverCapture}
      onDragLeaveCapture={onDragLeaveCapture}
      onDropCapture={onDropCapture}
      onPasteCapture={onPasteCapture}
    >
      <div className="atomic-markdown-toolbar">
        <div className="atomic-markdown-hint">
          <strong>Markdown</strong>
          <span>拖入 / 粘贴图片，或</span>
          <button
            type="button"
            className="atomic-markdown-insert"
            onClick={() => fileInputRef.current?.click()}
          >
            插入图片
          </button>
          <input
            ref={(element) => {
              // Unfold installs a global change handler on every file input and
              // assumes admin-file-field parent nesting. Opt this custom
              // toolbar picker out using Unfold's own listener flag.
              if (element) element.hasChangeListener = true;
              fileInputRef.current = element;
            }}
            type="file"
            accept="image/png,image/jpeg,image/gif,image/webp"
            multiple
            hidden
            onChange={onFileInputChange}
          />
        </div>
        <span
          className={`atomic-markdown-status is-${status.tone}`}
          role="status"
          aria-live="polite"
        >
          {status.text}
        </span>
      </div>
      <div className="atomic-markdown-host">
        <AtomicCodeMirrorEditor
          documentId={textareaId}
          markdownSource={initialMarkdown}
          onMarkdownChange={onMarkdownChange}
          editorHandleRef={handleRef}
          codeLanguages={CODE_LANGUAGES}
          extensions={EDITOR_EXTENSIONS}
        />
      </div>
    </div>
  );
}

function mountTextarea(textarea, {
  uploadUrl,
  postId = "",
  editorToken = "",
  initialMarkdown = null,
  urlToPath = {},
}) {
  if (!textarea || textarea.dataset.atomicMounted === "1") return;
  if (textarea.disabled || textarea.readOnly) return;
  if (
    textarea.id === "id_content" &&
    document.querySelector('meta[name="atomic-content-mode"]')?.content === "html"
  ) {
    return;
  }
  const label = textarea.id
    ? document.querySelector(`label[for="${textarea.id}"]`)
    : null;
  const ariaLabel = (
    label?.textContent ||
    textarea.getAttribute("aria-label") ||
    "Markdown 编辑器"
  )
    .replace(/\s+/g, " ")
    .trim();
  const host = document.createElement("div");
  host.className = "atomic-markdown-mount";
  host.dataset.atomicHost = textarea.id || textarea.name;
  textarea.parentNode.insertBefore(host, textarea);
  textarea.dataset.atomicMounted = "1";
  textarea.hidden = true;
  textarea.required = false;
  textarea.tabIndex = -1;
  const root = createRoot(host);
  root.render(
    <MountedAtomicEditor
      textareaId={textarea.id}
      uploadUrl={uploadUrl}
      postId={postId}
      editorToken={editorToken}
      ariaLabel={ariaLabel}
      initialMarkdown={initialMarkdown}
      urlToPath={urlToPath}
    />,
  );
}

function initAtomicEditors() {
  const editorConfig = readEditorConfig();
  const displaySources = editorConfig.sources || {};
  const urlToPath = editorConfig.urlToPath || {};
  document.querySelectorAll("form[data-atomic-editor-form]").forEach((form) => {
    const uploadUrl = form.dataset.atomicUploadUrl || "";
    const editorToken = form.querySelector("input[name=editor_token]")?.value || "";
    form.querySelectorAll("textarea").forEach((textarea) => {
      if (TARGET_NAMES.includes(textarea.name)) {
        mountTextarea(textarea, {
          uploadUrl,
          editorToken,
          initialMarkdown: displaySources[textarea.name] ?? null,
          urlToPath,
        });
      }
    });
  });

  const uploadMeta = document.querySelector('meta[name="atomic-upload-url"]');
  const postMeta = document.querySelector('meta[name="atomic-post-id"]');
  const contentMode = document.querySelector('meta[name="atomic-content-mode"]');
  if (uploadMeta && postMeta && postMeta.content && contentMode?.content !== "html") {
    TARGET_NAMES.forEach((name) => {
      const textarea = document.getElementById(`id_${name}`);
      if (textarea) {
        mountTextarea(textarea, {
          uploadUrl: uploadMeta.content,
          postId: postMeta.content,
        });
      }
    });
  }
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", initAtomicEditors, { once: true });
} else {
  initAtomicEditors();
}
