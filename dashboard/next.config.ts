import type { NextConfig } from "next";

// The browser only ever talks to this server. /api is forwarded to Shipyard's FastAPI server
// (`shipyard serve`), so the session cookie stays same-origin and no CORS is needed.
const api = process.env.SHIPYARD_API_URL ?? "http://127.0.0.1:8001";

const config: NextConfig = {
  poweredByHeader: false,
  async rewrites() {
    return [{ source: "/api/:path*", destination: `${api}/api/:path*` }];
  },
  async headers() {
    return [
      {
        source: "/:path*",
        headers: [
          { key: "X-Frame-Options", value: "DENY" },
          { key: "X-Content-Type-Options", value: "nosniff" },
          { key: "Referrer-Policy", value: "same-origin" },
        ],
      },
    ];
  },
};

export default config;
