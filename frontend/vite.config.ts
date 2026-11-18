import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// 开发服务器：npm run dev -- --host 127.0.0.1 --port 7100
//（Vite 原生转发 CLI host/port 参数；Kimi Work 预览生命周期按端口重映射）
export default defineConfig({
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: false,
  },
  build: {
    outDir: "dist",
    // R-FE-05：生产构建不公开 sourcemap（避免源码经 .map 还原）
  },
});
