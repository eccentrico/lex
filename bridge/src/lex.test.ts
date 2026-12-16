import { test } from "node:test";
import assert from "node:assert/strict";
import { LexProcess } from "./lex.ts";

// Defaults to the in-repo stand-in, so these run under a plain `pnpm test`.
const FAKE = process.env.FAKE_LEX ?? new URL("../test/fake_lex.py", import.meta.url).pathname;
const make = (timeout = 5000) => new LexProcess("python3", [FAKE], process.cwd(), timeout);

test("round trip, ignoring non-protocol stdout", async () => {
  const lex = make();
  assert.deepEqual(await lex.ask("1", "hi"), { text: "re: hi", react: undefined, images: [] });
  assert.equal((await lex.ask("2", "again")).text, "re: again");
  lex.stop();
});

test("a crash rejects the pending ask and the next ask restarts Lex", async () => {
  const lex = make();
  await assert.rejects(lex.ask("1", "crash"), /Lex exited/);
  assert.equal((await lex.ask("2", "back")).text, "re: back");
  lex.stop();
});

test("a hang times out and the next ask gets a fresh process", async () => {
  const lex = make(400);
  await assert.rejects(lex.ask("1", "hang"), /timed out/);
  assert.equal((await lex.ask("2", "ok")).text, "re: ok");
  lex.stop();
});

test("a tapback chosen by Lex travels with the reply", async () => {
  const lex = make();
  assert.deepEqual(await lex.ask("1", "react:like"), { text: "re: react:like", react: "like", images: [] });
  lex.stop();
});

test("chart file names travel with the reply, capped, strings only", async () => {
  const lex = make();
  const one = await lex.ask("1", "images:ITC-0123456789.png");
  assert.deepEqual(one.images, ["ITC-0123456789.png"]);
  const many = await lex.ask("2", "images:a-0123456789.png,b-0123456789.png,c-0123456789.png,d-0123456789.png");
  assert.equal(many.images.length, 3);
  assert.deepEqual((await lex.ask("3", "images-junk")).images, []); // not a list: ignored
  lex.stop();
});
