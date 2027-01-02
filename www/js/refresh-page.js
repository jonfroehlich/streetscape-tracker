/**
 * refresh-page.js
 * Replaces a page whose files come from different builds (docs/frontend.md,
 * "A page and its files are one build").
 *
 * The web server sends no cache lifetime, so a browser guesses one per file
 * and can run today's city.js with last month's pano-overview.js. Each of our
 * scripts therefore checks the `?v=` it was asked for by, and loads this file
 * if that is another build's. A page that never heard of this file can load it
 * that way, and no cache holds an old copy of it.
 *
 * It asks for the page and its files past the cache, then reloads, once. If
 * that did not help, it says so; the next reload by hand tries again.
 */
(() => {
  const root = document.documentElement;
  if (root.dataset.refreshing) return; // another script of the page was first
  root.dataset.refreshing = "true";

  // The tab's name outlives a reload, and works where storage is blocked. It
  // also outlives a visit to another page, hence the second question.
  const mark = `refreshed ${location.pathname}`;
  const tried = window.name === mark &&
    performance.getEntriesByType("navigation")[0]?.type === "reload";

  /** Readable on a page of any age, so it brings its own style. */
  function say() {
    window.name = "";
    const message = document.createElement("p");
    message.setAttribute("role", "alert");
    message.textContent = "This page was updated. Please reload it.";
    message.style.cssText = "position: fixed; inset: 0 0 auto; z-index: 10000; margin: 0; " +
      "padding: 12px 16px; background: Canvas; color: CanvasText; text-align: center; " +
      "font: 16px/1.4 system-ui, sans-serif; box-shadow: 0 1px 4px GrayText";
    document.body.append(message);
  }

  async function refresh() {
    const files = [...document.querySelectorAll("script[src], link[rel='stylesheet']")]
      .map((el) => el.src || el.href)
      .filter((url) => url.startsWith(location.origin));
    const answers = await Promise.all([location.href, ...files].map((url) =>
      fetch(url, { cache: "reload" })));
    if (!answers[0].ok) throw new Error(`The page answered ${answers[0].status}`);
    window.name = mark;
    location.reload();
  }

  if (tried) say();
  else refresh().catch(say);
})();
