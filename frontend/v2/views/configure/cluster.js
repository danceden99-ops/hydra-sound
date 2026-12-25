// Configure -> Cluster manager: multi-unit LAN role, discovery, updates, and profile linkage.

import { del, get, post, put } from "../../core/api.js";
import { clear, h, toast } from "../../core/dom.js";

function profileName(profiles, id) {
  const hit = (profiles || []).find((p) => p.id === id);
  return hit ? hit.name : id || "\u2014";
}

// The follower's audio output: its name and Ready / Error (not shown as current while offline).
function outputLine(f, online) {
  if (!online) {
    return h("div", { class: "muted small follower-output" }, f.output_name ? `Output (last seen): ${f.output_name}` : "Output: unknown while offline");
  }
  if (!f.output_status) {
    return h("div", { class: "muted small follower-output" }, "Output: not reported (update this follower)");
  }
  const ok = f.output_status === "ready";
  return h(
    "div",
    { class: "small follower-output" },
    `Output: ${f.output_name} `,
    h("span", { class: `badge ${ok ? "good" : "bad"}` }, ok ? "Ready" : "Error"),
    ok || !f.output_detail ? null : h("span", {}, ` ${f.output_detail}`)
  );
}

export function mount(el) {
  const root = h("div", { class: "blocks", id: "cluster-root" });
  clear(el, h("h2", {}, "Cluster Manager"), root);

  let data = null;
  let linksDraft = [];
  let timer = null;

  async function load() {
    try {
      data = await get("/api/v2/cluster/status");
      linksDraft = (data.config?.profile_links || []).map((l) => ({ ...l }));
      render();
    } catch (err) {
      clear(root, h("p", { class: "note warn" }, `Could not load cluster status: ${err.message}`));
    }
  }

  async function saveRoleAndName(role, unitName, profileLinks = null) {
    try {
      const payload = { role, unit_name: unitName };
      if (profileLinks !== null) payload.profile_links = profileLinks;
      data = await put("/api/v2/cluster/config", payload);
      linksDraft = (data.config?.profile_links || []).map((l) => ({ ...l }));
      toast("Cluster settings saved");
      render();
    } catch (err) {
      toast(`Could not save: ${err.message}`, "error");
    }
  }

  function roleBlock() {
    const cfg = data.config || {};
    const me = data.self || {};
    const conflicts = data.conflicting_leaders || [];

    const roleSel = h(
      "select",
      { id: "cluster-role", "aria-label": "Cluster role" },
      [
        { value: "standalone", label: "Standalone (single unit)" },
        { value: "leader", label: "Leader (auto-discovers followers; one per LAN)" },
        { value: "follower", label: "Follower (managed by LAN Leader)" },
      ].map((o) => h("option", { value: o.value, selected: o.value === cfg.role }, o.label))
    );
    const netName = me.name || cfg.unit_name || "";
    const saveBtn = h(
      "button",
      {
        class: "btn btn-primary",
        type: "button",
        onclick: () => saveRoleAndName(roleSel.value, netName),
      },
      "Save role"
    );

    const notes = [];
    if (conflicts.length) {
      const other = conflicts[0];
      notes.push(
        h(
          "p",
          { class: "note warn" },
          `Another Leader is already advertising on this LAN: ${other.name} (${other.ip}). Only one unit on the LAN should be Leader.`
        )
      );
    }
    if (cfg.role === "follower") {
      notes.push(
        h(
          "p",
          { class: "note" },
          "This unit is advertising itself as a Follower on the LAN. The Leader can view status, trigger updates, and switch between profiles defined on this unit."
        )
      );
    }

    return h(
      "section",
      { class: "block", id: "block-cluster-role" },
      h("header", {}, h("h3", {}, "This unit"), h("span", { class: "summary" }, `${cfg.role || "standalone"} \u00b7 ${netName}`)),
      h(
        "div",
        { class: "block-body" },
        ...notes,
        h(
          "div",
          { class: "fields" },
          h("div", { class: "field" }, h("span", { class: "field-label" }, "Role"), roleSel),
          h(
            "div",
            { class: "field" },
            h("span", { class: "field-label" }, "Network name"),
            h(
              "p",
              { class: "small", style: "margin:4px 0" },
              h("strong", {}, netName || "hydrasound"),
              " \u2014 ",
              h("a", { href: "#/configure/network" }, "Change in Network & DBA")
            )
          ),
          h("div", { class: "field" }, h("div", { class: "buttons" }, saveBtn))
        )
      )
    );
  }

  function followersBlock() {
    const followers = data.followers || [];
    const refreshBtn = h(
      "button",
      {
        class: "btn",
        type: "button",
        onclick: async () => {
          refreshBtn.disabled = true;
          try {
            data = await post("/api/v2/cluster/refresh");
            render();
            toast("Followers refreshed");
          } catch (err) {
            toast(`Refresh failed: ${err.message}`, "error");
          } finally {
            refreshBtn.disabled = false;
          }
        },
      },
      "Refresh followers"
    );

    const rows = followers.map((f) => {
      const online = f.status === "online";
      const profs = f.available_profiles || [];
      const profSel = h(
        "select",
        { "aria-label": `Profile for ${f.name}`, disabled: !online || !profs.length },
        profs.length
          ? profs.map((p) => h("option", { value: p.id, selected: p.id === f.active_profile_id }, p.name))
          : h("option", { value: "" }, "No profiles")
      );
      const switchBtn = h(
        "button",
        {
          class: "btn btn-sm",
          type: "button",
          disabled: !online || !profs.length,
          onclick: async () => {
            switchBtn.disabled = true;
            try {
              await post(`/api/v2/cluster/followers/${encodeURIComponent(f.uuid)}/profile`, { profile_id: profSel.value });
              toast(`Switched ${f.name} to ${profileName(profs, profSel.value)}`);
              await load();
            } catch (err) {
              toast(`Profile switch failed: ${err.message}`, "error");
              switchBtn.disabled = false;
            }
          },
        },
        "Switch"
      );
      const updateBtn = h(
        "button",
        {
          class: "btn btn-sm",
          type: "button",
          disabled: !online,
          onclick: async () => {
            if (!window.confirm(`Update ${f.name} (${f.ip}) to the latest Hydra Sound release?`)) return;
            updateBtn.disabled = true;
            try {
              const res = await post(`/api/v2/cluster/followers/${encodeURIComponent(f.uuid)}/update`, {});
              toast(`Update started on ${f.name} (${res.tag || "latest"})`);
            } catch (err) {
              toast(`Update failed: ${err.message}`, "error");
            } finally {
              updateBtn.disabled = false;
            }
          },
        },
        "Update app"
      );
      const delBtn = h(
        "button",
        {
          class: "btn btn-sm btn-danger",
          type: "button",
          onclick: async () => {
            if (!window.confirm(`Remove ${f.name} from the summary? If discovered again later, it will reappear automatically.`)) return;
            try {
              data = await del(`/api/v2/cluster/followers/${encodeURIComponent(f.uuid)}`);
              toast(`Removed ${f.name}`);
              render();
            } catch (err) {
              toast(`Delete failed: ${err.message}`, "error");
            }
          },
        },
        "Delete"
      );

      const port = f.port || 8000;
      const addrLabel = f.ip ? `${f.ip}:${port}` : "unknown address";
      const addrEl = f.ip
        ? h(
            "a",
            {
              href: `http://${f.ip}:${port}/`,
              target: "_blank",
              rel: "noopener noreferrer",
              title: `Open ${f.name || f.ip} in a new tab`,
              style: "color:#60a5fa;text-decoration:underline;",
            },
            addrLabel
          )
        : addrLabel;

      return h(
        "li",
        { class: "modrow", dataset: { follower: f.uuid } },
        h(
          "div",
          {},
          h("strong", {}, f.name || f.ip),
          h("span", { class: `badge ${online ? "badge-good" : "badge-warn"}`, style: "margin-left:8px" }, online ? "Online" : "Offline"),
          h("div", { class: "muted small" }, addrEl, ` \u00b7 ${f.git_tag || f.app_version || "unknown version"}`),
          outputLine(f, online),
          h("div", { class: "muted small" }, `Profiles: ${profs.length ? profs.map((p) => p.name).join(", ") : "none"} \u00b7 Active: ${profileName(profs, f.active_profile_id)}`)
        ),
        h("div", { class: "buttons" }, profSel, switchBtn, updateBtn, delBtn)
      );
    });

    return h(
      "section",
      { class: "block", id: "block-cluster-followers" },
      h("header", {}, h("h3", {}, "Discovered followers"), h("span", { class: "summary" }, `${followers.length} unit(s)`)),
      h(
        "div",
        { class: "block-body" },
        h("div", { class: "buttons", style: "margin-bottom:10px" }, refreshBtn),
        followers.length
          ? h("ul", { class: "modlist" }, ...rows)
          : h("p", { class: "muted" }, "No followers discovered yet. Set another Hydra Sound unit's role to Follower on the same LAN and it will appear here automatically.")
      )
    );
  }

  function linksBlock() {
    const leaderProfs = data.self?.available_profiles || [];
    const followers = data.followers || [];

    const followerChoices = [
      { value: "*", label: "All followers" },
      ...followers.map((f) => ({ value: f.uuid, label: f.name || f.ip })),
    ];

    const collectFollowerProfs = (fUuid) => {
      if (fUuid === "*") {
        const seen = new Map();
        for (const f of followers) {
          for (const p of f.available_profiles || []) {
            if (!seen.has(p.id)) seen.set(p.id, p.name);
          }
        }
        return [...seen.entries()].map(([id, name]) => ({ id, name }));
      }
      const hit = followers.find((f) => f.uuid === fUuid);
      return hit?.available_profiles || [];
    };

    const rows = linksDraft.map((lnk, idx) => {
      const lSel = h(
        "select",
        { "aria-label": "Leader profile" },
        leaderProfs.map((p) => h("option", { value: p.id, selected: p.id === lnk.leader_profile_id }, p.name))
      );
      lSel.addEventListener("change", () => {
        linksDraft[idx].leader_profile_id = lSel.value;
      });

      const fSel = h(
        "select",
        { "aria-label": "Target follower" },
        followerChoices.map((o) => h("option", { value: o.value, selected: o.value === lnk.follower_uuid }, o.label))
      );
      fSel.addEventListener("change", () => {
        linksDraft[idx].follower_uuid = fSel.value;
        const fp = collectFollowerProfs(fSel.value);
        if (fp.length && !fp.some((p) => p.id === linksDraft[idx].follower_profile_id)) {
          linksDraft[idx].follower_profile_id = fp[0].id;
        }
        render();
      });

      const fProfs = collectFollowerProfs(lnk.follower_uuid);
      const fpSel = fProfs.length
        ? h(
            "select",
            { "aria-label": "Follower profile" },
            fProfs.map((p) => h("option", { value: p.id, selected: p.id === lnk.follower_profile_id }, p.name))
          )
        : h("input", {
            type: "text",
            value: lnk.follower_profile_id || "",
            placeholder: "follower profile id",
          });
      fpSel.addEventListener("change", () => {
        linksDraft[idx].follower_profile_id = fpSel.value;
      });

      const rmBtn = h(
        "button",
        {
          class: "btn btn-sm btn-danger",
          type: "button",
          onclick: () => {
            linksDraft.splice(idx, 1);
            render();
          },
        },
        "Remove"
      );

      return h(
        "li",
        { class: "modrow" },
        h("div", { class: "buttons" }, h("span", { class: "small" }, "Leader:"), lSel, h("span", { class: "small" }, "\u2192"), fSel, h("span", { class: "small" }, "to:"), fpSel),
        rmBtn
      );
    });

    const addBtn = h(
      "button",
      {
        class: "btn",
        type: "button",
        onclick: () => {
          const lp = leaderProfs[0]?.id || "music";
          const fp = collectFollowerProfs("*")[0]?.id || lp;
          linksDraft.push({ leader_profile_id: lp, follower_uuid: "*", follower_profile_id: fp });
          render();
        },
      },
      "Add profile link"
    );

    const saveBtn = h(
      "button",
      {
        class: "btn btn-primary",
        type: "button",
        onclick: () => saveRoleAndName(data.config.role, data.config.unit_name || "", linksDraft),
      },
      "Save profile links"
    );

    return h(
      "section",
      { class: "block", id: "block-cluster-links" },
      h("header", {}, h("h3", {}, "Profile linkage"), h("span", { class: "summary" }, `${linksDraft.length} rule(s)`)),
      h(
        "div",
        { class: "block-body" },
        h("p", { class: "muted small" }, "When this Leader switches profiles, matching Followers automatically switch to the linked profile."),
        rows.length ? h("ul", { class: "modlist" }, ...rows) : h("p", { class: "muted small" }, "No linkage rules yet."),
        h("div", { class: "buttons", style: "margin-top:10px" }, addBtn, saveBtn)
      )
    );
  }

  function render() {
    if (!data) return;
    const isLeader = data.config?.role === "leader";
    clear(root, roleBlock(), ...(isLeader ? [followersBlock(), linksBlock()] : []));
  }

  load();
  timer = setInterval(async () => {
    if (root.contains(document.activeElement) && document.activeElement !== document.body) return;
    try {
      data = await get("/api/v2/cluster/status");
      render();
    } catch {}
  }, 10000);

  return () => {
    if (timer) clearInterval(timer);
  };
}
