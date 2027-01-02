"use client";

import { useActionState } from "react";

import { inputClass, primaryButtonClass } from "@/components/controls";

import { signInAction, type SignInState } from "./actions";

export function SignInForm({ workspace }: { workspace: string }) {
  const [state, action, pending] = useActionState<SignInState, FormData>(signInAction, {
    message: null,
    workspace,
    email: "",
  });
  return (
    <form
      action={action}
      aria-describedby={state.message ? "sign-in-error" : undefined}
      className="flex flex-col gap-4 rounded-panel border border-border bg-surface px-4 py-4"
    >
      <span className="flex flex-col gap-1">
        <label htmlFor="workspace" className="font-medium">
          Workspace ID
        </label>
        <input
          id="workspace"
          name="workspace"
          defaultValue={state.workspace}
          required
          spellCheck={false}
          autoComplete="off"
          aria-describedby="workspace-hint"
          className={`${inputClass} font-mono`}
        />
        <span id="workspace-hint" className="text-small text-muted">
          The ID your operator gave you with your account.
        </span>
      </span>
      <span className="flex flex-col gap-1">
        <label htmlFor="email" className="font-medium">
          Email
        </label>
        <input
          id="email"
          name="email"
          type="email"
          defaultValue={state.email}
          required
          autoComplete="username"
          className={inputClass}
        />
      </span>
      <span className="flex flex-col gap-1">
        <label htmlFor="password" className="font-medium">
          Password
        </label>
        <input
          id="password"
          name="password"
          type="password"
          required
          autoComplete="current-password"
          className={inputClass}
        />
      </span>
      {state.message ? (
        <p id="sign-in-error" role="alert" className="text-danger">
          {state.message}
        </p>
      ) : null}
      <div>
        <button type="submit" disabled={pending} className={primaryButtonClass}>
          {pending ? "Signing in…" : "Sign in"}
        </button>
      </div>
    </form>
  );
}
