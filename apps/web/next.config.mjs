/** Same-origin reverse proxy to FastAPI (browser never talks to model/ERP/mailbox directly). */
const API_ORIGIN = process.env.API_ORIGIN || "http://127.0.0.1:8080";
const nextConfig = {
  output: "standalone",
  poweredByHeader: false,
  distDir: process.env.NEXT_DIST_DIR || ".next",
  reactStrictMode: true,
  async rewrites() {
    return [
      { source: "/api/:path*", destination: `${API_ORIGIN}/api/:path*` },
      { source: "/auth/:path*", destination: `${API_ORIGIN}/auth/:path*` },
      { source: "/metrics", destination: `${API_ORIGIN}/metrics` },
    ];
  },
};
export default nextConfig;
