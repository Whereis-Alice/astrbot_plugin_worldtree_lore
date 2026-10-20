/* UI policy only: template presets still share the same runtime engine. */
export const DEFAULT_PAGE_SORT = "template";

const KEYWORDS = ["keywords", "keyword_mode"];
const LIFETIME = ["duration", "times"];
export const TEMPLATE_FIELDS = {
  character: [...KEYWORDS, ...LIFETIME],
  common: [...KEYWORDS, ...LIFETIME],
  resident: [],
  chance: ["probability", ...LIFETIME],
  schedule: ["cron", ...LIFETIME],
  group: [],
  user: [],
};

export const FIELD_DEFAULTS = {
  keywords: [], keyword_mode: "modern", probability: 1,
  duration: 180, times: 5, cron: "",
};

export function editorLayout(template, values, defaults = {}) {
  // Unknown future templates remain fully editable instead of losing fields.
  const primary = new Set(TEMPLATE_FIELDS[template] || Object.keys(FIELD_DEFAULTS));
  const advanced = Object.keys(FIELD_DEFAULTS).filter((key) => !primary.has(key));
  const custom = advanced.filter((key) => {
    const expected = defaults[key] ?? FIELD_DEFAULTS[key];
    return JSON.stringify(values[key]) !== JSON.stringify(expected);
  });
  return { primary, advanced, custom };
}

export function scopeIssue(template, scope) {
  const prefix = template === "group" ? "group:" : template === "user" ? "user:" : "";
  if (!prefix) return "";
  const label = template === "group" ? "群聊" : "用户";
  if (!scope.some((item) => item.startsWith(prefix) && item.slice(prefix.length).trim())) {
    return `请至少填写一个 ${prefix}<ID>，否则「${label}限定」并不会真正限定${label}。`;
  }
  return "";
}

export function parseBranchPreferences(raw) {
  const fresh = () => ({ collapsedByDefault: true, overrides: new Map() });
  try {
    const value = JSON.parse(raw);
    if (value?.version !== 1 || typeof value.collapsedByDefault !== "boolean" || !Array.isArray(value.overrides)) {
      return fresh();
    }
    const overrides = value.overrides.filter((item) =>
      Array.isArray(item) && typeof item[0] === "string" && item[0].length <= 256 && typeof item[1] === "boolean",
    ).slice(-1000);
    return { collapsedByDefault: value.collapsedByDefault, overrides: new Map(overrides) };
  } catch {
    return fresh();
  }
}

export function serialiseBranchPreferences(preferences) {
  return JSON.stringify({
    version: 1,
    collapsedByDefault: preferences.collapsedByDefault,
    overrides: [...preferences.overrides].slice(-1000),
  });
}

export function isBranchCollapsed(preferences, key) {
  return preferences.overrides.get(key) ?? preferences.collapsedByDefault;
}

export function setBranchCollapsed(preferences, key, collapsed) {
  if (collapsed === preferences.collapsedByDefault) preferences.overrides.delete(key);
  else preferences.overrides.set(key, collapsed);
}

export function setAllBranchesCollapsed(preferences, collapsed) {
  // Apply to all pages, including groups not loaded yet.
  preferences.collapsedByDefault = collapsed;
  preferences.overrides.clear();
}
