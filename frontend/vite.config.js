import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
// Dev server runs on :5173. The API proxy forwards /cave-diver/api/* to the
// Flask backend (default :5001). Set CDV_API_URL to point at a different host
// if needed.
var apiUrl = process.env.CDV_API_URL || "http://127.0.0.1:5001";
export default defineConfig({
    // The app is served under a fixed path prefix — it deploys as a "local" CAVE
    // service at <host>/cave-diver. `base` makes Vite emit hashed asset URLs and
    // `import.meta.env.BASE_URL` under that prefix; the router basename and
    // apiFetch both read BASE_URL so the prefix lives in exactly one place.
    base: "/cave-diver/",
    plugins: [react()],
    server: {
        port: 5173,
        proxy: {
            "/cave-diver/api": {
                target: apiUrl,
                changeOrigin: true,
            },
        },
    },
});
