"use client";

import { useEffect, useSyncExternalStore } from "react";
import {
  APPEARANCE_EVENT,
  APPEARANCE_KEY,
  DEFAULT_APPEARANCE,
  LEGACY_APPEARANCE_KEY,
  normalizeAppearance,
  readAppearance,
} from "@/lib/appearance";
import type { Appearance } from "@/lib/appearance";

// Set only when storage is blocked (private mode): the choice then lasts for this visit.
let visitOnlyMode: Appearance | null = null;

function read(): Appearance {
  if (visitOnlyMode) return visitOnlyMode;
  try {
    return readAppearance(localStorage);
  } catch {
    return DEFAULT_APPEARANCE;
  }
}

function apply(mode: Appearance) {
  document.documentElement.setAttribute("data-app-theme", mode);
  document.documentElement.style.colorScheme = mode;
  window.dispatchEvent(new Event(APPEARANCE_EVENT));
}

function subscribe(listener: () => void) {
  window.addEventListener(APPEARANCE_EVENT, listener);
  return () => {
    window.removeEventListener(APPEARANCE_EVENT, listener);
  };
}

/** Keep all routes synchronized with changes made in another tab, including the Bible reader. */
export function AppearanceSync() {
  useEffect(() => {
    const onStorage = (event: StorageEvent) => {
      if (event.storageArea === localStorage && (event.key === APPEARANCE_KEY || event.key === LEGACY_APPEARANCE_KEY || event.key === null)) {
        visitOnlyMode = null;
        apply(read());
      }
    };
    window.addEventListener("storage", onStorage);
    return () => window.removeEventListener("storage", onStorage);
  }, []);
  return null;
}

export default function AppearanceSelect() {
  const mode = useSyncExternalStore(subscribe, read, () => DEFAULT_APPEARANCE);

  return (
    <select
      className="app-theme-select"
      aria-label="Appearance"
      value={mode}
      onChange={(event) => {
        const next = normalizeAppearance(event.target.value);
        try {
          localStorage.setItem(APPEARANCE_KEY, next);
          visitOnlyMode = null;
        } catch {
          visitOnlyMode = next; // private mode or blocked storage: apply for this visit only
        }
        apply(next);
      }}
    >
      <option value="light">Standard Light</option>
      <option value="dark">Dark Mode</option>
    </select>
  );
}
