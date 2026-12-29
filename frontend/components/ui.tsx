"use client";
import { ReactNode, useEffect, useRef, useState } from "react";

export function Card({ title, right, children, className = "" }: { title?: string; right?: ReactNode; children: ReactNode; className?: string }) {
  return (
    <section className={`rounded-2xl bg-panel border border-line p-4 ${className}`}>
      {(title || right) && (
        <div className="mb-3 flex items-center justify-between">
          {title && <h2 className="text-xs font-semibold uppercase tracking-wider text-mute">{title}</h2>}
          {right}
        </div>
      )}
      {children}
    </section>
  );
}

export function Stat({ label, value, className = "" }: { label: string; value: ReactNode; className?: string }) {
  return (
    <div className="min-w-0">
      <div className="text-[11px] uppercase tracking-wide text-mute">{label}</div>
      <div className={`truncate font-mono text-base tabular-nums ${className}`}>{value}</div>
    </div>
  );
}

export function Dot({ ok }: { ok: boolean }) {
  return <span className={`inline-block h-2 w-2 rounded-full ${ok ? "bg-up" : "bg-down animate-pulse"}`} />;
}

export function Badge({ children, tone = "mute" }: { children: ReactNode; tone?: "up" | "down" | "warn" | "accent" | "mute" }) {
  const c = { up: "bg-up/15 text-up", down: "bg-down/15 text-down", warn: "bg-warn/15 text-warn",
              accent: "bg-accent/15 text-accent", mute: "bg-line text-mute" }[tone];
  return <span className={`shrink-0 whitespace-nowrap rounded-full px-2 py-0.5 text-[11px] font-semibold ${c}`}>{children}</span>;
}

export function Sparkline({ data, up }: { data: number[]; up: boolean }) {
  if (data.length < 2) return <div className="h-10" />;
  const min = Math.min(...data), max = Math.max(...data);
  const w = 120, h = 40;
  const pts = data.map((v, i) => `${(i / (data.length - 1)) * w},${h - ((v - min) / (max - min || 1)) * h}`).join(" ");
  return (
    <svg viewBox={`0 0 ${w} ${h}`} className="h-10 w-full" preserveAspectRatio="none">
      <polyline points={pts} fill="none" strokeWidth="1.5" className={up ? "stroke-up" : "stroke-down"} />
    </svg>
  );
}

export function Btn({ children, onClick, tone = "accent", disabled, big }: {
  children: ReactNode; onClick?: () => void; tone?: "accent" | "up" | "down" | "warn" | "mute"; disabled?: boolean; big?: boolean;
}) {
  const c = { accent: "bg-accent", up: "bg-up text-black", down: "bg-down", warn: "bg-warn text-black", mute: "bg-line" }[tone];
  return (
    <button onClick={onClick} disabled={disabled}
      className={`${c} ${big ? "py-4 text-base" : "py-3 text-sm"} w-full rounded-xl font-semibold transition active:scale-[.98] disabled:opacity-40`}>
      {children}
    </button>
  );
}

/** Bottom sheet confirmation — big touch targets, explicit confirm. */
export function Sheet({ open, onClose, title, children }: { open: boolean; onClose: () => void; title: string; children: ReactNode }) {
  if (!open) return null;
  return (
    <div className="fixed inset-0 z-50 flex items-end bg-black/60" onClick={onClose}>
      <div className="w-full rounded-t-3xl border-t border-line bg-panel p-5 pb-[calc(env(safe-area-inset-bottom)+20px)]"
        onClick={(e) => e.stopPropagation()}>
        <div className="mx-auto mb-4 h-1 w-10 rounded-full bg-line" />
        <h3 className="mb-3 text-lg font-semibold">{title}</h3>
        {children}
      </div>
    </div>
  );
}

/** Press-and-hold button for destructive actions (avoids accidental taps in a pocket). */
export function HoldButton({ label, onConfirm, ms = 1500 }: { label: string; onConfirm: () => void; ms?: number }) {
  const [p, setP] = useState(0);
  const t = useRef<ReturnType<typeof setInterval> | null>(null);
  const start = () => {
    const t0 = Date.now();
    t.current = setInterval(() => {
      const v = Math.min(1, (Date.now() - t0) / ms);
      setP(v);
      if (v >= 1) { end(); onConfirm(); }
    }, 30);
  };
  const end = () => { if (t.current) clearInterval(t.current); t.current = null; setP(0); };
  useEffect(() => end, []);
  return (
    <button onPointerDown={start} onPointerUp={end} onPointerLeave={end} onContextMenu={(e) => e.preventDefault()}
      className="relative w-full select-none overflow-hidden rounded-xl bg-down/20 py-4 font-bold text-down ring-1 ring-down">
      <span className="absolute inset-y-0 left-0 bg-down/40" style={{ width: `${p * 100}%` }} />
      <span className="relative">{p > 0 ? "Keep holding…" : label}</span>
    </button>
  );
}

/** A number that glides to each new value (≈0.4 s ease-out) instead of jumping. */
export function Rolling({ value, format, ms = 400 }: { value: number | null | undefined; format: (n: number) => string; ms?: number }) {
  const [shown, setShown] = useState<number | null>(value ?? null);
  const from = useRef<number | null>(value ?? null);
  const raf = useRef<number | null>(null);
  useEffect(() => {
    if (value === null || value === undefined) { setShown(null); from.current = null; return; }
    const start = from.current ?? value;
    if (start === value) { setShown(value); from.current = value; return; }
    const t0 = performance.now();
    if (raf.current) cancelAnimationFrame(raf.current);
    const step = (t: number) => {
      const k = Math.min(1, (t - t0) / ms);
      const v = start + (value - start) * (1 - Math.pow(1 - k, 3));
      from.current = v;
      setShown(v);
      if (k < 1) raf.current = requestAnimationFrame(step);
    };
    raf.current = requestAnimationFrame(step);
    return () => { if (raf.current) cancelAnimationFrame(raf.current); };
  }, [value, ms]);
  return <>{shown === null ? "—" : format(shown)}</>;
}
