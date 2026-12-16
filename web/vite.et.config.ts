// Camera Lab on a different public folder, e.g. an E.T. bundle from scripts/et/make_viz_bundle.py.
// web/public stays as it is (scripts/audit-environments.ts expects only stadium and factory there).
//
//   ET_VIZ_PUBLIC=/path/to/bundle npx vite --config web/vite.et.config.ts --configLoader runner
//   then open http://127.0.0.1:4174/et-index.html
import { defineConfig } from "vite";
import * as path from "node:path";
import { cameraPipelineApiPlugin } from "./pipeline-api-plugin";

const webRoot = import.meta.dirname;
const publicDir = process.env.ET_VIZ_PUBLIC
  ? path.resolve(process.env.ET_VIZ_PUBLIC)
  : path.resolve(webRoot, "public");

export default defineConfig({
  root: webRoot,
  base: "./",
  publicDir,
  plugins: [
    cameraPipelineApiPlugin({
      environmentsDirectory: path.join(publicDir, "environments"),
    }),
  ],
  server: { host: "127.0.0.1", port: 4174 },
  preview: { host: "127.0.0.1", port: 4174 },
});
