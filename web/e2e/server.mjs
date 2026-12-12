// Plain JavaScript, typed by server.d.mts: the web project carries no Node type definitions, and one
// file of process handling is not a reason to add them.
import { execFile, spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { promisify } from "node:util";

const REPO = resolve(import.meta.dirname, "../..");
const VENV = join(REPO, ".venv/bin");
const SEED = join(REPO, ".claude/skills/verify/seed_store.py");
const START_DEADLINE_MS = 20_000;

/** The URL the command prints once its socket is bound: the only proof the port is THIS server's. */
function printedUrl(server) {
  return new Promise((found, failed) => {
    let output = "";
    const fail = (why) => failed(new Error(`the viewer did not start (${why}):\n${output}`));
    const timer = setTimeout(() => fail("timed out"), START_DEADLINE_MS);
    const read = (chunk) => {
      output += chunk;
      const url = /http:\/\/127\.0\.0\.1:\d+\/#[\w-]+(?=\s)/.exec(output)?.[0];
      if (url === undefined) return;
      clearTimeout(timer);
      found(new URL(url));
    };
    server.stdout.on("data", read);
    server.stderr.on("data", read);
    server.once("exit", (code) => {
      clearTimeout(timer);
      fail(`exit ${code}`);
    });
  });
}

export async function startViewer() {
  const store = await mkdtemp(join(tmpdir(), "boardwatch-e2e-"));
  const dropStore = () => rm(store, { recursive: true, force: true });
  try {
    await promisify(execFile)(join(VENV, "python"), [SEED, store], { cwd: REPO });
    const args = ["web", "--no-open", "--port", "0"];
    args.push("--out-root", join(store, "out"), "--queue-root", join(store, "queue"));
    const env = {
      ...process.env,
      PYTHONUNBUFFERED: "1",
      // The browser runs in UTC too; otherwise the two disagree about "today" for part of each day.
      TZ: "UTC",
      BOARDWATCH_CONFIG_DIR: join(store, "config"),
      BOARDWATCH_DATA_DIR: join(store, "data"),
    };
    // Playwright sets it for its workers, and it would put colour codes inside the printed URL.
    delete env.FORCE_COLOR;
    const server = spawn(join(VENV, "boardwatch"), args, { cwd: REPO, env, stdio: ["ignore", "pipe", "pipe"] });
    const exited = once(server, "exit");
    const stop = async () => {
      server.kill("SIGINT");
      await exited;
      await dropStore();
    };
    try {
      const url = await printedUrl(server);
      return { origin: url.origin, token: url.hash.slice(1), url: url.href, stop };
    } catch (error) {
      await stop();
      throw error;
    }
  } catch (error) {
    await dropStore();
    throw error;
  }
}
