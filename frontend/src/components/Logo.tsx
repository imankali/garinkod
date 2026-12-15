// frontend/src/components/Logo.tsx

import { Sprout } from "lucide-react";

// The mark used to do a rotateY 180° flip on hover, with a pulsing glow and a
// blinking dot. `backface-hidden` on the icon hides it past 90°, so a pointer
// resting on the logo showed an empty tile. A brand mark should not perform; the
// tile, the icon and the wordmark are enough. No measurement is claimed here —
// the flip, the glow and the dot are simply gone.
//
// The `compact` prop is gone with the header's collapse: every call site
// (`Header`, `MobileMenu`, `SiteFooter`) already rendered `<Logo />` without it,
// so it only kept a second layout and a second icon size alive.

export default function Logo() {
  return (
    <a
      href="/"
      className="group flex select-none items-center gap-2.5"
      aria-label="گرین کود - صفحه اصلی"
    >
      <span className="flex h-11 w-11 shrink-0 items-center justify-center rounded-2xl bg-gradient-to-br from-emerald-500 via-emerald-600 to-lime-500 shadow-lg shadow-emerald-300/50 md:h-12 md:w-12">
        <Sprout size={24} className="text-white drop-shadow" aria-hidden="true" />
      </span>

      {/* Logo Text */}
      <div className="leading-tight">
        {/* dark:text-white: the wordmark's second half used to stay at
            text-slate-800 in dark mode — “گرین” rendered, “کود” vanished
            into the background. */}
        <p className="text-lg font-extrabold tracking-tight text-slate-800 md:text-xl dark:text-white">
          <span className="text-gradient-green">گرین</span>
          <span>کود</span>
        </p>
        <p className="hidden text-fluid-2xs font-medium text-slate-500 md:block dark:text-slate-400">
          فروشگاه تخصصی نهاده‌های کشاورزی
        </p>
      </div>
    </a>
  );
}
