// frontend/src/components/Logo.tsx

import { motion } from "framer-motion";
import { Sprout } from "lucide-react";

// The mark used to do a rotateY 180° flip on hover, with a pulsing glow and a
// blinking dot. The flip is why the tile sometimes rendered as a blank square:
// `backface-hidden` on the icon hides it past 90°, so a pointer resting on the
// logo showed an empty tile. A brand mark should not perform; the tile, the
// icon and the wordmark are enough.

// ========================================
// Types
// ========================================
interface LogoProps {
  compact?: boolean;
}

// ========================================
// Logo Component
// ========================================
export default function Logo({ compact = false }: LogoProps) {
  return (
    <motion.a
      href="/"
      className="group flex select-none items-center gap-2.5"
      whileHover={{ scale: 1.05 }}
      whileTap={{ scale: 0.98 }}
      aria-label="گرین کود - صفحه اصلی"
    >
      <span className="flex h-11 w-11 shrink-0 items-center justify-center rounded-2xl bg-gradient-to-br from-emerald-500 via-emerald-600 to-lime-500 shadow-lg shadow-emerald-300/50 md:h-12 md:w-12">
        <Sprout size={compact ? 20 : 24} className="text-white drop-shadow" aria-hidden="true" />
      </span>

      {/* ======================================== */}
      {/* Logo Text */}
      {/* ======================================== */}
      {!compact && (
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
      )}

      {/* Compact Mode Text */}
      {compact && (
        <motion.p
          initial={{ opacity: 0, x: -10 }}
          animate={{ opacity: 1, x: 0 }}
          className="text-base font-extrabold text-slate-800 dark:text-white"
        >
          گرین کود
        </motion.p>
      )}
    </motion.a>
  );
}