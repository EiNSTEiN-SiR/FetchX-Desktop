import test from "node:test";
import assert from "node:assert/strict";
import { shouldIntercept, hostMatches, extensionOf, streamKind, streamLabel } from "./rules.js";

test("extensionOf", () => {
  assert.equal(extensionOf("a/b/file.ZIP"), "zip");
  assert.equal(extensionOf("https://x.test/a.mp4?token=1"), "mp4");
  assert.equal(extensionOf("noext"), "");
});

test("hostMatches covers subdomains only", () => {
  assert.ok(hostMatches("cdn.example.com", ["example.com"]));
  assert.ok(hostMatches("example.com", ["*.example.com"]));
  assert.ok(!hostMatches("badexample.com", ["example.com"]));
  assert.ok(!hostMatches("x.test", []));
});

test("shouldIntercept defaults to everything over http(s)", () => {
  assert.ok(shouldIntercept({}, { url: "https://x.test/a.bin", fileSize: 10 }).intercept);
  assert.ok(!shouldIntercept({}, { url: "blob:https://x.test/uuid" }).intercept);
  assert.ok(!shouldIntercept({}, { url: "data:text/plain,hi" }).intercept);
  assert.ok(!shouldIntercept({}, { url: "file:///c:/a.zip" }).intercept);
});

test("shouldIntercept honours settings", () => {
  const cfg = { min_size: 1000, exclude_domains: ["skip.test"], extensions: ["zip", ".iso"] };
  assert.ok(shouldIntercept(cfg, { url: "https://x.test/a", filename: "C:\\dl\\a.zip", fileSize: 5000 }).intercept);
  assert.ok(shouldIntercept(cfg, { url: "https://x.test/a", filename: "a.iso", fileSize: -1 }).intercept);
  assert.equal(shouldIntercept(cfg, { url: "https://x.test/a", filename: "a.zip", fileSize: 10 }).reason, "below minimum size");
  assert.equal(shouldIntercept(cfg, { url: "https://cdn.skip.test/a.zip" }).reason, "excluded domain");
  assert.equal(shouldIntercept(cfg, { url: "https://x.test/a.pdf", filename: "a.pdf" }).reason, "extension not selected");
  assert.equal(shouldIntercept({ intercept: false }, { url: "https://x.test/a.zip" }).reason, "disabled");
});

test("finalUrl wins over url", () => {
  const cfg = { exclude_domains: ["final.test"] };
  assert.ok(!shouldIntercept(cfg, { url: "https://ok.test/r", finalUrl: "https://final.test/a" }).intercept);
});

test("stream detection", () => {
  assert.equal(streamKind("https://x.test/v/master.m3u8?sig=1"), "hls");
  assert.equal(streamKind("https://x.test/v/manifest.MPD"), "dash");
  assert.equal(streamKind("https://x.test/v/seg.ts"), "");
  assert.equal(streamLabel("https://cdn.x.test/v/master.m3u8"), "master.m3u8 (cdn.x.test)");
});
