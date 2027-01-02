"use client";

type Property = "backgroundColor" | "fontSize" | "lineHeight" | "borderRadius" | "width";

/**
 * The value the browser computed for the element just before this one, read from the live
 * page, so the /design page never restates a token's value by hand.
 */
export function ComputedValue({ property }: { property: Property }) {
  return (
    <code
      suppressHydrationWarning
      ref={(el) => {
        const target = el?.previousElementSibling;
        if (el && target) el.textContent = getComputedStyle(target)[property];
      }}
      className="font-mono text-small text-muted"
    >
      …
    </code>
  );
}
