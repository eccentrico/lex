import { resolve } from "node:path";
import { Spectrum, typing } from "spectrum-ts";
import { imessage } from "@spectrum-ts/imessage";
import { mask, normalizeSender, parseAllowlist, splitText, tapbackEmoji } from "./format.ts";
import { LexProcess } from "./lex.ts";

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

async function handle(space: any, message: any) {
  const text: string = message.content.text;
  const nudge = () => space.send(typing()).catch(() => {});
  void nudge();
  const ticker = setInterval(nudge, TYPING_EVERY_MS);
  let reply: { text: string; react?: string };
  try {
    reply = await lex.ask(message.id, text);
  } catch (err) {
    console.error(`[bridge] lex failed for ${message.id}:`, (err as Error).message);
    reply = { text: "I couldn't reach my research engine just now. Please try again in a minute." };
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
