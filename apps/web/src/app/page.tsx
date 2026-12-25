import Link from "next/link";
import { connection } from "next/server";
import { Suspense } from "react";

import { config } from "@/lib/config";

type Ready = { status: "ok" | "unavailable"; database: "ok" | "unreachable" };

async function readApi(): Promise<Ready | null> {
  await connection();
  try {
    const res = await fetch(`${config.apiUrl}/healthz/ready`, {
      cache: "no-store",
      signal: AbortSignal.timeout(3000),
    });
    return (await res.json()) as Ready;
  } catch {
    return null;
  }
}

async function ApiStatus() {
  const ready = await readApi();
  if (ready === null) {
    return (
      <p>
        <span aria-hidden>○</span> API unreachable at <code>{config.apiUrl}</code>. Start it with{" "}
        <code>uv run intake-api</code> in <code>apps/api</code>.
      </p>
    );
  }
  return (
    <p>
      <span aria-hidden>{ready.status === "ok" ? "●" : "◐"}</span> API{" "}
      {ready.status === "ok" ? "ready" : "up, database unreachable"}
    </p>
  );
}

export default function Home() {
  return (
    <main className="mx-auto flex w-full max-w-prose flex-col gap-4 px-6 py-16">
      <h1 className="text-title font-semibold tracking-tight">Intake</h1>
      <p className="text-muted">Local development build. Screens arrive with the S1 prototype.</p>
      <Suspense
        fallback={
          <p role="status" className="text-muted">
            Checking the API…
          </p>
        }
      >
        <ApiStatus />
      </Suspense>
      <p>
        <Link href="/documents">Documents and their results</Link>
      </p>
    </main>
  );
}
