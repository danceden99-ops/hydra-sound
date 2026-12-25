// Hardware volume fallback notice. If the DAC's hardware mixer fails while playing, the server
// switches to software (CamillaDSP) volume control and logs a warning. This strip tells the user,
// with a toast the first time and a banner on every page until they choose a volume mode again.

import { clear, h, toast } from "./dom.js";
import { state, subscribe } from "./store.js";

export function mountVolumeFallbackStrip(host) {
  let shown = "";
  const paint = () => {
    const notice = state.status?.volume_fallback_notice || "";
    if (notice === shown) return;
    const first = notice && !shown;
    shown = notice;
    host.hidden = !notice;
    if (!notice) return clear(host);
    clear(host, h("strong", {}, notice.startsWith("The settings file") ? "Settings: " : "Volume control changed: "), notice, " ", h("a", { href: "#/configure/output" }, "Check the Volume settings"));
    if (first) toast(notice, "error");
  };
  subscribe((kind) => {
    if (kind === "status") paint();
  });
  paint();
}
