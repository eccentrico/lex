import { test } from "node:test";
import assert from "node:assert/strict";
import { LexProcess } from "./lex.ts";

const FAKE = process.env.FAKE_LEX!;
const make = (timeout = 5000) => new LexProcess("python3", [FAKE], process.cwd(), timeout);

test("round trip, ignoring non-protocol stdout", { skip: !FAKE }, async () => {
  const lex = make();
  assert.equal(await lex.ask("1", "hi"), "re: hi");
  assert.equal(await lex.ask("2", "again"), "re: again");
  lex.stop();
});

test("a crash rejects the pending ask and the next ask restarts Lex", { skip: !FAKE }, async () => {
  const lex = make();
  await assert.rejects(lex.ask("1", "crash"), /Lex exited/);
  assert.equal(await lex.ask("2", "back"), "re: back");
  lex.stop();
});

test("a hang times out and the next ask gets a fresh process", { skip: !FAKE }, async () => {
  const lex = make(400);
  await assert.rejects(lex.ask("1", "hang"), /timed out/);
  assert.equal(await lex.ask("2", "ok"), "re: ok");
  lex.stop();
});
