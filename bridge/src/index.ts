import { lstat, unlink } from "node:fs/promises";
import { homedir } from "node:os";
import { join, resolve } from "node:path";
import { Spectrum, attachment, typing } from "spectrum-ts";
import { imessage } from "@spectrum-ts/imessage";
import {
  chartPath,
  mask,
  normalizeSender,
  parseAllowlist,
  splitText,
  tapbackEmoji,
} from "./format.ts";
import { LexProcess, type LexReply } from "./lex.ts";

// Fail closed: with no allowlist anyone registered on the Photon project could
// talk to an agent that has market-data and web tools behind it.
const allowed = parseAllowlist(process.env.ALLOWED_SENDERS);
if (allowed.size === 0) {
  console.error("ALLOWED_SENDERS is empty — refusing to start. Set it in bridge/.env.");
  process.exit(1);
}

const repoRoot = resolve(import.meta.dirname, "../..");
const lex = new LexProcess(
  process.env.LEX_PYTHON ?? resolve(repoRoot, ".venv/bin/python"),
  ["-m", "lex.imessage"],
  repoRoot,
);

// Where lex/charts.py writes chart images (LEX_HOME, as Lex resolves it).
const chartsDir = join(process.env.LEX_HOME ?? join(homedir(), ".lex"), "charts");
const MAX_CHART_BYTES = 10 * 1024 * 1024;

const app = await Spectrum({
  projectId: process.env.PROJECT_ID!,
  projectSecret: process.env.PROJECT_SECRET!,
  providers: [imessage.config()],
});

const IGNORED = new Set(["read", "reaction", "typing"]);
const seen = new Set<string>();
const TYPING_EVERY_MS = 7000;

function firstTime(id: string): boolean {
  if (seen.has(id)) return false;
  seen.add(id);
  if (seen.size > 500) seen.delete(seen.values().next().value!);
  return true;
}

/**
 * Send one chart image, best effort: the text has already gone, and a failed
 * image must never turn into a failed reply. Only regular files inside the
 * charts directory are sent, and each is deleted afterwards.
 */
async function sendChart(space: any, name: string) {
  const path = chartPath(chartsDir, name);
  if (!path) {
    console.warn("[bridge] refused chart with an unexpected name");
    return;
  }
  try {
    const info = await lstat(path);
    if (!info.isFile() || info.size === 0 || info.size > MAX_CHART_BYTES) {
      throw new Error(`not a sendable file (${info.size} bytes)`);
    }
    await space.send(attachment(path, { mimeType: "image/png", name: "chart.png" }));
  } catch (err) {
    console.warn(`[bridge] chart ${name} not sent:`, (err as Error).message);
  } finally {
    await unlink(path).catch(() => {});
  }
}

async function handle(space: any, message: any) {
  const text: string = message.content.text;
  const nudge = () => space.send(typing()).catch(() => {});
  void nudge();
  const ticker = setInterval(nudge, TYPING_EVERY_MS);
  let reply: LexReply;
  try {
    reply = await lex.ask(message.id, text);
  } catch (err) {
    console.error(`[bridge] lex failed for ${message.id}:`, (err as Error).message);
    reply = {
      text: "I couldn't reach my research engine just now. Please try again in a minute.",
      images: [],
    };
  } finally {
    clearInterval(ticker);
  }
  // Tapback first, best effort: a failed reaction must never cost the answer.
  const emoji = tapbackEmoji(reply.react);
  if (emoji) {
    await message.react?.(emoji).catch((err: Error) =>
      console.warn(`[bridge] reaction failed for ${message.id}:`, err.message),
    );
  }
  for (const part of splitText(reply.text)) await space.send(part);
  for (const name of reply.images) await sendChart(space, name);
}

console.log(`[bridge] up — ${allowed.size} allowed sender(s)`);

for await (const [space, message] of app.messages) {
  const m = message as any;
  const type: string = m.content?.type;
  if (IGNORED.has(type) || !m.id || !firstTime(m.id)) continue;

  const sender = normalizeSender(String(m.sender?.id ?? ""));
  if (!allowed.has(sender)) {
    console.warn(`[bridge] dropped ${type} from non-allowlisted sender ${mask(sender)}`);
    continue;
  }
  if ((space as any).type !== "dm") {
    console.warn("[bridge] dropped non-DM message");
    continue;
  }
  console.log(`[bridge] ${type} from ${mask(sender)} (${m.id})`);

  // Read receipts are never automatic: without this the sender only ever sees
  // "Delivered". iMessage marks the whole chat read. Only allowlisted senders
  // get one, so a stranger can't use us to confirm the number is live.
  void m.read?.().catch((err: Error) =>
    console.warn(`[bridge] read receipt failed for ${m.id}:`, err.message),
  );

  if (type !== "text") {
    void (space as any).send("I can only read text messages for now.").catch(() => {});
    continue;
  }
  void handle(space, m).catch((err) =>
    console.error("[bridge] handler error:", (err as Error).message),
  );
}

for (const sig of ["SIGINT", "SIGTERM"] as const) {
  process.on(sig, () => {
    lex.stop();
    process.exit(0);
  });
}
