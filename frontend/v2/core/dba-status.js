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

// A slave's AES67 receiver reports "connected" while a stream arrives ("RX ..." in older builds).
export function aes67Receiving(status) {
  const s = String(status || "").trim().toLowerCase();
  return s === "connected" || /\brx\b/.test(s);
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

// Master only: one line about the paired rear slave, from the master's own heartbeat poll
// (slave_health). Returns null when this node has no paired slave. `ok` is true only when the
// slave answers, has PTP locked and reports AES67 receive.
export function slaveLine(st) {
  if (st?.node_role !== "master" || !st.dba?.paired_slave_ip) return null;
  const sl = st.slave_health || {};
  const name = st.dba.paired_slave_name || st.dba.paired_slave_ip;
  if (!sl.online) {
    return { ok: false, text: `Rear slave ${name} \u00b7 ${sl.status === "unpaired" ? "not reachable" : sl.status || "offline"}` };
  }
  const locked = String(sl.ptp_lock_state || "").toUpperCase() === "SLAVE_LOCKED";
  const rx = aes67Receiving(sl.aes67_status);
  // PTP can be locked to the Master's network clock while that clock itself is wrong. The sound needs both right.
  const off = Number(sl.clock_off_s || 0);
  const sync = off ? `clock ${Math.round(Math.abs(off))} s ${off > 0 ? "ahead of" : "behind"} this box: the rear is probably silent` : locked ? "in sync" : `PTP ${sl.ptp_lock_state || "unknown"}`;
  const bits = [`Rear slave ${name} connected`, sync];
  if (sl.ptp_offset_ns !== null && sl.ptp_offset_ns !== undefined) bits.push(`offset ${Math.round(sl.ptp_offset_ns)} ns`);
  // The slave reports the level of what it receives (v6.3.1+): packets of zeros look connected.
  const silent = rx && Number(sl.aes67_rx_silent_s || 0) >= 10;
  bits.push(!rx ? `AES67 ${sl.aes67_status || "idle"}` : silent ? `receiving silence (${Math.round(sl.aes67_rx_silent_s)} s)` : "receiving AES67");
  if (rx && !silent && sl.aes67_rx_peak_dbfs !== null && sl.aes67_rx_peak_dbfs !== undefined) bits.push(`peak ${sl.aes67_rx_peak_dbfs} dBFS`);
  if (sl.rtt_ms) bits.push(`${sl.rtt_ms} ms`);
  return { ok: locked && !off && rx && !silent, text: bits.join(" \u00b7 ") };
}
