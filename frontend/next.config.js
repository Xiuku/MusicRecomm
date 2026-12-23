/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  images: {
    remotePatterns: [
      {
        protocol: "https",
        hostname: "images.unsplash.com",
      },
      {
        protocol: "https",
        hostname: "**.mzstatic.com",
      },
      {
        protocol: "https",
        hostname: "**.spotifycdn.com",
      },
      {
        protocol: "https",
        hostname: "i.scdn.co",
      },
      {
        protocol: "https",
        hostname: "**.ytimg.com",
      },
      {
        protocol: "https",
        hostname: "static.vocadb.net",
      },
      {
        protocol: "https",
        hostname: "**.nimg.jp",
      },
    ],
  },
  async rewrites() {
    const rawBackend =
      process.env.BACKEND_ORIGIN ||
      process.env.NEXT_PUBLIC_BACKEND_ORIGIN ||
      "http://127.0.0.1:8000";
    const backendOrigin = rawBackend
      .trim()
      .replace(/\/+$/, "")
      .replace(/\/api\/v1$/i, "");

    return [
      {
        source: "/api/v1/:path*",
        destination: `${backendOrigin}/api/v1/:path*`,
      },
      {
        source: "/health",
        destination: `${backendOrigin}/health`,
      },
    ];
  },
};

module.exports = nextConfig;
