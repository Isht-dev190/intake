import { signInAgainAction } from "@/app/sign-in/actions";
import { smallButtonClass } from "@/components/controls";

/**
 * "Sign in" where the API refused this browser's session, or there was none (follow-up 320):
 * a button, not a plain link, because it first takes sign-out's path (the refused session's
 * cookie is revoked and forgotten) and then opens the sign-in form (`signInAgainAction`).
 * `context` names what it is for, for a screen reader (a row's file name).
 */
export function SignInAgain({
  context,
  className = smallButtonClass,
}: {
  context?: string;
  className?: string;
}) {
  return (
    <form action={signInAgainAction} className="inline">
      <button type="submit" className={className}>
        Sign in{context ? <span className="sr-only"> to upload {context}</span> : null}
      </button>
    </form>
  );
}
