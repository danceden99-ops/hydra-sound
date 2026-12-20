// Persistent speaker-protection banner. A USB DAC with Volume mode = Disabled (0 dB pass-through, no
// limiter) is held muted until the user confirms. The one-off prompt after Apply can be cancelled and
// the mute re-arms when a DAC is replugged, so this strip stays up on every page until it is confirmed.

import { post } from "./api.js";
import { clear, h, toast } from "./dom.js";
import { state, subscribe } from "./store.js";

export const USB_SAFETY_PROMPT =
  "SPEAKER PROTECTION WARNING\n\nThis USB DAC is set to Volume mode = Disabled (0 dB full-scale pass-through, no maximum-volume limiter).\n\n" +
  "Turn your downstream amp or preamp volume down before you continue.\n\nUnmute at 0 dB pass-through?";

export function mountUsbSafetyStrip(host) {
  let shown = false;
  const paint = () => {
    const muted = Boolean(state.status?.usb_safety_muted);
    if (muted === shown) return;
    shown = muted;
    host.hidden = !muted;
    if (!muted) return clear(host);
    const btn = h("button", { class: "btn btn-sm btn-danger", type: "button", id: "usb-safety-confirm" }, "I confirm \u2014 unmute 0 dB pass-through");
    btn.addEventListener("click", async () => {
      if (!window.confirm(USB_SAFETY_PROMPT)) return;
      btn.disabled = true;
      try {
        await post("/api/volume/confirm-usb-disabled");
        toast("USB 0 dB pass-through confirmed and unmuted");
        shown = false; // the next status frame decides; hide now
        host.hidden = true;
        clear(host);
      } catch (err) {
        btn.disabled = false;
        toast(`Could not confirm: ${err.message}`, "error");
      }
    });
    clear(host, h("strong", {}, "Speaker protection: output is muted. "), "A USB DAC is selected with Volume mode = Disabled (0 dB pass-through, no limiter). Check that your downstream amp volume is turned down before unmuting. ", btn);
  };
  subscribe((kind) => {
    if (kind === "status") paint();
  });
  paint();
}
