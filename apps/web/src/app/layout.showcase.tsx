import type { Metadata } from "next";
import { Geist, Geist_Mono } from "next/font/google";
import Link from "next/link";

import { DatasetCredit } from "@/components/dataset-credit";
import { NavLink } from "@/components/nav-link";
import { RecordedBanner } from "@/components/recorded-banner";
import { ThemeSwitch } from "@/components/theme-switch";
import { snapshot } from "@/lib/snapshot";
import { THEME_SCRIPT } from "@/lib/theme";

import "./globals.css";

// The showcase's root layout (S8.1; next.config.ts builds `*.showcase.tsx` routes only). The
// app's layout has the command palette, whose saved views and sign-in have no static page.

const geistSans = Geist({
  variable: "--font-geist-sans",
  subsets: ["latin"],
});

const geistMono = Geist_Mono({
  variable: "--font-geist-mono",
  subsets: ["latin"],
});

export const metadata: Metadata = {
  title: "Intake · recorded showcase",
  description:
    "A static, recorded snapshot of Intake, a document-to-data pipeline for receipts: documents, results and runs.",
};

export default function ShowcaseLayout({ children }: LayoutProps<"/">) {
  return (
    <html
      lang="en"
      className={`${geistSans.variable} ${geistMono.variable} h-full antialiased`}
      // The theme script sets data-theme before React hydrates (lib/theme.ts).
      suppressHydrationWarning
    >
      <head>
        <script dangerouslySetInnerHTML={{ __html: THEME_SCRIPT }} />
      </head>
      <body className="min-h-full flex flex-col text-body">
        <a
          href="#main"
          className="sr-only focus:not-sr-only focus:absolute focus:left-2 focus:top-2 focus:rounded-control focus:bg-surface focus:px-2 focus:py-1"
        >
          Skip to content
        </a>
        <header className="border-b border-border">
          {/* Wraps on a narrow window like the app's header (layout.tsx, follow-up 900). */}
          <nav
            aria-label="Main"
            className="mx-auto flex w-full max-w-content flex-wrap items-baseline gap-x-6 gap-y-2 px-6 py-3"
          >
            <Link href="/" className="font-semibold no-underline">
              Intake
            </Link>
            <NavLink href="/documents">Documents</NavLink>
            <NavLink href="/runs">Runs</NavLink>
            <NavLink href="/review">Review</NavLink>
            <span className="ml-auto flex flex-wrap items-baseline justify-end gap-2">
              <ThemeSwitch />
            </span>
          </nav>
        </header>
        <RecordedBanner snapshot={snapshot()} />
        <div id="main" className="flex flex-1 flex-col">
          {children}
        </div>
        <DatasetCredit snapshot={snapshot()} />
      </body>
    </html>
  );
}
