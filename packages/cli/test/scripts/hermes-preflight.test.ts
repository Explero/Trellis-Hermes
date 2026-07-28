import { describe, expect, it } from "vitest";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import {
  checkClaudeAgentOutputContract,
  checkHermesRequiredFiles,
  checkHookMatcherIncludes,
  checkLocalRunnerConfiguration,
  checkNoPythonCaches,
  checkReleaseIntegrityConstraint,
  checkRuntimeCompatibilityManifest,
} from "../../scripts/hermes-preflight.js";

const repoRoot = path.resolve(import.meta.dirname, "../../../../");
const scriptPath = path.join(
  repoRoot,
  "packages/cli/scripts/hermes-preflight.js",
);

function withTempRoot<T>(run: (root: string) => T): T {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "research-trellis-preflight-"));
  try {
    return run(tmpDir);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}

function writeFile(root: string, relativePath: string, content = "ok\n"): void {
  const filePath = path.join(root, ...relativePath.split("/"));
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  fs.writeFileSync(filePath, content, "utf-8");
}

describe("hermes-preflight checks", () => {
  it("reports missing Hermes required files", () => {
    withTempRoot((root) => {
      writeFile(root, "packages/cli/src/templates/trellis/hermes/config.yaml");

      const result = checkHermesRequiredFiles(root);

      expect(result.ok).toBe(false);
      expect(result.messages.join("\n")).toContain("experiment.yaml");
      expect(result.messages.join("\n")).toContain("runner.py");
      expect(result.messages.join("\n")).toContain("scripts/closure.py");
    });
  });

  it("reports Python cache pollution under template directories", () => {
    withTempRoot((root) => {
      writeFile(root, "packages/cli/src/templates/trellis/scripts/hermes/__pycache__/runtime.pyc");

      const result = checkNoPythonCaches(root);

      expect(result.ok).toBe(false);
      expect(result.messages.join("\n")).toContain("__pycache__");
      expect(result.messages.join("\n")).toContain(".pyc");
    });
  });

  it("requires the fix and release integrity project constraint", () => {
    withTempRoot((root) => {
      writeFile(
        root,
        "packages/cli/src/templates/trellis/project/CONSTRAINTS.md",
        "# Project Constraints\n",
      );

      const missing = checkReleaseIntegrityConstraint(root);
      expect(missing.ok).toBe(false);
      expect(missing.messages.join("\n")).toContain("root-cause coverage");

      writeFile(
        root,
        "packages/cli/src/templates/trellis/project/CONSTRAINTS.md",
        [
          "## Fix And Release Integrity",
          "root-cause coverage",
          "full interaction surface",
          "independent release review",
          "`Tests passed`, `review passed`, and `release ready`",
          "## Public User Journey Integrity",
          "must not derive hidden job names",
          "built or packed artifact",
          "## Test Oracle Independence",
          "four verification layers",
          "## Compatibility Receipt Semantics",
          "User customization is not template lag",
          "## Review Convergence",
          "A hook-output claim is valid only when the authoritative host documents the field",
        ].join("\n"),
      );
      expect(checkReleaseIntegrityConstraint(root).ok).toBe(true);
    });
  });

  it("validates the shared Hermes runtime compatibility manifest", () => {
    const result = checkRuntimeCompatibilityManifest(repoRoot);
    expect(result.ok, result.messages.join("\n")).toBe(true);
  });

  it("reports missing MultiEdit and Bash hook matchers", () => {
    withTempRoot((root) => {
      writeFile(
        root,
        "packages/cli/src/templates/shared-hooks/hermes-runtime-guard.py",
        'WRITE_TOOL_NAMES = {"Edit", "Write"}\n',
      );

      const result = checkHookMatcherIncludes(root);

      expect(result.ok).toBe(false);
      expect(result.messages.join("\n")).toContain("MultiEdit");
      expect(result.messages.join("\n")).toContain("Bash");
    });
  });

  it("locks Claude Agent output replacement to the supported host contract", () => {
    const result = checkClaudeAgentOutputContract(repoRoot);
    expect(result.ok, result.messages.join("\n")).toBe(true);
  });

  it("checks direct local runner templates", () => {
    withTempRoot((root) => {
      writeFile(root, "packages/cli/src/templates/trellis/hermes/config.yaml", 'runtime_boundary: "runs directly in the project workspace"\n');
      writeFile(root, "packages/cli/src/templates/trellis/hermes/experiments/experiment.yaml", "allowed_commands:\n  - \"python3\"\nartifact_dir: \".trellis/tasks/{task}/hermes/runs\"\n");
      const result = checkLocalRunnerConfiguration(root);
      expect(result.ok).toBe(true);
    });
  });

  it("quick CLI runs local runner checks without build/typecheck", () => {
    const result = spawnSync(
      process.execPath,
      [scriptPath, "--", "--quick", "--skip-python-compile"],
      {
        cwd: repoRoot,
        encoding: "utf-8",
      },
    );

    expect(result.status).toBe(0);
    expect(result.stdout).toContain("Hermes local workflow preflight");
    expect(result.stdout).toContain("quick mode");
    expect(result.stdout).toContain("current project workspace");
  });
});
