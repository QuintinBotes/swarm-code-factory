import axe from "axe-core";

/**
 * The ids of the serious and critical axe violations on the rendered page. jsdom has
 * no layout or styles, so contrast in each theme is checked by `e2e/v2.spec.ts`.
 */
export async function seriousAxeViolations(): Promise<string[]> {
  const { violations } = await axe.run(document.body, {
    rules: { "color-contrast": { enabled: false } },
  });
  return violations
    .filter(({ impact }) => impact === "serious" || impact === "critical")
    .map(({ id }) => id);
}
