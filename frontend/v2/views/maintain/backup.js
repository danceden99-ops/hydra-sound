// Maintain -> Backup: save, download, restore and delete settings backups.

import { api, get, post } from "../../core/api.js";
import { actionButton, card, errText, fmtBytes } from "../../core/actions.js";
import { clear, h, toast } from "../../core/dom.js";
import { clearPending } from "../../core/pending.js";
import { refreshConfig } from "../../core/store.js";

function when(iso) {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso || "" : d.toLocaleString();
}

export function mount(el) {
  const list = h("div", { id: "backup-list" });
  const msg = h("p", { class: "muted small", id: "backup-msg", "aria-live": "polite" });
  clear(el, h("h2", {}, "Backup"), h("div", { class: "blocks" }, actions(), card("backups", "Saved backups", "on this box", list)));

  function say(text, kind) {
    msg.textContent = text;
    if (kind) toast(text, kind);
  }

  // A restore asks again with force=true when the backup is from another version.
  async function restoreWith(send, label) {
    let res = await send(false);
    if (res.version_mismatch && !res.ok) {
      if (!window.confirm(`${res.warning}\n\nRestoring a backup from a different Hydra Sound version may bring incompatible settings. Restore anyway?`)) {
        say(`Restore of ${label} cancelled.`);
        return;
      }
      res = await send(true);
    }
    if (!res.ok) throw new Error(res.error || "Restore failed");
    clearPending(); // unapplied edits were made against the old settings
    await refreshConfig();
    const imp = res.restored_impulses ? `, ${res.restored_impulses} Room EQ impulse file(s)` : "";
    const lay = res.restored_layouts ? ", Audio Path layouts" : "";
    const layErr = res.layouts_error ? ` The Audio Path layouts were not restored: ${res.layouts_error}` : "";
    say(`Settings restored from ${label}${imp}${lay}. ${res.volume_note || ""}${layErr}`.trim(), "info");
  }

  async function load() {
    let items = [];
    try {
      items = await get("/api/system/backups");
    } catch (err) {
      clear(list, h("p", { class: "note warn" }, `Could not list backups: ${errText(err)}`));
      return;
    }
    if (!items.length) return clear(list, h("p", { class: "muted" }, "No backups saved on this box yet."));
    clear(
      list,
      h("ul", { class: "modlist" },
        items.map((b) =>
          h("li", { class: "modrow", dataset: { backup: b.filename } },
            h("div", {}, h("strong", {}, b.filename), h("div", { class: "muted small" }, `${when(b.created_at || b.modified_at)} \u00b7 v${b.app_version || "?"} \u00b7 ${fmtBytes(b.size_bytes)}`)),
            h("div", { class: "rowactions" },
              h("a", { class: "btn", href: `/api/system/backups/${encodeURIComponent(b.filename)}/download`, download: b.filename }, "Download"),
              actionButton("Restore", async () => {
                if (!window.confirm(`Restore settings from ${b.filename}?\n\nThis replaces the current settings.`)) return;
                await restoreWith((force) => post(`/api/system/backups/${encodeURIComponent(b.filename)}/restore`, { force }), b.filename);
                await load();
              }, { kind: "restore" }),
              actionButton("Delete", async () => {
                if (!window.confirm(`Delete ${b.filename}? This cannot be undone.`)) return;
                await api(`/api/system/backups/${encodeURIComponent(b.filename)}`, { method: "DELETE" });
                say(`Deleted ${b.filename}.`);
                await load();
              }, { kind: "btn-danger" })
            )
          )
        )
      )
    );
  }

  function actions() {
    const file = h("input", { type: "file", accept: ".zip,application/zip", id: "backup-file", hidden: true });
    file.addEventListener("change", async () => {
      const f = file.files[0];
      file.value = "";
      if (!f) return;
      if (!window.confirm(`Restore settings from ${f.name}?\n\nThis replaces the current settings.`)) return;
      try {
        const b64 = await new Promise((resolve, reject) => {
          const r = new FileReader();
          r.onload = () => resolve(String(r.result).split(",")[1] || "");
          r.onerror = () => reject(new Error("Could not read the file"));
          r.readAsDataURL(f);
        });
        await restoreWith((force) => post("/api/system/backups/restore-upload", { filename: f.name, content_b64: b64, force }), f.name);
      } catch (err) {
        say(`Restore failed: ${errText(err)}`, "error");
      }
    });
    return card("backup-now", "This box", "",
      h("p", { class: "muted small" }, "A backup holds all settings, Audio Path layouts, Room EQ impulse files and the saved snapshots of a Focusrite interface, not audio or software. Restoring brings the snapshots back as files; load one yourself if the interface needs it."),
      h("div", { class: "buttons" },
        actionButton("Save a backup on this box", async () => {
          const res = await post("/api/system/backups/create");
          if (res.ok === false) throw new Error(res.error || "Backup failed");
          say(`Saved ${res.filename || "backup"}.`, "info");
          await load();
        }, { id: "backup-create", kind: "btn-primary" }),
        h("a", { class: "btn", id: "backup-download", href: "/api/system/backups/download", download: "" }, "Download a backup"),
        h("button", { class: "btn", type: "button", id: "backup-upload", onclick: () => file.click() }, "Restore from a file\u2026"),
        file
      ),
      msg
    );
  }

  load();
  return () => {};
}
