import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { resolve } from "node:path";
import packageInfo from "./package.json" with { type: "json" };

export default defineConfig({
  base: "./",
  plugins: [react()],
  define: { "import.meta.env.VITE_FACEID_UI_VERSION": JSON.stringify(packageInfo.version) },
  build: {
    outDir: resolve(import.meta.dirname, "../static"),
    emptyOutDir: true,
    sourcemap: false,
    rollupOptions: {
      output: {
        entryFileNames: `assets/faceid-${packageInfo.version}.js`,
        chunkFileNames: "assets/[name]-[hash].js",
        assetFileNames: asset => asset.name?.endsWith(".css") ? `assets/faceid-${packageInfo.version}[extname]` : "assets/[name]-[hash][extname]"
      }
    }
  }
});
