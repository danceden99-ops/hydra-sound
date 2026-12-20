// Re-render a container of form blocks without disturbing the user.
//
// A field edit fires "pending", which asks the view to rebuild. Most edits do not change the
// shape of the page, so rebuilding would only replace the element the user is about to click
// (a rebuild between mousedown and mouseup drops the click) and steal focus. So:
//   * build the new DOM,
//   * if it has the same structure as what is on screen, keep the old elements and copy over
//     what can differ (pending marks, summaries, values of fields that are not focused),
//   * otherwise swap in the new DOM, keeping open "Advanced" sections and the focused field.
// Never call this from the 1 Hz "status" feed.

const SIG_SELECTOR = ".block, .field, input, select, textarea, button, option, details, li, p.note, h3";

function signature(nodes) {
  const rows = [];
  for (const root of nodes) {
    if (root.nodeType !== 1) continue;
    for (const el of [root, ...root.querySelectorAll("*")]) {
      if (!el.matches(SIG_SELECTOR)) continue;
      const text = /^(OPTION|BUTTON|H3)$/.test(el.tagName) || el.matches("p.note") ? el.textContent : "";
      rows.push(`${el.tagName}|${el.dataset?.path || el.dataset?.block || el.id || ""}|${el.disabled ? 1 : 0}|${el.type || ""}|${text}`);
    }
  }
  return rows.join("\n");
}

const elementsOf = (nodes) => nodes.filter((n) => n.nodeType === 1).flatMap((root) => [root, ...root.querySelectorAll("*")]);

function syncInPlace(oldNodes, newNodes) {
  const olds = elementsOf(oldNodes);
  const news = elementsOf(newNodes);
  const active = document.activeElement;
  olds.forEach((o, i) => {
    const n = news[i];
    if (!n || o.tagName !== n.tagName) return;
    if (o.matches(".field, .block")) o.className = n.className;
    if (o.matches(".summary, .field-label, p.note") && o.textContent !== n.textContent) o.textContent = n.textContent;
    if (o === active) return;
    if (o.tagName === "INPUT" && (o.type === "checkbox" || o.type === "radio")) {
      if (o.checked !== n.checked) o.checked = n.checked;
    } else if (/^(INPUT|SELECT|TEXTAREA)$/.test(o.tagName) && o.value !== n.value) {
      o.value = n.value;
    }
  });
}

/** build(target) must fill `target` with the container's content. */
export function rerender(container, build) {
  const oldNodes = [...container.childNodes];
  const open = new Set([...container.querySelectorAll("details.advanced[open]")].map((d) => d.dataset.block));
  const active = document.activeElement;
  const field = active && container.contains(active) ? active.closest(".field") : null;
  const path = field?.dataset.path;
  const tag = active?.tagName?.toLowerCase();
  const caret = typeof active?.selectionStart === "number" ? active.selectionStart : null;

  const next = document.createElement("div");
  build(next); // builds the fresh nodes off-screen; the user's focus is untouched
  const newNodes = [...next.childNodes];
  if (oldNodes.length && signature(oldNodes) === signature(newNodes)) {
    syncInPlace(oldNodes, newNodes);
    return;
  }
  container.replaceChildren(...newNodes);
  for (const id of open) container.querySelector(`details.advanced[data-block="${id}"]`)?.setAttribute("open", "");
  if (path && tag) {
    const el = container.querySelector(`.field[data-path="${CSS.escape(path)}"] ${tag}`);
    if (el) {
      el.focus({ preventScroll: true });
      if (caret !== null && el.setSelectionRange && /^(text|password|search|url)$/.test(el.type || "text")) {
        try {
          el.setSelectionRange(caret, caret);
        } catch {
          /* some input types do not support selection */
        }
      }
    }
  }
}
