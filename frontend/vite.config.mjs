import path from "node:path";
import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

const frontendDir = path.dirname(fileURLToPath(import.meta.url));
const projectDir = path.resolve(frontendDir, "..");

/**
 * Builds the self-contained admin Markdown editor bundle with vendor chunk
 * splitting so React and CodeMirror core stay cached independently and every
 * chunk stays under 500 kB.
 *
 * Rebuild with:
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
        manualChunks(id) {
          if (!id.includes("node_modules")) return undefined;
          if (
            id.includes("/react/") ||
            id.includes("\\react\\") ||
            id.includes("/react-dom/") ||
            id.includes("\\react-dom\\") ||
            id.includes("/scheduler/") ||
            id.includes("\\scheduler\\")
          ) {
            return "vendor-react";
          }
          if (
            id.includes("@codemirror/state") ||
            id.includes("@codemirror/view") ||
            id.includes("@codemirror/commands") ||
            id.includes("@codemirror/search") ||
            id.includes("@codemirror/autocomplete") ||
            id.includes("crelt") ||
            id.includes("style-mod") ||
            id.includes("w3c-keyname")
          ) {
            return "vendor-cm-core";
          }
          if (
            id.includes("@codemirror/language") ||
            id.includes("@codemirror/lang-markdown") ||
            id.includes("@lezer/common") ||
            id.includes("@lezer/highlight") ||
            id.includes("@lezer/lr") ||
            id.includes("@lezer/markdown")
          ) {
            return "vendor-cm-markdown";
          }
          return undefined;
        },
        assetFileNames: (assetInfo) => {
          const name = assetInfo.name || "";
          if (name.endsWith(".css")) return "atomic-editor.css";
          return "assets/[name]-[hash][extname]";
        },
      },
    },
  },
});
