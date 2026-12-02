// @vitest-environment happy-dom
import { describe, expect, it, vi } from "vitest";
import { outboundEventName, sanitizeReferrer, selectionToPath } from "../lib/analytics";
import type { EntitySelection } from "../types/data";

const SITE = "https://mralbu.github.io/ogprod/";

describe("selectionToPath", () => {
  const cases: [EntitySelection, string | null, string][] = [
    [{ kind: "overview" }, null, "/"],
    [{ kind: "overview" }, "brazil", "/brazil"],
    [{ kind: "basin", source: "brazil", basin: "Santos" }, "brazil", "/brazil/basin/Santos"],
    [{ kind: "field", source: "brazil", id: "BÚZIOS" }, null, "/brazil/field/B%C3%9AZIOS"],
    [{ kind: "facility", source: "norway", id: "A/B?c" }, null, "/norway/facility/A%2FB%3Fc"],
    [{ kind: "well", source: "mexico", id: "  " }, null, "/mexico/well/-"],
  ];

  it.each(cases)("maps %o (source=%s) to %s", (selection, source, expected) => {
    expect(selectionToPath(selection, source)).toBe(expected);
  });

  it("never leaks a query string, fragment, or extra path segment", () => {
    const nasty = ["a?b=c", "x#y", "p/q", "&=%", "../.."];
    for (const id of nasty) {
      for (const kind of ["field", "facility", "well"] as const) {
        const path = selectionToPath({ kind, source: id, id }, null);
        expect(path).not.toMatch(/[?#&]/);
        expect(path.split("/")).toHaveLength(4);
      }
      const basin = selectionToPath({ kind: "basin", source: id, basin: id }, null);
      expect(basin).not.toMatch(/[?#&]/);
      expect(basin.split("/")).toHaveLength(4);
    }
  });
});

describe("outboundEventName", () => {
  it.each([
    ["https://huggingface.co/datasets/mralbu/ogprod", "outbound/huggingface"],
    ["https://github.com/mralbu/ogprod", "outbound/github"],
    ["https://mralbu.github.io/ogprod/llms.txt", "outbound/llms-txt"],
    ["./llms.txt", "outbound/llms-txt"],
    ["https://www.gov.br/anp", "outbound/source-docs"],
    ["https://www.sodir.no/en/", "outbound/source-docs"],
  ])("classifies %s as %s", (href, expected) => {
    expect(outboundEventName(href, SITE)).toBe(expected);
  });

  it.each([
    "https://mralbu.github.io/ogprod/?entity=field:brazil/X",
    "https://mralbu.github.io/ogprod/data/meta.json",
    "#",
    "mailto:someone@example.com",
    "javascript:void(0)",
  ])("ignores %s", (href) => {
    expect(outboundEventName(href, SITE)).toBeNull();
  });

  it("does not treat look-alike hosts as GitHub or Hugging Face", () => {
    expect(outboundEventName("https://notgithub.com/x", SITE)).toBe("outbound/source-docs");
    expect(outboundEventName("https://huggingface.co.evil.io/x", SITE)).toBe(
      "outbound/source-docs",
    );
  });
});

describe("initAnalytics ad-blocker stub handling", () => {
  it("disables analytics and drops pending hits when load fires without window.goatcounter.count", async () => {
    vi.resetModules();
    document.head.innerHTML = "";
    delete window.goatcounter;

    const mod = await import("../lib/analytics");
    mod.trackPageview("/brazil");
    mod.initAnalytics("https://example.goatcounter.com/count");
    mod.trackEvent("export/csv");

    const script = document.head.querySelector("script");
    expect(script).not.toBeNull();
    script!.dispatchEvent(new Event("load"));

    // Even if window.goatcounter is later defined, analytics stays disabled for this session.
    const countSpy = vi.fn();
    window.goatcounter = { count: countSpy };
    mod.trackPageview("/norway");
    expect(countSpy).not.toHaveBeenCalled();
  });
});

describe("referrer sanitization and SPA pageview referrer clearing", () => {
  it("strips query strings, fragments, and same-origin URLs from referrer", () => {
    expect(sanitizeReferrer("https://news.ycombinator.com/item?id=12345#top", SITE)).toBe(
      "https://news.ycombinator.com/item",
    );
    expect(sanitizeReferrer("https://mralbu.github.io/ogprod/?entity=field:brazil/X", SITE)).toBe(
      "",
    );
    expect(sanitizeReferrer("", SITE)).toBe("");
    expect(sanitizeReferrer("not-a-url", SITE)).toBe("");
  });

  it("sends sanitized initial referrer only on first pageview and clears referrer thereafter", async () => {
    vi.resetModules();
    document.head.innerHTML = "";
    const appendSpy = vi.spyOn(document.head, "appendChild").mockImplementation((node) => node);
    const countSpy = vi.fn();
    window.goatcounter = { count: countSpy };
    Object.defineProperty(document, "referrer", {
      configurable: true,
      value: "https://example.org/post?utm_source=secret&token=abc",
    });

    try {
      const mod = await import("../lib/analytics");
      mod._resetAnalyticsForTests();
      mod.initAnalytics("https://example.goatcounter.com/count");

      mod.trackPageview("/brazil");
      mod.trackPageview("/brazil/field/BUZIOS");
      mod.trackEvent("export/csv");

      expect(countSpy).toHaveBeenCalledTimes(3);
      expect(countSpy).toHaveBeenNthCalledWith(1, {
        path: "/brazil",
        referrer: "https://example.org/post",
      });
      expect(countSpy).toHaveBeenNthCalledWith(2, {
        path: "/brazil/field/BUZIOS",
        referrer: "",
      });
      expect(countSpy).toHaveBeenNthCalledWith(3, {
        path: "export/csv",
        title: "export/csv",
        referrer: "",
        event: true,
      });
    } finally {
      appendSpy.mockRestore();
    }
  });
});
