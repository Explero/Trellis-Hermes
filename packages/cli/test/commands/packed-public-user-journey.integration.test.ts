import { execFileSync, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it } from "vitest";

const PYTHON = process.platform === "win32" ? "python" : "python3";
const cliRoot = path.resolve(import.meta.dirname, "../..");
const coreRoot = path.resolve(cliRoot, "../core");
const COMMAND_TIMEOUT_MS = 60_000;
const packageVersion = (
  JSON.parse(fs.readFileSync(path.join(cliRoot, "package.json"), "utf-8")) as {
    version: string;
  }
).version;

function packPackage(packageRoot: string, destination: string): string {
  execFileSync("pnpm", ["pack", "--pack-destination", destination], {
    cwd: packageRoot,
    stdio: "pipe",
    timeout: COMMAND_TIMEOUT_MS,
  });
  const tarballs = fs
    .readdirSync(destination)
    .filter((entry) => entry.endsWith(".tgz"));
  expect(tarballs).toHaveLength(1);
  if (tarballs.length !== 1) {
    throw new Error(`pnpm pack produced ${tarballs.length} tarballs`);
  }
  return path.join(destination, tarballs[0]);
}

function localPackageSpec(from: string, tarball: string): string {
  const relative = path.relative(from, tarball).split(path.sep).join("/");
  return `file:${relative.startsWith(".") ? relative : `./${relative}`}`;
}

function runInstalledCli(
  installRoot: string,
  projectRoot: string,
  args: string[],
) {
  const executable = path.join(
    installRoot,
    "node_modules",
    ".bin",
    process.platform === "win32" ? "research-trellis.cmd" : "research-trellis",
  );
  return spawnSync(executable, args, {
    cwd: projectRoot,
    encoding: "utf-8",
    timeout: COMMAND_TIMEOUT_MS,
    env: {
      ...process.env,
      CODEX_PROJECT_DIR: projectRoot,
      CLAUDE_PROJECT_DIR: "",
      TRELLIS_CONTEXT_ID: "packed-journey",
      TRELLIS_HOOKS_ACTIVE: "1",
      TRELLIS_PLATFORM: "codex",
    },
  });
}

function runPython(root: string, script: string, args: string[]) {
  return spawnSync(
    PYTHON,
    [path.join(root, ".trellis", "scripts", script), ...args],
    {
      cwd: root,
      encoding: "utf-8",
      timeout: COMMAND_TIMEOUT_MS,
      env: {
        ...process.env,
        CODEX_PROJECT_DIR: root,
        CLAUDE_PROJECT_DIR: "",
        TRELLIS_CONTEXT_ID: "packed-journey",
        TRELLIS_HOOKS_ACTIVE: "1",
        TRELLIS_PLATFORM: "codex",
      },
    },
  );
}

function runHook(root: string, input: Record<string, unknown>) {
  return spawnSync(
    PYTHON,
    [path.join(root, ".codex", "hooks", "hermes-runtime-guard.py")],
    {
      cwd: root,
      encoding: "utf-8",
      input: JSON.stringify(input),
      timeout: COMMAND_TIMEOUT_MS,
      env: {
        ...process.env,
        CODEX_PROJECT_DIR: root,
        CLAUDE_PROJECT_DIR: "",
        TRELLIS_CONTEXT_ID: "packed-journey",
        TRELLIS_HOOKS_ACTIVE: "1",
        TRELLIS_PLATFORM: "codex",
      },
    },
  );
}

describe("packed public user journey", () => {
  const roots: string[] = [];
  const packageDocPaths = [cliRoot, coreRoot].flatMap((packageRoot) =>
    ["README.md", "LICENSE", "COPYRIGHT"].map((file) =>
      path.join(packageRoot, file),
    ),
  );
  let packageDocSnapshots: {
    filePath: string;
    exists: boolean;
    content: Buffer | null;
  }[] = [];

  afterEach(() => {
    for (const root of roots.splice(0)) {
      fs.rmSync(root, { recursive: true, force: true });
    }
    for (const snapshot of packageDocSnapshots) {
      if (snapshot.exists && snapshot.content) {
        fs.writeFileSync(snapshot.filePath, snapshot.content);
      } else {
        fs.rmSync(snapshot.filePath, { force: true });
      }
    }
    packageDocSnapshots = [];
  });

  it("runs create, run, spawn, result, and apply from packed Hermes templates", async () => {
    const root = fs.mkdtempSync(
      path.join(os.tmpdir(), "trellis-packed-journey-"),
    );
    const installRoot = fs.mkdtempSync(
      path.join(os.tmpdir(), "trellis-packed-install-"),
    );
    const packRoot = fs.mkdtempSync(
      path.join(os.tmpdir(), "trellis-packed-artifacts-"),
    );
    const corePackDir = path.join(packRoot, "core");
    const cliPackDir = path.join(packRoot, "cli");
    fs.mkdirSync(corePackDir);
    fs.mkdirSync(cliPackDir);
    roots.push(root, installRoot, packRoot);
    packageDocSnapshots = packageDocPaths.map((filePath) => ({
      filePath,
      exists: fs.existsSync(filePath),
      content: fs.existsSync(filePath) ? fs.readFileSync(filePath) : null,
    }));
    const coreTarball = packPackage(coreRoot, corePackDir);
    const cliTarball = packPackage(cliRoot, cliPackDir);
    const coreSpec = localPackageSpec(installRoot, coreTarball);
    const cliSpec = localPackageSpec(installRoot, cliTarball);
    fs.writeFileSync(
      path.join(installRoot, "package.json"),
      `${JSON.stringify(
        {
          private: true,
          dependencies: {
            "research-trellis": cliSpec,
            "research-trellis-core": coreSpec,
          },
        },
        null,
        2,
      )}\n`,
      "utf-8",
    );
    execFileSync(
      "npm",
      ["install", "--ignore-scripts", "--no-audit", "--no-fund"],
      {
        cwd: installRoot,
        stdio: "pipe",
        timeout: COMMAND_TIMEOUT_MS,
      },
    );

    const packageLock = JSON.parse(
      fs.readFileSync(path.join(installRoot, "package-lock.json"), "utf-8"),
    ) as {
      packages: Record<
        string,
        { dependencies?: Record<string, string>; resolved?: string }
      >;
    };
    expect(packageLock.packages[""]?.dependencies).toEqual({
      "research-trellis": cliSpec,
      "research-trellis-core": coreSpec,
    });
    expect(
      packageLock.packages["node_modules/research-trellis"]?.resolved,
    ).toBe(cliSpec);
    expect(
      packageLock.packages["node_modules/research-trellis-core"]?.resolved,
    ).toBe(coreSpec);
    expect(
      packageLock.packages[
        "node_modules/research-trellis/node_modules/research-trellis-core"
      ],
    ).toBeUndefined();

    const version = runInstalledCli(installRoot, root, ["--version"]);
    expect(version.error, version.error?.message).toBeUndefined();
    expect(version.status, version.stderr).toBe(0);
    expect(version.stdout.trim()).toBe(packageVersion);

    const initialized = runInstalledCli(installRoot, root, [
      "init",
      "--yes",
      "--force",
      "--user",
      "packed-user",
      "--codex",
    ]);
    expect(initialized.status, initialized.stderr).toBe(0);
    expect(fs.existsSync(path.join(root, ".trellis", ".version"))).toBe(true);

    const updated = runInstalledCli(installRoot, root, ["update", "--force"]);
    expect(updated.status, updated.stderr).toBe(0);

    const installedCliManifest = JSON.parse(
      fs.readFileSync(
        path.join(
          installRoot,
          "node_modules",
          "research-trellis",
          "package.json",
        ),
        "utf-8",
      ),
    ) as { dependencies: Record<string, string> };
    expect(installedCliManifest.dependencies["research-trellis-core"]).toBe(
      packageVersion,
    );
    const installedCoreManifest = JSON.parse(
      fs.readFileSync(
        path.join(
          installRoot,
          "node_modules",
          "research-trellis-core",
          "package.json",
        ),
        "utf-8",
      ),
    ) as { version: string };
    expect(installedCoreManifest.version).toBe(packageVersion);

    const prd = path.join(
      root,
      ".trellis",
      "tasks",
      "00-bootstrap-guidelines",
      "prd.md",
    );
    fs.appendFileSync(
      prd,
      [
        "",
        "## Decision",
        "Verify the packed public dispatch contract.",
        "",
        "## Rationale",
        "The release artifact must expose every host launch input.",
        "",
        "## Evidence",
        "The packed runtime executes the documented public journey.",
        "",
        "## Alternatives",
        "Rely only on source-template tests.",
        "",
        "## Failure Conditions",
        "A required launch input is absent or the packed result cannot apply.",
        "",
      ].join("\n"),
      "utf-8",
    );
    const closure = (args: string[]) => runPython(root, "closure.py", args);
    expect(
      closure([
        "grill",
        "--task",
        "00-bootstrap-guidelines",
        "--complete",
        "--decision-ref",
        "prd.md",
      ]).status,
    ).toBe(0);
    expect(
      closure(["validate", "--task", "00-bootstrap-guidelines"]).status,
    ).toBe(0);

    const dispatch = (args: string[]) =>
      runPython(root, "hermes/dispatch.py", args);
    const created = dispatch([
      "create",
      "--task",
      "00-bootstrap-guidelines",
      "--job-id",
      "job-packed-research",
      "--role",
      "researcher",
      "--profile",
      "codebase",
      "--objective",
      "Inspect the bounded packed runtime contract",
      "--platform",
      "codex",
    ]);
    expect(created.status, created.stderr).toBe(0);
    const started = dispatch([
      "run",
      "--task",
      "00-bootstrap-guidelines",
      "--job-id",
      "job-packed-research",
      "--platform",
      "codex",
    ]);
    expect(started.status, started.stderr).toBe(0);
    const publicOutput = JSON.parse(started.stdout) as {
      launch: { task_name: string; message: string; fork_turns: string };
    };
    const revisionMatch = publicOutput.launch.message.match(
      /@ plan revision (\d+)/,
    );
    expect(revisionMatch).not.toBeNull();
    if (!revisionMatch)
      throw new Error("public launch message omitted plan revision");

    const preSpawn = runHook(root, {
      cwd: root,
      hook_event_name: "PreToolUse",
      tool_name: "spawn_agent",
      tool_input: publicOutput.launch,
      session_id: "packed-parent",
      tool_call_id: "packed-spawn",
    });
    expect(preSpawn.status, preSpawn.stderr).toBe(0);
    const updatedInput = preSpawn.stdout
      ? JSON.parse(preSpawn.stdout).hookSpecificOutput.updatedInput
      : publicOutput.launch;
    const postSpawn = runHook(root, {
      cwd: root,
      hook_event_name: "PostToolUse",
      tool_name: "spawn_agent",
      tool_input: updatedInput,
      tool_response: {
        task_name: publicOutput.launch.task_name,
        nickname: "researcher",
      },
      session_id: "packed-parent",
    });
    expect(postSpawn.status, postSpawn.stderr).toBe(0);
    const childStart = runHook(root, {
      cwd: root,
      hook_event_name: "SubagentStart",
      agent_id: "packed-child-agent",
      agent_type: "default",
      session_id: "packed-child",
    });
    expect(childStart.status, childStart.stderr).toBe(0);

    const result = {
      schema: "hermes-result/v1",
      job_id: "job-packed-research",
      task_revision: Number(revisionMatch[1]),
      role: "researcher",
      profile: "codebase",
      status: "success",
      conclusion: "The packed public journey completed.",
      evidence_refs: [],
      artifact_refs: [],
      changed_files: [],
      verification: { status: "not_recorded", run_refs: [] },
      risks: [],
      uncertainties: [],
      next_action: "Apply the validated result.",
    };
    const childStop = runHook(root, {
      cwd: root,
      hook_event_name: "SubagentStop",
      agent_id: "packed-child-agent",
      agent_type: "default",
      session_id: "packed-child",
      hook_run_id: "packed-result",
      last_assistant_message: JSON.stringify(result),
    });
    expect(childStop.status, childStop.stderr).toBe(0);
    const applied = dispatch([
      "apply",
      "--task",
      "00-bootstrap-guidelines",
      "--job-id",
      "job-packed-research",
      "--result-json",
      JSON.stringify(result),
    ]);
    expect(applied.status, applied.stderr).toBe(0);
    expect(
      fs.existsSync(
        path.join(
          root,
          ".trellis",
          "tasks",
          "00-bootstrap-guidelines",
          "hermes",
          "dispatches",
          "job-packed-research.result.json",
        ),
      ),
    ).toBe(true);
  }, 120_000);
});
