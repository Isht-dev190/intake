"use client";

import { useEffect } from "react";

import { uploadStore } from "@/lib/upload-store";

/**
 * Empties the inbox's upload rows (`lib/upload-store.ts`) when the sign-in form is shown after
 * an explicit sign-out (follow-up 316): whoever signs in next in this tab must not see them.
 * The "Sign in" button on a refused upload (follow-up 320) does not empty them: the store keeps
 * them for the same account and drops them when another one signs in (`claim`). Renders nothing.
 */
export function ForgetUploads() {
  useEffect(() => uploadStore.forget(), []);
  return null;
}
