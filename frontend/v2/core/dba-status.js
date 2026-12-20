// One-line DBA / PTP status shared by Configure -> Network and the Signal flow page, built from
// GET /api/dba/status, e.g. "Rear slave · PTP SLAVE_LOCKED · offset 32209 ns · PTP Deterministic".

export function ptpText(st) {
  if (!st) return "no data yet";
  const s = st.status || {};
  const bits = [s.lock_state || "UNLOCKED"];
  if (s.offset_ns !== null && s.offset_ns !== undefined) bits.push(`offset ${Math.round(s.offset_ns)} ns`);
  if (s.timing_mode) bits.push(s.timing_mode);
  if (s.error) bits.push(s.error);
  return bits.join(" \u00b7 ");
}

export function roleLabel(role) {
  return role === "master" ? "Master" : role === "slave_dba" ? "Rear slave" : "Standalone";
}

// The banner's colour class: green when PTP is locked, accent while it is running but not locked.
export function dbaStatusClass(st) {
  const locked = st?.ptp?.status?.lock_state;
  const good = locked === "SLAVE_LOCKED" || locked === "MASTER_GM";
  return good ? "good" : st?.ptp?.status?.running ? "dsp" : "";
}

// extras: also list the AES67 transmit counter and the paired slave (Configure -> Network does).
export function dbaStatusText(st, { extras = false } = {}) {
  const role = st.node_role;
  let text = `${roleLabel(role)} \u00b7 PTP ${ptpText(st.ptp)}`;
  if (extras) {
    if (st.aes67_tx?.running) text += `, AES67 sending (${st.aes67_tx.packets_sent} packets)`;
    const sl = st.slave_health || {};
    if (role === "master" && st.dba?.paired_slave_ip) {
      text += `, slave ${sl.online ? "online" : sl.status || "offline"}${sl.rtt_ms ? ` (${sl.rtt_ms} ms)` : ""}`;
    }
  }
  return text;
}
