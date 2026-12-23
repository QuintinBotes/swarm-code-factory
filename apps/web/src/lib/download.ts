/** Saves `blob` to the person's downloads under `filename`. */
export function downloadBlob(blob: Blob, filename: string): void {
  if (typeof document === "undefined") return;
  if (typeof URL === "undefined" || typeof URL.createObjectURL !== "function") {
    return; // jsdom / SSR: no object URLs.
  }
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  URL.revokeObjectURL(url);
}
