import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process";
import { createInterface } from "node:readline";

import { imageNames } from "./format.ts";

/**
 * What Lex answers: the text, optionally a tapback name for the user's message,
 * and optionally chart file names (bare names inside Lex's charts directory).
 */
export type LexReply = { text: string; react?: string; images: string[] };

type Waiter = {
  child: ChildProcessWithoutNullStreams;
  resolve: (reply: LexReply) => void;
  reject: (err: Error) => void;
  timer: NodeJS.Timeout;
};

/**
 * One long-lived Lex process, spoken to in JSON lines (see lex/imessage.py).
 * Started on first use and again after any exit, so a crash costs one message,
 * not the bridge. Lex answers in order, one at a time.
 */
export class LexProcess {
  private child?: ChildProcessWithoutNullStreams;
  private waiting = new Map<string, Waiter>();

  constructor(
    private readonly cmd: string,
    private readonly args: string[],
    private readonly cwd: string,
    private readonly timeoutMs = 20 * 60 * 1000,
  ) {}

  private start(): ChildProcessWithoutNullStreams {
    const child = spawn(this.cmd, this.args, {
      cwd: this.cwd,
      stdio: ["pipe", "pipe", "pipe"],
    });
    this.child = child;

    createInterface({ input: child.stdout }).on("line", (line) => {
      let msg: { id?: string; text?: string; react?: string; images?: unknown };
      try {
        msg = JSON.parse(line);
      } catch {
        return; // not protocol; ignore
      }
      const w = msg.id ? this.waiting.get(msg.id) : undefined;
      if (!w || !msg.id) return;
      clearTimeout(w.timer);
      this.waiting.delete(msg.id);
      w.resolve({ text: msg.text ?? "", react: msg.react, images: imageNames(msg.images) });
    });

    // Lex logs to its own file; anything on stderr is a startup error or crash.
    child.stderr.on("data", (d) => process.stderr.write(`[lex] ${d}`));

    child.on("error", (err) => this.failAll(child, err));
    child.on("exit", (code, signal) =>
      this.failAll(child, new Error(`Lex exited (code ${code}, signal ${signal})`)),
    );
    return child;
  }

  private failAll(child: ChildProcessWithoutNullStreams, err: Error) {
    if (this.child === child) this.child = undefined;
    for (const [id, w] of this.waiting) {
      if (w.child !== child) continue; // belongs to a newer process
      clearTimeout(w.timer);
      w.reject(err);
      this.waiting.delete(id);
    }
  }

  ask(id: string, text: string): Promise<LexReply> {
    const child = this.child ?? this.start();
    return new Promise<LexReply>((resolve, reject) => {
      const timer = setTimeout(() => {
        this.waiting.delete(id);
        reject(new Error("Lex timed out"));
        // detach first: the next ask must not be written to a dying process
        if (this.child === child) this.child = undefined;
        child.kill(); // a wedged process is replaced on the next message
      }, this.timeoutMs);
      this.waiting.set(id, { child, resolve, reject, timer });
      child.stdin.write(JSON.stringify({ id, text }) + "\n", (err) => {
        if (err) {
          clearTimeout(timer);
          this.waiting.delete(id);
          reject(err);
        }
      });
    });
  }

  stop() {
    this.child?.kill();
  }
}
