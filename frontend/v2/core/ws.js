// Live status over /ws/status with automatic reconnect.

export function connectStatus({ onMessage, onState }) {
  let ws = null;
  let timer = null;
  let closed = false;

  const open = () => {
    const scheme = location.protocol === "https:" ? "wss:" : "ws:";
    ws = new WebSocket(`${scheme}//${location.host}/ws/status`);
    ws.onopen = () => onState && onState(true);
    ws.onmessage = (ev) => {
      try {
        onMessage(JSON.parse(ev.data));
      } catch {
        /* ignore malformed frames */
      }
    };
    ws.onclose = () => {
      onState && onState(false);
      if (!closed) timer = setTimeout(open, 2000);
    };
    ws.onerror = () => ws.close();
  };

  open();
  return () => {
    closed = true;
    clearTimeout(timer);
    if (ws) ws.close();
  };
}
