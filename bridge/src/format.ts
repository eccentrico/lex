/**
 * Split a reply into message-sized parts. Photon documents no maximum length,
 * so stay conservative and break on paragraph, then line, then sentence, then
 * space boundaries before resorting to a hard cut.
 */
export function splitText(text: string, max = 1500): string[] {
  const out: string[] = [];
  let rest = text.trim();
  while (rest.length > max) {
    const window = rest.slice(0, max);
    let cut = -1;
    for (const sep of ["\n\n", "\n", ". ", " "]) {
      const i = window.lastIndexOf(sep);
      if (i >= max * 0.4) {
        cut = i + (sep === ". " ? 1 : 0);
        break;
      }
    }
    if (cut === -1) cut = max;
    out.push(rest.slice(0, cut).trim());
    rest = rest.slice(cut).trim();
  }
  if (rest) out.push(rest);
  return out;
}

/** Allowlist entries: comma separated, phone numbers or emails, case-insensitive. */
export function parseAllowlist(raw: string | undefined): Set<string> {
  return new Set(
    (raw ?? "")
      .split(",")
      .map((s) => normalizeSender(s))
      .filter(Boolean),
  );
}

export function normalizeSender(id: string): string {
  return id.trim().toLowerCase().replace(/[\s()-]/g, "");
}

/** Last four characters only — enough to tell senders apart in a log. */
export function mask(id: string): string {
  return id.length <= 4 ? "****" : `…${id.slice(-4)}`;
}

/** iMessage's native tapbacks, by the names lex/imessage.py (REACTIONS) uses. */
const TAPBACKS: Record<string, string> = {
  love: "❤️",
  like: "👍",
  dislike: "👎",
  laugh: "😂",
  emphasize: "‼️",
  question: "❓",
};

/** The emoji for a tapback name, or undefined for anything unrecognised. */
export function tapbackEmoji(kind: unknown): string | undefined {
  return typeof kind === "string" && Object.hasOwn(TAPBACKS, kind) ? TAPBACKS[kind] : undefined;
}
