// Runs the Windows helper's tests (helper/tests, Python stdlib unittest) and checks every helper file compiles.
// Part of `pnpm test`, which `pnpm build` runs first: a failing test stops the Vercel deploy, so it never reaches a pharmacy.
// No Python on the machine: say so and skip (the web tests still gate the deploy).
import { spawnSync } from "node:child_process";
import { readdirSync } from "node:fs";

const py = ["python3", "python"].find((cmd) => spawnSync(cmd, ["--version"]).status === 0);
if (!py) {
  console.warn("helper tests skipped: no python3 on this machine");
  process.exit(0);
}
const run = (args) => spawnSync(py, args, { cwd: "helper", stdio: "inherit" }).status ?? 1;
const pyFiles = (dir) => readdirSync(`helper/${dir}`).filter((f) => f.endsWith(".py")).map((f) => (dir === "." ? f : `${dir}/${f}`));
const compiled = run(["-m", "py_compile", ...pyFiles("."), ...pyFiles("bridge")]);
const tested = run(["-m", "unittest", "discover", "-s", "tests", "-t", "."]);
process.exit(compiled || tested);
