const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { setImmediate: nextTurn } = require("node:timers/promises");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../../static/admin/workflow.js"), "utf8");

function editor() {
  const requests = [], beacons = [], navigations = [], timers = new Set();
  const submissions = [];
  const revisionField = { name: "_draft_revision", type: "hidden", value: "v1" };
  const status = { dataset: {}, style: {} };
  const listeners = {};
  const listen = (name, fn) => { listeners[name] = fn; };
  const later = { href: "/posts/", addEventListener(name, fn) { this[name] = fn; } };
  const form = {
    dataset: { autosaveUrl: "/save/", autosaveRevision: "v1" },
    elements: [
      revisionField,
      { name: "editor_token", type: "hidden", value: "token" },
      { name: "title", value: "original" },
      { name: "content", tagName: "textarea", value: "body" },
      { name: "project_featured_present", type: "hidden", value: "1" },
      { name: "project_featured", type: "checkbox", value: "1", checked: true },
      { name: "media_a_include", type: "checkbox", value: "1", checked: true },
    ],
    addEventListener: listen,
    requestSubmit(submitter) {
      const event = { submitter, preventDefault() { this.defaultPrevented = true; } };
      listeners.submit(event);
      if (!event.defaultPrevented) submissions.push({ submitter, revision: revisionField.value });
    },
    querySelector: selector => selector === "[data-autosave-status]" ? status :
      selector === "[data-continue-later]" ? later :
      selector === "input[name='_draft_revision']" ? revisionField :
      selector.includes("csrfmiddlewaretoken") ? { value: "csrf" } : null,
  };
  const document = {
    addEventListener: listen,
    visibilityState: "visible",
    querySelector: selector => selector === "form[data-autosave-url]" ? form : null,
    querySelectorAll: selector => selector === "form[data-autosave-url]" ? [form] : [],
  };
  vm.runInNewContext(source, {
    document, window: { addEventListener: listen, location: { assign: url => navigations.push(url) } },
    URLSearchParams, AbortController,
    MutationObserver: class { observe() {} },
    setTimeout(fn) { const timer = { fn }; timers.add(timer); return timer; },
    clearTimeout(timer) { timers.delete(timer); },
    navigator: { sendBeacon(url, body) { beacons.push(Object.fromEntries(body)); return true; } },
    fetch(url, { body }) {
      return new Promise((resolve, reject) => {
        requests.push({
          data: Object.fromEntries(body), reject,
          reply(status, payload) {
            resolve({ status, ok: status === 200, json: async () => payload });
          },
        });
      });
    },
  });
  function edit(name, value) {
    const target = form.elements.find(field => field.name === name);
    const checkbox = target.type === "checkbox";
    target[checkbox ? "checked" : "value"] = value;
    listeners[checkbox ? "change" : "input"]({ target });
  }
  // Finish pending responses, then run one round of debounce or retry callbacks.
  async function tick() {
    await nextTurn();
    for (const timer of [...timers]) if (timers.delete(timer)) timer.fn();
    await nextTurn();
  }
  function visibility(state) {
    document.visibilityState = state;
    listeners.visibilitychange();
  }
  const restore = () => listeners.pageshow({ persisted: true });
  const leave = () => later.click({ currentTarget: later, preventDefault() {} });
  const uploaded = detail => listeners["draft-asset-saved"]({ detail });
  return {
    edit, tick, requests, status, visibility, beacons, navigations, leave, uploaded, restore,
    submit: form.requestSubmit, submissions, revisionField, manualSave: form._triggerManualAutosave,
  };
}

test("a title edit omits unchanged fields and an acknowledged edit is not sent twice", async () => {
  const { edit, tick, requests } = editor();
  edit("title", "edited");
  await tick();
  const { data } = requests[0];
  assert.equal(data.title, "edited");
  assert.equal(data.editor_token, "token");
  assert.equal(data._autosave_revision, "v1");
  assert.equal(data.content, undefined);
  assert.equal(data.project_featured_present, undefined);
  assert.equal(data.media_a_include, undefined);
  requests[0].reply(200, { ok: true, updated_at: "v2", saved_at: "10:00" });
  await tick();
  edit("title", "edited");
  await tick();
  assert.equal(requests.length, 1);
});

test("clearing text and unchecking project and media options are explicit changes", async () => {
  const { edit, tick, requests } = editor();
  edit("content", "");
  edit("project_featured", false);
  edit("media_a_include", false);
  await tick();
  assert.equal(requests.length, 1);
  assert.equal(requests[0].data.content, "");
  assert.equal(requests[0].data.project_featured, "0");
  assert.equal(requests[0].data.media_a_include, "0");
});

test("edits during a save are serialized against the acknowledged snapshot", async () => {
  const { edit, tick, requests } = editor();
  edit("title", "in flight");
  await tick();
  edit("title", "original");
  edit("content", "latest");
  await tick();
  assert.equal(requests.length, 1);
  requests[0].reply(200, { ok: true, updated_at: "v2", saved_at: "10:00" });
  await tick();
  assert.equal(requests.length, 2);
  assert.equal(requests[1].data._autosave_revision, "v2");
  assert.equal(requests[1].data.title, "original");
  assert.equal(requests[1].data.content, "latest");
});

test("undo after a lost response still sends the original value", async () => {
  const { edit, tick, requests } = editor();
  edit("title", "possibly committed");
  await tick();
  requests[0].reject(new Error("response lost"));
  await nextTurn();
  edit("title", "original");
  await tick();
  assert.equal(requests[1].data.title, "original");
  assert.deepEqual(JSON.parse(requests[1].data._autosave_previous), { title: "possibly committed" });
});

test("a stale revision can be retried if the submitted field is unchanged remotely", async () => {
  const { edit, tick, requests } = editor();
  edit("title", "local");
  await tick();
  requests[0].reply(409, { ok: false, updated_at: "v3", values: { title: "original" } });
  await tick();
  assert.equal(requests[1].data._autosave_revision, "v3");
  assert.equal(requests[1].data.title, "local");
  assert.equal(requests[1].data.content, undefined);
  requests[1].reply(200, { ok: true, updated_at: "v4", saved_at: "10:00" });
  await tick();
  // The title was checked, but the body might have changed in another tab.
  edit("content", "edited later");
  await tick();
  assert.equal(requests[2].data._autosave_revision, "check");
});

test("a conflicting title is reported without overwriting another tab", async () => {
  const { edit, tick, requests, status } = editor();
  edit("title", "local");
  await tick();
  requests[0].reply(409, { ok: false, updated_at: "v3", values: { title: "remote" } });
  await tick();
  assert.equal(status.dataset.error, "true");
  assert.equal(requests.length, 1);
});

test("queuing a beacon on hide does not acknowledge the edit", async () => {
  const { edit, tick, visibility, beacons, requests } = editor();
  edit("title", "pending");
  visibility("hidden");
  assert.equal(beacons[0].csrfmiddlewaretoken, "csrf");
  assert.equal(beacons[0].title, "pending");
  assert.equal(beacons[0].content, undefined);
  assert.equal(beacons[0]._autosave_revision, "v1");
  visibility("visible");
  await tick();
  assert.equal(requests[0].data.title, "pending");
  assert.equal(requests[0].data._autosave_revision, "v1");
});

test("restoring a cached page reconciles a beacon without writing the same edit again", async () => {
  const { edit, tick, requests, visibility, beacons, restore } = editor();
  edit("title", "saved by beacon");
  visibility("hidden");
  await tick();
  assert.equal(beacons.length, 1);
  assert.equal(requests.length, 0);
  restore();
  await tick();
  requests[0].reply(409, { updated_at: "v2", values: { title: "saved by beacon" } });
  await tick();
  assert.equal(requests.length, 1);
});

test("leaving with an undo in flight includes the pending value for reconciliation", async () => {
  const { edit, tick, visibility, beacons } = editor();
  edit("title", "pending");
  await tick();
  edit("title", "original");
  visibility("hidden");
  assert.equal(beacons[0].title, "original");
  assert.deepEqual(JSON.parse(beacons[0]._autosave_previous), { title: "pending" });
});

test("an inline upload advances only the revision it started from", async () => {
  const { edit, tick, requests, uploaded, revisionField } = editor();
  uploaded({ previous_revision: "v1", updated_at: "v2" });
  uploaded({ previous_revision: "v3", updated_at: "v4" });
  edit("content", "![image](inline/example.png)");
  await tick();
  assert.equal(requests[0].data._autosave_revision, "v2");
  assert.equal(requests[0].data._draft_revision, undefined);
  assert.equal(revisionField.value, "v2");
});

test("a media action waits for the active save and submits its confirmed revision once", async () => {
  const { edit, tick, requests, submit, submissions } = editor();
  const button = { value: "clear_cover" };
  edit("title", "changed");
  await tick();
  submit(button);
  submit(button);
  assert.deepEqual(submissions, []);
  requests[0].reply(200, { ok: true, updated_at: "v2" });
  await tick();
  assert.deepEqual(submissions, [{ submitter: button, revision: "v2" }]);
});

test("a failed save cancels a queued publish even when the retry succeeds", async () => {
  const { edit, tick, requests, submit, submissions } = editor();
  edit("title", "changed");
  await tick();
  submit({ value: "publish" });
  requests[0].reject(new Error("response lost"));
  await tick();
  requests[1].reply(200, { ok: true, updated_at: "v2" });
  await tick();
  assert.deepEqual(submissions, []);
});

test("continue later cancels a publish queued during autosave", async () => {
  const { edit, tick, requests, submit, submissions, leave, navigations } = editor();
  edit("content", "keep as a draft");
  await tick();
  submit({ value: "publish" });
  leave();
  requests[0].reply(200, { ok: true, updated_at: "v2" });
  await tick();
  assert.deepEqual(navigations, ["/posts/"]);
  assert.deepEqual(submissions, []);
});

test("only the latest save or publish action survives an in-flight autosave", async () => {
  const { edit, tick, requests, submit, submissions } = editor();
  edit("title", "unfinished");
  await tick();
  submit({ value: "publish" });
  const draft = { value: "draft" };
  submit(draft);
  requests[0].reply(200, { ok: true, updated_at: "v2" });
  await tick();
  assert.deepEqual(submissions, [{ submitter: draft, revision: "v2" }]);
});

test("manual autosave cancels a queued publish", async () => {
  const { edit, tick, requests, submit, submissions, manualSave } = editor();
  edit("title", "unfinished");
  await tick();
  submit({ value: "publish" });
  manualSave();
  requests[0].reply(200, { ok: true, updated_at: "v2" });
  await tick();
  assert.deepEqual(submissions, []);
});

test("continue later waits for the latest save before navigation", async () => {
  const { edit, tick, requests, navigations, leave } = editor();
  edit("content", "body edited");
  await tick();
  edit("title", "new");
  leave();
  assert.deepEqual(navigations, []);
  requests[0].reply(200, { ok: true, updated_at: "v2" });
  await tick();
  assert.deepEqual(navigations, []);
  assert.equal(requests[1].data.title, "new");
  requests[1].reply(200, { ok: true, updated_at: "v3" });
  await tick();
  assert.deepEqual(navigations, ["/posts/"]);
});

test("merging a title cannot authorize overwriting a remotely edited body", async () => {
  const { edit, tick, requests, status } = editor();
  edit("title", "local");
  await tick();
  requests[0].reply(409, { updated_at: "v2", values: { title: "original" } });
  await tick();
  requests[1].reply(200, { ok: true, updated_at: "v3" });
  await tick();
  edit("content", "local body");
  await tick();
  assert.notEqual(requests[2].data._autosave_revision, "v3");
  requests[2].reply(409, { updated_at: "v3", values: { content: "remote body" } });
  await tick();
  assert.equal(status.dataset.error, "true");
  assert.equal(requests.length, 3);
});
