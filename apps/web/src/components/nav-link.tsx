"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { Suspense, type ReactNode } from "react";

type Props = { href: string; children: ReactNode };

function CurrentAwareLink({ href, children }: Props) {
  const pathname = usePathname();
  const here = pathname === href || pathname.startsWith(`${href}/`);
  return (
    <Link
      href={href}
      aria-current={here ? "page" : undefined}
      className={here ? "font-semibold" : undefined}
    >
      {children}
    </Link>
  );
}

/**
 * A main-navigation link that says when it is the current section: `aria-current="page"` for
 * screen readers, and a heavier weight on screen (not a colour change). The path is only known
 * at request time, so the prerendered shell has the plain link and the marked one streams in.
 */
export function NavLink({ href, children }: Props) {
  return (
    <Suspense fallback={<Link href={href}>{children}</Link>}>
      <CurrentAwareLink href={href}>{children}</CurrentAwareLink>
    </Suspense>
  );
}
