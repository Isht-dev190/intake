/**
 * Fix the static export's per-segment prefetch files on Windows (follow-up 126).
 *
 * The client router asks a static host for `<route>/__next.<segment path with "/" as ".">.txt`,
 * for example `runs/__next.runs.__PAGE__.txt` (next's `convertSegmentPathToStaticExportFilename`).
 * On Windows, Next.js 16.5.3's export builds that name from a `path.relative` result, which uses
 * `\`, so only the forward slashes become dots and the file lands at
 * `runs/__next.runs/__PAGE__.txt` instead: every prefetch is a 404 and a console error on a
 * static host. On Linux (CI, the 8.0 deploys) the export already writes the flat names and this
 * finds nothing to move.
 *
 * `flattenSegmentFiles(outDir)` moves each file under a directory named `__next.*` to the flat
 * name the client asks for and removes the emptied directory. It refuses to overwrite a file.
 */
import { existsSync, readdirSync, renameSync, rmSync, statSync } from "node:fs";
import { join, relative, sep } from "node:path";

const PREFIX = "__next.";

function filesUnder(dir) {
  const out = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) out.push(...filesUnder(path));
    else out.push(path);
  }
  return out;
}

/** Returns the moves made, as `[from, to]` paths relative to `outDir` with `/` separators. */
export function flattenSegmentFiles(outDir) {
  const moves = [];
  const visit = (dir) => {
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
      if (!entry.isDirectory()) continue;
      const path = join(dir, entry.name);
      if (!entry.name.startsWith(PREFIX)) {
        visit(path);
        continue;
      }
      for (const file of filesUnder(path)) {
        const rest = relative(path, file).split(sep).join(".");
        const target = join(dir, `${entry.name}.${rest}`);
        if (existsSync(target)) {
          throw new Error(`showcase segments: ${target} exists already; not overwriting it`);
        }
        renameSync(file, target);
        moves.push([relative(outDir, file), relative(outDir, target)].map((p) => p.split(sep).join("/")));
      }
      rmSync(path, { recursive: true });
    }
  };
  if (existsSync(outDir) && statSync(outDir).isDirectory()) visit(outDir);
  return moves;
}
