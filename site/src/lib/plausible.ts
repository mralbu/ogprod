import type { HtmlTagDescriptor } from "vite";

const PLAUSIBLE_INIT = `
  window.plausible=window.plausible||function(){(plausible.q=plausible.q||[]).push(arguments)},plausible.init=plausible.init||function(i){plausible.o=i||{}};
  plausible.init()
`;

/**
 * Plausible's snippet as `<head>` tags for the Vite build; none when `scriptUrl` is unset, so
 * local dev, forks, and the `ogprod serve` bundle never report. See docs/adr/0016-plausible-analytics.md.
 */
export function plausibleTags(scriptUrl: string | undefined): HtmlTagDescriptor[] {
  const src = (scriptUrl ?? "").trim();
  if (!src.startsWith("https://")) return [];
  return [
    { tag: "script", attrs: { async: true, src }, injectTo: "head" },
    { tag: "script", children: PLAUSIBLE_INIT, injectTo: "head" },
  ];
}
