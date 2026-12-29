"use client";
import { useEffect, useRef, useState } from "react";
import { api, State } from "./api";

/** Live engine state over WebSocket, with automatic reconnect and HTTP polling fallback. */
export function useEngineState(enabled: boolean) {
  const [state, setState] = useState<State | null>(null);
  const [connected, setConnected] = useState(false);
  const [lastUpdate, setLastUpdate] = useState(0);
  const wsRef = useRef<WebSocket | null>(null);

  useEffect(() => {
    if (!enabled) return;
    let stop = false;
    let retry = 0;
    let poll: ReturnType<typeof setInterval> | null = null;

    const startPolling = () => {
      if (poll) return;
      poll = setInterval(async () => {
        try { setState(await api<State>("/api/state")); setLastUpdate(Date.now()); } catch { /* ignore */ }
      }, 3000);
    };
    const connect = () => {
      if (stop) return;
      const proto = location.protocol === "https:" ? "wss" : "ws";
      const ws = new WebSocket(`${proto}://${location.host}/ws`);
      wsRef.current = ws;
      ws.onopen = () => {
        retry = 0; setConnected(true);
        if (poll) { clearInterval(poll); poll = null; }
      };
      ws.onmessage = (e) => {
        const m = JSON.parse(e.data);
        if (m.type === "pos") {          // light 4×/s update for the open trade
          setState((s) => (s && s.position && s.position.symbol === m.symbol
            ? { ...s, position: { ...s.position, ltp: m.ltp, unrealized_net: m.unrealized_net,
                underlying_ltp: m.underlying_ltp ?? s.position.underlying_ltp, peak: m.peak ?? s.position.peak } }
            : s));
          return;
        }
        setState(m); setLastUpdate(Date.now());
      };
      ws.onclose = () => {
        setConnected(false); startPolling();
        if (!stop) setTimeout(connect, Math.min(15000, 1000 * 2 ** retry++));
      };
      ws.onerror = () => ws.close();
    };
    connect();
    // phones suspend sockets in the background: reconnect when the app comes back
    const onVis = () => {
      if (document.visibilityState === "visible" && wsRef.current?.readyState !== WebSocket.OPEN) {
        wsRef.current?.close(); connect();
      }
    };
    document.addEventListener("visibilitychange", onVis);
    return () => {
      stop = true; wsRef.current?.close(); if (poll) clearInterval(poll);
      document.removeEventListener("visibilitychange", onVis);
    };
  }, [enabled]);

  return { state, connected, lastUpdate };
}
