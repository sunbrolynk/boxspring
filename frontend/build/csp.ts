import type { Plugin } from "vite";

// The server's Content-Security-Policy allows scripts and styles only from files, never inline.
const INLINE_SCRIPT = /<script\b(?![^>]*\ssrc\s*=)[^>]*>/i;
const INLINE_HANDLER = /<[^>]*\son[a-z]+\s*=/i;
const INLINE_STYLE = /<style\b|<[^>]*[\s/]style\s*=/i;

export function inlineCode(html: string): string[] {
  const found: string[] = [];
  if (INLINE_SCRIPT.test(html)) found.push("an inline script");
  if (INLINE_HANDLER.test(html)) found.push("an inline event handler");
  if (INLINE_STYLE.test(html)) found.push("an inline style");
  return found;
}

export function noInlineCode(): Plugin {
  return {
    name: "no-inline-code",
    apply: "build",
    enforce: "post",
    generateBundle(_options, bundle) {
      const page = bundle["index.html"];
      if (page?.type !== "asset" || typeof page.source !== "string") {
        this.error("index.html is missing from the build");
      }
      const found = inlineCode(page.source);
      if (found.length > 0) {
        this.error(`index.html has ${found.join(" and ")}, which the server's CSP refuses`);
      }
    },
  };
}
