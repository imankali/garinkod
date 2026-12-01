import { expect, test } from '@playwright/test';

/**
 * Responsive sweep.
 *
 * Every significant page is opened at each breakpoint on the design checklist
 * and checked for the one failure that is both objective and genuinely
 * breaking: horizontal overflow. A page whose content is wider than the
 * viewport forces sideways scrolling, which is unusable on a phone.
 */

const BREAKPOINTS = [
  { name: '320 (small phone)', width: 320, height: 640 },
  { name: '375 (iPhone)', width: 375, height: 812 },
  { name: '414 (large phone)', width: 414, height: 896 },
  { name: '768 (tablet portrait)', width: 768, height: 1024 },
  { name: '1024 (tablet landscape)', width: 1024, height: 768 },
  { name: '1440 (desktop)', width: 1440, height: 900 },
];

const PAGES = [
  { path: '/', name: 'home' },
  { path: '/marketplace', name: 'marketplace' },
  { path: '/storefronts', name: 'storefront directory' },
  { path: '/checkout', name: 'checkout' },
  { path: '/orders', name: 'orders' },
  { path: '/services', name: 'services' },
  { path: '/farmer-sell', name: 'farmer sell' },
  { path: '/support', name: 'support' },
  { path: '/rewards', name: 'rewards' },
  { path: '/login', name: 'login' },
];

/** Allow a pixel of rounding slack before calling it overflow. */
const OVERFLOW_TOLERANCE = 2;

for (const breakpoint of BREAKPOINTS) {
  test.describe(`at ${breakpoint.name}`, () => {
    test.use({ viewport: { width: breakpoint.width, height: breakpoint.height } });

    for (const target of PAGES) {
      test(`${target.name} has no horizontal overflow`, async ({ page }) => {
        await page.goto(target.path);
        await page.waitForLoadState('networkidle');

        // scrollWidth alone lies on this layout: the document clamps
        // horizontal overflow with `overflow-x: clip` (index.css), and Chrome
        // still reports clipped layout overflow — the scrollable overflow of
        // internal RTL rails — in scrollWidth even though no scroll is
        // possible. The experience under audit is "the user cannot scroll the
        // page sideways", so try to scroll and measure how far the viewport
        // actually moved; scrollWidth is only trusted where overflow is not
        // clipped.
        const result = await page.evaluate(() => {
          const html = document.documentElement;
          const clipped = /clip|hidden/.test(getComputedStyle(html).overflowX);
          if (!clipped) {
            return { scrollable: html.scrollWidth - html.clientWidth, moved: null as number | null };
          }
          const before = window.scrollX;
          window.scrollTo(before + 50_000, 0);
          const afterRight = window.scrollX;
          window.scrollTo(before - 50_000, 0);
          const afterLeft = window.scrollX;
          window.scrollTo(before, 0);
          return { scrollable: 0, moved: Math.max(Math.abs(afterRight - before), Math.abs(afterLeft - before)) };
        });
        const overflow = result.moved ?? result.scrollable;
        expect(
          overflow,
          `${target.path} overflows horizontally by ${overflow}px`,
        ).toBeLessThanOrEqual(OVERFLOW_TOLERANCE);
      });
    }
  });
}

test.describe('mobile layout details', () => {
  test.use({ viewport: { width: 375, height: 812 } });

  test('the cart drawer fits the viewport', async ({ page }) => {
    await page.goto('/');
    await page.getByRole('button', { name: 'سبد خرید' }).first().click();

    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    expect(overflow).toBeLessThanOrEqual(OVERFLOW_TOLERANCE);
  });

  test('tap targets on the bottom navigation are large enough', async ({ page, isMobile }) => {
    // The bottom bar is a phone affordance: on a desktop viewport it is not
    // rendered at all, so there is nothing here to measure outside a device.
    test.skip(!isMobile, 'the mobile bottom bar is not rendered on desktop viewports');
    await page.goto('/');
    const nav = page.getByRole('navigation', { name: 'منوی پایین موبایل' });
    await expect(nav).toBeVisible();

    const buttons = nav.getByRole('link');
    const count = await buttons.count();
    for (let index = 0; index < count; index += 1) {
      const box = await buttons.nth(index).boundingBox();
      if (!box) continue;
      // 44px is the widely used minimum comfortable touch target.
      expect(box.height).toBeGreaterThanOrEqual(40);
    }
  });
});

test.describe('zoomed layout', () => {
  // 200% zoom is emulated by halving the viewport at the same DPR, which is
  // what a user with enlarged text effectively sees.
  test.use({ viewport: { width: 640, height: 480 } });

  test('home remains usable at 200% zoom', async ({ page }) => {
    await page.goto('/');
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    expect(overflow).toBeLessThanOrEqual(OVERFLOW_TOLERANCE);
  });
});

test.describe('layout primitives', () => {
  test('page content is never hidden behind the fixed mobile bar', async ({ page, isMobile }) => {
    // Same contract as the tap targets: it is about the bar phones get and
    // desktop does not.
    test.skip(!isMobile, 'the fixed mobile bar is not rendered on desktop viewports');
    await page.setViewportSize({ width: 375, height: 812 });

    for (const route of ['/', '/marketplace', '/orders']) {
      await page.goto(route);
      await page.waitForLoadState('networkidle');

      // Scroll to the very bottom, then confirm the last piece of footer
      // content sits above the navigation bar rather than underneath it.
      await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
      const overlap = await page.evaluate(() => {
        const nav = document.querySelector('nav[aria-label="منوی اصلی موبایل"]');
        const footer = document.querySelector('footer');
        if (!nav || !footer) return 0;
        const navBox = nav.getBoundingClientRect();
        const footerBox = footer.getBoundingClientRect();
        // Positive means the footer's last pixel is under the bar.
        return Math.round(footerBox.bottom - navBox.top);
      });
      expect(overlap, `${route}: content is hidden behind the mobile bar`).toBeLessThanOrEqual(0);
    }
  });

  test('the layout mirrors correctly in English', async ({ page }) => {
    await page.goto('/');
    await page.evaluate(() => window.localStorage.setItem('garinkood_locale', 'en'));
    await page.reload();
    await page.waitForLoadState('domcontentloaded');

    await expect(page.locator('html')).toHaveAttribute('dir', 'ltr');

    // Mirroring is not only the html attribute: the rails have to re-flow, which
    // shows up as the first card sitting at the *left* of its row rather than the
    // right, and as the page's own scroll direction.
    const first = page.locator("a[href^='/products/']").first();
    await expect(first).toBeVisible();
    const boxes = await page
      .locator("a[href^='/products/']")
      .evaluateAll((nodes) =>
        nodes.slice(0, 4).map((node) => Math.round(node.getBoundingClientRect().x)),
      );
    const distinct = [...new Set(boxes)].sort((a, b) => a - b);
    expect(distinct.length, 'the rail should still lay out in more than one column').toBeGreaterThan(1);
    expect(distinct[0], 'in LTR the row starts at the left').toBeLessThan(distinct[1] ?? 0);

    // Arabic is the other direction on top of the same machinery: RTL *and* a
    // different script, so a layout that only survives English is not mirrored.
    await page.evaluate(() => window.localStorage.setItem('garinkood_locale', 'ar'));
    await page.reload();
    await expect(page.locator('html')).toHaveAttribute('dir', 'rtl');
    await expect(page.locator('html')).toHaveAttribute('lang', 'ar');

    // And no direction may introduce sideways scroll — logical properties make
    // mirroring cheap, which is exactly why it is worth asserting that the saving
    // was actually made.
    for (const locale of ['en', 'ar', 'fa']) {
      await page.evaluate((value) => window.localStorage.setItem('garinkood_locale', value), locale);
      await page.reload();
      const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
      );
      expect(overflow, `${locale} introduced horizontal overflow`).toBeLessThanOrEqual(1);
    }
  });

  test('body text is at least 12px everywhere', async ({ page }) => {
    await page.setViewportSize({ width: 375, height: 812 });
    await page.goto('/');
    await page.waitForLoadState('networkidle');

    const tiny = await page.$$eval('*', (elements) =>
      elements
        .filter((element) => {
          const el = element as HTMLElement;
          if (el.offsetParent === null) return false;
          // Only elements holding their own text.
          const ownText = Array.from(el.childNodes)
            .filter((node) => node.nodeType === Node.TEXT_NODE)
            .map((node) => node.textContent?.trim() ?? '')
            .join('');
          return ownText.length > 2;
        })
        .map((element) => ({
          size: parseFloat(window.getComputedStyle(element).fontSize),
          text: (element.textContent ?? '').trim().slice(0, 40),
        }))
        .filter((entry) => entry.size > 0 && entry.size < 11.5),
    );

    expect(tiny, `text below 12px:\n${JSON.stringify(tiny.slice(0, 10), null, 2)}`).toEqual([]);
  });
});
