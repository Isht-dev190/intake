import type { Metadata } from "next";
import { Geist, Geist_Mono } from "next/font/google";
import Link from "next/link";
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
    >
      <body className="min-h-full flex flex-col text-body">
        <a
          href="#main"
          className="sr-only focus:not-sr-only focus:absolute focus:left-2 focus:top-2 focus:rounded-control focus:bg-surface focus:px-2 focus:py-1"
        >
          Skip to content
        </a>
        <header className="border-b border-border">
          <nav
            aria-label="Main"
            className="mx-auto flex w-full max-w-content items-baseline gap-6 px-6 py-3"
          >
            <Link href="/" className="font-semibold no-underline">
              Intake
            </Link>
            <Link href="/documents">Documents</Link>
            <Link href="/review">Review</Link>
          </nav>
        </header>
        <div id="main" className="flex flex-1 flex-col">
          {children}
        </div>
      </body>
    </html>
  );
}
