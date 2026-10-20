import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

// A data URL avoids requiring a package.json or changing Node's project mode.
const source = readFileSync(new URL("../pages/worldtree/editor-policy.js", import.meta.url), "utf8");
const policy = await import(`data:text/javascript;base64,${Buffer.from(source).toString("base64")}`);
const {
  DEFAULT_PAGE_SORT, FIELD_DEFAULTS, TEMPLATE_FIELDS, editorLayout, scopeIssue,
  parseBranchPreferences, serialiseBranchPreferences, isBranchCollapsed,
  setBranchCollapsed, setAllBranchesCollapsed,
} = policy;

test("all seven templates have distinct, intentional primary controls", () => {
  assert.equal(DEFAULT_PAGE_SORT, "template");
  assert.deepEqual(Object.keys(TEMPLATE_FIELDS), ["character", "common", "resident", "chance", "schedule", "group", "user"]);
  for (const key of ["character", "common"]) {
    assert.deepEqual([...editorLayout(key, FIELD_DEFAULTS).primary], ["keywords", "keyword_mode", "duration", "times"]);
  }
  for (const key of ["resident", "group", "user"]) assert.equal(editorLayout(key, FIELD_DEFAULTS).primary.size, 0);
  assert.deepEqual([...editorLayout("chance", FIELD_DEFAULTS).primary], ["probability", "duration", "times"]);
  assert.deepEqual([...editorLayout("schedule", FIELD_DEFAULTS).primary], ["cron", "duration", "times"]);
});

test("standard resident internals do not appear as custom settings", () => {
  const defaults = { keywords: ["re:.*"], duration: 0, times: 0, probability: 1 };
  const result = editorLayout("resident", { ...FIELD_DEFAULTS, ...defaults }, defaults);
  assert.deepEqual(result.custom, []);
  assert.equal(result.advanced.length, 6);
});

test("nonstandard imported values are detected without modifying them", () => {
  const defaults = { keywords: ["re:.*"], duration: 0, times: 0, probability: 1 };
  const values = { ...FIELD_DEFAULTS, ...defaults, keywords: ["旧触发词"], cron: "0 9 * * *", duration: 3600 };
  const before = structuredClone(values);
  assert.deepEqual(editorLayout("resident", values, defaults).custom, ["keywords", "duration", "cron"]);
  assert.deepEqual(values, before);
  assert.deepEqual(editorLayout("common", { ...FIELD_DEFAULTS, probability: 0.3 }).custom, ["probability"]);
});

test("unknown future templates stay fully editable", () => {
  assert.equal(editorLayout("future-template", FIELD_DEFAULTS).primary.size, 6);
});

test("group and user templates require a real corresponding target", () => {
  assert.match(scopeIssue("group", []), /group:/);
  assert.match(scopeIssue("group", ["user:123", "group:"]), /group:/);
  assert.match(scopeIssue("user", ["group:123"]), /user:/);
  assert.equal(scopeIssue("group", ["group:123"]), "");
  assert.equal(scopeIssue("user", ["user:123"]), "");
  assert.equal(scopeIssue("resident", []), "");
});

test("first visit and invalid stored preferences default to all collapsed", () => {
  for (const raw of [null, "", "not-json", "null", "[]", '{"version":2}', '{"version":1,"collapsedByDefault":true,"overrides":"bad"}']) {
    const preferences = parseBranchPreferences(raw);
    assert.equal(isBranchCollapsed(preferences, "tpl:common"), true);
    assert.equal(preferences.overrides.size, 0);
  }
});

test("individual groups remember their state across reload, sort and page changes", () => {
  const preferences = parseBranchPreferences(null);
  setBranchCollapsed(preferences, "tpl:group", false);
  setBranchCollapsed(preferences, "tier-core", false);
  const restored = parseBranchPreferences(serialiseBranchPreferences(preferences));
  assert.equal(isBranchCollapsed(restored, "tpl:group"), false);
  assert.equal(isBranchCollapsed(restored, "tier-core"), false);
  assert.equal(isBranchCollapsed(restored, "tpl:user"), true);
  setBranchCollapsed(restored, "tpl:group", true);
  assert.equal(restored.overrides.has("tpl:group"), false);
});

test("expand/collapse all covers groups on unloaded pages", () => {
  const preferences = parseBranchPreferences(null);
  setBranchCollapsed(preferences, "tpl:common", false);
  setAllBranchesCollapsed(preferences, false);
  assert.equal(preferences.overrides.size, 0);
  assert.equal(isBranchCollapsed(preferences, "unloaded-page"), false);
  setBranchCollapsed(preferences, "tpl:common", true);
  setAllBranchesCollapsed(preferences, true);
  assert.equal(isBranchCollapsed(preferences, "unloaded-page"), true);
  assert.equal(isBranchCollapsed(preferences, "tpl:common"), true);
});

test("stored preferences reject malformed entries and bound storage", () => {
  const preferences = parseBranchPreferences(JSON.stringify({ version: 1, collapsedByDefault: true,
    overrides: [["bad", "false"], null, ["__proto__", false], ["x".repeat(300), false]] }));
  assert.deepEqual([...preferences.overrides], [["__proto__", false]]);
  for (let index = 0; index < 1100; index++) setBranchCollapsed(preferences, `group:${index}`, false);
  assert.equal(parseBranchPreferences(serialiseBranchPreferences(preferences)).overrides.size, 1000);
});
