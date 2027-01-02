import * as Sentry from "@sentry/nextjs";

import { sentryOptions } from "@/lib/sentry";

// The browser's Sentry setup (S7.1), injected before hydration by `next.config.ts`
// (`instrumentationClientInject`) only when the app build has a web DSN: a build without one,
// and the static showcase, ship no Sentry code to the browser.
const options = sentryOptions("web-browser");
if (options !== null) Sentry.init(options);

// Names each navigation's trace after its route; a no-op while Sentry is off.
export const onRouterTransitionStart = Sentry.captureRouterTransitionStart;
