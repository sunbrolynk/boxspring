import { expect, it } from "vitest";

import { inlineCode } from "./csp";

it("passes a page that loads its script and style from files", () => {
  const page =
    '<!doctype html><html><head><script type="module" crossorigin src="/assets/index-a1.js"></script>' +
    '<link rel="stylesheet" href="/assets/index-b2.css"></head><body><div id="root"></div></body></html>';
  expect(inlineCode(page)).toEqual([]);
});

it.each([
  ["<script>alert(1)</script>", "an inline script"],
  ['<script type="module">import "/x.js"</script>', "an inline script"],
  ["<SCRIPT\ntype=module>x()</SCRIPT>", "an inline script"],
  ["<style>body{}</style>", "an inline style"],
  ['<div style="color:red"></div>', "an inline style"],
])("refuses %s", (html, found) => {
  expect(inlineCode(html)).toEqual([found]);
});
