/**
 * A real listening socket for the web tests (follow-up 131). Without a session the web server
 * falls back to the API's dev tenant only while this process listens on loopback only
 * (src/lib/bind.ts reads the process's own listening sockets), so a test file that exercises
 * that fallback listens on 127.0.0.1, as `pnpm dev` does, for its whole run
 * (`listenOnLoopbackForTheFile`). One test in the whole run opens a second, wider listener
 * (`whileListeningOn`, in scripts/auth.test.mjs); every other negative test stands in a
 * `ProcessView` for this process instead (`globalThis.__intakeBind`), so a test run opens a
 * public listener once.
 */
import { createServer } from "node:http";
import { after, before } from "node:test";

function listen(host) {
  const server = createServer((_, res) => res.end());
  return new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, host, () => resolve(server));
  });
}

function close(server) {
  return new Promise((resolve) => server.close(() => resolve()));
}

/** Listen on 127.0.0.1 from before the file's first test until after its last. */
export function listenOnLoopbackForTheFile() {
  let server;
  before(async () => {
    server = await listen("127.0.0.1");
  });
  after(async () => {
    if (server !== undefined) await close(server);
  });
}

/** Run `body` while this process also listens on `host` (for example 0.0.0.0). */
export async function whileListeningOn(host, body) {
  const server = await listen(host);
  try {
    return await body();
  } finally {
    await close(server);
  }
}
