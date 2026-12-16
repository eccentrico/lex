import { test } from "node:test";
import assert from "node:assert/strict";
import { mask, normalizeSender, parseAllowlist, splitText, tapbackEmoji } from "./format.ts";

test("short text is one part", () => {
  assert.deepEqual(splitText("hello"), ["hello"]);
});

test("long text splits on paragraphs, loses nothing, respects the limit", () => {
  const para = "word ".repeat(60).trim(); // ~300 chars
  const text = Array.from({ length: 12 }, () => para).join("\n\n");
  const parts = splitText(text, 1000);
  assert.ok(parts.length > 1);
  assert.ok(parts.every((p) => p.length <= 1000));
  assert.equal(parts.join(" ").replace(/\s+/g, " "), text.replace(/\s+/g, " "));
});

test("text with no break points is hard-cut", () => {
  const parts = splitText("x".repeat(2500), 1000);
  assert.deepEqual(parts.map((p) => p.length), [1000, 1000, 500]);
});

test("allowlist normalises spaces, case and punctuation", () => {
  const set = parseAllowlist(" +91 987-654 3210 , Me@Example.com ,");
  assert.ok(set.has(normalizeSender("+919876543210")));
  assert.ok(set.has("me@example.com"));
  assert.equal(set.size, 2);
});

test("empty or missing allowlist is empty", () => {
  assert.equal(parseAllowlist(undefined).size, 0);
  assert.equal(parseAllowlist(" , ").size, 0);
});

test("mask shows only the tail", () => {
  assert.equal(mask("+919876543210"), "…3210");
  assert.equal(mask("ab"), "****");
});

test("tapback names map to iMessage's native emoji, anything else to nothing", () => {
  assert.equal(tapbackEmoji("like"), "👍");
  assert.equal(tapbackEmoji("emphasize"), "‼️");
  assert.equal(tapbackEmoji("question"), "❓");
  for (const bad of ["thumbs", "", "constructor", "__proto__", undefined, null, 5]) {
    assert.equal(tapbackEmoji(bad), undefined);
  }
});
