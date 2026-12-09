// Browser storage keys were renamed from `forge` to `scf`. Until 0.2.0, a value stored
// under the old key moves to the new one the first time it is read, so a saved view,
// theme or dismissed banner survives the upgrade. It moves, so a choice cleared later
// (the theme's "system" is no key at all) does not come back from the old key.

export const LEGACY_KEYS: Record<string, string> = {
  "scf.board.savedViews": "forge.board.savedViews",
  "scf.dev-banner.dismissed.v1": "forge.dev-banner.dismissed.v1",
  "scf.walkthrough.v1": "forge.walkthrough.v1",
  "scf-theme": "forge-theme",
};

/** Move the value under `key`'s old name to `key`; a value under `key` wins. */
export function adoptLegacyKey(store: Storage, key: string): void {
  const legacy = LEGACY_KEYS[key];
  const value = legacy ? store.getItem(legacy) : null;
  if (value === null) return;
  if (store.getItem(key) === null) store.setItem(key, value);
  store.removeItem(legacy);
}
