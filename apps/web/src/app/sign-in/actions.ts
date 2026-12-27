"use server";

/**
 * Server Actions for signing in and out. Each is a public POST endpoint (Next.js checks its
 * Origin against the Host), so every field is checked here before it reaches the API, which
 * checks it again. The password is passed on and never kept or logged.
 */

import { redirect } from "next/navigation";

import { EMAIL_MAX, PASSWORD_MAX, sessionToken, signIn, signOut } from "@/lib/auth";

export type SignInState = { message: string | null; workspace: string; email: string };

function field(form: FormData, name: string): string {
  const value = form.get(name);
  return typeof value === "string" ? value : "";
}

export async function signInAction(_previous: SignInState, form: FormData): Promise<SignInState> {
  const workspace = field(form, "workspace").trim();
  const email = field(form, "email").trim();
  const password = field(form, "password");
  // Echo back what was typed, except the password.
  const keep = { workspace: workspace.slice(0, 64), email: email.slice(0, EMAIL_MAX) };
  if (workspace === "" || email === "" || password === "") {
    return { ...keep, message: "Enter the workspace ID, your email and your password." };
  }
  if (email.length > EMAIL_MAX || password.length > PASSWORD_MAX) {
    return { ...keep, message: "Wrong workspace, email or password." };
  }
  const outcome = await signIn(workspace.toLowerCase(), email, password);
  if (!outcome.ok) return { ...keep, message: outcome.message };
  redirect("/documents");
}

/**
 * "Sign in" offered where the API refused this browser's session, or there was none (an upload,
 * a retry or a reprocess; follow-up 320): sign-out's path first, so a refused session's cookie is
 * revoked and forgotten (the revoke's 401 counts as done, `revokeThenForget`), then the sign-in
 * form. A revoke that fails keeps the cookie, as sign-out does, and the page says so.
 */
export async function signInAgainAction(): Promise<void> {
  const hadSession = (await sessionToken()) !== null;
  const told = await signOut();
  if (!told) redirect("/sign-in?signed-out=failed");
  redirect(hadSession ? "/sign-in?session=ended" : "/sign-in");
}

export async function signOutAction(): Promise<void> {
  const told = await signOut();
  // Failed: the cookie is kept (see `signOut`), so the page still shows the session and the
  // button, and the person can retry.
  redirect(told ? "/sign-in?signed-out=1" : "/sign-in?signed-out=failed");
}
