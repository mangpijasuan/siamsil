// Application appearance: Standard Light or Dark. Browser-local and non-sensitive.
// The chosen mode is stored under APPEARANCE_KEY; the mode actually shown ("light" or "dark") is written to
// <html data-app-theme> before first paint by APPEARANCE_BOOT_SCRIPT, and kept in step by AppearanceSelect.

export type Appearance = "light" | "dark";
export type ResolvedAppearance = "light" | "dark";

export const APPEARANCES: readonly Appearance[] = ["light", "dark"];
export const DEFAULT_APPEARANCE: Appearance = "light";
export const APPEARANCE_KEY = "siamsil.theme";
export const LEGACY_APPEARANCE_KEY = "siamsil-app-theme";
export const APPEARANCE_EVENT = "siamsil:appearance";

/** Accept anything stored (it may be stale or edited) and return a valid mode. */
export function normalizeAppearance(value: unknown): Appearance {
  return APPEARANCES.includes(value as Appearance) ? (value as Appearance) : DEFAULT_APPEARANCE;
}

/** Preserve explicit legacy choices; retired System falls back to Standard Light. */
export function readAppearance(storage: Pick<Storage, "getItem">): Appearance {
  return normalizeAppearance(storage.getItem(APPEARANCE_KEY) ?? storage.getItem(LEGACY_APPEARANCE_KEY));
}

/**
 * Inline script run while the page is parsed, so the saved mode applies before first paint (no flash of the wrong look).
 * It only reads localStorage and sets an attribute and color-scheme on <html>. Static text; no user input.
 */
export const APPEARANCE_BOOT_SCRIPT = `(function(){try{var m="light";try{var s=localStorage.getItem(${JSON.stringify(APPEARANCE_KEY)});if(s===null){s=localStorage.getItem(${JSON.stringify(LEGACY_APPEARANCE_KEY)});if(s==="dark")m="dark";if(s!==null)localStorage.setItem(${JSON.stringify(APPEARANCE_KEY)},m)}else if(s==="dark")m="dark"}catch(e){}
var h=document.documentElement;h.setAttribute("data-app-theme",m);h.style.colorScheme=m;}catch(e){}})();`;
