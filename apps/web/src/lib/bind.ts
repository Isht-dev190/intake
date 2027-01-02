/**
 * Whether this web server listens on loopback only (follow-up 131). Without a session the web
 * server calls the API from 127.0.0.1 with no credential, so the API serves its dev tenant to
 * whoever reached this server. The Host allowlist (`isLocalHost`) stops DNS rebinding, but the
 * client sets Host: a LAN or tailnet peer that sends `Host: localhost` passes it whenever Next.js
 * listens on another interface (`next dev -H 0.0.0.0`, no `-H` at all, a published container
 * port). Neither the proxy nor a route handler can see the TCP peer, so the web server checks its
 * own listening sockets instead, and falls back to the dev tenant only while every one of them
 * is a loopback address. `pnpm dev` and `pnpm start` bind to 127.0.0.1 (package.json), so they
 * pass; anything else needs a session (`INTAKE_WEB_REQUIRE_SIGN_IN=1` to serve beyond loopback).
 *
 * The sockets come from Node's `process._getActiveHandles()`, which has no documented
 * replacement that returns the handles. When it is missing, or lists no TCP listener at all (a
 * worker thread), the answer is "not loopback" (fails closed). What it can't see: a listener
 * that was `unref()`ed is left out of the list, so an unref'd wider listener next to a ref'd
 * loopback one reads as loopback (Next.js unrefs neither of its own); and anything in front of
 * a loopback server (a reverse proxy, `ssh -L`, `tailscale serve`, which can also rewrite Host)
 * is another process's socket. Those are residual risks (docs/security/threat-model.md).
 *
 * Next.js's experimental Switchyard (16.5) puts its own listener, a separate binary, in front of
 * a Node server it binds to `127.0.0.1:0`, so this process's sockets look loopback whatever
 * Switchyard listens on. The answer is "not loopback" whenever it may be on: the CLI flag
 * `--experimental-new-server` in this process's argv (`next start`), the env switch, a binary
 * override, a child process whose file names switchyard, and (belt and braces: Next gives it to
 * the Switchyard child only) the token.
 *
 * Server-side only, and no imports, so the proxy can use it.
 */

type Handle = {
  listening?: unknown;
  address?: unknown;
  spawnfile?: unknown;
  pid?: unknown;
};

// next/dist/server/lib/switchyard-env.js and cli/next-start.js (Next.js 16.5.3).
const SWITCHYARD_FLAG = "--experimental-new-server";
const SWITCHYARD_SWITCH = "__NEXT_EXPERIMENTAL_SWITCHYARD"; // "1" turns it on
const SWITCHYARD_BINARY = "__NEXT_EXPERIMENTAL_SWITCHYARD_BINARY";
const SWITCHYARD_TOKEN = "__NEXT_PRIVATE_SWITCHYARD_TOKEN";

const IPV4 = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/;

/** A loopback IP address as `server.address()` writes it: 127.0.0.0/8, ::1, ::ffff:127.x.x.x. */
export function isLoopbackAddress(address: string): boolean {
  const lower = address.toLowerCase();
  if (lower === "::1" || lower === "0:0:0:0:0:0:0:1") return true;
  const v4 = lower.startsWith("::ffff:") ? lower.slice("::ffff:".length) : lower;
  const match = IPV4.exec(v4);
  return match !== null && match.slice(1).every((part) => Number(part) <= 255) && match[1] === "127";
}

/** What `loopbackBind` looks at, so a test can hand it one. */
export type ProcessView = {
  /** Listening servers: an IP for a TCP listener, a path for a pipe or Unix socket; null when
   * Node can't say. */
  listeners: (string | { address: string })[] | null;
  /** The files this process's child processes run. */
  children: string[];
  argv: readonly string[];
  env: Record<string, string | undefined>;
};

/** This process, as Node reports it now. */
export function processView(handles: () => unknown[] | undefined = activeHandles): ProcessView {
  const all = handles();
  const listeners: (string | { address: string })[] = [];
  const children: string[] = [];
  for (const handle of Array.isArray(all) ? all : []) {
    if (typeof handle !== "object" || handle === null) continue;
    const h = handle as Handle;
    if (typeof h.spawnfile === "string" && typeof h.pid === "number") children.push(h.spawnfile);
    if (h.listening !== true || typeof h.address !== "function") continue;
    const address: unknown = (h.address as () => unknown).call(handle);
    if (typeof address === "string") listeners.push(address);
    else if (typeof address === "object" && address !== null) {
      const ip = (address as { address?: unknown }).address;
      if (typeof ip === "string") listeners.push({ address: ip });
    }
  }
  return {
    listeners: Array.isArray(all) ? listeners : null,
    children,
    argv: process.argv,
    env: process.env,
  };
}

function activeHandles(): unknown[] | undefined {
  const probe = (process as unknown as { _getActiveHandles?: () => unknown[] })._getActiveHandles;
  return typeof probe === "function" ? probe.call(process) : undefined;
}

/** Whether Switchyard may be in front of this server (see above). */
export function switchyardMayBeOn(view: ProcessView): boolean {
  const { argv, env, children } = view;
  return (
    argv.includes(SWITCHYARD_FLAG) ||
    env[SWITCHYARD_SWITCH] === "1" ||
    (env[SWITCHYARD_BINARY] ?? "") !== "" ||
    (env[SWITCHYARD_TOKEN] ?? "") !== "" ||
    children.some((file) => /switchyard/i.test(file.split(/[\\/]/).pop() ?? ""))
  );
}

/**
 * True only when Switchyard is not in play, this server listens on at least one TCP address,
 * and every TCP address it listens on is loopback. A pipe or Unix socket is local by nature and
 * is not counted either way.
 */
export function loopbackBind(view: ProcessView = processView()): boolean {
  if (switchyardMayBeOn(view)) return false;
  if (view.listeners === null) return false;
  const tcp = view.listeners.filter((entry) => typeof entry !== "string");
  return tcp.length > 0 && tcp.every((entry) => isLoopbackAddress(entry.address));
}
