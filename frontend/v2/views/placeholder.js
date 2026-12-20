import { clear, h } from "../core/dom.js";

export function mount(el, page, note) {
  clear(
    el,
    h("h2", {}, page ? page.label : "Hydra Sound"),
    note ? h("p", { class: "note" }, note) : null,
    h(
      "div",
      { class: "placeholder" },
      page ? "This page is not built yet. The same settings are available in the " : "Nothing is available in this install profile. ",
      page ? h("a", { href: "/classic/" }, "classic interface") : null,
      page ? "." : null
    )
  );
  return () => {};
}
