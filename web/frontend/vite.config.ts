import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// https://vite.dev/config/
export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8000",
        ws: true,
      },
      // report.html/frames -- FastAPI mounts these directly from runs_dir
      // (web/app.py). Only /api was proxied before, so a report.html link
      // (a plain relative href) 404'd into the SPA fallback and rendered a
      // blank page when viewed through the Vite dev server specifically;
      // production doesn't hit this since visionagent-web serves both the
      // built frontend and /runs from the same origin.
      "/runs": {
        target: "http://127.0.0.1:8000",
      },
      // Audit evidence images and audit.html, same story as /runs.
      "/audits": {
        target: "http://127.0.0.1:8000",
      },
    },
  },
});
