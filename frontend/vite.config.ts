/// <reference types="vitest/config" />
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// The UI always calls /api on its OWN origin. In dev, Vite forwards /api to the backend; in Docker,
// nginx does the same (nginx.conf). One origin = no CORS, no "localhost inside Docker" confusion.
const backend = process.env.BACKEND_URL ?? "http://localhost:8000";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: { port: 5173, proxy: { "/api": { target: backend, changeOrigin: true } } },
  test: { environment: "node", include: ["src/**/*.test.ts"] },
});
