// Build parts items with the editor's kit (editor/src/kit.js) in node, with three.js from editor/vendor, and print each
// item's bounding box in the plan frame. Used by tests/test_bedding.py; by hand: node tests/editor_kit_node.mjs '<json>'
// where <json> is {"name": catalog entry, ...}.
import * as mod from "node:module";
import { pathToFileURL } from "node:url";

const vendor = new URL("../editor/vendor/three@0.170.0/", import.meta.url).href;
const map = (spec) => (spec === "three" ? `${vendor}build/three.module.js` : spec.startsWith("three/addons/") ? `${vendor}examples/jsm/${spec.slice(13)}` : null);
if (mod.registerHooks) mod.registerHooks({ resolve: (spec, ctx, next) => (map(spec) ? { url: map(spec), shortCircuit: true } : next(spec, ctx)) });
else {
  const hooks = `export async function resolve(spec, ctx, next) {
    if (spec === "three") return { url: "${vendor}build/three.module.js", shortCircuit: true };
    if (spec.startsWith("three/addons/")) return { url: "${vendor}examples/jsm/" + spec.slice(13), shortCircuit: true };
    return next(spec, ctx);
  }`;
  mod.register("data:text/javascript," + encodeURIComponent(hooks), pathToFileURL("./"));
}

const THREE = await import("three");
const { buildModel } = await import(new URL("../editor/src/kit.js", import.meta.url).href);
const out = {};
for (const [name, spec] of Object.entries(JSON.parse(process.argv[2]))) {
  const g = buildModel(spec);
  g.updateMatrixWorld(true);
  const bb = new THREE.Box3().setFromObject(g);
  let meshes = 0;
  g.traverse((o) => { if (o.isMesh) meshes++; });
  // editor frame (x, y_up, z_front) -> plan (x, -z, y)
  out[name] = { min: [bb.min.x, -bb.max.z, bb.min.y], max: [bb.max.x, -bb.min.z, bb.max.y], meshes };
}
console.log(JSON.stringify(out));
