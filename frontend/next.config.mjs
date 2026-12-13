/** Production build is a static export served by the FastAPI backend (same origin,
 *  so the session cookie and WebSocket just work). In dev, API calls are proxied. */
const isExport = !!process.env.NEXT_EXPORT;
const backend = process.env.BACKEND_URL || "http://127.0.0.1:8000";

export default {
  output: isExport ? "export" : undefined,
  distDir: isExport ? "out" : ".next",
  images: { unoptimized: true },
  reactStrictMode: true,
  ...(isExport ? {} : {
    async rewrites() {
      return [
        { source: "/api/:path*", destination: `${backend}/api/:path*` },
        { source: "/ws", destination: `${backend}/ws` },
      ];
    },
  }),
};
