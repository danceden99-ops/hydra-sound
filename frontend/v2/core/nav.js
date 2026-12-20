// Pure helpers (no DOM) so they can be unit-tested under Node.

/** Pages the manifest says are available, in menu order, grouped by mode. */
export function visibleNav(manifest) {
  return manifest.navigation
    .map((mode) => ({ ...mode, pages: mode.pages.filter((p) => p.available) }))
    .filter((mode) => mode.pages.length > 0);
}

/** Route id ("listen/flow") from a location hash ("#/listen/flow"). */
export function routeFromHash(hash) {
  return (hash || "").replace(/^#\/?/, "").split("?")[0].replace(/\/+$/, "");
}

/** The ?focus=<config path> part of a hash, if any (settings search). */
export function focusFromHash(hash) {
  const q = (hash || "").split("?")[1] || "";
  return new URLSearchParams(q).get("focus") || "";
}

/** Resolve a route against the manifest: the page to show, or a fallback with a reason. */
export function resolveRoute(manifest, route) {
  const nav = visibleNav(manifest);
  const all = nav.flatMap((m) => m.pages);
  const hit = all.find((p) => p.id === route);
  if (hit) return { page: hit, redirected: false };
  const fallback = all[0] || null;
  let reason = "";
  for (const mode of manifest.navigation) {
    const page = mode.pages.find((p) => p.id === route);
    if (page && page.reason) reason = page.reason;
  }
  return { page: fallback, redirected: Boolean(route), reason };
}
