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
      ws.onmessage = (e) => { setState(JSON.parse(e.data)); setLastUpdate(Date.now()); };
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
