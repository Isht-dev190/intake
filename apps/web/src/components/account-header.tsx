import Link from "next/link";

import { AccountMenu } from "@/components/account-menu";
import { readAccount } from "@/lib/account";

function SignInLink({ note }: { note?: string }) {
  return (
    <span className="flex items-baseline gap-2">
      {note ? <span className="text-small text-muted">{note}</span> : null}
      <Link href="/sign-in">Sign in</Link>
    </span>
  );
}

/**
 * The header's account area: a Sign in link, or the signed-in account's menu with Sign out. The
 * read (GET /whoami with the session's own token, never a redirect) is `readAccount` in
 * lib/account.ts.
 */
export async function AccountHeader() {
  const state = await readAccount();
  switch (state.kind) {
    case "signed_out":
      return <SignInLink />;
    case "ended":
      return <SignInLink note="Your session ended." />;
    case "unavailable":
      return <AccountMenu who={null} />;
    case "signed_in":
      return <AccountMenu who={state.who} />;
  }
}
