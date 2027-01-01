import { describe, expect, it } from "vitest";
import { plausibleTags } from "../lib/plausible";

describe("plausibleTags", () => {
  it.each([undefined, "", "  ", "http://plausible.example/js/pa-x.js", "javascript:alert(1)"])(
    "injects nothing for %o",
    (url) => {
      expect(plausibleTags(url)).toEqual([]);
    },
  );

  it("loads the script asynchronously and initializes the queue stub", () => {
    const [loader, init] = plausibleTags(" https://plausible.example/js/pa-x.js ");
    expect(loader).toEqual({
      tag: "script",
      attrs: { async: true, src: "https://plausible.example/js/pa-x.js" },
      injectTo: "head",
    });
    expect(init.children).toContain("plausible.init()");
  });
});
