import assert from "node:assert/strict";
import { test } from "node:test";

import { APPEARANCE_BOOT_SCRIPT, APPEARANCE_KEY, LEGACY_APPEARANCE_KEY, DEFAULT_APPEARANCE, normalizeAppearance, readAppearance } from "./appearance.ts";

test("only the two explicit modes are accepted", () => {
  assert.equal(APPEARANCE_KEY, "siamsil.theme");
  for (const mode of ["light", "dark"]) assert.equal(normalizeAppearance(mode), mode);
  for (const bad of [undefined, null, "", "Dark", "sepia", 1, {}, "system", "system "]) assert.equal(normalizeAppearance(bad), DEFAULT_APPEARANCE);
});

test("existing explicit preferences are preserved and the new key wins", () => {
  const storage = (current: string | null, legacy: string) => ({ getItem: (key: string) => key === APPEARANCE_KEY ? current : key === LEGACY_APPEARANCE_KEY ? legacy : null });
  assert.equal(readAppearance(storage(null, "dark")), "dark");
  assert.equal(readAppearance(storage(null, "system")), "light");
  assert.equal(readAppearance(storage("light", "dark")), "light");
  assert.equal(readAppearance(storage("invalid", "dark")), "light");
});

// Run the boot script against a minimal stand-in for the browser to check what it sets before first paint.
function boot(stored: string | null, prefersDark: boolean, storageThrows = false, legacy: string | null = null) {
  const attrs: Record<string, string> = {};
  const html = { setAttribute: (name: string, value: string) => { attrs[name] = value; }, style: {} as Record<string, string> };
  const localStorage = {
    getItem: (key: string) => { if (storageThrows) throw new Error("blocked"); return key === APPEARANCE_KEY ? stored : key === LEGACY_APPEARANCE_KEY ? legacy : null; },
    setItem: (key: string, value: string) => { assert.equal(key, APPEARANCE_KEY); stored = value; },
  };
  const window = { matchMedia: () => ({ matches: prefersDark }) };
  new Function("localStorage", "document", "window", "matchMedia", APPEARANCE_BOOT_SCRIPT)(
    localStorage, { documentElement: html }, window, window.matchMedia);
  return { theme: attrs["data-app-theme"], scheme: html.style.colorScheme };
}

test("boot migrates the legacy choice to the canonical key", () => {
  const values = new Map([[LEGACY_APPEARANCE_KEY, "dark"]]);
  const localStorage = { getItem: (key: string) => values.get(key) ?? null, setItem: (key: string, value: string) => values.set(key, value) };
  const html = { setAttribute() {}, style: {} };
  new Function("localStorage", "document", APPEARANCE_BOOT_SCRIPT)(localStorage, { documentElement: html });
  assert.equal(values.get(APPEARANCE_KEY), "dark");
});

test("the boot script applies the saved mode before paint", () => {
  assert.deepEqual(boot("dark", false), { theme: "dark", scheme: "dark" });
  assert.deepEqual(boot("light", true), { theme: "light", scheme: "light" });
  assert.deepEqual(boot("system", true), { theme: "light", scheme: "light" });
  assert.deepEqual(boot("system", false), { theme: "light", scheme: "light" });
  assert.deepEqual(boot(null, false, false, "dark"), { theme: "dark", scheme: "dark" });
  assert.deepEqual(boot("light", true, false, "dark"), { theme: "light", scheme: "light" });
});

test("the boot script falls back to light for nothing, junk, or blocked storage", () => {
  for (const stored of [null, "", "sepia", "DARK"]) assert.equal(boot(stored, true).theme, "light", String(stored));
  assert.equal(boot(null, true, true).theme, "light");
});
