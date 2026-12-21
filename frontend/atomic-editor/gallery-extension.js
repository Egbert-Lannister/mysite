import { StateField } from "@codemirror/state";
import { Decoration, EditorView, WidgetType } from "@codemirror/view";

/**
 * A first-class image gallery block for Atomic Editor.
 *
 * Storage format (hidden comment fences around ordinary Markdown images so
 * existing upload/rewrite/media-copy code keeps working):
 *
 *   <!-- atomic-gallery:start cols=3 -->
 *   <!-- ![caption](inline/.../a.png) -->
 *   <!-- ![caption](inline/.../b.png) {span=2} -->
 *   <!-- atomic-gallery:end -->
 *
 * The editor replaces the whole block with an interactive gallery widget:
 * drag handles reorder images, a corner handle resizes an image's column span,
 * captions are inline-editable, and a select controls 2/3/4 columns.
 */

const START_RE = /^\s*<!--\s*atomic-gallery:start(?:\s+cols=(\d+))?\s*-->\s*$/i;
const END_RE = /^\s*<!--\s*atomic-gallery:end\s*-->\s*$/i;
const ITEM_RE = /^\s*<!--\s*!\[((?:\\.|[^\]\\])*)\]\(([^)\s]+)\)(?:\s*\{span=(\d+)\})?\s*-->\s*$/i;

function clampCols(value) {
  const cols = Number.parseInt(value, 10);
  return Number.isFinite(cols) ? Math.max(2, Math.min(4, cols)) : 3;
}

function clampSpan(value, cols) {
  const span = Number.parseInt(value, 10);
  return Math.max(1, Math.min(cols, Number.isFinite(span) ? span : 1));
}

function unescapeAlt(value) {
  return String(value || "").replace(/\\(.)/g, "$1");
}

function escapeAlt(value) {
  return String(value || "")
    .replace(/\r?\n/g, " ")
    .replace(/-->/g, "→")
    .replace(/\\/g, "\\\\")
    .replace(/\]/g, "\\]")
    .replace(/\[/g, "\\[");
}

function parseItemLine(line) {
  const match = ITEM_RE.exec(line);
  if (!match) return null;
  return {
    alt: unescapeAlt(match[1]),
    dest: match[2],
    span: clampSpan(match[3] || 1, 4),
  };
}

function parseGalleryText(text) {
  const lines = String(text || "").split(/\r?\n/);
  const start = START_RE.exec(lines[0] || "");
  if (!start) return null;
  const cols = clampCols(start[1]);
  const items = [];
  for (let index = 1; index < lines.length; index += 1) {
    const line = lines[index];
    if (END_RE.test(line)) {
      return items.length ? { cols, items } : null;
    }
    const item = parseItemLine(line);
    if (item) items.push({ ...item, span: clampSpan(item.span, cols) });
    else if (line.trim()) return null;
  }
  return null;
}

function findGalleryBlocks(doc) {
  const blocks = [];
  let open = null;
  for (let number = 1; number <= doc.lines; number += 1) {
    const line = doc.line(number);
    const text = line.text;
    if (!open) {
      const start = START_RE.exec(text);
      if (start) {
        open = { from: line.from, cols: clampCols(start[1]), items: [] };
      }
      continue;
    }
    if (END_RE.test(text)) {
      if (open.items.length) {
        blocks.push({
          from: open.from,
          to: line.to,
          cols: open.cols,
          items: open.items,
        });
      }
      open = null;
      continue;
    }
    const item = parseItemLine(text);
    if (item) {
      open.items.push({ ...item, span: clampSpan(item.span, open.cols) });
    } else if (text.trim()) {
      // Not a gallery item line: treat the fences as ordinary source text
      // rather than silently swallowing prose.
      open = null;
    }
  }
  return blocks;
}

function buildGalleryDecorations(state) {
  const ranges = findGalleryBlocks(state.doc).map((block) =>
    Decoration.replace({ widget: new GalleryWidget(block), block: true }).range(
      block.from,
      block.to,
    ),
  );
  return Decoration.set(ranges, true);
}

function serializeGallery(items, cols) {
  const safeCols = clampCols(cols);
  const lines = [`<!-- atomic-gallery:start cols=${safeCols} -->`];
  for (const item of items) {
    const span = clampSpan(item.span, safeCols);
    const suffix = span > 1 ? ` {span=${span}}` : "";
    lines.push(`<!-- ![${escapeAlt(item.alt)}](${item.dest})${suffix} -->`);
  }
  lines.push("<!-- atomic-gallery:end -->");
  return lines.join("\n");
}

/**
 * Locate the gallery block currently owning a widget DOM node. Positions can
 * shift when other widgets or text change, so resolve from the live doc rather
 * than trusting the position captured at render time.
 */
function currentGallery(view, wrap) {
  let pos = 0;
  try {
    pos = view.posAtDOM(wrap);
  } catch (_) {
    pos = 0;
  }
  const doc = view.state.doc;
  const anchor = doc.lineAt(Math.max(0, Math.min(pos, doc.length)));
  let startLine = null;
  for (let delta = 0; delta <= 2 && !startLine; delta += 1) {
    for (const number of [anchor.number - delta, anchor.number + delta]) {
      if (number < 1 || number > doc.lines) continue;
      const candidate = doc.line(number);
      if (START_RE.test(candidate.text)) {
        startLine = candidate;
        break;
      }
    }
  }
  if (!startLine) return null;
  const startMatch = START_RE.exec(startLine.text);
  const cols = clampCols(startMatch ? startMatch[1] : 3);
  const items = [];
  let endLine = null;
  for (let number = startLine.number + 1; number <= doc.lines; number += 1) {
    const line = doc.line(number);
    if (END_RE.test(line.text)) {
      endLine = line;
      break;
    }
    const item = parseItemLine(line.text);
    if (item) items.push({ ...item, span: clampSpan(item.span, cols) });
  }
  if (!endLine) return null;
  return { from: startLine.from, to: endLine.to, cols, items };
}

function commitGallery(view, wrap, mutate) {
  const current = currentGallery(view, wrap);
  if (!current) return false;
  const next = mutate({
    cols: current.cols,
    items: current.items.map((item) => ({ ...item })),
  });
  if (!next) return false;
  if (!next.items.length) {
    view.dispatch({
      changes: { from: current.from, to: current.to, insert: "" },
      selection: { anchor: current.from },
    });
    return true;
  }
  const cols = clampCols(next.cols);
  const text = serializeGallery(next.items, cols);
  view.dispatch({
    changes: { from: current.from, to: current.to, insert: text },
    selection: { anchor: current.from + text.length },
  });
  return true;
}

function uploadItemFromPayload(item) {
  const markdown = String(item.preview_markdown || item.markdown || "").trim();
  const match = /^!\[((?:\\.|[^\]\\])*)\]\((.*)\)$/.exec(markdown);
  if (!match) return null;
  return { alt: unescapeAlt(match[1]), dest: match[2], span: 1 };
}

class GalleryWidget extends WidgetType {
  constructor(block) {
    super();
    this.block = block;
    this.signature = JSON.stringify({ cols: block.cols, items: block.items });
  }

  eq(other) {
    return other instanceof GalleryWidget && other.signature === this.signature;
  }

  ignoreEvent() {
    return true;
  }

  toDOM(view) {
    const { cols: initialCols, items: initialItems } = this.block;
    const cols = clampCols(initialCols);
    const wrap = document.createElement("div");
    wrap.className = "cm-atomic-gallery-block";
    wrap.dataset.cols = String(cols);

    const toolbar = document.createElement("div");
    toolbar.className = "cm-atomic-gallery-toolbar";
    const label = document.createElement("span");
    label.className = "cm-atomic-gallery-label";
    label.textContent = "图库";
    const hint = document.createElement("span");
    hint.className = "cm-atomic-gallery-hint";
    hint.textContent = "拖动左上角排序 · 右下角调整宽度 · 可拖入图片追加";
    const colsSelect = document.createElement("select");
    colsSelect.className = "cm-atomic-gallery-cols";
    colsSelect.setAttribute("aria-label", "每行列数");
    [2, 3, 4].forEach((value) => {
      const option = document.createElement("option");
      option.value = String(value);
      option.textContent = `${value} 列`;
      option.selected = value === cols;
      colsSelect.appendChild(option);
    });
    toolbar.append(label, hint, colsSelect);

    const grid = document.createElement("div");
    grid.className = "cm-atomic-gallery-grid";
    grid.style.setProperty("--atomic-gallery-cols", String(cols));

    initialItems.forEach((item, index) => {
      const span = clampSpan(item.span, cols);
      const card = document.createElement("div");
      card.className = `cm-atomic-gallery-card${span > 1 ? ` span-${span}` : ""}`;
      card.style.gridColumn = `span ${span}`;
      card.dataset.index = String(index);

      const media = document.createElement("div");
      media.className = "cm-atomic-gallery-media";
      const img = document.createElement("img");
      img.className = "cm-atomic-gallery-image";
      img.src = item.dest;
      img.alt = item.alt;
      img.loading = "lazy";
      img.draggable = false;
      media.appendChild(img);

      const drag = document.createElement("span");
      drag.className = "cm-atomic-gallery-drag";
      drag.draggable = false;
      drag.title = "拖动排序";
      drag.setAttribute("aria-hidden", "true");
      drag.textContent = "⋮⋮";

      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "cm-atomic-gallery-remove";
      remove.title = "移除图片";
      remove.setAttribute("aria-label", "移除图片");
      remove.textContent = "×";
      remove.addEventListener("click", (event) => {
        event.preventDefault();
        event.stopPropagation();
        commitGallery(view, wrap, (current) => ({
          ...current,
          items: current.items.filter((_, itemIndex) => itemIndex !== index),
        }));
      });

      const caption = document.createElement("input");
      caption.type = "text";
      caption.className = "cm-atomic-gallery-caption";
      caption.value = item.alt;
      caption.placeholder = "添加说明…";
      caption.setAttribute("aria-label", "图片说明");
      caption.maxLength = 240;
      caption.addEventListener("input", (event) => event.stopPropagation());
      caption.addEventListener("keydown", (event) => {
        if (event.key === "Enter") {
          event.preventDefault();
          caption.blur();
        } else if (event.key === "Escape") {
          caption.value = item.alt;
          caption.blur();
        }
        event.stopPropagation();
      });
      caption.addEventListener("change", () => {
        const nextAlt = caption.value.trim();
        commitGallery(view, wrap, (current) => {
          const nextItems = current.items.map((entry, itemIndex) =>
            itemIndex === index ? { ...entry, alt: nextAlt } : entry,
          );
          return { ...current, items: nextItems };
        });
      });

      const resize = document.createElement("span");
      resize.className = "cm-atomic-gallery-resize";
      resize.title = "拖动调整宽度";
      resize.setAttribute("aria-hidden", "true");
      resize.addEventListener("pointerdown", (event) => {
        if (event.button !== 0) return;
        event.preventDefault();
        event.stopPropagation();
        const startX = event.clientX;
        const startSpan = span;
        let previewSpan = startSpan;
        const step = Math.max(1, grid.getBoundingClientRect().width / cols);
        card.classList.add("is-resizing");
        try {
          resize.setPointerCapture(event.pointerId);
        } catch (_) {
          /* pointer capture is progressive enhancement */
        }
        const onMove = (moveEvent) => {
          moveEvent.preventDefault();
          const delta = moveEvent.clientX - startX;
          const nextSpan = Math.max(
            1,
            Math.min(cols, startSpan + Math.round(delta / step)),
          );
          if (nextSpan !== previewSpan) {
            previewSpan = nextSpan;
            card.style.gridColumn = `span ${nextSpan}`;
          }
        };
        const finish = () => {
          resize.removeEventListener("pointermove", onMove);
          resize.removeEventListener("pointerup", finish);
          resize.removeEventListener("pointercancel", finish);
          card.classList.remove("is-resizing");
          if (previewSpan !== startSpan) {
            commitGallery(view, wrap, (current) => {
              const nextItems = current.items.map((entry, itemIndex) =>
                itemIndex === index
                  ? { ...entry, span: clampSpan(previewSpan, current.cols) }
                  : entry,
              );
              return { ...current, items: nextItems };
            });
          }
        };
        resize.addEventListener("pointermove", onMove);
        resize.addEventListener("pointerup", finish);
        resize.addEventListener("pointercancel", finish);
      });

      // Pointer-based dragging is more reliable than HTML5 drag-and-drop
      // inside a CodeMirror widget and also works for touch/pen input.
      drag.addEventListener("pointerdown", (event) => {
        if (event.button !== 0) return;
        event.preventDefault();
        event.stopPropagation();
        const startIndex = index;
        let targetIndex = index;
        card.classList.add("is-dragging");
        try {
          drag.setPointerCapture(event.pointerId);
        } catch (_) {
          /* pointer capture is progressive enhancement */
        }
        const clearTarget = () => {
          wrap.querySelectorAll(".is-drop-target").forEach((element) =>
            element.classList.remove("is-drop-target"),
          );
        };
        const onMove = (moveEvent) => {
          moveEvent.preventDefault();
          const hit = document.elementFromPoint(moveEvent.clientX, moveEvent.clientY);
          const hitCard = hit?.closest?.(".cm-atomic-gallery-card");
          if (!hitCard || !grid.contains(hitCard)) {
            targetIndex = startIndex;
            clearTarget();
            return;
          }
          const nextIndex = Array.from(grid.children).indexOf(hitCard);
          if (nextIndex < 0) return;
          targetIndex = nextIndex;
          clearTarget();
          if (nextIndex !== startIndex) hitCard.classList.add("is-drop-target");
        };
        const finish = () => {
          drag.removeEventListener("pointermove", onMove);
          drag.removeEventListener("pointerup", finish);
          drag.removeEventListener("pointercancel", finish);
          card.classList.remove("is-dragging");
          clearTarget();
          if (targetIndex === startIndex) return;
          commitGallery(view, wrap, (current) => {
            if (startIndex < 0 || startIndex >= current.items.length) return current;
            if (targetIndex < 0 || targetIndex >= current.items.length) return current;
            const nextItems = current.items.slice();
            const [moved] = nextItems.splice(startIndex, 1);
            nextItems.splice(targetIndex, 0, moved);
            return { ...current, items: nextItems };
          });
        };
        drag.addEventListener("pointermove", onMove);
        drag.addEventListener("pointerup", finish);
        drag.addEventListener("pointercancel", finish);
      });

      card.append(media, drag, remove, caption, resize);
      grid.appendChild(card);
    });

    colsSelect.addEventListener("change", () => {
      const nextCols = clampCols(colsSelect.value);
      commitGallery(view, wrap, (current) => ({
        cols: nextCols,
        items: current.items.map((item) => ({
          ...item,
          span: clampSpan(item.span, nextCols),
        })),
      }));
    });

    wrap.addEventListener("atomic-gallery-append", (event) => {
      const payloads = event.detail?.items || [];
      const additions = payloads
        .map(uploadItemFromPayload)
        .filter(Boolean);
      if (!additions.length) return;
      commitGallery(view, wrap, (current) => ({
        ...current,
        items: [...current.items, ...additions],
      }));
    });

    wrap.append(toolbar, grid);
    return wrap;
  }
}

export function atomicGallery() {
  return StateField.define({
    create: buildGalleryDecorations,
    update(value, transaction) {
      if (transaction.docChanged) return buildGalleryDecorations(transaction.state);
      return value.map(transaction.changes);
    },
    provide: (field) => EditorView.decorations.from(field),
  });
}
