const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(path.join(__dirname, "../../static/admin/theme-preference.js"), "utf8");

function loadPreference(saved) {
  const storage = new Map([["theme", "light"]]);
  if (saved !== null) storage.set("adminTheme", saved);
  const localStorage = {
    getItem: key => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: key => storage.delete(key),
  };
  vm.runInNewContext(script, { localStorage });
  assert.equal(storage.get("theme"), "light", "leave the public site preference alone");
  return localStorage.getItem("adminTheme");
}

test("plain and JSON admin preferences both load as Alpine Persist values", () => {
  for (const mode of ["light", "dark", "auto"]) {
    assert.equal(JSON.parse(loadPreference(mode)), mode);
    assert.equal(JSON.parse(loadPreference(JSON.stringify(mode))), mode);
  }
});

test("missing or invalid preferences leave Unfold free to follow the system", () => {
  for (const saved of [null, "", "{", '"unknown"', "null"]) {
    assert.equal(loadPreference(saved), null);
  }
});
