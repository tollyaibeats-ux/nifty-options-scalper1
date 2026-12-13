"use client";
import { useEffect, useRef } from "react";
import { createChart, IChartApi, IPriceLine, ISeriesApi, LineStyle, UTCTimestamp } from "lightweight-charts";
import type { Position } from "@/lib/api";

// lightweight-charts renders timestamps as UTC; shift by IST so the axis shows exchange time
const IST = 5.5 * 3600;

export default function PositionChart({ pos }: { pos: Position }) {
  const el = useRef<HTMLDivElement>(null);
  const chart = useRef<IChartApi | null>(null);
  const series = useRef<ISeriesApi<"Candlestick"> | null>(null);
  const lines = useRef<IPriceLine[]>([]);

  useEffect(() => {
    if (!el.current) return;
    const c = createChart(el.current, {
      height: 220, layout: { background: { color: "transparent" }, textColor: "#8593a3", fontSize: 11 },
      grid: { vertLines: { color: "#1e2733" }, horzLines: { color: "#1e2733" } },
      rightPriceScale: { borderColor: "#1e2733" },
      timeScale: { borderColor: "#1e2733", timeVisible: true, secondsVisible: false },
      handleScroll: false, handleScale: false,
    });
    series.current = c.addCandlestickSeries({ upColor: "#22c55e", downColor: "#ef4444", borderVisible: false,
      wickUpColor: "#22c55e", wickDownColor: "#ef4444" });
    chart.current = c;
    const ro = new ResizeObserver(() => c.applyOptions({ width: el.current!.clientWidth }));
    ro.observe(el.current);
    return () => { ro.disconnect(); c.remove(); };
  }, []);

  useEffect(() => {
    const s = series.current;
    if (!s) return;
    s.setData(pos.candles.map((k) => ({ ...k, time: (k.time + IST) as UTCTimestamp })));
    lines.current.forEach((l) => s.removePriceLine(l));
    lines.current = [
      s.createPriceLine({ price: pos.entry_price, color: "#3b82f6", lineWidth: 1, lineStyle: LineStyle.Solid, title: "entry" }),
      s.createPriceLine({ price: pos.stop, color: "#ef4444", lineWidth: 1, lineStyle: LineStyle.Dashed, title: "stop" }),
      s.createPriceLine({ price: pos.target, color: "#22c55e", lineWidth: 1, lineStyle: LineStyle.Dashed, title: "target" }),
    ];
  }, [pos.candles, pos.entry_price, pos.stop, pos.target]);

  return <div ref={el} className="w-full" />;
}
