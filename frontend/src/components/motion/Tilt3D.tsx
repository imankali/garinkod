// frontend/src/components/motion/Tilt3D.tsx

import { useEffect, useRef, type ReactNode } from 'react';

/**
 * Pointer-driven 3D tilt for showcase cards — the hero/product "depth" layer.
 *
 * Contract (MOTION_DOCTRINE.md + AGENTS.md §5):
 *  - HOVER ONLY, FINE POINTERS ONLY. Tilt is a "tens of times a day" surface,
 *    so it is decorative, capped (max 6deg), and never runs on touch, where
 *    the pointer IS the scroll gesture and a tilting card fights the swipe.
 *  - REDUCED MOTION = NO MOTION. The card renders flat; content is untouched.
 *  - Content-first: the children render before any transform exists; if this
 *    component throws or never mounts, the card is an ordinary card.
 *  - One rAF per frame shared by pointermove → no layout thrash: transform is
 *    the only property written, and only while hovered.
 *  - StrictMode: every listener/tick is created in the effect and torn down
 *    on cleanup, so a double-mount leaves nothing behind.
 *
 * The scale is 1.015 — barely a breath. Larger scales on a grid read as the
 * card "escaping" toward the user and clip against neighbours.
 */
const MAX_TILT_DEG = 6;
const SCALE = 1.015;
const RESET_MS = 260;

export default function Tilt3D({
  children,
  className,
}: {
  children: ReactNode;
  className?: string;
}) {
  const ref = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const node = ref.current;
    if (!node) return;
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
    if (!window.matchMedia('(hover: hover) and (pointer: fine)').matches) return;

    let frame = 0;
    let resetTimer: number | undefined;

    const tilt = (x: number, y: number) => {
      const rect = node.getBoundingClientRect();
      // -1..1 across the card, RTL-agnostic (percentages, not left/right).
      const px = (x - rect.left) / rect.width - 0.5;
      const py = (y - rect.top) / rect.height - 0.5;
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        node.style.transform = `perspective(900px) rotateX(${(-py * MAX_TILT_DEG).toFixed(2)}deg) rotateY(${(px * MAX_TILT_DEG).toFixed(2)}deg) scale(${SCALE})`;
      });
    };

    const onMove = (event: PointerEvent) => {
      window.clearTimeout(resetTimer);
      tilt(event.clientX, event.clientY);
    };
    const onLeave = () => {
      cancelAnimationFrame(frame);
      // Ease back, never snap: a card that slams flat reads as broken.
      node.style.transition = `transform ${RESET_MS}ms cubic-bezier(0.4, 0, 0.2, 1)`;
      node.style.transform = '';
      resetTimer = window.setTimeout(() => {
        node.style.transition = '';
      }, RESET_MS);
    };
    const onEnter = () => {
      // While tracking, no CSS transition — the pointer drives every frame.
      node.style.transition = '';
    };

    node.addEventListener('pointermove', onMove);
    node.addEventListener('pointerenter', onEnter);
    node.addEventListener('pointerleave', onLeave);
    return () => {
      cancelAnimationFrame(frame);
      window.clearTimeout(resetTimer);
      node.removeEventListener('pointermove', onMove);
      node.removeEventListener('pointerenter', onEnter);
      node.removeEventListener('pointerleave', onLeave);
      node.style.transform = '';
      node.style.transition = '';
    };
  }, []);

  return (
    <div ref={ref} className={className} style={{ transformStyle: 'preserve-3d' }}>
      {children}
    </div>
  );
}
