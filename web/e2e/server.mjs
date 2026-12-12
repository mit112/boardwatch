// Plain JavaScript, typed by server.d.mts: the web project carries no Node type definitions, and one
// file of process handling is not a reason to add them.
import { execFile, spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { promisify } from "node:util";

const REPO = resolve(import.meta.dirname, "../..");
const VENV = join(REPO, ".venv/bin");
const SEED = join(REPO, ".claude/skills/verify/seed_store.py");
const START_DEADLINE_MS = 20_000;

async function freePort() {
  const probe = createServer().listen(0, "127.0.0.1");
  await once(probe, "listening");
  const { port } = probe.address();
  probe.close();
  await once(probe, "close");
  return port;
}

async function waitUntilServing(origin, server, output) {
  const deadline = Date.now() + START_DEADLINE_MS;
  while (Date.now() < deadline && server.exitCode === null) {
    try {
      if ((await fetch(origin)).ok) return;
    } catch {
      // Not listening yet.
    }
    await sleep(50);
  }
  throw new Error(`the viewer did not start:\n${output.join("")}`);
}

export async function startViewer() {
  const store = await mkdtemp(join(tmpdir(), "boardwatch-e2e-"));
  const dropStore = () => rm(store, { recursive: true, force: true });
  try {
    await promisify(execFile)(join(VENV, "python"), [SEED, store], { cwd: REPO });
    const port = await freePort();
    const origin = `http://127.0.0.1:${port}`;
    const args = ["web", "--no-open", "--port", String(port)];
    args.push("--out-root", join(store, "out"), "--queue-root", join(store, "queue"));
    const env = {
      ...process.env,
      BOARDWATCH_CONFIG_DIR: join(store, "config"),
      BOARDWATCH_DATA_DIR: join(store, "data"),
    };
    const server = spawn(join(VENV, "boardwatch"), args, { cwd: REPO, env, stdio: ["ignore", "pipe", "pipe"] });
    const output = [];
    server.stdout.on("data", (chunk) => output.push(chunk));
    server.stderr.on("data", (chunk) => output.push(chunk));
    const exited = once(server, "exit");
    const stop = async () => {
      server.kill("SIGINT");
      await exited;
      await dropStore();
    };
    try {
      await waitUntilServing(origin, server, output);
      const token = (await readFile(join(store, "config/web-token"), "utf8")).trim();
      return { origin, token, url: `${origin}/#${token}`, stop };
    } catch (error) {
      await stop();
      throw error;
    }
  } catch (error) {
    await dropStore();
    throw error;
  }
}
