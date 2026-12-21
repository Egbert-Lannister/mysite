import path from "node:path";
import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

const frontendDir = path.dirname(fileURLToPath(import.meta.url));
const projectDir = path.resolve(frontendDir, "..");

/**
 * Builds the self-contained admin Markdown editor bundle.
 *
 * The compiled files are committed under static/admin/atomic-editor so Django
 * deployments do not need Node at runtime. Rebuild with:
 *   pnpm run build:editor
 */
export default defineConfig({
  root: frontendDir,
  plugins: [react()],
  base: "/static/admin/atomic-editor/",
  build: {
    outDir: path.resolve(projectDir, "static/admin/atomic-editor"),
    emptyOutDir: true,
    manifest: false,
    sourcemap: false,
    rollupOptions: {
      input: path.resolve(frontendDir, "atomic-editor/main.jsx"),
      output: {
        entryFileNames: "atomic-editor.js",
        chunkFileNames: "chunks/[name]-[hash].js",
        assetFileNames: (assetInfo) => {
          const name = assetInfo.name || "";
          if (name.endsWith(".css")) return "atomic-editor.css";
          return "assets/[name]-[hash][extname]";
        },
      },
    },
  },
});
