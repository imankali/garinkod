// frontend/src/components/Header.tsx
//
// The site header: top bar, the main row (menu, logo, search, wishlist, cart),
// the mobile search row and the desktop navigation.
//
// Only the main row sticks. The top bar scrolls away above it and the desktop
// navigation scrolls away below it, so 206px of chrome no longer sits on top of
// every page. `position: sticky` does the whole job; the one listener here only
// toggles the shadow.
//
// `--header-height` is published from the sticky row, not from the whole header,
// because sticky in-page bars, scroll offsets and anchor jumps all want the
// height of what stays on screen. Measured in system Chrome on the production
// build at scrollY 0, 300, 1000 and 2500: the row stayed at top 0 and measured
// 97px at 1280x800 and 130px at 390x844, and --header-height held 97px / 130px.
// The old header measured 206px on desktop at every scroll position.

import { useEffect, useRef, useState } from "react";
import { Heart, Menu, ShoppingCart, X } from "lucide-react";

import TopBar from "./TopBar";
import Logo from "./Logo";
import DesktopNav from "./DesktopNav";
import SearchBar from "./SearchBar";
import MobileMenu from "./MobileMenu";
import { useCartStore } from "../store/cartStore";
import { useTranslation } from "../i18n";

// ========================================
// Cart Button - خارج از Header تا remount نشود
// ========================================
function CartButton({
  mobile = false,
  count,
  isOpen,
  onOpen,
}: {
  mobile?: boolean;
  count: number;
  isOpen: boolean;
  onOpen: () => void;
}) {
  return (
    <button
      type="button"
      id={mobile ? undefined : "cart-icon-target"}
      onClick={onOpen}
      className={`relative flex items-center gap-1.5 rounded-xl bg-brand-gradient-accent text-white shadow-md shadow-emerald-200 transition-shadow duration-300 hover:shadow-lg dark:shadow-emerald-950/50 ${
        mobile ? "h-11 w-11 justify-center px-0" : "h-11 px-3 sm:gap-2 md:px-4"
      }`}
      aria-label={`سبد خرید${count > 0 ? ` - ${count} کالا` : ""}`}
      aria-expanded={isOpen}
      aria-haspopup="dialog"
    >
      <span className="relative flex items-center">
        <ShoppingCart
          size={mobile ? 17 : 18}
          className={mobile ? undefined : "sm:h-5 sm:w-5"}
          aria-hidden="true"
        />
        {count > 0 && (
          <span
            className={`absolute -end-2 -top-2.5 flex h-4 min-w-4 items-center justify-center rounded-full bg-white px-0.5 text-fluid-2xs font-bold text-green-700 shadow ring-2 ring-emerald-500/20 ${
              mobile ? "" : "sm:-end-2.5 sm:-top-3 sm:h-5 sm:min-w-5"
            }`}
          >
            {count > 99 ? "۹۹+" : count.toLocaleString("fa-IR")}
          </span>
        )}
      </span>

      {!mobile && (
        <span className="hidden text-xs font-semibold md:inline md:text-sm">سبد خرید</span>
      )}
    </button>
  );
}

// ========================================
// Icon Button
// ========================================
function IconButton({
  onClick,
  label,
  className = "",
  children,
}: {
  onClick?: () => void;
  label: string;
  className?: string;
  children: React.ReactNode;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={`relative flex h-11 w-11 items-center justify-center rounded-xl transition-colors duration-200 ${className}`}
      title={label}
      aria-label={label}
    >
      {children}
    </button>
  );
}

// ========================================
// Header Props
// ========================================
interface HeaderProps {
  cartOpen: boolean;
  onCartOpenChange: (open: boolean) => void;
  mobileOpen: boolean;
  onMobileOpenChange: (open: boolean) => void;
  isDark: boolean;
  onToggleDark: () => void;
  wishlistCount?: number;
  onOpenWishlist?: () => void;
}

// ========================================
// Header Component
// ========================================
export default function Header({
  cartOpen,
  onCartOpenChange,
  mobileOpen,
  onMobileOpenChange,
  isDark,
  onToggleDark,
  wishlistCount = 0,
  onOpenWishlist,
}: HeaderProps) {
  const [scrolled, setScrolled] = useState(false);
  const { t } = useTranslation();

  const cartCount = useCartStore((state) => state.cart?.total_items || 0);
  const stickyRef = useRef<HTMLElement>(null);

  // ========================================
  // ارتفاع ردیف sticky را در --header-height منتشر می‌کنیم.
  //    نوارهای sticky داخل صفحه و پرش به لنگرها این مقدار را می‌خوانند.
  // ========================================
  useEffect(() => {
    const element = stickyRef.current;
    if (!element) return;

    // Only write when the rounded height actually moved: each write to :root
    // invalidates every rule that reads --header-height.
    let published = -1;
    const publish = () => {
      const height = Math.round(element.getBoundingClientRect().height);
      if (height === published) return;
      published = height;
      document.documentElement.style.setProperty("--header-height", `${height}px`);
    };
    publish();

    const observer = new ResizeObserver(publish);
    observer.observe(element);
    window.addEventListener("resize", publish);
    return () => {
      observer.disconnect();
      window.removeEventListener("resize", publish);
    };
  }, []);

  // One listener for the one thing that changes: the shadow. Two thresholds,
  // not one, so a few pixels of trackpad jitter cannot flip it back and forth.
  useEffect(() => {
    const onScroll = () => {
      const y = window.scrollY;
      setScrolled((current) => (current ? y > 40 : y > 80));
    };
    onScroll();
    window.addEventListener("scroll", onScroll, { passive: true });
    return () => window.removeEventListener("scroll", onScroll);
  }, []);

  return (
    <>
      {/* Outside the <header> on purpose: a sticky child is confined to its
          parent's box, so a row inside a 206px header would leave the screen
          with it. Here its containing block is the page wrapper. */}
      <TopBar />

      {/* The only sticky part. Opaque, not `bg-white/90 backdrop-blur-xl`: a
          full-width backdrop-filter repaints the page behind the bar on every
          scroll frame. The cost of either choice is not measured; a solid
          surface is the cheaper one. */}
      <header
        ref={stickyRef}
        className={`sticky top-0 z-50 border-b border-emerald-100/70 bg-white transition-shadow duration-300 dark:border-emerald-900/50 dark:bg-ink-deep ${
          scrolled ? "shadow-lg shadow-emerald-900/8" : ""
        }`}
      >
        {/* Main Row: منو (راست) | لوگو (وسط) | سبد (چپ) */}
        <div className="mx-auto flex max-w-7xl items-center gap-2 px-[var(--page-gutter)] py-2.5 sm:gap-3 sm:py-3 md:gap-4 md:py-3.5">
          <button
            type="button"
            onClick={() => onMobileOpenChange(!mobileOpen)}
            className="flex h-11 w-11 shrink-0 items-center justify-center rounded-xl border border-emerald-100 bg-emerald-50 text-green-700 transition-colors hover:bg-emerald-100 dark:border-emerald-900 dark:bg-emerald-950 dark:text-emerald-300"
            aria-label={mobileOpen ? t("header.closeMenu") : t("header.openMenu")}
            aria-expanded={mobileOpen}
            aria-controls="mobile-menu"
          >
            {mobileOpen ? <X size={18} /> : <Menu size={18} />}
          </button>

          {/* Logo — never shrinks the search field on desktop. */}
          <div className="flex flex-1 justify-center sm:justify-start md:flex-none">
            <Logo />
          </div>

          {/* Search (Desktop) — پهن‌ترین عنصر ردیف هدر.
              z-40 بالاتر از بقیه هدر تا نتایج جستجو روی همه چیز بیفتد. */}
          <div className="relative z-40 hidden min-w-0 flex-1 md:block">
            <SearchBar />
          </div>

          {/* Desktop Actions: علاقه‌مندی و سبد خرید؛ بقیهٔ امکانات (حالت شب،
              پیام‌ها، حساب کاربری و…) در منوی اصلی هستند. */}
          <div className="ms-auto hidden shrink-0 items-center gap-1 sm:flex sm:gap-1.5 md:gap-2">
            <IconButton
              onClick={onOpenWishlist}
              label={t("nav.wishlist")}
              className="text-slate-500 hover:bg-rose-50 hover:text-rose-500 dark:text-emerald-200 dark:hover:bg-rose-950/40"
            >
              <Heart size={18} className="sm:h-5 sm:w-5" aria-hidden="true" />
              {wishlistCount > 0 && (
                <span className="absolute -end-1 -top-1 flex h-4 min-w-4 items-center justify-center rounded-full bg-brand-orange px-0.5 text-fluid-2xs font-bold text-white shadow-md sm:h-5 sm:min-w-5">
                  {wishlistCount > 99 ? "۹۹+" : wishlistCount.toLocaleString("fa-IR")}
                </span>
              )}
            </IconButton>

            <CartButton count={cartCount} isOpen={cartOpen} onOpen={() => onCartOpenChange(true)} />
          </div>

          {/* Cart on compact screens */}
          <div className="flex items-center gap-1 sm:hidden">
            <CartButton
              mobile
              count={cartCount}
              isOpen={cartOpen}
              onOpen={() => onCartOpenChange(true)}
            />
          </div>
        </div>

        {/* Mobile Search — its own row, always visible: it is the shop's
            primary control, not auxiliary chrome. */}
        <div className="relative z-40 border-t border-emerald-50 px-[var(--page-gutter)] dark:border-emerald-900/50 md:hidden">
          <div className="py-2 sm:py-2.5">
            <SearchBar variant="mobile" />
          </div>
        </div>
      </header>

      {/* Below the sticky row, so it leaves the screen with the content. */}
      <DesktopNav />

      <MobileMenu
        open={mobileOpen}
        onClose={() => onMobileOpenChange(false)}
        dark={isDark}
        onToggleDark={onToggleDark}
        wishlistCount={wishlistCount}
        onOpenWishlist={onOpenWishlist}
      />

      {/* The global CartDrawer lives in App — rendering it here too would mount
          a second instance whose scroll lock conflicts with the first one. */}
    </>
  );
}
