import { StateField } from "@codemirror/state";
import { Decoration, EditorView, ViewPlugin, WidgetType } from "@codemirror/view";

/**
 * First-class image gallery & drag-to-row layout extension for Atomic Editor.
 *
 * Storage format (hidden comment fences around ordinary Markdown images so
 * existing upload/rewrite/media-copy code keeps working):
 *
 *   <!-- atomic-gallery:start cols=3 -->
 *   <!-- ![caption](inline/.../a.png) -->
 *   <!-- ![caption](inline/.../b.png) {span=2} -->
 *   <!-- atomic-gallery:end -->
 *
 * Capabilities:
 * - Drag any standalone uploaded image onto the left/right side of another
 *   standalone image to merge them into one side-by-side row (cols=2).
 * - Drag any standalone image into an existing gallery row (auto-expands cols
 *   up to 4 so images sit on the same row).
 * - Reorder cards left/right inside a gallery, move cards across galleries, or
 *   drag a card above/below a gallery to split it back into a standalone image.
 * - Drop OS image files directly onto the left/right half of a standalone image
 *   to upload and place them side-by-side on the same row.
 */

const START_RE = /^\s*<!--\s*atomic-gallery:start(?:\s+cols=(\d+))?\s*-->\s*$/i;
const END_RE = /^\s*<!--\s*atomic-gallery:end\s*-->\s*$/i;
const ITEM_RE = /^\s*<!--\s*!\[((?:\\.|[^\]\\])*)\]\(([^)\s]+)\)(?:\s*\{span=(\d+)\})?\s*-->\s*$/i;
const STANDALONE_IMAGE_RE = /^\s*!\[((?:\\.|[^\]\\])*)\]\(([^\s)"']+)(?:\s+["'][^)]*["'])?\)\s*$/;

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

function serializeStandaloneImage(item) {
  return `![${escapeAlt(item.alt)}](${item.dest})`;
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

function parseStandaloneLine(lineText) {
  const match = STANDALONE_IMAGE_RE.exec(lineText);
  if (!match) return null;
  return {
    alt: unescapeAlt(match[1]),
    dest: match[2],
    span: 1,
  };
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

export function serializeGallery(items, cols) {
  if (!items || !items.length) return "";
  if (items.length === 1) {
    return serializeStandaloneImage(items[0]);
  }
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
 * Resolve the standalone `![alt](url)` line owning a `.cm-atomic-image` widget DOM element.
 */
export function resolveStandaloneImage(view, imageWrap) {
  if (!view || !imageWrap) return null;
  let pos = -1;
  try {
    pos = view.posAtDOM(imageWrap);
  } catch (_) {
    return null;
  }
  if (pos < 0) return null;
  const doc = view.state.doc;
  const imgEl = imageWrap.querySelector("img");
  const domSrc = imgEl?.getAttribute("src") || "";
  const probe = doc.lineAt(Math.max(0, Math.min(pos > 0 ? pos - 1 : 0, doc.length)));
  const candidates = [probe.number, probe.number + 1, probe.number - 1];
  let fallback = null;

  for (const lineNo of candidates) {
    if (lineNo < 1 || lineNo > doc.lines) continue;
    const line = doc.line(lineNo);
    const parsed = parseStandaloneLine(line.text);
    if (!parsed) continue;
    const entry = {
      from: line.from,
      to: line.to,
      lineNumber: line.number,
      item: parsed,
    };
    if (domSrc && parsed.dest === domSrc) return entry;
    if (!fallback) fallback = entry;
  }
  return fallback;
}

/**
 * Compute a clean removal range for a block (`from..to`) including one adjacent
 * blank separator line so removing an image doesn't leave double blank gaps,
 * clamped so it never overlaps `protectFrom..protectTo`.
 */
function cleanRemovalRange(doc, from, to, protectFrom, protectTo) {
  let delFrom = from;
  let delTo = to;
  const startLine = doc.lineAt(from);
  const endLine = doc.lineAt(to);

  if (endLine.to < doc.length) {
    delTo = endLine.to + 1;
    if (endLine.number + 1 <= doc.lines) {
      const nextLine = doc.line(endLine.number + 1);
      if (nextLine.text.trim() === "" && nextLine.to < doc.length) {
        delTo = nextLine.to + 1;
      }
    }
  } else if (startLine.from > 0) {
    delFrom = startLine.from - 1;
    if (startLine.number - 1 >= 1) {
      const prevLine = doc.line(startLine.number - 1);
      if (prevLine.text.trim() === "" && prevLine.from > 0) {
        delFrom = prevLine.from - 1;
      }
    }
  }

  if (typeof protectFrom === "number" && typeof protectTo === "number") {
    if (to <= protectFrom) {
      delTo = Math.min(delTo, protectFrom);
    } else if (from >= protectTo) {
      delFrom = Math.max(delFrom, protectTo);
    }
  }
  return { from: delFrom, to: delTo };
}

function dispatchOrderedChanges(view, rawChanges, selectionAnchor = null) {
  const valid = rawChanges
    .filter((ch) => ch && ch.from <= ch.to)
    .sort((a, b) => (a.from - b.from) || (a.to - b.to));
  if (!valid.length) return false;
  for (let i = 1; i < valid.length; i += 1) {
    if (valid[i].from < valid[i - 1].to) return false;
  }
  const spec = { changes: valid };
  if (typeof selectionAnchor === "number") {
    spec.selection = { anchor: Math.max(0, selectionAnchor) };
  }
  view.dispatch(spec);
  view.focus();
  return true;
}

/**
 * Locate the gallery block currently owning a widget DOM node.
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
    const del = cleanRemovalRange(view.state.doc, current.from, current.to);
    view.dispatch({
      changes: { from: del.from, to: del.to, insert: "" },
      selection: { anchor: del.from },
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

export function uploadItemFromPayload(item) {
  const markdown = String(item.preview_markdown || item.markdown || "").trim();
  const match = /^!\[((?:\\.|[^\]\\])*)\]\((.*)\)$/.exec(markdown);
  if (!match) return null;
  return { alt: unescapeAlt(match[1]), dest: match[2], span: 1 };
}

/**
 * Merge newly uploaded payloads with an existing standalone `.cm-atomic-image`
 * on its left or right side into a single side-by-side gallery row.
 */
export function mergePayloadsWithStandaloneImage(view, imageWrap, payloads, side = "right") {
  const target = resolveStandaloneImage(view, imageWrap);
  const additions = (payloads || []).map(uploadItemFromPayload).filter(Boolean);
  if (!target || !additions.length) return false;
  const combined =
    side === "left"
      ? [...additions, { ...target.item, span: 1 }]
      : [{ ...target.item, span: 1 }, ...additions];
  const cols = clampCols(Math.min(4, Math.max(2, combined.length)));
  const text = serializeGallery(combined, cols);
  view.dispatch({
    changes: { from: target.from, to: target.to, insert: text },
    selection: { anchor: target.from + text.length },
  });
  view.focus();
  return true;
}

// ---------------------------------------------------------------------------
// Unified pointer drag-and-drop across standalone images & gallery cards
// ---------------------------------------------------------------------------
function createDragGhost(imgSrc, labelText) {
  const ghost = document.createElement("div");
  ghost.className = "cm-atomic-drag-ghost";
  if (imgSrc) {
    const thumb = document.createElement("img");
    thumb.src = imgSrc;
    thumb.alt = "";
    ghost.appendChild(thumb);
  }
  const text = document.createElement("span");
  text.textContent = labelText || "拖动到另一张图片左/右侧并排";
  ghost.appendChild(text);
  document.body.appendChild(ghost);
  return ghost;
}

function clearDropHighlights(root) {
  if (!root) return;
  root
    .querySelectorAll(
      ".is-drop-left, .is-drop-right, .is-drop-target, .is-split-above, .is-split-below",
    )
    .forEach((el) => {
      el.classList.remove(
        "is-drop-left",
        "is-drop-right",
        "is-drop-target",
        "is-split-above",
        "is-split-below",
      );
    });
}

/**
 * Inspect what drop target lies under `(clientX, clientY)` inside `view.dom`.
 */
function detectImageDropTarget(view, sourceDesc, clientX, clientY) {
  const hit = document.elementFromPoint(clientX, clientY);
  if (!hit || !view.dom.contains(hit)) return null;

  const hitCard = hit.closest(".cm-atomic-gallery-card");
  if (hitCard) {
    const galleryWrap = hitCard.closest(".cm-atomic-gallery-block");
    if (!galleryWrap) return null;
    const cardIndex = Number.parseInt(hitCard.dataset.index || "0", 10);
    const rect = hitCard.getBoundingClientRect();
    const side = clientX < rect.left + rect.width / 2 ? "left" : "right";
    if (
      sourceDesc.kind === "gallery-card" &&
      sourceDesc.galleryWrap === galleryWrap &&
      sourceDesc.cardIndex === cardIndex
    ) {
      return null;
    }
    return {
      kind: "gallery-card",
      element: hitCard,
      galleryWrap,
      cardIndex,
      side,
    };
  }

  const hitGallery = hit.closest(".cm-atomic-gallery-block");
  if (hitGallery) {
    if (sourceDesc.kind === "gallery-card" && sourceDesc.galleryWrap === hitGallery) {
      return null;
    }
    const rect = hitGallery.getBoundingClientRect();
    const side = clientX < rect.left + rect.width / 2 ? "left" : "right";
    return {
      kind: "gallery-edge",
      element: hitGallery,
      galleryWrap: hitGallery,
      side,
    };
  }

  const hitStandalone = hit.closest(".cm-atomic-image");
  if (hitStandalone) {
    if (sourceDesc.kind === "standalone" && sourceDesc.imageWrap === hitStandalone) {
      return null;
    }
    const rect = hitStandalone.getBoundingClientRect();
    const side = clientX < rect.left + rect.width / 2 ? "left" : "right";
    return {
      kind: "standalone",
      element: hitStandalone,
      imageWrap: hitStandalone,
      side,
    };
  }

  // Dragging a card above or below its own gallery splits it back into a single row
  if (sourceDesc.kind === "gallery-card" && sourceDesc.galleryWrap) {
    const gRect = sourceDesc.galleryWrap.getBoundingClientRect();
    if (clientY < gRect.top - 18) {
      return {
        kind: "split-gallery",
        element: sourceDesc.galleryWrap,
        galleryWrap: sourceDesc.galleryWrap,
        where: "above",
      };
    }
    if (clientY > gRect.bottom + 18) {
      return {
        kind: "split-gallery",
        element: sourceDesc.galleryWrap,
        galleryWrap: sourceDesc.galleryWrap,
        where: "below",
      };
    }
  }

  return null;
}

function applyDropHighlight(view, target, ghost) {
  clearDropHighlights(view.dom);
  const label = ghost?.querySelector("span");
  if (!target) {
    if (label) label.textContent = "拖到另一张图片左/右侧即可并排同一行";
    return;
  }
  if (target.kind === "standalone" || target.kind === "gallery-card" || target.kind === "gallery-edge") {
    target.element.classList.add(target.side === "left" ? "is-drop-left" : "is-drop-right");
    if (label) {
      label.textContent = target.side === "left" ? "← 松开并排到左侧" : "松开并排到右侧 →";
    }
  } else if (target.kind === "split-gallery") {
    target.element.classList.add(target.where === "above" ? "is-split-above" : "is-split-below");
    if (label) {
      label.textContent = target.where === "above" ? "↑ 松开拆分为上方独立图片" : "↓ 松开拆分为下方独立图片";
    }
  }
}

function executeImageDrop(view, sourceDesc, target) {
  if (!target) return false;
  const doc = view.state.doc;

  // Resolve source
  let sourceItem = null;
  let sourceRange = null;
  let sourceGallery = null;
  if (sourceDesc.kind === "standalone") {
    const resolved = resolveStandaloneImage(view, sourceDesc.imageWrap);
    if (!resolved) return false;
    sourceItem = { ...resolved.item, span: 1 };
    sourceRange = { from: resolved.from, to: resolved.to };
  } else if (sourceDesc.kind === "gallery-card") {
    sourceGallery = currentGallery(view, sourceDesc.galleryWrap);
    if (!sourceGallery) return false;
    if (sourceDesc.cardIndex < 0 || sourceDesc.cardIndex >= sourceGallery.items.length) {
      return false;
    }
    sourceItem = { ...sourceGallery.items[sourceDesc.cardIndex], span: 1 };
    sourceRange = { from: sourceGallery.from, to: sourceGallery.to };
  }
  if (!sourceItem || !sourceRange) return false;

  // Case A: Reorder within the exact same gallery
  if (
    sourceDesc.kind === "gallery-card" &&
    target.kind === "gallery-card" &&
    sourceDesc.galleryWrap === target.galleryWrap
  ) {
    return commitGallery(view, sourceDesc.galleryWrap, (current) => {
      const fromIdx = sourceDesc.cardIndex;
      if (fromIdx < 0 || fromIdx >= current.items.length) return current;
      const nextItems = current.items.slice();
      const [moved] = nextItems.splice(fromIdx, 1);
      let insertAt = target.side === "left" ? target.cardIndex : target.cardIndex + 1;
      if (fromIdx < insertAt) insertAt -= 1;
      insertAt = Math.max(0, Math.min(nextItems.length, insertAt));
      nextItems.splice(insertAt, 0, moved);
      return { ...current, items: nextItems };
    });
  }

  // Case B: Split a gallery card above/below its own gallery into a standalone image
  if (sourceDesc.kind === "gallery-card" && target.kind === "split-gallery" && sourceGallery) {
    const remaining = sourceGallery.items.filter((_, idx) => idx !== sourceDesc.cardIndex);
    const nextCols = clampCols(Math.min(sourceGallery.cols, Math.max(2, remaining.length)));
    const galleryText = serializeGallery(remaining, nextCols);
    const standaloneText = serializeStandaloneImage(sourceItem);
    const replacement =
      !galleryText
        ? standaloneText
        : target.where === "above"
          ? `${standaloneText}\n\n${galleryText}`
          : `${galleryText}\n\n${standaloneText}`;
    return dispatchOrderedChanges(
      view,
      [{ from: sourceGallery.from, to: sourceGallery.to, insert: replacement }],
      sourceGallery.from + replacement.length,
    );
  }

  // Build source mutation (either delete standalone line, or remove card from sourceGallery)
  function buildSourceChange(protectFrom, protectTo) {
    if (sourceDesc.kind === "standalone") {
      const del = cleanRemovalRange(doc, sourceRange.from, sourceRange.to, protectFrom, protectTo);
      return { from: del.from, to: del.to, insert: "" };
    }
    const remaining = sourceGallery.items.filter((_, idx) => idx !== sourceDesc.cardIndex);
    if (!remaining.length) {
      const del = cleanRemovalRange(doc, sourceGallery.from, sourceGallery.to, protectFrom, protectTo);
      return { from: del.from, to: del.to, insert: "" };
    }
    const nextCols = clampCols(Math.min(sourceGallery.cols, Math.max(2, remaining.length)));
    return {
      from: sourceGallery.from,
      to: sourceGallery.to,
      insert: serializeGallery(remaining, nextCols),
    };
  }

  // Case C: Drop onto another standalone image -> create a 2-column side-by-side row!
  if (target.kind === "standalone") {
    const resolvedTarget = resolveStandaloneImage(view, target.imageWrap);
    if (!resolvedTarget) return false;
    if (
      sourceDesc.kind === "standalone" &&
      resolvedTarget.from === sourceRange.from
    ) {
      return false;
    }
    const pair =
      target.side === "left"
        ? [sourceItem, { ...resolvedTarget.item, span: 1 }]
        : [{ ...resolvedTarget.item, span: 1 }, sourceItem];
    const mergedText = serializeGallery(pair, 2);
    const srcChange = buildSourceChange(resolvedTarget.from, resolvedTarget.to);
    const dstChange = { from: resolvedTarget.from, to: resolvedTarget.to, insert: mergedText };
    return dispatchOrderedChanges(view, [srcChange, dstChange]);
  }

  // Case D: Drop onto a card or edge of another gallery -> insert into that gallery row!
  if (target.kind === "gallery-card" || target.kind === "gallery-edge") {
    const dstGallery = currentGallery(view, target.galleryWrap);
    if (!dstGallery) return false;
    if (sourceGallery && dstGallery.from === sourceGallery.from) return false;
    const nextItems = dstGallery.items.map((it) => ({ ...it }));
    const insertAt =
      target.kind === "gallery-edge"
        ? (target.side === "left" ? 0 : nextItems.length)
        : (target.side === "left" ? target.cardIndex : target.cardIndex + 1);
    nextItems.splice(Math.max(0, Math.min(nextItems.length, insertAt)), 0, sourceItem);
    // Auto-expand columns up to 4 when adding to a single-row gallery so items stay on one row
    const nextCols =
      nextItems.length <= 4 && dstGallery.items.length === dstGallery.cols
        ? clampCols(nextItems.length)
        : clampCols(Math.max(dstGallery.cols, Math.min(4, nextItems.length)));
    const galleryText = serializeGallery(nextItems, nextCols);
    const srcChange = buildSourceChange(dstGallery.from, dstGallery.to);
    const dstChange = { from: dstGallery.from, to: dstGallery.to, insert: galleryText };
    return dispatchOrderedChanges(view, [srcChange, dstChange]);
  }

  return false;
}

function startUnifiedImageDrag(view, startEvent, sourceDesc, activeElement, imgSrc, onClickFallback) {
  if (startEvent.button !== 0) return;
  startEvent.preventDefault();
  startEvent.stopPropagation();

  const startX = startEvent.clientX;
  const startY = startEvent.clientY;
  let dragging = false;
  let ghost = null;
  let currentTarget = null;

  const positionGhost = (x, y) => {
    if (!ghost) return;
    ghost.style.transform = `translate3d(${Math.round(x + 14)}px, ${Math.round(y + 14)}px, 0)`;
  };

  const onMove = (moveEvent) => {
    const dx = moveEvent.clientX - startX;
    const dy = moveEvent.clientY - startY;
    if (!dragging) {
      if (Math.hypot(dx, dy) < 6) return;
      dragging = true;
      activeElement.classList.add("is-dragging");
      view.dom.classList.add("is-image-layout-dragging");
      ghost = createDragGhost(imgSrc);
    }
    moveEvent.preventDefault();
    positionGhost(moveEvent.clientX, moveEvent.clientY);
    currentTarget = detectImageDropTarget(view, sourceDesc, moveEvent.clientX, moveEvent.clientY);
    applyDropHighlight(view, currentTarget, ghost);
  };

  const finish = (endEvent) => {
    window.removeEventListener("pointermove", onMove, true);
    window.removeEventListener("pointerup", finish, true);
    window.removeEventListener("pointercancel", finish, true);
    activeElement.classList.remove("is-dragging");
    view.dom.classList.remove("is-image-layout-dragging");
    clearDropHighlights(view.dom);
    if (ghost) {
      ghost.remove();
      ghost = null;
    }
    if (!dragging) {
      if (typeof onClickFallback === "function") onClickFallback(endEvent);
      return;
    }
    if (currentTarget) {
      executeImageDrop(view, sourceDesc, currentTarget);
    }
  };

  window.addEventListener("pointermove", onMove, true);
  window.addEventListener("pointerup", finish, true);
  window.addEventListener("pointercancel", finish, true);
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
    label.textContent = "并排图库";
    const hint = document.createElement("span");
    hint.className = "cm-atomic-gallery-hint";
    hint.textContent = "左右拖动图片排序 · 拖到上/下方拆回单行 · 右下角拉宽 · 可继续拖入图片";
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
      drag.title = "左右拖动调整顺序，或拖到上方/下方拆分为独立单排图片";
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
      resize.title = "拖动调整所占列宽";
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
        } catch (_) {}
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

      // Allow dragging a gallery card either from the `⋮⋮` handle OR directly by pressing the image
      const beginCardDrag = (event) => {
        startUnifiedImageDrag(
          view,
          event,
          { kind: "gallery-card", galleryWrap: wrap, cardIndex: index },
          card,
          item.dest,
        );
      };
      drag.addEventListener("pointerdown", beginCardDrag);
      media.addEventListener("pointerdown", beginCardDrag);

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
      const side = event.detail?.side || "right";
      const cardIndex = event.detail?.cardIndex;
      const additions = payloads.map(uploadItemFromPayload).filter(Boolean);
      if (!additions.length) return;
      commitGallery(view, wrap, (current) => {
        const nextItems = current.items.slice();
        if (typeof cardIndex === "number" && cardIndex >= 0 && cardIndex <= nextItems.length) {
          const insertAt = side === "left" ? cardIndex : cardIndex + 1;
          nextItems.splice(Math.max(0, Math.min(nextItems.length, insertAt)), 0, ...additions);
        } else {
          nextItems.push(...additions);
        }
        const nextCols =
          nextItems.length <= 4 && current.items.length === current.cols
            ? clampCols(nextItems.length)
            : clampCols(Math.max(current.cols, Math.min(4, nextItems.length)));
        return {
          cols: nextCols,
          items: nextItems,
        };
      });
    });

    wrap.append(toolbar, grid);
    return wrap;
  }
}

/**
 * Capture-phase pointer interceptor on standalone `.cm-atomic-image` widgets:
 * - Short click (< 6px): places caret on the Markdown image line as before.
 * - Drag (>= 6px): initiates drag-to-row merging onto another standalone image
 *   or gallery card!
 */
const standaloneImageDragPlugin = ViewPlugin.fromClass(
  class {
    constructor(view) {
      this.view = view;
      this.onPointerDown = (event) => {
        if (event.button !== 0) return;
        const target = event.target instanceof Element ? event.target : null;
        if (!target) return;
        const imageWrap = target.closest(".cm-atomic-image");
        if (!imageWrap || !this.view.dom.contains(imageWrap)) return;
        const resolved = resolveStandaloneImage(this.view, imageWrap);
        if (!resolved) return;
        const imgEl = imageWrap.querySelector("img");
        startUnifiedImageDrag(
          this.view,
          event,
          { kind: "standalone", imageWrap },
          imageWrap,
          imgEl?.src || resolved.item.dest,
          () => {
            // Plain click without dragging: focus the source Markdown line
            const fresh = resolveStandaloneImage(this.view, imageWrap);
            const anchor = fresh ? fresh.from : resolved.from;
            this.view.focus();
            this.view.dispatch({
              selection: { anchor },
              scrollIntoView: false,
            });
          },
        );
      };
      this.onMouseDown = (event) => {
        if (event.button !== 0) return;
        const target = event.target instanceof Element ? event.target : null;
        const imageWrap = target?.closest(".cm-atomic-image");
        if (imageWrap && this.view.dom.contains(imageWrap)) {
          // Prevent @atomic-editor/editor's bubble-phase mousedown from jumping
          // the caret before we know whether the user is clicking or dragging.
          event.preventDefault();
          event.stopPropagation();
        }
      };
      view.dom.addEventListener("pointerdown", this.onPointerDown, true);
      view.dom.addEventListener("mousedown", this.onMouseDown, true);
    }

    destroy() {
      this.view.dom.removeEventListener("pointerdown", this.onPointerDown, true);
      this.view.dom.removeEventListener("mousedown", this.onMouseDown, true);
    }
  },
);

const galleryStateField = StateField.define({
  create: buildGalleryDecorations,
  update(value, transaction) {
    if (transaction.docChanged) return buildGalleryDecorations(transaction.state);
    return value.map(transaction.changes);
  },
  provide: (field) => EditorView.decorations.from(field),
});

export function atomicGallery() {
  return [galleryStateField, standaloneImageDragPlugin];
}
