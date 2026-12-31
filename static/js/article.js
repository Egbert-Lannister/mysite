(() => {
  "use strict";
  const t = (message) => window.publicTranslate?.(message) || message;

  const LANG_LABELS = {
    py: "Python",
    python: "Python",
    js: "JavaScript",
    jsx: "JSX",
    javascript: "JavaScript",
    ts: "TypeScript",
    tsx: "TSX",
    typescript: "TypeScript",
    sh: "Shell",
    bash: "Bash",
    zsh: "Zsh",
    shell: "Shell",
    powershell: "PowerShell",
    ps1: "PowerShell",
    html: "HTML",
    xml: "XML",
    css: "CSS",
    scss: "SCSS",
    json: "JSON",
    yaml: "YAML",
    yml: "YAML",
    toml: "TOML",
    sql: "SQL",
    c: "C",
    cpp: "C++",
    "c++": "C++",
    cxx: "C++",
    cs: "C#",
    java: "Java",
    kt: "Kotlin",
    go: "Go",
    golang: "Go",
    rs: "Rust",
    rust: "Rust",
    rb: "Ruby",
    ruby: "Ruby",
    php: "PHP",
    swift: "Swift",
    dockerfile: "Dockerfile",
    docker: "Docker",
    md: "Markdown",
    markdown: "Markdown",
    tex: "LaTeX",
    latex: "LaTeX",
    diff: "Diff",
    plaintext: "Text",
    text: "Text",
  };

  function detectLanguageLabel(block, code) {
    const classSource = `${block.className || ""} ${code.className || ""}`;
    const match = /\blanguage-([a-z0-9_+#-]+)\b/i.exec(classSource);
    if (!match) return "";
    const raw = match[1].toLowerCase();
    return LANG_LABELS[raw] || raw.toUpperCase();
  }

  function ready(callback) {
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", callback, { once: true });
    else callback();
  }

  ready(() => {
    // 1. Reading progress bar
    const progressEl = document.getElementById("reading-progress");
    const primaryArticle = document.querySelector(".article-page, .project-page");
    if (progressEl && primaryArticle) {
      const header = progressEl.closest(".site-header");
      let ticking = false;
      const syncProgress = () => {
        ticking = false;
        const rect = primaryArticle.getBoundingClientRect();
        const top = header?.offsetHeight || 0;
        const total = Math.max(1, rect.height - (window.innerHeight - top));
        const ratio = rect.bottom <= window.innerHeight + 1
          ? 1
          : Math.min(1, Math.max(0, (top - rect.top) / total));
        progressEl.style.transform = `scaleX(${ratio.toFixed(4)})`;
      };
      const onScroll = () => {
        if (!ticking) {
          ticking = true;
          window.requestAnimationFrame(syncProgress);
        }
      };
      window.addEventListener("scroll", onScroll, { passive: true });
      window.addEventListener("resize", onScroll, { passive: true });
      if ("ResizeObserver" in window) new ResizeObserver(onScroll).observe(primaryArticle);
      syncProgress();
    }

    // 2. KaTeX math rendering
    document.querySelectorAll(".article-content, [data-toc-link]").forEach((content) => {
      if (!window.renderMathInElement) return;
      try {
        window.renderMathInElement(content, {
          delimiters: [
            { left: "$$", right: "$$", display: true },
            { left: "\\[", right: "\\]", display: true },
            { left: "\\(", right: "\\)", display: false },
            { left: "$", right: "$", display: false },
          ],
          throwOnError: false,
          ignoredTags: ["script", "noscript", "style", "textarea", "pre", "code"]
        });
      } catch (_) { /* Raw, escaped math remains readable. */ }
    });

    async function copyText(text) {
      if (navigator.clipboard?.writeText) return navigator.clipboard.writeText(text);
      const helper = document.createElement("textarea");
      helper.value = text;
      helper.style.position = "fixed";
      helper.style.opacity = "0";
      document.body.appendChild(helper);
      helper.select();
      const copied = document.execCommand("copy");
      helper.remove();
      if (!copied) throw new Error("Copy unavailable");
    }

    // 3. Code block language header + Copy button
    document.querySelectorAll(".article-content pre").forEach((pre) => {
      const code = pre.querySelector("code");
      if (!code || pre.closest(".code-block-wrapper")) return;
      const block = pre.parentElement?.classList.contains("highlight") ? pre.parentElement : pre;
      const wrapper = document.createElement("div");
      wrapper.className = "code-block-wrapper";
      block.parentNode.insertBefore(wrapper, block);
      wrapper.appendChild(block);

      const langLabel = detectLanguageLabel(block, code);
      if (langLabel) {
        const badge = document.createElement("span");
        badge.className = "code-lang-badge";
        badge.textContent = langLabel;
        wrapper.appendChild(badge);
      }

      const button = document.createElement("button");
      button.type = "button";
      button.className = "copy-btn";
      button.textContent = t("Copy");
      button.setAttribute("aria-label", t("Copy code block"));
      button.addEventListener("click", async () => {
        try {
          await copyText(code.innerText);
          button.textContent = t("Copied");
          button.classList.add("copied");
        } catch (_) { button.textContent = t("Failed"); }
        window.setTimeout(() => { button.textContent = t("Copy"); button.classList.remove("copied"); }, 1800);
      });
      wrapper.appendChild(button);
    });

    // 4. Scrollable tables & image grid tables
    document.querySelectorAll(".article-content table").forEach((table) => {
      if (table.parentElement?.classList.contains("table-scroll")) return;
      const isGallery = table.classList.contains("image-grid-table");
      const wrapper = document.createElement("div");
      wrapper.className = `table-scroll${isGallery ? " image-grid-wrap" : ""}`;
      if (!isGallery) {
        wrapper.setAttribute("tabindex", "0");
        wrapper.setAttribute("aria-label", t("Scrollable table"));
      }
      table.parentNode.insertBefore(wrapper, table);
      wrapper.appendChild(table);
    });

    // 5. Lightweight zero-dependency Image Lightbox
    const zoomableImages = [
      ...document.querySelectorAll(
        ".article-content img, .project-hero-visual img, .project-media-frame-image img, .media-diagram img"
      ),
    ].filter((img) => {
      if (img.closest("#qr-code")) return false;
      // Preserve the author's destination for linked logos, badges and downloads.
      const link = img.closest("a[href]");
      return !link || (!link.hasAttribute("download") && /\.(png|jpe?g|gif|webp|svg|avif)$/i.test(link.pathname));
    });

    let lightbox = null;
    let lightboxImg = null;
    let lightboxCaption = null;
    let lightboxClose = null;
    let lightboxReturnFocus = null;

    function ensureLightbox() {
      if (lightbox) return;
      const isZh = (document.documentElement.lang || "").toLowerCase().startsWith("zh");
      const closeLabel = isZh ? "关闭大图预览 (Esc)" : "Close image preview (Esc)";
      lightbox = document.createElement("div");
      lightbox.id = "image-lightbox";
      lightbox.className = "image-lightbox hidden";
      lightbox.setAttribute("role", "dialog");
      lightbox.setAttribute("aria-modal", "true");
      lightbox.setAttribute("aria-label", isZh ? "图片放大预览" : "Image preview");

      lightboxClose = document.createElement("button");
      lightboxClose.type = "button";
      lightboxClose.className = "image-lightbox-close";
      lightboxClose.setAttribute("aria-label", closeLabel);
      lightboxClose.title = closeLabel;
      lightboxClose.textContent = "✕";

      const stage = document.createElement("figure");
      stage.className = "image-lightbox-stage";
      lightboxImg = document.createElement("img");
      lightboxImg.className = "image-lightbox-img";
      lightboxImg.alt = "";
      lightboxCaption = document.createElement("figcaption");
      lightboxCaption.className = "image-lightbox-caption";
      stage.append(lightboxImg, lightboxCaption);
      lightbox.append(lightboxClose, stage);
      document.body.appendChild(lightbox);

      lightboxClose.addEventListener("click", () => setLightboxOpen(false));
      lightbox.addEventListener("click", (event) => {
        if (event.target === lightbox || event.target === stage) setLightboxOpen(false);
      });
    }

    function captionForImage(img) {
      const galleryItem = img.closest(".atomic-gallery-item");
      const galleryCap = galleryItem?.querySelector(".atomic-gallery-caption")?.textContent?.trim();
      if (galleryCap) return galleryCap;
      const fig = img.closest("figure");
      const figCap = fig?.querySelector("figcaption")?.textContent?.trim();
      if (figCap) return figCap;
      return (img.getAttribute("alt") || "").trim();
    }

    function setLightboxOpen(open, sourceImg = null) {
      ensureLightbox();
      if (!lightbox) return;
      if (open && sourceImg) {
        const parentLink = sourceImg.closest("a[href]");
        lightboxImg.src = parentLink?.href || sourceImg.currentSrc || sourceImg.src;
        const caption = captionForImage(sourceImg);
        lightboxImg.alt = caption;
        lightboxCaption.textContent = caption;
        lightboxCaption.classList.toggle("hidden", !caption);
        lightboxReturnFocus = document.activeElement;
        lightbox.classList.remove("hidden");
        document.body.style.overflow = "hidden";
        lightboxClose?.focus();
      } else {
        lightbox.classList.add("hidden");
        document.body.style.overflow = "";
        if (lightboxImg) lightboxImg.removeAttribute("src");
        lightboxReturnFocus?.focus?.();
      }
    }

    zoomableImages.forEach((img) => {
      img.classList.add("is-zoomable");
      img.addEventListener("click", (event) => {
        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        event.stopPropagation();
        setLightboxOpen(true, img);
      });
    });

    // 6. Mobile TOC & Series TOC
    const tocToggle = document.getElementById("mobile-toc-toggle");
    const tocDialog = document.getElementById("mobile-toc");
    let tocReturnFocus = null;
    function setTocOpen(open) {
      if (!tocDialog || !tocToggle) return;
      tocDialog.classList.toggle("hidden", open === false);
      tocToggle.setAttribute("aria-expanded", String(open));
      document.body.style.overflow = open ? "hidden" : "";
      if (open) {
        tocReturnFocus = document.activeElement;
        tocDialog.querySelector("[data-toc-close]")?.focus();
      } else { tocReturnFocus?.focus(); }
    }
    tocToggle?.addEventListener("click", () => setTocOpen(true));
    if (tocToggle && tocDialog) {
      window.matchMedia("(min-width: 1024px)").addEventListener?.("change", (event) => {
        if (event.matches && tocToggle.getAttribute("aria-expanded") === "true") setTocOpen(false);
      });
    }
    tocDialog?.querySelectorAll("[data-toc-close]").forEach((button) => button.addEventListener("click", () => setTocOpen(false)));
    tocDialog?.querySelectorAll("[data-toc-mobile-link]").forEach((link) => link.addEventListener("click", () => setTocOpen(false)));

    const seriesButton = document.getElementById("toggle-series-toc");
    const seriesToc = document.getElementById("series-toc");
    seriesButton?.addEventListener("click", () => {
      const open = seriesToc?.classList.toggle("hidden") === false;
      seriesButton.setAttribute("aria-expanded", String(open));
    });

    // 7. Share & WeChat QR modal
    document.getElementById("copy-link-btn")?.addEventListener("click", async () => {
      try { await copyText(window.location.href); window.showToast?.(t("Link copied")); }
      catch (_) { window.showToast?.(t("Unable to copy the link"), "error"); }
    });
    document.querySelector("[data-native-share]")?.addEventListener("click", async (event) => {
      try { await navigator.share({ title: event.currentTarget.dataset.shareTitle || document.title, url: window.location.href }); }
      catch (error) { if (error.name !== "AbortError") window.showToast?.(t("Sharing is unavailable"), "error"); }
    });

    const qrModal = document.getElementById("qr-modal");
    const qrClose = document.getElementById("qr-close");
    let qrReturnFocus = null;
    function setQrOpen(open) {
      if (!qrModal) return;
      qrModal.classList.toggle("hidden", !open);
      qrModal.classList.toggle("flex", open);
      document.body.style.overflow = open ? "hidden" : "";
      if (open) { qrReturnFocus = document.activeElement; qrClose?.focus(); }
      else qrReturnFocus?.focus();
    }
    document.getElementById("wechat-share-btn")?.addEventListener("click", () => {
      const container = document.getElementById("qr-code");
      if (!container || typeof QRCode !== "function") {
        setQrOpen(false);
        window.showToast?.(t("QR component did not load; use Copy link instead"), "error");
        return;
      }
      container.replaceChildren();
      try {
        new QRCode(container, {
          text: window.location.href,
          width: 200,
          height: 200,
          colorDark: "#000000",
          colorLight: "#ffffff",
          correctLevel: QRCode.CorrectLevel.M
        });
        setQrOpen(true);
      } catch (_) {
        container.replaceChildren();
        setQrOpen(false);
        window.showToast?.(t("Unable to create QR code; use Copy link instead"), "error");
      }
    });
    qrClose?.addEventListener("click", () => setQrOpen(false));
    qrModal?.addEventListener("click", (event) => { if (event.target === qrModal) setQrOpen(false); });

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        if (lightbox && !lightbox.classList.contains("hidden")) {
          event.preventDefault();
          setLightboxOpen(false);
          return;
        }
        if (qrModal && !qrModal.classList.contains("hidden")) setQrOpen(false);
        else if (tocDialog && !tocDialog.classList.contains("hidden")) setTocOpen(false);
      }
      const dialog = (lightbox && !lightbox.classList.contains("hidden"))
        ? lightbox
        : (qrModal && !qrModal.classList.contains("hidden"))
          ? qrModal
          : (tocDialog && !tocDialog.classList.contains("hidden"))
            ? tocDialog
            : null;
      if (event.key === "Tab" && dialog) {
        const items = [...dialog.querySelectorAll("a[href], button:not([disabled]), [tabindex='0']")].filter((el) => el.offsetParent !== null);
        if (!items.length) return;
        const first = items[0], last = items[items.length - 1];
        if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
      }
    });

    const tocLinks = [...document.querySelectorAll("[data-toc-link]")];
    const headings = document.querySelectorAll(".article-content h1[id], .article-content h2[id], .article-content h3[id], .article-content h4[id]");
    if (tocLinks.length && headings.length && "IntersectionObserver" in window) {
      const observer = new IntersectionObserver((entries) => {
        entries.forEach((entry) => {
          if (!entry.isIntersecting) return;
          tocLinks.forEach((link) => link.classList.toggle("active", link.getAttribute("href") === `#${entry.target.id}`));
        });
      }, { rootMargin: "-90px 0px -75% 0px" });
      headings.forEach((heading) => observer.observe(heading));
    }

    const giscusContainer = document.getElementById("giscus-container");
    if (giscusContainer) {
      const data = giscusContainer.dataset;
      const script = document.createElement("script");
      script.src = "https://giscus.app/client.js";
      script.async = true;
      script.crossOrigin = "anonymous";
      const attributes = {
        repo: data.repo, repoId: data.repoId, category: data.category, categoryId: data.categoryId,
        mapping: data.mapping, strict: "0", reactionsEnabled: data.reactions, emitMetadata: data.metadata,
        inputPosition: data.inputPosition, theme: document.documentElement.classList.contains("dark") ? "dark" : "light", lang: data.lang
      };
      Object.entries(attributes).forEach(([key, value]) => script.setAttribute(`data-${key.replace(/[A-Z]/g, (c) => `-${c.toLowerCase()}`)}`, value || ""));
      giscusContainer.appendChild(script);
      window.addEventListener("themechange", (event) => {
        const iframe = document.querySelector("iframe.giscus-frame");
        iframe?.contentWindow?.postMessage({ giscus: { setConfig: { theme: event.detail.isDark ? "dark" : "light" } } }, "https://giscus.app");
      });
    }
  });
})();
