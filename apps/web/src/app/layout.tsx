import type { Metadata } from "next";
import { Geist, Geist_Mono } from "next/font/google";
import Link from "next/link";
import { Suspense } from "react";

import { AccountHeader } from "@/components/account-header";
import { CommandPalette } from "@/components/command-palette";
import { KeyboardHelp } from "@/components/keyboard-help";
import { NavLink } from "@/components/nav-link";
import { ThemeSwitch } from "@/components/theme-switch";
import { THEME_SCRIPT } from "@/lib/theme";

import "./globals.css";

const geistSans = Geist({
  variable: "--font-geist-sans",
  subsets: ["latin"],
});

const geistMono = Geist_Mono({
  variable: "--font-geist-mono",
  subsets: ["latin"],
});

export const metadata: Metadata = {
  title: "Intake",
  description: "Documents in, validated data out.",
};

export default function RootLayout({ children }: LayoutProps<"/">) {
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
          {/* One row when it fits; on a narrow window or at high zoom the links and the
              controls wrap onto more rows instead of scrolling sideways (WCAG 1.4.10 reflow,
              follow-up 900), so every link stays visible and the Tab order stays the same. */}
          <nav
            aria-label="Main"
            className="mx-auto flex w-full max-w-content flex-wrap items-baseline gap-x-6 gap-y-2 px-6 py-3"
          >
            <Link href="/" className="font-semibold no-underline">
              Intake
            </Link>
            <NavLink href="/documents">Documents</NavLink>
            <NavLink href="/review">Review</NavLink>
            <NavLink href="/runs">Runs</NavLink>
            <NavLink href="/integrations/drive">Drive</NavLink>
            <NavLink href="/integrations/imap">Mail</NavLink>
            <NavLink href="/design">Design</NavLink>
            <span className="ml-auto flex flex-wrap items-baseline justify-end gap-2">
              <CommandPalette />
              <KeyboardHelp />
              <ThemeSwitch />
              {/* Who is signed in (U9); streamed in, since it reads the session cookie. */}
              <Suspense fallback={null}>
                <AccountHeader />
              </Suspense>
            </span>
          </nav>
        </header>
        <div id="main" className="flex flex-1 flex-col">
          {children}
        </div>
      </body>
    </html>
  );
}
