#!/usr/bin/env node
/**
 * Shared release / publish preflight.
 *
 * One source of truth for:
 *   1. Version match between the CLI package and core package (and the current git tag when checked from
 *      a tag context).
 *   2. Stable versions use the `latest` npm dist-tag; prereleases use their
 *      first prerelease identifier (`beta`, `rc`, and so on).
 *   3. An idempotent publish plan that checks npm for each package + version
 *      and reports whether a fresh publish is needed.
 *
 * Used by both `packages/cli` release scripts (humans) and
 * `.github/workflows/publish.yml` (CI) so the rules cannot drift.
 *
 * Commands:
 *   check-versions [--require-tag]   Verify core/cli (and optional GITHUB_REF
 *                                    tag) all agree on the exact version.
 *   check-licenses                   Verify project/package SPDX metadata,
 *                                    docs, and the upstream later-version grant.
 *   prepare-packed-cli               Build core before CLI for pack/publish.
 *   npm-tag                          Print the computed npm dist-tag.
 *   publish-plan [--json|--github]   Decide which packages still need a
 *                                    publish. Idempotent: if a package
 *                                    version already exists on npm it is
 *                                    skipped (but version mismatches still
 *                                    fail loudly).
 *   verify-packed-core              Verify the core tarball includes package
 *                                    docs, its manifest, and every dist entry.
 *   verify-published-cli-manifest   Verify the published CLI registry metadata
 *                                    pins the core dependency to the exact
 *                                    shared version, matching the packed
 *                                    artifact contract.
 *   verify-npm [--package all|core|cli]
 *                                    Verify the published package version and
 *                                    dist-tag are visible on the public npm
 *                                    registry. Used after CI publish so a
 *                                    registry visibility problem fails the
 *                                    release pipeline instead of being fixed
 *                                    by a local publish.
 *
 * Idempotency rule: a CI rerun on the same tag must not republish an
 * already-published version, but must also never silently paper over a
 * version/tag mismatch. Version equality is checked first; npm existence
 * decides per-package skip.
 */
import { execFileSync, execSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, "../../..");
const ROOT_PKG = path.join(REPO_ROOT, "package.json");
const CORE_PKG = path.join(REPO_ROOT, "packages/core/package.json");
const CLI_PKG = path.join(REPO_ROOT, "packages/cli/package.json");
const ROOT_README = path.join(REPO_ROOT, "README.md");
const CLI_README = path.join(REPO_ROOT, "packages/cli/README.md");
const ROOT_COPYRIGHT = path.join(REPO_ROOT, "COPYRIGHT");
const LICENSE_MANUAL = path.join(
  REPO_ROOT,
  "docs/manual/appendix-f-feature-status.md",
);
const EXPECTED_LICENSE = "AGPL-3.0-or-later";
const FORBIDDEN_LICENSE = "AGPL-3.0-only";
const CLI_PACK_LIFECYCLE =
  "node scripts/release-preflight.js prepare-packed-cli && pnpm run sync-package-docs";
const HERMES_PYTHON_TEMPLATE_FILES = [
  "packages/cli/src/templates/trellis/scripts/hermes/__init__.py",
  "packages/cli/src/templates/trellis/scripts/hermes/experiment.py",
  "packages/cli/src/templates/trellis/scripts/hermes/guard.py",
  "packages/cli/src/templates/trellis/scripts/hermes/heartbeat.py",
  "packages/cli/src/templates/trellis/scripts/hermes/jobs.py",
  "packages/cli/src/templates/trellis/scripts/hermes/record.py",
  "packages/cli/src/templates/trellis/scripts/hermes/report.py",
  "packages/cli/src/templates/trellis/scripts/hermes/runner.py",
  "packages/cli/src/templates/trellis/scripts/hermes/runtime.py",
  "packages/cli/src/templates/trellis/scripts/hermes/validate.py",
  "packages/cli/src/templates/trellis/scripts/common/closure.py",
  "packages/cli/src/templates/trellis/scripts/common/dispatch.py",
  "packages/cli/src/templates/trellis/scripts/common/firewall.py",
  "packages/cli/src/templates/shared-hooks/hermes-runtime-guard.py",
  "packages/cli/src/templates/shared-hooks/inject-subagent-context.py",
  "packages/cli/src/templates/shared-hooks/inject-workflow-state.py",
];
const PACKED_CLI_REQUIRED_FILES = [
  "package/README.md",
  "package/LICENSE",
  "package/COPYRIGHT",
  "package/dist/templates/trellis/hermes/config.yaml",
  "package/dist/templates/hermes-runtime-compatibility.json",
  "package/dist/templates/trellis/hermes/HERMES_MAIN_AGENT_BOOT_GUARD.md",
  "package/dist/templates/trellis/hermes/state_machine.yaml",
  "package/dist/templates/trellis/scripts/hermes/experiment.py",
  "package/dist/templates/trellis/scripts/hermes/runner.py",
  "package/dist/templates/trellis/scripts/hermes/report.py",
  "package/dist/templates/trellis/scripts/common/closure.py",
  "package/dist/templates/trellis/scripts/common/dispatch.py",
  "package/dist/templates/trellis/hermes/schemas/result-envelope.schema.json",
  "package/dist/templates/shared-hooks/hermes-runtime-guard.py",
  "package/dist/templates/shared-hooks/inject-subagent-context.py",
  "package/dist/templates/shared-hooks/inject-workflow-state.py",
  "package/dist/templates/codex/hooks.json",
  "package/dist/templates/common/commands/status.md",
  "package/dist/templates/common/commands/handoff.md",
];

const RED = "\x1b[31m";
const YELLOW = "\x1b[33m";
const GREEN = "\x1b[32m";
const DIM = "\x1b[2m";
const RESET = "\x1b[0m";

function readJSON(p) {
  return JSON.parse(fs.readFileSync(p, "utf-8"));
}

function verifyLicenseConsistency({ quiet = false } = {}) {
  const manifests = [
    ["project", ROOT_PKG],
    ["core package", CORE_PKG],
    ["CLI package", CLI_PKG],
  ];
  for (const [label, manifestPath] of manifests) {
    const license = readJSON(manifestPath).license;
    if (license !== EXPECTED_LICENSE) {
      fail(
        `${label} SPDX license is "${license ?? "missing"}"; expected "${EXPECTED_LICENSE}".`,
      );
    }
  }

  const docs = [ROOT_README, CLI_README, LICENSE_MANUAL];
  for (const docPath of docs) {
    const text = fs.readFileSync(docPath, "utf-8");
    const relativePath = path.relative(REPO_ROOT, docPath);
    if (!text.includes(EXPECTED_LICENSE)) {
      fail(`${relativePath} does not state ${EXPECTED_LICENSE}.`);
    }
    if (text.includes(FORBIDDEN_LICENSE)) {
      fail(`${relativePath} still narrows the license to ${FORBIDDEN_LICENSE}.`);
    }
  }

  const copyright = fs.readFileSync(ROOT_COPYRIGHT, "utf-8");
  if (
    !/either version 3 of the License, or\s+\(at your option\) any later version\./s.test(
      copyright,
    )
  ) {
    fail(
      `COPYRIGHT must preserve the upstream "version 3 or any later version" grant.`,
    );
  }

  if (!quiet) {
    console.log(
      `${GREEN}ok${RESET} project, package, and documentation licenses agree on ${EXPECTED_LICENSE}.`,
    );
  }
}

function verifyCliPackLifecycle() {
  const scripts = readJSON(CLI_PKG).scripts ?? {};
  for (const lifecycle of ["prepack", "prepublishOnly"]) {
    if (scripts[lifecycle] !== CLI_PACK_LIFECYCLE) {
      fail(
        `CLI ${lifecycle} must run prepare-packed-cli before syncing package docs.`,
      );
    }
  }
}

function readVersions() {
  const core = readJSON(CORE_PKG);
  const cli = readJSON(CLI_PKG);
  return {
    coreName: core.name,
    coreVersion: core.version,
    cliName: cli.name,
    cliVersion: cli.version,
  };
}

function tagVersionFromEnv() {
  // GITHUB_REF for `push: tags: v*` looks like `refs/tags/v0.6.0-beta.12`.
  // GITHUB_REF_NAME on `release.published` is the tag name.
  const ref = process.env.GITHUB_REF_NAME || process.env.GITHUB_REF || "";
  const m = ref.match(/(?:refs\/tags\/)?v(\d+\.\d+\.\d+(?:-[A-Za-z0-9.+-]+)?)$/);
  return m ? m[1] : null;
}

export function computeNpmTag(version = readVersions().cliVersion) {
  const prerelease = version.match(/-([0-9A-Za-z-]+)/);
  return prerelease ? prerelease[1] : "latest";
}

export function npmVersionExists(pkgName, version) {
  try {
    const out = execSync(
      `npm view ${pkgName}@${version} version --json --registry=https://registry.npmjs.org/`,
      { encoding: "utf-8", stdio: ["pipe", "pipe", "pipe"], timeout: 15_000 },
    ).trim();
    if (!out) return false;
    // npm returns the literal version string for an exact-version match,
    // and an empty body for unknown versions.
    return JSON.parse(out) === version;
  } catch (err) {
    const stderr = err.stderr?.toString() ?? "";
    if (stderr.includes("E404") || stderr.includes("not found")) return false;
    // Any other npm failure (network, auth) should surface; don't pretend
    // the version doesn't exist, because that would trigger a republish.
    throw err;
  }
}

function npmViewJSON(args) {
  const out = execSync(
    `npm view ${args} --json --registry=https://registry.npmjs.org/`,
    { encoding: "utf-8", stdio: ["pipe", "pipe", "pipe"], timeout: 15_000 },
  ).trim();
  return out ? JSON.parse(out) : null;
}

async function sleep(ms) {
  await new Promise((resolve) => setTimeout(resolve, ms));
}

async function retry(label, fn) {
  const attempts = 6;
  let lastError;
  for (let i = 1; i <= attempts; i += 1) {
    try {
      return fn();
    } catch (err) {
      lastError = err;
      if (i === attempts) break;
      console.error(
        `${YELLOW}! ${label} not visible yet; retrying (${i}/${attempts})${RESET}`,
      );
      await sleep(10_000);
    }
  }
  throw lastError;
}

function fail(msg) {
  console.error(`${RED}x ${msg}${RESET}`);
  process.exit(1);
}

function checkVersions({ requireTag, quiet = false }) {
  verifyLicenseConsistency({ quiet: true });
  verifyCliPackLifecycle();
  const v = readVersions();
  if (v.coreVersion !== v.cliVersion) {
    fail(
      `Version mismatch:\n` +
        `  ${v.coreName}: ${v.coreVersion}\n` +
        `  ${v.cliName}:  ${v.cliVersion}\n` +
        `Both packages must share the exact same version. Re-run the release\n` +
        `bump script so they move together.`,
    );
  }
  const tagVersion = tagVersionFromEnv();
  if (requireTag) {
    if (!tagVersion) {
      fail(
        `Expected a git tag like v${v.cliVersion} via GITHUB_REF / GITHUB_REF_NAME but found "${
          process.env.GITHUB_REF_NAME || process.env.GITHUB_REF || ""
        }".`,
      );
    }
    if (tagVersion !== v.cliVersion) {
      fail(
        `Git tag version (${tagVersion}) does not match package version (${v.cliVersion}).\n` +
          `Refusing to publish: the tag, core package, and CLI package must agree.`,
      );
    }
  } else if (tagVersion && tagVersion !== v.cliVersion) {
    fail(
      `Git tag version (${tagVersion}) does not match package version (${v.cliVersion}).`,
    );
  }
  if (!quiet) {
    console.log(
      `${GREEN}ok${RESET} versions match: ${v.coreName}@${v.coreVersion} = ${v.cliName}@${v.cliVersion}` +
        (tagVersion ? ` = git tag v${tagVersion}` : ""),
    );
  }
  verifyHermesPythonTemplates({ quiet });
  return { ...v, tagVersion };
}

function preparePackedCli() {
  verifyLicenseConsistency({ quiet: true });
  verifyCliPackLifecycle();
  const v = readVersions();
  if (v.coreVersion !== v.cliVersion) {
    fail(
      `Version mismatch: ${v.coreName}@${v.coreVersion} != ${v.cliName}@${v.cliVersion}.`,
    );
  }
  execFileSync("pnpm", ["--filter", v.coreName, "build"], {
    cwd: REPO_ROOT,
    stdio: "inherit",
  });
  execFileSync("pnpm", ["--filter", v.cliName, "build"], {
    cwd: REPO_ROOT,
    stdio: "inherit",
  });
}

function verifyHermesPythonTemplates({ quiet = false } = {}) {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "research-trellis-pycompile-"));
  try {
    const files = HERMES_PYTHON_TEMPLATE_FILES.map((file) => path.join(REPO_ROOT, file));
    for (const file of files) {
      if (!fs.existsSync(file)) {
        fail(`Hermes Python template is missing: ${path.relative(REPO_ROOT, file)}`);
      }
    }
    execSync(`python3 -m py_compile ${files.map((file) => JSON.stringify(file)).join(" ")}`, {
      cwd: REPO_ROOT,
      env: {
        ...process.env,
        PYTHONPYCACHEPREFIX: tmp,
      },
      stdio: ["pipe", "pipe", "pipe"],
    });
    if (!quiet) {
      console.log(`${GREEN}ok${RESET} Hermes Python templates compile.`);
    }
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
}

function publishPlan({ output }) {
  const v = checkVersions({ requireTag: false, quiet: output === "json" });
  const tag = computeNpmTag();
  const coreExists = npmVersionExists(v.coreName, v.coreVersion);
  const cliExists = npmVersionExists(v.cliName, v.cliVersion);
  const plan = {
    version: v.cliVersion,
    tag,
    core: { name: v.coreName, publish: !coreExists, alreadyOnNpm: coreExists },
    cli: { name: v.cliName, publish: !cliExists, alreadyOnNpm: cliExists },
  };
  if (output === "json") {
    process.stdout.write(JSON.stringify(plan, null, 2) + "\n");
    return plan;
  }
  if (output === "github") {
    const gh = process.env.GITHUB_OUTPUT;
    if (!gh) fail(`--github requested but GITHUB_OUTPUT is not set.`);
    fs.appendFileSync(
      gh,
      [
        `version=${plan.version}`,
        `tag=${plan.tag}`,
        `core_publish=${plan.core.publish}`,
        `cli_publish=${plan.cli.publish}`,
        `core_already_on_npm=${plan.core.alreadyOnNpm}`,
        `cli_already_on_npm=${plan.cli.alreadyOnNpm}`,
      ].join("\n") + "\n",
    );
  }
  const status = (pkg) =>
    pkg.publish
      ? `${GREEN}publish${RESET}`
      : `${YELLOW}skip (already on npm)${RESET}`;
  console.log(
    `${DIM}plan for v${plan.version} -> npm tag "${plan.tag}":${RESET}\n` +
      `  ${plan.core.name}@${plan.version}: ${status(plan.core)}\n` +
      `  ${plan.cli.name}@${plan.version}:  ${status(plan.cli)}`,
  );
  return plan;
}

function snapshotFile(filePath) {
  if (!fs.existsSync(filePath)) {
    return { exists: false, content: null };
  }
  return { exists: true, content: fs.readFileSync(filePath) };
}

function restoreFileSnapshot(filePath, snapshot) {
  if (snapshot.exists) {
    fs.writeFileSync(filePath, snapshot.content);
    return;
  }
  fs.rmSync(filePath, { force: true });
}

function withSyncedPackageDocs(packageDir, callback) {
  const pkg = readJSON(path.join(packageDir, "package.json"));
  if (!pkg.scripts?.["sync-package-docs"]) {
    return callback();
  }

  const readmePath = path.join(packageDir, "README.md");
  const licensePath = path.join(packageDir, "LICENSE");
  const copyrightPath = path.join(packageDir, "COPYRIGHT");
  const rootReadmePath = path.join(REPO_ROOT, "README.md");
  const rootLicensePath = path.join(REPO_ROOT, "LICENSE");
  const rootCopyrightPath = path.join(REPO_ROOT, "COPYRIGHT");
  const readmeSnapshot = snapshotFile(readmePath);
  const licenseSnapshot = snapshotFile(licensePath);
  const copyrightSnapshot = snapshotFile(copyrightPath);

  fs.copyFileSync(rootReadmePath, readmePath);
  fs.copyFileSync(rootLicensePath, licensePath);
  fs.copyFileSync(rootCopyrightPath, copyrightPath);

  try {
    return callback();
  } finally {
    restoreFileSnapshot(readmePath, readmeSnapshot);
    restoreFileSnapshot(licensePath, licenseSnapshot);
    restoreFileSnapshot(copyrightPath, copyrightSnapshot);
  }
}

function packWorkspacePackage(packageDir, destinationDir) {
  return withSyncedPackageDocs(packageDir, () => {
    const out = execFileSync("pnpm", ["pack", "--pack-destination", destinationDir], {
      cwd: packageDir,
      encoding: "utf-8",
      stdio: ["pipe", "pipe", "pipe"],
    });
    const last = out.trim().split("\n").filter(Boolean).pop() || "";
    let packed = path.isAbsolute(last) ? last : path.join(destinationDir, last);
    if (!fs.existsSync(packed)) {
      const tgz = fs.readdirSync(destinationDir).find((f) => f.endsWith(".tgz"));
      if (!tgz) fail(`pnpm pack did not produce a tarball in ${destinationDir}`);
      packed = path.join(destinationDir, tgz);
    }
    return packed;
  });
}

function collectDistEntries(value, entries) {
  if (typeof value === "string") {
    if (value.startsWith("./dist/")) {
      entries.add(`package/${value.slice(2)}`);
    }
    return;
  }
  if (Array.isArray(value)) {
    for (const item of value) collectDistEntries(item, entries);
    return;
  }
  if (value && typeof value === "object") {
    for (const item of Object.values(value)) collectDistEntries(item, entries);
  }
}

function requiredPackedCoreFiles() {
  const pkg = readJSON(CORE_PKG);
  const distEntries = new Set();
  for (const field of [pkg.main, pkg.module, pkg.types, pkg.exports, pkg.bin]) {
    collectDistEntries(field, distEntries);
  }
  return [
    "package/README.md",
    "package/LICENSE",
    "package/COPYRIGHT",
    "package/package.json",
    ...distEntries,
  ];
}

function verifyPackedCoreTarball(packed) {
  const manifest = new Set(
    execFileSync("tar", ["-tzf", path.basename(packed)], {
      cwd: path.dirname(packed),
      encoding: "utf-8",
      stdio: ["pipe", "pipe", "pipe"],
    })
      .split("\n")
      .map((line) => line.trim())
      .filter(Boolean),
  );
  const missingFiles = requiredPackedCoreFiles().filter(
    (file) => !manifest.has(file),
  );
  if (missingFiles.length > 0) {
    fail(
      `packed core is missing required files:\n` +
        missingFiles.map((file) => `  - ${file}`).join("\n"),
    );
  }
}

function verifyPackedCore() {
  checkVersions({ requireTag: false, quiet: true });
  const tmp = fs.mkdtempSync(path.join(REPO_ROOT, ".pack-verify-core-"));
  try {
    const packed = packWorkspacePackage(path.join(REPO_ROOT, "packages/core"), tmp);
    verifyPackedCoreTarball(packed);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
  console.log(`${GREEN}ok${RESET} packed core includes package docs and dist entries.`);
}

function packedCliCoreDependency() {
  const v = checkVersions({ requireTag: false, quiet: true });
  const tmp = fs.mkdtempSync(path.join(REPO_ROOT, ".pack-verify-"));
  const extractDirName = "extract";
  let packed;
  try {
    packed = packWorkspacePackage(path.join(REPO_ROOT, "packages/cli"), tmp);
    const extractDir = path.join(tmp, extractDirName);
    fs.mkdirSync(extractDir);
    execSync(`tar -xzf ${path.basename(packed)} -C ${extractDirName} package/package.json`, {
      cwd: tmp,
      stdio: ["pipe", "pipe", "pipe"],
    });
    const manifest = new Set(
      execSync(`tar -tzf ${path.basename(packed)}`, {
        cwd: tmp,
        encoding: "utf-8",
        stdio: ["pipe", "pipe", "pipe"],
      })
        .split("\n")
        .map((line) => line.trim())
        .filter(Boolean),
    );
    const packedPkg = readJSON(path.join(extractDir, "package/package.json"));
    return {
      coreName: v.coreName,
      cliVersion: v.cliVersion,
      dependency: packedPkg.dependencies?.[v.coreName] ?? null,
      missingFiles: PACKED_CLI_REQUIRED_FILES.filter((file) => !manifest.has(file)),
    };
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
}

function verifyPackedCli() {
  const packed = packedCliCoreDependency();
  if (!packed.dependency) {
    fail(`packed CLI is missing dependency on ${packed.coreName}.`);
  }
  if (packed.dependency !== packed.cliVersion) {
    fail(
      `packed CLI depends on ${packed.coreName}@"${packed.dependency}" but expected exact "${packed.cliVersion}".\n` +
        `pnpm should rewrite workspace:* to the exact published version; got "${packed.dependency}" instead.`,
    );
  }
  if (packed.missingFiles.length > 0) {
    fail(
      `packed CLI is missing required Hermes files:\n` +
        packed.missingFiles.map((file) => `  - ${file}`).join("\n"),
    );
  }
  console.log(
    `${GREEN}ok${RESET} packed CLI pins ${packed.coreName} to exact ${packed.cliVersion} and includes Hermes templates.`,
  );
}

function packPublishArtifacts() {
  const v = checkVersions({ requireTag: false, quiet: true });
  const tmp = fs.mkdtempSync(path.join(REPO_ROOT, ".publish-pack-"));
  const coreDir = path.join(REPO_ROOT, "packages/core");
  const cliDir = path.join(REPO_ROOT, "packages/cli");
  const coreTarball = packWorkspacePackage(coreDir, tmp);
  verifyPackedCoreTarball(coreTarball);
  const cliTarball = packWorkspacePackage(cliDir, tmp);
  process.stdout.write(
    JSON.stringify(
      {
        version: v.cliVersion,
        core: { name: v.coreName, tarball: coreTarball },
        cli: { name: v.cliName, tarball: cliTarball },
      },
      null,
      2,
    ) + "\n",
  );
}

async function verifyPublishedCliManifest() {
  const v = checkVersions({ requireTag: false });
  let dep;
  try {
    dep = await retry(`published CLI metadata for ${v.cliName}@${v.cliVersion}`, () => {
      const dependencies = npmViewJSON(`${v.cliName}@${v.cliVersion} dependencies`);
      const dependency = dependencies?.[v.coreName] ?? null;
      if (!dependency) {
        throw new Error(
          `published CLI metadata for ${v.cliName}@${v.cliVersion} is missing dependency on ${v.coreName}.`,
        );
      }
      return dependency;
    });
  } catch {
    fail(
      `published CLI metadata for ${v.cliName}@${v.cliVersion} is missing dependency on ${v.coreName}.`,
    );
  }
  if (dep !== v.cliVersion) {
    fail(
      `published CLI metadata for ${v.cliName}@${v.cliVersion} depends on ${v.coreName}@"${dep}" but expected exact "${v.cliVersion}".\n` +
        `This means npm registry metadata does not match the packed artifact contract.`,
    );
  }
  console.log(
    `${GREEN}ok${RESET} published CLI metadata pins ${v.coreName} to exact ${v.cliVersion}.`,
  );
}

async function verifyNpm({ packageFilter }) {
  const v = checkVersions({ requireTag: false });
  const tag = computeNpmTag();
  const packages = [
    { key: "core", name: v.coreName },
    { key: "cli", name: v.cliName },
  ].filter((pkg) => packageFilter === "all" || pkg.key === packageFilter);

  for (const pkg of packages) {
    try {
      await retry(`${pkg.name}@${v.cliVersion}`, () => {
        const version = npmViewJSON(`${pkg.name}@${v.cliVersion} version`);
        if (version !== v.cliVersion) {
          throw new Error(
            `${pkg.name}@${v.cliVersion} is not visible on the public npm registry.`,
          );
        }
        const taggedVersion = npmViewJSON(`${pkg.name}@${tag} version`);
        if (taggedVersion !== v.cliVersion) {
          throw new Error(
            `${pkg.name}@${tag} resolves to ${taggedVersion ?? "nothing"}, expected ${v.cliVersion}.`,
          );
        }
      });
    } catch (error) {
      fail(error instanceof Error ? error.message : String(error));
    }
    console.log(
      `${GREEN}ok${RESET} ${pkg.name}@${v.cliVersion} visible on npm tag "${tag}".`,
    );
  }
}

async function main() {
  const [cmd, ...rest] = process.argv.slice(2);
  if (!cmd || cmd === "--help" || cmd === "-h") {
    console.log(
      `release-preflight <command>\n\n` +
        `commands:\n` +
        `  check-versions [--require-tag]\n` +
        `  check-licenses\n` +
        `  prepare-packed-cli\n` +
        `  npm-tag\n` +
        `  publish-plan [--json|--github]\n` +
        `  pack-publish-artifacts\n` +
        `  verify-packed-core\n` +
        `  verify-packed-cli\n` +
        `  verify-published-cli-manifest\n` +
        `  verify-npm [--package all|core|cli]\n`,
    );
    return;
  }
  if (cmd === "check-versions") {
    checkVersions({ requireTag: rest.includes("--require-tag") });
    return;
  }
  if (cmd === "check-licenses") {
    verifyLicenseConsistency();
    return;
  }
  if (cmd === "prepare-packed-cli") {
    preparePackedCli();
    return;
  }
  if (cmd === "npm-tag") {
    const v = readVersions();
    process.stdout.write(computeNpmTag() + "\n");
    return;
  }
  if (cmd === "publish-plan") {
    const output = rest.includes("--json")
      ? "json"
      : rest.includes("--github")
        ? "github"
        : "text";
    publishPlan({ output });
    return;
  }
  if (cmd === "pack-publish-artifacts") {
    packPublishArtifacts();
    return;
  }
  if (cmd === "verify-packed-core") {
    verifyPackedCore();
    return;
  }
  if (cmd === "verify-packed-cli") {
    verifyPackedCli();
    return;
  }
  if (cmd === "verify-published-cli-manifest") {
    await verifyPublishedCliManifest();
    return;
  }
  if (cmd === "verify-npm") {
    const packageIndex = rest.indexOf("--package");
    const packageArg = packageIndex >= 0 ? rest[packageIndex + 1] : "all";
    if (!["all", "core", "cli"].includes(packageArg)) {
      fail(`--package must be one of: all, core, cli`);
    }
    await verifyNpm({ packageFilter: packageArg });
    return;
  }
  fail(`unknown command: ${cmd}`);
}

main();
