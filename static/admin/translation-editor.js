(() => {
  const form = document.getElementById("translation-editor");
  if (!form) return;
  // A single field also works for long documents with >1000 editable slots.
  form.addEventListener("submit", () => {
    form.elements.texts.value = JSON.stringify(Array.from(form.querySelectorAll("textarea"), el => el.value));
  });
  const preview = document.querySelector(".translation-preview");
  if (preview && window.renderMathInElement) {
    window.renderMathInElement(preview, {
      delimiters: [
        {left: "$$", right: "$$", display: true},
        {left: "\\[", right: "\\]", display: true},
        {left: "\\(", right: "\\)", display: false},
        {left: "$", right: "$", display: false},
      ],
      throwOnError: false,
    });
  }
})();
