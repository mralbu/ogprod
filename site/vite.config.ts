import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import type { Plugin } from "vite";
import { defineConfig } from "vitest/config";
import { plausibleTags } from "./src/lib/plausible";

const SITE_ROOT = path.dirname(fileURLToPath(import.meta.url));

function exposeLlmsTxt(): Plugin {
  let outDir = "dist";
  let base = "/";
  const sourcePath = () => path.resolve(SITE_ROOT, "public/data/llms.txt");

  return {
    name: "ogprod-expose-llms-txt",
    configResolved(config) {
      outDir = path.resolve(config.root, config.build.outDir);
      base = config.base.endsWith("/") ? config.base : `${config.base}/`;
    },
    configureServer(server) {
      server.middlewares.use((req, res, next) => {
        const pathname = (req.url ?? "").split("?", 1)[0];
        if (pathname === `${base}llms.txt` || pathname === "/llms.txt") {
          const src = sourcePath();
          if (fs.existsSync(src)) {
            res.setHeader("Content-Type", "text/markdown; charset=utf-8");
            res.end(fs.readFileSync(src, "utf-8"));
            return;
          }
        }
        next();
      });
    },
    closeBundle() {
      const src = sourcePath();
      if (fs.existsSync(src) && fs.existsSync(outDir)) {
        fs.copyFileSync(src, path.join(outDir, "llms.txt"));
      }
    },
  };
}

function normalizeSiteUrl(raw: string | undefined): string {
  const cleaned = (raw ?? "").trim();
  if (!cleaned || (!cleaned.startsWith("http://") && !cleaned.startsWith("https://"))) {
    return "";
  }
  return cleaned.replace(/\/+$/, "") + "/";
}

function escapeXml(value: string): string {
  return value.replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
}

function siteMetadataPlugin(): Plugin {
  let outDir = "dist";
  const siteUrl = normalizeSiteUrl(process.env.VITE_SITE_URL);
  const googleVerification = (process.env.VITE_GOOGLE_SITE_VERIFICATION ?? "").trim();

  return {
    name: "ogprod-site-metadata",
    configResolved(config) {
      outDir = path.resolve(config.root, config.build.outDir);
    },
    transformIndexHtml() {
      if (!siteUrl) return [];
      return [
        { tag: "link", attrs: { rel: "canonical", href: siteUrl }, injectTo: "head" },
        { tag: "meta", attrs: { property: "og:url", content: siteUrl }, injectTo: "head" },
        {
          tag: "meta",
          attrs: { property: "og:image", content: `${siteUrl}og-image.png` },
          injectTo: "head",
        },
      ];
    },
    closeBundle() {
      if (!fs.existsSync(outDir)) return;
      if (siteUrl) {
        const sitemap = [
          '<?xml version="1.0" encoding="UTF-8"?>',
          '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
          "  <url>",
          `    <loc>${escapeXml(siteUrl)}</loc>`,
          "    <changefreq>weekly</changefreq>",
          "  </url>",
          "  <url>",
          `    <loc>${escapeXml(`${siteUrl}llms.txt`)}</loc>`,
          "    <changefreq>weekly</changefreq>",
          "  </url>",
          "</urlset>",
          "",
        ].join("\n");
        fs.writeFileSync(path.join(outDir, "sitemap.xml"), sitemap, "utf-8");
      }
      if (/^google[0-9a-f]+\.html$/i.test(googleVerification)) {
        fs.writeFileSync(
          path.join(outDir, googleVerification),
          `google-site-verification: ${googleVerification}\n`,
          "utf-8",
        );
      }
    },
  };
}

function plausiblePlugin(): Plugin {
  return {
    name: "ogprod-plausible",
    transformIndexHtml: () => plausibleTags(process.env.VITE_PLAUSIBLE_SCRIPT_URL),
  };
}

export default defineConfig({
  base: process.env.VITE_BASE_PATH ?? "/",
  plugins: [react(), tailwindcss(), exposeLlmsTxt(), siteMetadataPlugin(), plausiblePlugin()],
  build: {
    target: "es2022",
    sourcemap: false,
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id.includes("node_modules/maplibre-gl") || id.includes("node_modules/pmtiles")) {
            return "maplibre";
          }
          if (id.includes("node_modules/echarts") || id.includes("node_modules/zrender")) {
            return "echarts";
          }
          return undefined;
        },
      },
    },
  },
  test: {
    environment: "node",
    include: ["src/__tests__/**/*.test.{ts,tsx}"],
  },
});
