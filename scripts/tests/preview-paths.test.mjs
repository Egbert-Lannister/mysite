import assert from "node:assert/strict";
import { test } from "node:test";
import { createPreviewPaths } from "../../frontend/atomic-editor/preview-paths.mjs";

test("all editors see new uploads and path changes after the first edit", () => {
  const paths = createPreviewPaths();
  const article = "/admin/upload/asset/t/inline/a.jpg";
  const project = "/admin/project-upload/asset/t/inline/b.png";
  const source = "![A](" + article + ")\n![B](" + project + ")";
  const firstEditor = paths.restore;
  const secondEditor = paths.restore;
  assert.equal(firstEditor(source), source);
  paths.set(article, "inline/a.jpg");
  assert.equal(secondEditor(source), "![A](inline/a.jpg)\n![B](" + project + ")");
  paths.set(project, "inline/b.png");
  assert.equal(firstEditor(source), "![A](inline/a.jpg)\n![B](inline/b.png)");
  paths.set(article, "images/a.jpg");
  assert.equal(secondEditor(source), "![A](images/a.jpg)\n![B](inline/b.png)");
});

test("URLs and paths are literal, including regex and replacement syntax", () => {
  const paths = createPreviewPaths();
  const url = "/admin/upload/asset/t/(x)+[1].png?q=a|b^$*{}\\end";
  paths.set(url, "图/$&-$1-$$.png");
  paths.set("/admin/upload/asset/t/b.png", "b.png");
  paths.set("", "ignored");
  assert.equal(paths.restore(url + url + " /unknown"), "图/$&-$1-$$.png图/$&-$1-$$.png /unknown");
  assert.equal(paths.restore("/admin/upload/asset/t/bXpng"), "/admin/upload/asset/t/bXpng");
});

test("a longer URL wins even when another URL starts earlier", () => {
  const paths = createPreviewPaths();
  paths.set("/a/b", "short");
  paths.set("/b/long", "long");
  paths.set("/a/b.png", "image");
  assert.equal(paths.restore("/a/b/long /a/b.png /a/b"), "/along image short");
});

test("overlapping URLs of equal length keep insertion order", () => {
  const paths = createPreviewPaths();
  paths.set("bc", "B");
  paths.set("ab", "A");
  assert.equal(paths.restore("abc"), "aB");
});

test("nested paths and matches formed at a boundary follow the original order", () => {
  const paths = createPreviewPaths();
  paths.set("/long/url", "/next");
  paths.set("/next", "done");
  assert.equal(paths.restore("/long/url /next"), "done done");
  paths.set("/long/url", "/ne");
  assert.equal(paths.restore("/long/urlxt"), "done");
  paths.set("/next", "/long/url");
  assert.equal(paths.restore("/next"), "/long/url");
});

test("adjacent replacements can cancel each other before a cascade", () => {
  const paths = createPreviewPaths();
  paths.set("abc", "abcdef");
  paths.set("def", "g");
  paths.set("ghi", "hi");
  assert.equal(paths.restore("abcdefghi"), "abcgghi");
});
