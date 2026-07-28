import { spawn, spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import {
  getAllHermesTemplates,
  getAllScripts,
} from "../../src/templates/trellis/index.js";
import { getSharedHookScripts } from "../../src/templates/shared-hooks/index.js";

const PYTHON = process.platform === "win32" ? "python" : "python3";

function writeClaudeVersionStub(directory: string, version: string): string {
  fs.mkdirSync(directory, { recursive: true });
  const unixPath = path.join(directory, "claude");
  fs.writeFileSync(
    unixPath,
    `#!/bin/sh\nprintf '%s\\n' '${version} (Claude Code)'\n`,
    "utf-8",
  );
  fs.chmodSync(unixPath, 0o755);
  fs.writeFileSync(
    path.join(directory, "claude.cmd"),
    `@echo off\r\necho ${version} (Claude Code)\r\n`,
    "utf-8",
  );
  return `${directory}${path.delimiter}${process.env.PATH ?? ""}`;
}

function codexTaskName(role: string, jobId: string): string {
  const token = createHash("sha256")
    .update(`${role}\0${jobId}`)
    .digest("hex")
    .slice(0, 16);
  return `hermes_${role}_${token}`;
}

interface CommandResult {
  status: number | null;
  stdout: string;
  stderr: string;
}

function writeJson(filePath: string, value: unknown): void {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  fs.writeFileSync(filePath, `${JSON.stringify(value, null, 2)}\n`, "utf-8");
}

function writeJsonl(filePath: string, values: unknown[]): void {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  fs.writeFileSync(
    filePath,
    `${values.map((value) => JSON.stringify(value)).join("\n")}\n`,
    "utf-8",
  );
}

function baseTask(overrides: Record<string, unknown> = {}) {
  return {
    id: "demo",
    title: "Firewall demo",
    description: "Verify bounded agent context",
    status: "in_progress",
    hermes_revision: 4,
    hermes_phase: "running",
    closure_state: "open",
    closure_mode: "lean",
    intent: "Verify bounded agent context",
    in_scope: ["firewall"],
    out_of_scope: [],
    definition_of_done: ["Firewall behavior is verified"],
    work_packages: [
      {
        id: "WP1",
        title: "Implement firewall",
        outcome: "Firewall behavior exists",
        done_when: ["Firewall behavior is verified"],
        evidence_required: [],
        depends_on: [],
        status: "running",
        evidence_refs: [],
        blocker: null,
      },
    ],
    current_work_package: "WP1",
    next_action: "Implement WP1",
    blockers: [],
    repair_count: 0,
    max_repair_count: 1,
    ...overrides,
  };
}

describe("Agent Context Firewall dispatch CLI", () => {
  let root: string;
  let taskDir: string;
  let supportedClaudePath: string;

  beforeEach(() => {
    root = fs.mkdtempSync(path.join(os.tmpdir(), "trellis-firewall-"));
    supportedClaudePath = writeClaudeVersionStub(
      path.join(root, ".test-bin", "claude-2.1.121"),
      "2.1.121",
    );
    spawnSync("git", ["init", "-q", "-b", "main"], {
      cwd: root,
      encoding: "utf-8",
    });
    taskDir = path.join(root, ".trellis", "tasks", "demo");
    for (const [relativePath, content] of getAllScripts()) {
      const target = path.join(root, ".trellis", "scripts", relativePath);
      fs.mkdirSync(path.dirname(target), { recursive: true });
      fs.writeFileSync(target, content, "utf-8");
    }
    for (const [relativePath, content] of getAllHermesTemplates()) {
      const target = path.join(root, ".trellis", "hermes", relativePath);
      fs.mkdirSync(path.dirname(target), { recursive: true });
      fs.writeFileSync(target, content, "utf-8");
    }
    for (const hook of getSharedHookScripts()) {
      const target = path.join(root, ".claude", "hooks", hook.name);
      fs.mkdirSync(path.dirname(target), { recursive: true });
      fs.writeFileSync(target, hook.content, "utf-8");
    }
    writeJson(path.join(taskDir, "task.json"), baseTask());
    fs.writeFileSync(path.join(taskDir, "prd.md"), "# PRD\n", "utf-8");
    anchorTask();
    fs.mkdirSync(path.join(root, "src"), { recursive: true });
    fs.writeFileSync(path.join(root, "src", "app.ts"), "export {};\n", "utf-8");
    const sessions = path.join(root, ".trellis", ".runtime", "sessions");
    fs.mkdirSync(sessions, { recursive: true });
    fs.writeFileSync(
      path.join(sessions, "firewall-session.json"),
      `${JSON.stringify({ current_task: ".trellis/tasks/demo" })}\n`,
      "utf-8",
    );
  });

  afterEach(() => {
    fs.rmSync(root, { recursive: true, force: true });
  });

  function run(
    args: string[],
    env: Record<string, string | undefined> = {},
  ): CommandResult {
    const result = spawnSync(
      PYTHON,
      [path.join(root, ".trellis", "scripts", "hermes", "dispatch.py"), ...args],
      {
        cwd: root,
        encoding: "utf-8",
        env: {
          ...process.env,
          PATH: supportedClaudePath,
          TRELLIS_HOOKS_ACTIVE: "1",
          TRELLIS_PLATFORM: "claude",
          ...env,
        },
      },
    );
    return {
      status: result.status,
      stdout: result.stdout.trim(),
      stderr: result.stderr.trim(),
    };
  }

  function runAsync(args: string[]): Promise<CommandResult> {
    return new Promise((resolve) => {
      const child = spawn(
        PYTHON,
        [path.join(root, ".trellis", "scripts", "hermes", "dispatch.py"), ...args],
        {
          cwd: root,
          env: {
            ...process.env,
            PATH: supportedClaudePath,
            TRELLIS_HOOKS_ACTIVE: "1",
            TRELLIS_PLATFORM: "claude",
          },
        },
      );
      let stdout = "";
      let stderr = "";
      child.stdout.setEncoding("utf-8").on("data", (chunk) => { stdout += chunk; });
      child.stderr.setEncoding("utf-8").on("data", (chunk) => { stderr += chunk; });
      child.on("close", (status) => resolve({
        status,
        stdout: stdout.trim(),
        stderr: stderr.trim(),
      }));
    });
  }

  function create(
    jobId: string,
    role = "coder",
    extra: string[] = [],
  ): CommandResult {
    const args = [
      "create",
      "--task",
      "demo",
      "--job-id",
      jobId,
      "--role",
      role,
      "--objective",
      `Complete ${jobId}`,
      "--ref",
      "prd.md",
    ];
    if (["coder", "runner"].includes(role)) {
      args.push("--work-package", "WP1");
    }
    if (role === "coder") {
      args.push("--allowed-file", "src/**");
    }
    args.push(...extra);
    return run(args);
  }

  function anchorTask(): void {
    const result = spawnSync(
      PYTHON,
      [
        "-c",
        [
          "import json, sys",
          "from pathlib import Path",
          "sys.path.insert(0, '.trellis/scripts')",
          "from common.closure import create_plan_anchor",
          "path = Path('.trellis/tasks/demo/task.json')",
          "task = json.loads(path.read_text(encoding='utf-8'))",
          "task['plan_anchor'] = create_plan_anchor(task, path.parent)",
          "path.write_text(json.dumps(task, ensure_ascii=False, indent=2) + '\\n', encoding='utf-8')",
        ].join("; "),
      ],
      { cwd: root, encoding: "utf-8" },
    );
    expect(result.status, result.stderr).toBe(0);
  }

  function apply(jobId: string, value: Record<string, unknown>): CommandResult {
    return run([
      "apply",
      "--task",
      "demo",
      "--job-id",
      jobId,
      "--result-json",
      JSON.stringify(value),
    ]);
  }

  function validResult(jobId: string, overrides: Record<string, unknown> = {}) {
    const dispatch = JSON.parse(
      fs.readFileSync(
        path.join(taskDir, "hermes", "dispatches", `${jobId}.dispatch.json`),
        "utf-8",
      ),
    ) as Record<string, unknown>;
    return {
      schema: "hermes-result/v1",
      job_id: jobId,
      task_revision: dispatch.task_revision,
      role: dispatch.role,
      profile: dispatch.profile,
      status: "success",
      conclusion: "Bounded work completed.",
      uncertainties: [],
      changed_files: ["src/app.ts"],
      evidence_refs: [],
      artifact_refs: [],
      verification: { status: "not_recorded", run_refs: [] },
      risks: [],
      next_action: "Review the current package.",
      ...overrides,
    };
  }

  function runHook(
    hookName: "inject-subagent-context.py" | "hermes-runtime-guard.py",
    input: Record<string, unknown>,
    env: Record<string, string> = {},
  ): CommandResult {
    const result = spawnSync(
      PYTHON,
      [path.join(root, ".claude", "hooks", hookName)],
      {
        cwd: root,
        encoding: "utf-8",
        input: JSON.stringify(input),
        env: {
          ...process.env,
          CLAUDE_PROJECT_DIR: root,
          PATH: supportedClaudePath,
          TRELLIS_CONTEXT_ID: "firewall-session",
          TRELLIS_HOOKS_ACTIVE: "1",
          TRELLIS_PLATFORM: "claude",
          ...env,
        },
      },
    );
    return {
      status: result.status,
      stdout: result.stdout.trim(),
      stderr: result.stderr.trim(),
    };
  }

  it("creates a revision-bound canonical dispatch with exact metrics", () => {
    const result = create("job-create");
    expect(result.status).toBe(0);
    const dispatch = JSON.parse(
      fs.readFileSync(
        path.join(taskDir, "hermes", "dispatches", "job-create.dispatch.json"),
        "utf-8",
      ),
    ) as {
      plan_revision: number;
      state_revision: number;
      task_revision: number;
      hermes_revision: number;
      refs: string[];
      body: string;
      audit: { metrics: { body_chars: number; ref_count: number } };
    };
    expect(dispatch.plan_revision).toBe(4);
    expect(dispatch.state_revision).toBe(4);
    expect(dispatch.task_revision).toBe(dispatch.plan_revision);
    expect(dispatch.hermes_revision).toBe(4);
    expect(dispatch.refs).toEqual([".trellis/tasks/demo/prd.md"]);
    expect(dispatch.body.length).toBeLessThanOrEqual(2000);
    expect(dispatch.body).toContain('schema="hermes-result/v1"');
    expect(dispatch.body).toContain("verification may contain only status, run_refs, and commands");
    expect(dispatch.body).toContain("existing ledger IDs only");
    expect(dispatch.audit.metrics.body_chars).toBe(dispatch.body.length);
    expect(dispatch.audit.metrics.ref_count).toBe(1);
  });

  it("enforces the complete dispatch state by event matrix", () => {
    const checked = spawnSync(
      PYTHON,
      [
        "-c",
        `
import sys
sys.path.insert(0, ".trellis/scripts")
from common.dispatch import DispatchError, transition_dispatch

states = [None, "created", "validated", "running", "result_returned", "rewrite_required", "confirmed", "failed", "blocked", "superseded", "stale"]
events = [
    ("validate", {}, {None: "validated", "created": "validated"}),
    ("start", {}, {"validated": "running"}),
    ("result_confirmed", {"result_status": "success"}, {s: "confirmed" for s in ["validated", "running", "result_returned", "rewrite_required"]}),
    ("result_confirmed", {"result_status": "failure"}, {s: "failed" for s in ["validated", "running", "result_returned", "rewrite_required"]}),
    ("result_confirmed", {"result_status": "blocked"}, {s: "blocked" for s in ["validated", "running", "result_returned", "rewrite_required"]}),
    ("result_rejected", {}, {s: "rewrite_required" for s in ["validated", "running", "result_returned", "rewrite_required"]}),
    ("result_rejected", {"result_status": "blocked"}, {s: "blocked" for s in ["validated", "running", "result_returned", "rewrite_required"]}),
    ("mark_stale", {}, {s: "stale" for s in ["created", "validated", "running", "result_returned", "rewrite_required"]}),
    ("supersede", {}, {s: "superseded" for s in ["created", "validated", "running", "result_returned", "rewrite_required", "failed", "blocked", "stale", "superseded"]}),
]
for event, kwargs, allowed in events:
    for state in states:
        dispatch = {} if state is None else {"status": state}
        if state in allowed:
            actual = transition_dispatch(dispatch, event, **kwargs)
            assert actual == allowed[state], (state, event, actual)
            assert dispatch["status"] == allowed[state]
        else:
            try:
                transition_dispatch(dispatch, event, **kwargs)
            except DispatchError:
                pass
            else:
                raise AssertionError((state, event, "unexpectedly allowed"))
`,
      ],
      { cwd: root, encoding: "utf-8" },
    );
    expect(checked.status, checked.stderr).toBe(0);
  });

  it("describes a running dispatch as awaiting a result instead of rejected", () => {
    expect(create("job-running-summary").status).toBe(0);
    expect(run([
      "run", "--task", "demo", "--job-id", "job-running-summary", "--platform", "codex",
    ]).status).toBe(0);
    const status = run([
      "status", "--task", "demo", "--job-id", "job-running-summary",
    ]);
    expect(status.status, status.stderr).toBe(0);
    const value = JSON.parse(status.stdout);
    expect(value.summary.status).toBe("running");
    expect(value.summary.conclusion).toContain("no result envelope");
    expect(value.summary.risk_flags).toEqual([]);
  });

  it("rejects relaunching terminal or already-running dispatches", () => {
    expect(create("job-terminal-confirmed").status).toBe(0);
    expect(apply("job-terminal-confirmed", validResult("job-terminal-confirmed")).status).toBe(0);
    const confirmed = run([
      "run", "--task", "demo", "--job-id", "job-terminal-confirmed", "--platform", "codex",
    ]);
    expect(confirmed.status).toBe(1);
    expect(confirmed.stderr).toContain("dispatch_not_launchable");

    expect(create("job-terminal-failed").status).toBe(0);
    expect(apply(
      "job-terminal-failed",
      validResult("job-terminal-failed", { status: "failure", changed_files: [] }),
    ).status).toBe(0);
    const failed = run([
      "run", "--task", "demo", "--job-id", "job-terminal-failed", "--platform", "codex",
    ]);
    expect(failed.status).toBe(1);
    expect(failed.stderr).toContain("dispatch_not_launchable");

    expect(create("job-already-running").status).toBe(0);
    expect(run([
      "run", "--task", "demo", "--job-id", "job-already-running", "--platform", "codex",
    ]).status).toBe(0);
    const repeated = run([
      "run", "--task", "demo", "--job-id", "job-already-running", "--platform", "codex",
    ]);
    expect(repeated.status).toBe(1);
    expect(repeated.stderr).toContain("dispatch_already_running");
  });

  it("requires a validated plan before execution dispatch", () => {
    const task = JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8"));
    task.plan_anchor = null;
    writeJson(path.join(taskDir, "task.json"), task);

    const rejected = create("job-unvalidated");
    expect(rejected.status).toBe(1);
    expect(rejected.stderr).toContain("plan_not_validated");
  });

  it("rechecks the plan anchor before an existing dispatch executes", () => {
    expect(create("job-anchor-removed").status).toBe(0);
    const task = JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8"));
    task.plan_anchor = null;
    writeJson(path.join(taskDir, "task.json"), task);

    const rejected = run([
      "validate", "--task", "demo", "--job-id", "job-anchor-removed",
    ]);
    expect(rejected.status).toBe(1);
    expect(rejected.stderr).toContain("plan_not_validated");
  });

  it("binds formal dispatches to the approved plan anchor", () => {
    anchorTask();
    expect(create("job-anchor").status).toBe(0);
    const dispatch = JSON.parse(
      fs.readFileSync(
        path.join(taskDir, "hermes", "dispatches", "job-anchor.dispatch.json"),
        "utf-8",
      ),
    ) as { plan_anchor_id: string; plan_anchor_hash: string; body: string };
    expect(dispatch.plan_anchor_id).toMatch(/^pa-/);
    expect(dispatch.plan_anchor_hash).toMatch(/^sha256:/);
    expect(dispatch.body).toContain("plan_anchor:");

    const task = JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8"));
    task.definition_of_done = ["A weaker replacement requirement"];
    writeJson(path.join(taskDir, "task.json"), task);
    const rejected = run(["validate", "--task", "demo", "--job-id", "job-anchor"]);
    expect(rejected.status).toBe(1);
    expect(rejected.stderr).toContain("plan anchor drift detected");
  });

  it("rejects dispatch after a validated plan document changes", () => {
    anchorTask();
    fs.appendFileSync(path.join(taskDir, "prd.md"), "\nUnapproved plan replacement.\n");

    const rejected = create("job-document-drift");
    expect(rejected.status).toBe(1);
    expect(rejected.stderr).toContain("plan anchor drift detected");
    expect(rejected.stderr).toContain("plan_documents");
    expect(fs.existsSync(
      path.join(taskDir, "hermes", "dispatches", "job-document-drift.dispatch.json"),
    )).toBe(false);
    const diagnosis = create("job-document-drift-research", "researcher");
    expect(diagnosis.status, diagnosis.stderr).toBe(0);
  });

  it("permits a coder configuration dispatch only for the current task handoff", () => {
    const result = run([
      "create",
      "--task", "demo",
      "--job-id", "job-handoff",
      "--role", "coder",
      "--profile", "configuration",
      "--objective", "Write the current task handoff.",
      "--ref", "prd.md",
      "--allowed-file", ".trellis/tasks/demo/HANDOFF.md",
    ]);
    expect(result.status, result.stderr).toBe(0);
    const dispatch = JSON.parse(
      fs.readFileSync(
        path.join(taskDir, "hermes", "dispatches", "job-handoff.dispatch.json"),
        "utf-8",
      ),
    ) as { handoff_writer: boolean; work_package: string | null; body: string };
    expect(dispatch.handoff_writer).toBe(true);
    expect(dispatch.work_package).toBeNull();
    expect(dispatch.body).toContain("Handoff writer:");

    const applied = apply("job-handoff", validResult("job-handoff", {
      changed_files: [".trellis/tasks/demo/HANDOFF.md"],
    }));
    expect(applied.status, applied.stderr).toBe(0);
    const handoff = fs.readFileSync(path.join(taskDir, "HANDOFF.md"), "utf-8");
    expect(handoff).toContain("# Task Handoff");
    expect(handoff).toContain("- .trellis/tasks/demo/HANDOFF.md");
  });

  it("reserves the task handoff path for the dedicated handoff dispatch", () => {
    const result = create("job-handoff-escape", "coder", [
      "--allowed-file", ".trellis/tasks/demo/HANDOFF.md",
    ]);
    expect(result.status).toBe(1);
    expect(result.stderr).toContain("handoff_path_reserved");
  });

  it("adds only role-matched project context after explicit task refs", () => {
    const projectDir = path.join(root, ".trellis", "project");
    fs.mkdirSync(projectDir, { recursive: true });
    fs.writeFileSync(path.join(projectDir, "BACKGROUND.md"), "Background\n");
    fs.writeFileSync(path.join(projectDir, "RESEARCH_PLAN.md"), "Plan\n");
    fs.writeFileSync(path.join(projectDir, "CONSTRAINTS.md"), "Constraints\n");
    fs.writeFileSync(path.join(taskDir, "specific-spec.md"), "Spec\n");
    fs.writeFileSync(path.join(taskDir, "evidence.md"), "Evidence\n");

    expect(create("job-project-coder", "coder").status).toBe(0);
    expect(
      create("job-project-runner", "runner", [
        "--parent-job-id", "job-project-coder",
      ]).status,
    ).toBe(0);
    expect(
      create("job-project-review", "reviewer", [
        "--profile", "evidence",
        "--work-package", "WP1",
        "--parent-job-id", "job-project-runner",
      ])
        .status,
    ).toBe(0);
    expect(
      create("job-project-manual", "coder", [
        "--ref",
        "specific-spec.md",
        "--ref",
        "evidence.md",
      ]).status,
    ).toBe(0);

    const refsFor = (jobId: string): string[] => (
      JSON.parse(
        fs.readFileSync(
          path.join(taskDir, "hermes", "dispatches", `${jobId}.dispatch.json`),
          "utf-8",
        ),
      ) as { refs: string[] }
    ).refs;
    expect(refsFor("job-project-coder")).toEqual([
      ".trellis/tasks/demo/prd.md",
      ".trellis/project/CONSTRAINTS.md",
    ]);
    expect(refsFor("job-project-runner")).toEqual([
      ".trellis/tasks/demo/prd.md",
      ".trellis/project/RESEARCH_PLAN.md",
      ".trellis/project/CONSTRAINTS.md",
    ]);
    expect(refsFor("job-project-review")).toEqual([
      ".trellis/tasks/demo/prd.md",
      ".trellis/project/RESEARCH_PLAN.md",
      ".trellis/project/CONSTRAINTS.md",
    ]);
    expect(refsFor("job-project-manual")).toEqual([
      ".trellis/tasks/demo/prd.md",
      ".trellis/tasks/demo/specific-spec.md",
      ".trellis/tasks/demo/evidence.md",
    ]);
  });

  it("keeps dispatch --ref ahead of automatic context pins", () => {
    fs.writeFileSync(path.join(taskDir, "explicit.md"), "explicit\n");
    fs.writeFileSync(path.join(taskDir, "pin.md"), "pin\n");
    const task = JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8"));
    task.context_pins = ["pin.md"];
    writeJson(path.join(taskDir, "task.json"), task);
    anchorTask();

    const created = run([
      "create", "--task", "demo", "--job-id", "job-ref-priority", "--role", "planner",
      "--objective", "Use the explicit source first.", "--ref", "explicit.md",
    ]);
    expect(created.status, created.stderr).toBe(0);
    const dispatch = JSON.parse(fs.readFileSync(
      path.join(taskDir, "hermes", "dispatches", "job-ref-priority.dispatch.json"),
      "utf-8",
    ));
    expect(dispatch.explicit_refs).toEqual(["explicit.md"]);
    expect(dispatch.refs).toEqual([
      ".trellis/tasks/demo/explicit.md",
      ".trellis/tasks/demo/pin.md",
    ]);
  });

  it("uses one explicit ref and only the first two of three automatic context pins", () => {
    for (const name of ["explicit.md", "pin-a.md", "pin-b.md", "pin-c.md"]) {
      fs.writeFileSync(path.join(taskDir, name), `${name}\n`);
    }
    const task = JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8"));
    task.context_pins = ["pin-a.md", "pin-b.md", "pin-c.md"];
    writeJson(path.join(taskDir, "task.json"), task);
    anchorTask();

    const created = run([
      "create", "--task", "demo", "--job-id", "job-three-pins", "--role", "planner",
      "--objective", "Use the explicit source and bounded pins.", "--ref", "explicit.md",
    ]);
    expect(created.status, created.stderr).toBe(0);
    const dispatch = JSON.parse(fs.readFileSync(
      path.join(taskDir, "hermes", "dispatches", "job-three-pins.dispatch.json"),
      "utf-8",
    ));
    expect(dispatch.refs).toEqual([
      ".trellis/tasks/demo/explicit.md",
      ".trellis/tasks/demo/pin-a.md",
      ".trellis/tasks/demo/pin-b.md",
    ]);
    expect(dispatch.automatic_refs).toEqual(["pin-a.md", "pin-b.md"]);
  });

  it("does not add automatic pins or project context after three explicit refs", () => {
    const projectDir = path.join(root, ".trellis", "project");
    fs.mkdirSync(projectDir, { recursive: true });
    fs.writeFileSync(path.join(projectDir, "BACKGROUND.md"), "background\n");
    fs.writeFileSync(path.join(projectDir, "CONSTRAINTS.md"), "constraints\n");
    for (const name of ["one.md", "two.md", "three.md", "pin.md"]) {
      fs.writeFileSync(path.join(taskDir, name), `${name}\n`);
    }
    const task = JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8"));
    task.context_pins = ["pin.md"];
    writeJson(path.join(taskDir, "task.json"), task);
    anchorTask();

    const created = run([
      "create", "--task", "demo", "--job-id", "job-explicit-full", "--role", "planner",
      "--objective", "Use only explicit refs.",
      "--ref", "one.md", "--ref", "two.md", "--ref", "three.md",
    ]);
    expect(created.status, created.stderr).toBe(0);
    const dispatch = JSON.parse(fs.readFileSync(
      path.join(taskDir, "hermes", "dispatches", "job-explicit-full.dispatch.json"),
      "utf-8",
    ));
    expect(dispatch.refs).toEqual([
      ".trellis/tasks/demo/one.md",
      ".trellis/tasks/demo/two.md",
      ".trellis/tasks/demo/three.md",
    ]);
    expect(dispatch.automatic_refs).toEqual([]);
  });

  it("fills remaining slots from context pins before role-matched project context", () => {
    const projectDir = path.join(root, ".trellis", "project");
    fs.mkdirSync(projectDir, { recursive: true });
    fs.writeFileSync(path.join(projectDir, "BACKGROUND.md"), "background\n");
    fs.writeFileSync(path.join(projectDir, "CONSTRAINTS.md"), "constraints\n");
    fs.writeFileSync(path.join(taskDir, "explicit.md"), "explicit\n");
    fs.writeFileSync(path.join(taskDir, "pin.md"), "pin\n");
    const task = JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8"));
    task.context_pins = ["pin.md"];
    writeJson(path.join(taskDir, "task.json"), task);
    anchorTask();

    const created = run([
      "create", "--task", "demo", "--job-id", "job-auto-order", "--role", "planner",
      "--objective", "Use bounded automatic sources.", "--ref", "explicit.md",
    ]);
    expect(created.status, created.stderr).toBe(0);
    const dispatch = JSON.parse(fs.readFileSync(
      path.join(taskDir, "hermes", "dispatches", "job-auto-order.dispatch.json"),
      "utf-8",
    ));
    expect(dispatch.refs).toEqual([
      ".trellis/tasks/demo/explicit.md",
      ".trellis/tasks/demo/pin.md",
      ".trellis/project/BACKGROUND.md",
    ]);
  });

  it("deduplicates an explicit ref that also appears in automatic context", () => {
    const projectDir = path.join(root, ".trellis", "project");
    fs.mkdirSync(projectDir, { recursive: true });
    fs.writeFileSync(path.join(projectDir, "BACKGROUND.md"), "background\n");
    fs.writeFileSync(path.join(taskDir, "shared.md"), "shared\n");
    fs.writeFileSync(path.join(taskDir, "pin.md"), "pin\n");
    const task = JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8"));
    task.context_pins = [".trellis/tasks/demo/shared.md", "pin.md"];
    writeJson(path.join(taskDir, "task.json"), task);
    anchorTask();

    const created = run([
      "create", "--task", "demo", "--job-id", "job-ref-dedupe", "--role", "planner",
      "--objective", "Avoid duplicate sources.", "--ref", "shared.md",
    ]);
    expect(created.status, created.stderr).toBe(0);
    const dispatch = JSON.parse(fs.readFileSync(
      path.join(taskDir, "hermes", "dispatches", "job-ref-dedupe.dispatch.json"),
      "utf-8",
    ));
    expect(dispatch.refs).toEqual([
      ".trellis/tasks/demo/shared.md",
      ".trellis/tasks/demo/pin.md",
      ".trellis/project/BACKGROUND.md",
    ]);
  });

  it("rejects more than three explicit refs with source and occupancy metrics", () => {
    for (const name of ["a.md", "b.md", "c.md", "d.md"]) {
      fs.writeFileSync(path.join(taskDir, name), `${name}\n`);
    }
    const task = JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8"));
    task.context_pins = ["a.md", "b.md", "c.md"];
    writeJson(path.join(taskDir, "task.json"), task);
    anchorTask();

    const rejected = run([
      "create", "--task", "demo", "--job-id", "job-ref-overflow", "--role", "planner",
      "--objective", "Too many explicit refs.",
      "--ref", "a.md", "--ref", "b.md", "--ref", "c.md", "--ref", "d.md",
    ]);
    expect(rejected.status).toBe(1);
    expect(rejected.stderr).toContain("too_many_refs");
    expect(rejected.stderr).toContain("explicit_refs=4");
    expect(rejected.stderr).toContain("automatic_refs=0");
    expect(rejected.stderr).toContain("task.context_pins=3");
  });

  it("allows planner and reviewer task-level work without a package", () => {
    expect(create("job-planner", "planner").status).toBe(0);
    expect(
      create("job-review", "reviewer", ["--profile", "closure"]).status,
    ).toBe(0);
    const review = JSON.parse(
      fs.readFileSync(
        path.join(taskDir, "hermes", "dispatches", "job-review.dispatch.json"),
        "utf-8",
      ),
    ) as Record<string, unknown>;
    expect(review.work_package).toBeNull();
    expect(review.blind_review).toBe(true);
  });

  it("restricts non-coder writes to role-owned task record directories", () => {
    const sourceWrite = create("job-review-source-write", "reviewer", [
      "--profile", "closure",
      "--allowed-file", "src/**",
    ]);
    expect(sourceWrite.status).toBe(1);
    expect(sourceWrite.stderr).toContain("role_write_scope");

    const reviewRecord = create("job-review-record", "reviewer", [
      "--profile", "closure",
      "--allowed-file", ".trellis/tasks/demo/hermes/reviews/**",
    ]);
    expect(reviewRecord.status, reviewRecord.stderr).toBe(0);
  });

  it("allows researchers to write only whitelisted task research artifacts", () => {
    const allowed = create("job-research-note", "researcher", [
      "--allowed-file", ".trellis/tasks/demo/research/source-notes.md",
    ]);
    expect(allowed.status, allowed.stderr).toBe(0);
    const nestedAllowed = create("job-hermes-research-note", "researcher", [
      "--allowed-file", ".trellis/tasks/demo/hermes/research/literature.json",
    ]);
    expect(nestedAllowed.status, nestedAllowed.stderr).toBe(0);

    for (const [jobId, file] of [
      ["job-research-code", "src/app.ts"],
      ["job-research-run", ".trellis/tasks/demo/hermes/runs/output.json"],
      ["job-research-claim", ".trellis/tasks/demo/hermes/claim_ledger.jsonl"],
      ["job-research-state", ".trellis/tasks/demo/task.json"],
    ]) {
      const rejected = create(jobId, "researcher", ["--allowed-file", file]);
      expect(rejected.status).toBe(1);
      expect(rejected.stderr).toContain("role_write_scope");
    }
  });

  it("confirms sibling dispatch results in either order without making the plan stale", () => {
    expect(create("job-parallel-a").status).toBe(0);
    expect(create("job-parallel-b").status).toBe(0);

    const second = apply("job-parallel-b", validResult("job-parallel-b"));
    expect(second.status, second.stderr).toBe(0);
    const first = apply("job-parallel-a", validResult("job-parallel-a"));
    expect(first.status, first.stderr).toBe(0);

    const task = JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8"));
    expect(task.plan_revision).toBe(4);
    expect(task.state_revision).toBe(6);
    expect(task.confirmed_dispatches).toEqual(
      expect.arrayContaining(["job-parallel-a", "job-parallel-b"]),
    );
  });

  it("accepts concurrent identical results once and rejects a later conflicting result", async () => {
    expect(create("job-idempotent").status).toBe(0);
    const value = validResult("job-idempotent");
    const args = [
      "apply", "--task", "demo", "--job-id", "job-idempotent",
      "--result-json", JSON.stringify(value),
    ];
    const results = await Promise.all([runAsync(args), runAsync(args)]);
    expect(results.map((item) => item.status)).toEqual([0, 0]);

    const task = JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8"));
    expect(task.state_revision).toBe(5);
    const records = fs.readFileSync(
      path.join(taskDir, "hermes", "worker_records.jsonl"),
      "utf-8",
    ).trim().split("\n").map((line) => JSON.parse(line));
    expect(records.filter((item) => item.id === "cp-job-idempotent")).toHaveLength(1);
    expect(records.filter((item) => item.id === "rs-job-idempotent")).toHaveLength(1);

    const conflict = apply("job-idempotent", validResult("job-idempotent", {
      conclusion: "A different result must not replace the accepted result.",
    }));
    expect(conflict.status).toBe(1);
    expect(conflict.stderr).toContain("result_conflict");
    expect(JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8")).state_revision).toBe(5);

    const invalidDuplicate = apply("job-idempotent", {});
    expect(invalidDuplicate.status).toBe(1);
    expect(invalidDuplicate.stderr).toContain("result_conflict");
    const dispatch = JSON.parse(fs.readFileSync(
      path.join(taskDir, "hermes", "dispatches", "job-idempotent.dispatch.json"),
      "utf-8",
    ));
    expect(dispatch.status).toBe("confirmed");
    expect(dispatch.invalid_result_attempts).toBe(0);
  });

  it("does not let delayed invalid-result bookkeeping block a confirmed dispatch", () => {
    expect(create("job-delayed-invalid").status).toBe(0);
    expect(apply("job-delayed-invalid", validResult("job-delayed-invalid")).status).toBe(0);

    const delayed = spawnSync(
      PYTHON,
      [
        "-c",
        [
          "import json, sys",
          "from pathlib import Path",
          "sys.path.insert(0, '.trellis/scripts')",
          "from common.dispatch import DispatchError, _record_invalid_result",
          "task_dir = Path('.trellis/tasks/demo')",
          "task = json.loads((task_dir / 'task.json').read_text(encoding='utf-8'))",
          "dispatch = json.loads((task_dir / 'hermes/dispatches/job-delayed-invalid.dispatch.json').read_text(encoding='utf-8'))",
          "_record_invalid_result(task_dir, task, dispatch, DispatchError('invalid_result_json', 'late invalid output'))",
        ].join("; "),
      ],
      { cwd: root, encoding: "utf-8" },
    );
    expect(delayed.status, delayed.stderr).toBe(0);

    const task = JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8"));
    const dispatch = JSON.parse(fs.readFileSync(
      path.join(taskDir, "hermes", "dispatches", "job-delayed-invalid.dispatch.json"),
      "utf-8",
    ));
    expect(dispatch.status).toBe("confirmed");
    expect(dispatch.invalid_result_attempts).toBe(0);
    expect(task.work_packages[0].status).toBe("running");
    expect(task.work_packages[0].dispatch_blockers ?? []).toEqual([]);
  });

  it.each([
    ["blocked", "dispatch_not_accepting_result"],
    ["superseded", "dispatch_not_accepting_result"],
    ["confirmed", "result_conflict"],
    ["failed", "result_conflict"],
  ])("keeps a terminal %s dispatch unchanged when a delayed result arrives", (
    terminalStatus,
    errorCode,
  ) => {
    const jobId = `job-terminal-result-${terminalStatus}`;
    expect(create(jobId).status).toBe(0);

    if (terminalStatus === "confirmed") {
      expect(apply(jobId, validResult(jobId)).status).toBe(0);
    } else if (terminalStatus === "failed") {
      expect(apply(
        jobId,
        validResult(jobId, { status: "failure", changed_files: [] }),
      ).status).toBe(0);
    } else {
      const dispatchPath = path.join(
        taskDir,
        "hermes",
        "dispatches",
        `${jobId}.dispatch.json`,
      );
      const dispatch = JSON.parse(fs.readFileSync(dispatchPath, "utf-8"));
      dispatch.status = terminalStatus;
      writeJson(dispatchPath, dispatch);
    }

    const delayed = apply(jobId, validResult(jobId, {
      conclusion: "A delayed result must not replace terminal state.",
    }));
    expect(delayed.status).toBe(1);
    expect(delayed.stderr).toContain(errorCode);
    const current = JSON.parse(fs.readFileSync(
      path.join(taskDir, "hermes", "dispatches", `${jobId}.dispatch.json`),
      "utf-8",
    ));
    expect(current.status).toBe(terminalStatus);
  });

  it("recovers a stored result whose task and worker records were not confirmed", () => {
    expect(create("job-recover").status).toBe(0);
    const value = validResult("job-recover");
    expect(apply("job-recover", value).status).toBe(0);

    const recordsPath = path.join(taskDir, "hermes", "worker_records.jsonl");
    const records = fs.readFileSync(recordsPath, "utf-8").trim().split("\n")
      .map((line) => JSON.parse(line))
      .filter((item) => !["cp-job-recover", "rs-job-recover"].includes(item.id));
    writeJsonl(recordsPath, records);
    writeJson(path.join(taskDir, "task.json"), baseTask());
    anchorTask();

    const recovered = apply("job-recover", value);
    expect(recovered.status, recovered.stderr).toBe(0);
    const task = JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8"));
    expect(task.confirmed_dispatches).toContain("job-recover");
    const recoveredRecords = fs.readFileSync(recordsPath, "utf-8");
    expect(recoveredRecords).toContain('"id":"cp-job-recover"');
    expect(recoveredRecords).toContain('"id":"rs-job-recover"');
  });

  it("blocks formal work on blocked or closed tasks while allowing scoped diagnosis", () => {
    const blocked = baseTask({
      hermes_phase: "blocked",
      blockers: ["Await a bounded diagnosis"],
    });
    writeJson(path.join(taskDir, "task.json"), blocked);
    anchorTask();
    expect(create("job-blocked-coder").stderr).toContain("dispatch_gate_blocked");
    expect(create("job-blocked-review", "reviewer", ["--profile", "closure"]).stderr)
      .toContain("dispatch_gate_blocked");
    expect(create("job-blocked-plan", "planner").status).toBe(0);
    expect(create("job-blocked-research", "researcher").status).toBe(0);

    const closed = JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8"));
    closed.status = "completed";
    closed.hermes_phase = "closed";
    closed.closure_state = "closed";
    writeJson(path.join(taskDir, "task.json"), closed);
    const rejected = create("job-closed-plan", "planner");
    expect(rejected.status).toBe(1);
    expect(rejected.stderr).toContain("task_closed");
  });

  it("keeps safe legacy dispatches executable but rechecks legacy researcher writes", () => {
    expect(create("job-legacy").status).toBe(0);
    const legacyPath = path.join(taskDir, "hermes", "dispatches", "job-legacy.dispatch.json");
    const legacy = JSON.parse(fs.readFileSync(legacyPath, "utf-8"));
    delete legacy.plan_revision;
    delete legacy.state_revision;
    legacy.body = "Legacy bounded dispatch body.";
    writeJson(legacyPath, legacy);
    const accepted = run(["validate", "--task", "demo", "--job-id", "job-legacy"]);
    expect(accepted.status, accepted.stderr).toBe(0);

    expect(create("job-legacy-research", "researcher", [
      "--allowed-file", ".trellis/tasks/demo/research/notes.md",
    ]).status).toBe(0);
    const researchPath = path.join(
      taskDir,
      "hermes",
      "dispatches",
      "job-legacy-research.dispatch.json",
    );
    const research = JSON.parse(fs.readFileSync(researchPath, "utf-8"));
    delete research.plan_revision;
    delete research.state_revision;
    research.body = "Legacy researcher dispatch body.";
    research.allowed_files = ["src/**"];
    writeJson(researchPath, research);
    const rejected = run([
      "validate", "--task", "demo", "--job-id", "job-legacy-research",
    ]);
    expect(rejected.status).toBe(1);
    expect(rejected.stderr).toContain("role_write_scope");
  });

  it("generates a fresh job id when the same objective is dispatched after a state update", () => {
    const args = [
      "create", "--task", "demo", "--role", "planner",
      "--objective", "Repeat the same bounded planning check.",
    ];
    const first = run(args);
    expect(first.status, first.stderr).toBe(0);
    const firstJob = JSON.parse(first.stdout).job_id as string;
    expect(
      apply(firstJob, validResult(firstJob, { changed_files: [] })).status,
    ).toBe(0);

    const second = run(args);
    expect(second.status, second.stderr).toBe(0);
    const secondJob = JSON.parse(second.stdout).job_id as string;
    expect(secondJob).not.toBe(firstJob);
  });

  it("keeps the objective budget independent from structured dispatch fields and audits rejected creates", () => {
    const longObjective = "o".repeat(2000);
    const accepted = run([
      "create", "--task", "demo", "--job-id", "job-long-objective", "--role", "planner",
      "--objective", longObjective,
    ]);
    expect(accepted.status, accepted.stderr).toBe(0);
    const dispatch = JSON.parse(fs.readFileSync(
      path.join(taskDir, "hermes", "dispatches", "job-long-objective.dispatch.json"),
      "utf-8",
    ));
    expect(dispatch.body.length).toBeGreaterThan(2000);
    expect(dispatch.audit.metrics.readable_body_chars).toBe(2000);

    const overBudget = run([
      "create", "--task", "demo", "--job-id", "job-over-objective", "--role", "planner",
      "--objective", "o".repeat(2001),
    ]);
    expect(overBudget.status).toBe(1);
    expect(overBudget.stderr).toContain("dispatch_too_long");
    expect(overBudget.stderr).toContain("readable_body_chars=2001");
    expect(overBudget.stderr).toContain("fixed_protocol_chars=");

    const token = `github_pat_${"A".repeat(24)}`;
    const rejected = run([
      "create", "--task", "demo", "--job-id", "job-redacted-create", "--role", "planner",
      "--objective", `Do not persist ${token} from /home/alice/private.md`,
    ]);
    expect(rejected.status).toBe(1);
    const rejectedJobId = run([
      "create", "--task", "demo", "--job-id", token, "--role", "planner",
      "--objective", "Reject a secret-shaped job id without persisting it.",
    ]);
    expect(rejectedJobId.status).toBe(1);
    const auditText = fs.readFileSync(
      path.join(taskDir, "hermes", "dispatch_audit.jsonl"),
      "utf-8",
    );
    expect(auditText).toContain("dispatch_rejected");
    expect(auditText).toContain("objective_chars");
    expect(auditText).not.toContain(token);
    expect(auditText).not.toContain("/home/alice/private.md");
  });

  it("requires a runner checking coder work to bind the coder job", () => {
    expect(create("job-parent-coder", "coder").status).toBe(0);
    const unbound = create("job-unbound-runner", "runner", [
      "--profile", "validation",
    ]);
    expect(unbound.status).toBe(1);
    expect(unbound.stderr).toContain("missing_parent_job");

    const bound = create("job-bound-runner", "runner", [
      "--profile", "validation",
      "--parent-job-id", "job-parent-coder",
    ]);
    expect(bound.status, bound.stderr).toBe(0);
  });

  it("rejects missing jobs and stale plans, while state revisions keep a plan dispatch valid", () => {
    const missing = run(["validate", "--task", "demo", "--job-id", "missing"]);
    expect(missing.status).toBe(1);
    expect(missing.stderr).toContain("missing_dispatch");

    expect(create("job-stale").status).toBe(0);
    const task = JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8"));
    task.plan_revision = 4;
    task.task_revision = 4;
    task.state_revision = 5;
    task.hermes_revision = 5;
    writeJson(path.join(taskDir, "task.json"), task);
    const currentPlan = run(["validate", "--task", "demo", "--job-id", "job-stale"]);
    expect(currentPlan.status, currentPlan.stderr).toBe(0);

    task.plan_revision = 5;
    task.task_revision = 5;
    task.definition_of_done = ["A revised plan requirement"];
    writeJson(path.join(taskDir, "task.json"), task);
    anchorTask();
    const stale = run(["validate", "--task", "demo", "--job-id", "job-stale"]);
    expect(stale.status).toBe(1);
    expect(stale.stderr).toContain("stale_dispatch");

    const missingPackage = run([
      "create",
      "--task",
      "demo",
      "--job-id",
      "job-no-wp",
      "--role",
      "runner",
      "--objective",
      "Run validation",
    ]);
    expect(missingPackage.stderr).toContain("missing_work_package");
  });

  it("rejects excessive, missing, absolute, traversal, and sensitive refs", () => {
    for (const name of ["a.md", "b.md", "c.md", "d.md"]) {
      fs.writeFileSync(path.join(taskDir, name), name, "utf-8");
    }
    const tooMany = run([
      "create", "--task", "demo", "--job-id", "job-refs", "--role", "planner",
      "--objective", "Plan", "--ref", "a.md", "--ref", "b.md", "--ref", "c.md", "--ref", "d.md",
    ]);
    expect(tooMany.stderr).toContain("too_many_refs");
    expect(tooMany.stderr).toContain("explicit_refs=4");
    expect(tooMany.stderr).toContain("automatic_refs=0");
    for (const [job, ref, code] of [
      ["job-missing-ref", "missing.md", "invalid_ref"],
      ["job-abs-ref", path.join(root, "src", "app.ts"), "absolute_user_path"],
      ["job-traversal", "../outside.md", "ref_out_of_bounds"],
    ]) {
      const result = run([
        "create", "--task", "demo", "--job-id", job, "--role", "planner",
        "--objective", "Plan", "--ref", ref,
      ]);
      expect(result.stderr).toContain(code);
    }
    const sensitiveField = ["api", "key"].join("_");
    const syntheticSecret = "a".repeat(16);
    const sensitive = run([
      "create", "--task", "demo", "--job-id", "job-secret", "--role", "planner",
      "--objective", `Use ${sensitiveField}=${syntheticSecret}`,
    ]);
    expect(sensitive.stderr).toContain("sensitive_content");
    if (process.platform !== "win32") {
      const outside = path.join(os.tmpdir(), `trellis-firewall-outside-${Date.now()}.md`);
      fs.writeFileSync(outside, "outside\n", "utf-8");
      fs.symlinkSync(outside, path.join(root, "linked-outside.md"));
      const linked = run([
        "create", "--task", "demo", "--job-id", "job-linked-ref", "--role", "planner",
        "--objective", "Plan", "--ref", "linked-outside.md",
      ]);
      expect(linked.stderr).toContain("ref_out_of_bounds");
      fs.rmSync(outside, { force: true });
    }
  });

  it("applies closure constraints before creating an unrelated platform dispatch", () => {
    writeJson(
      path.join(taskDir, "task.json"),
      baseTask({
        context_pins: ["src/app.ts"],
        constraints: {
          excluded_platforms: ["codex"],
          excluded_paths: ["generated/**"],
          validation_level: "targeted",
        },
      }),
    );
    anchorTask();
    const excluded = create("job-excluded-platform", "coder", [
      "--platform",
      "codex",
    ]);
    expect(excluded.status).toBe(1);
    expect(excluded.stderr).toContain("excluded_platform");

    const allowed = create("job-constrained-claude");
    expect(allowed.status).toBe(0);
    const dispatch = JSON.parse(
      fs.readFileSync(
        path.join(
          taskDir,
          "hermes",
          "dispatches",
          "job-constrained-claude.dispatch.json",
        ),
        "utf-8",
      ),
    ) as { forbidden_files: string[]; refs: string[] };
    expect(dispatch.refs).toEqual([
      ".trellis/tasks/demo/prd.md",
      "src/app.ts",
    ]);
    expect(dispatch.forbidden_files).toContain("generated/**");
  });

  it("allows publication packet creation with the compact protocol", () => {
    writeJson(path.join(taskDir, "task.json"), baseTask({ closure_mode: "publication" }));
    anchorTask();
    const result = run(
      [
        "create", "--task", "demo", "--job-id", "job-publication", "--role", "planner",
        "--objective", "Plan publication checks",
      ],
      { TRELLIS_HOOKS: "0", TRELLIS_HOOKS_ACTIVE: "1" },
    );
    expect(result.status).toBe(0);
    expect(result.stderr).toContain("validated dispatch and Result Envelope protocol");
    const execution = run(
      [
        "run", "--task", "demo", "--job-id", "job-publication",
        "--platform", "codex", "--mode", "native",
      ],
      { TRELLIS_HOOKS: "0", TRELLIS_HOOKS_ACTIVE: "1" },
    );
    expect(execution.status).toBe(0);
    expect(execution.stdout).toContain('"status": "advisory"');
  });

  it("rejects invalid JSON, missing uncertainties, long logs, and full diffs", () => {
    expect(create("job-invalid-json").status).toBe(0);
    const invalid = run([
      "apply", "--task", "demo", "--job-id", "job-invalid-json", "--result-json", "not json",
    ]);
    expect(invalid.stderr).toContain("invalid_json");

    expect(create("job-missing-uncertainties").status).toBe(0);
    const missing = validResult("job-missing-uncertainties");
    delete (missing as Record<string, unknown>).uncertainties;
    expect(apply("job-missing-uncertainties", missing).stderr).toContain("missing_result_fields");

    expect(create("job-log").status).toBe(0);
    const logConclusion = Array.from({ length: 7 }, (_, index) => `INFO line ${index}`).join("\n");
    expect(apply("job-log", validResult("job-log", { conclusion: logConclusion })).stderr).toContain("long_log");

    expect(create("job-diff").status).toBe(0);
    expect(apply("job-diff", validResult("job-diff", { conclusion: "diff --git a/a b/a" })).stderr).toContain("full_diff");
  });

  it("blocks only the job/current package after two invalid envelopes", () => {
    expect(create("job-twice").status).toBe(0);
    for (let index = 0; index < 2; index += 1) {
      expect(run([
        "apply", "--task", "demo", "--job-id", "job-twice", "--result-json", "{}",
      ]).status).toBe(1);
    }
    const dispatch = JSON.parse(
      fs.readFileSync(
        path.join(taskDir, "hermes", "dispatches", "job-twice.dispatch.json"),
        "utf-8",
      ),
    ) as Record<string, unknown>;
    const task = JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8"));
    expect(dispatch.status).toBe("blocked");
    expect(task.status).toBe("in_progress");
    expect(task.closure_state).toBe("open");
    expect(task.work_packages[0].status).toBe("blocked");
    expect(task.work_packages[0].dispatch_blockers).toEqual(["job-twice"]);
  });

  it("stores raw output outside the task and returns only a sanitized result", () => {
    expect(create("job-valid").status).toBe(0);
    const result = apply("job-valid", validResult("job-valid"));
    expect(result.status).toBe(0);
    const sanitized = JSON.parse(result.stdout) as {
      audit: { raw_trace_stored: boolean };
    };
    expect(sanitized.audit.raw_trace_stored).toBe(true);
    expect(sanitized).not.toHaveProperty("raw");
    const traceRoot = path.join(root, ".trellis", ".runtime", "hermes-traces");
    const rawFiles = fs.readdirSync(traceRoot, { recursive: true })
      .map(String)
      .filter((name) => name.endsWith("job-valid.raw.jsonl"));
    expect(rawFiles).toHaveLength(1);
    const task = JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8"));
    expect(task.hermes_revision).toBe(5);
    expect(task.status).toBe("in_progress");
  });

  it("redacts github_pat tokens before any rejected result is persisted", () => {
    expect(create("job-github-pat").status).toBe(0);
    const token = `github_pat_${"A".repeat(24)}`;
    const basicCredential = ["QWxhZGRp", "bjpvcGVu", "IHNlc2Ft", "ZQ=="].join("");
    const userPath = "/home/alice/private/research-notes.txt";
    const rejected = apply(
      "job-github-pat",
      validResult("job-github-pat", {
        conclusion: `Do not persist ${token}; Authorization: Basic ${basicCredential}; ${userPath}`,
      }),
    );
    expect(rejected.status).toBe(1);
    expect(rejected.stderr).toContain("sensitive_content");

    const traceRoot = path.join(root, ".trellis", ".runtime", "hermes-traces");
    const traceFile = fs.readdirSync(traceRoot, { recursive: true })
      .map(String)
      .find((name) => name.endsWith("job-github-pat.raw.jsonl"));
    if (!traceFile) {
      throw new Error("expected the rejected result trace to be recorded");
    }
    const trace = fs.readFileSync(path.join(traceRoot, traceFile), "utf-8");
    expect(trace).toContain("[REDACTED]");
    expect(trace).toContain("[REDACTED_PATH]");
    expect(trace).not.toContain(token);
    expect(trace).not.toContain(basicCredential);
    expect(trace).not.toContain(userPath);
    expect(fs.existsSync(
      path.join(taskDir, "hermes", "dispatches", "job-github-pat.result.json"),
    )).toBe(false);
  });

  it("does not accept runner success as evidence and requires an existing run ref", () => {
    expect(create("job-runner", "runner").status).toBe(0);
    writeJsonl(path.join(taskDir, "hermes", "run_manifest.jsonl"), [
      { id: "run-pass", exit_code: 0 },
    ]);
    const withEvidence = apply(
      "job-runner",
      validResult("job-runner", {
        changed_files: [],
        evidence_refs: ["ev-chat"],
        run_refs: ["run-pass"],
      }),
    );
    expect(withEvidence.stderr).toContain("runner_evidence_forbidden");
  });

  it("rejects runner success when the referenced run failed", () => {
    expect(create("job-runner-failed", "runner").status).toBe(0);
    writeJsonl(path.join(taskDir, "hermes", "run_manifest.jsonl"), [
      { id: "run-failed", exit_code: 1, status: "failed" },
    ]);
    const result = apply(
      "job-runner-failed",
      validResult("job-runner-failed", {
        changed_files: [],
        verification: { status: "failed", run_refs: ["run-failed"] },
      }),
    );
    expect(result.stderr).toContain("failed_run_ref");
  });

  it("keeps blind review off worker explanations and rejects chat close authority", () => {
    fs.mkdirSync(path.join(taskDir, "hermes"), { recursive: true });
    fs.writeFileSync(path.join(taskDir, "hermes", "worker_records.jsonl"), "", "utf-8");
    const blind = run([
      "create", "--task", "demo", "--job-id", "job-blind", "--role", "reviewer",
      "--profile", "evidence", "--objective", "Review current evidence", "--ref",
      ".trellis/tasks/demo/hermes/worker_records.jsonl",
    ]);
    expect(blind.stderr).toContain("blind_review_ref");

    expect(create("job-chat-close", "planner").status).toBe(0);
    const closeAttempt = apply(
      "job-chat-close",
      validResult("job-chat-close", {
        changed_files: [],
        closure_state: "closed",
      }),
    );
    expect(closeAttempt.status).toBe(1);
    expect(closeAttempt.stderr).toContain("unknown_result_fields");
    const task = JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8"));
    expect(task.closure_state).toBe("open");
  });

  it("limits evidence and claim reviewers to proposed judgments", () => {
    expect(create("job-judgment-source", "runner").status).toBe(0);
    expect(
      create("job-evidence-judgment", "reviewer", [
        "--profile", "evidence",
        "--work-package", "WP1",
        "--parent-job-id", "job-judgment-source",
      ]).status,
    ).toBe(0);
    const approved = apply(
      "job-evidence-judgment",
      validResult("job-evidence-judgment", {
        changed_files: [],
        review_judgment: { state: "approved", finding: "looks good" },
      }),
    );
    expect(approved.stderr).toContain("review_authority_violation");

    expect(
      create("job-claim-judgment", "reviewer", [
        "--profile", "claim",
        "--work-package", "WP1",
        "--parent-job-id", "job-judgment-source",
      ]).status,
    ).toBe(0);
    const proposed = apply(
      "job-claim-judgment",
      validResult("job-claim-judgment", {
        changed_files: [],
        review_judgment: { state: "proposed", finding: "scope is bounded" },
      }),
    );
    expect(proposed.status, proposed.stderr).toBe(0);
  });

  it("replaces a 50k Claude prompt with the validated canonical dispatch", () => {
    expect(create("job-50k").status).toBe(0);
    const result = runHook("inject-subagent-context.py", {
      cwd: root,
      hook_event_name: "PreToolUse",
      tool_name: "Agent",
      tool_input: {
        subagent_type: "hermes-coder",
        job_id: "job-50k",
        prompt: `UNTRUSTED-${"x".repeat(50_000)}`,
      },
      session_id: "firewall-session",
    });
    expect(result.status).toBe(0);
    const payload = JSON.parse(result.stdout) as {
      hookSpecificOutput: { updatedInput: { prompt: string } };
    };
    const prompt = String(payload.hookSpecificOutput.updatedInput.prompt);
    expect(prompt).toContain("job_id: job-50k");
    expect(prompt).not.toContain("UNTRUSTED");
    expect(prompt.length).toBeLessThanOrEqual(2000);
  });

  it("rejects old Claude hosts even when a version environment variable claims support", () => {
    expect(create("job-old-claude").status).toBe(0);
    const result = runHook(
      "inject-subagent-context.py",
      {
        cwd: root,
        hook_event_name: "PreToolUse",
        tool_name: "Agent",
        tool_input: {
          subagent_type: "hermes-coder",
          prompt: "job-old-claude",
        },
        session_id: "firewall-session",
      },
      {
        CLAUDE_CODE_VERSION: "9.9.9",
        PATH: writeClaudeVersionStub(
          path.join(root, ".test-bin", "claude-2.1.120"),
          "2.1.120",
        ),
      },
    );
    const payload = JSON.parse(result.stdout).hookSpecificOutput;
    expect(payload.permissionDecision).toBe("deny");
    expect(payload.permissionDecisionReason).toContain("claude_host_unsupported");
    expect(payload.permissionDecisionReason).toContain("2.1.121");
    const dispatch = JSON.parse(
      fs.readFileSync(
        path.join(taskDir, "hermes", "dispatches", "job-old-claude.dispatch.json"),
        "utf-8",
      ),
    ) as { status: string };
    expect(dispatch.status).toBe("validated");
  });

  it("allows only the same Claude Agent tool call to retry launch", () => {
    const jobId = "job-claude-tool-call";
    expect(create(jobId).status).toBe(0);
    const input = {
      cwd: root,
      hook_event_name: "PreToolUse",
      tool_name: "Agent",
      tool_input: {
        subagent_type: "hermes-coder",
        job_id: jobId,
        prompt: "untrusted",
      },
      session_id: "claude-tool-call-parent",
      tool_use_id: "claude-call-1",
    };
    const first = runHook("inject-subagent-context.py", input);
    expect(JSON.parse(first.stdout).hookSpecificOutput.permissionDecision).toBe("allow");
    const retry = runHook("inject-subagent-context.py", input);
    expect(JSON.parse(retry.stdout).hookSpecificOutput.permissionDecision).toBe("allow");
    const different = runHook("inject-subagent-context.py", {
      ...input,
      tool_use_id: "claude-call-2",
    });
    expect(JSON.parse(different.stdout).hookSpecificOutput.permissionDecision).toBe("deny");
    expect(different.stdout).toContain("dispatch_already_running");
    const dispatch = JSON.parse(fs.readFileSync(
      path.join(taskDir, "hermes", "dispatches", `${jobId}.dispatch.json`),
      "utf-8",
    ));
    expect(dispatch.launch_tool_call_id).toBe("claude-call-1");
    expect(dispatch.launch_count).toBe(1);
  });

  it("denies Claude Hermes dispatch without a job, with a stale plan, or in async mode", () => {
    const missing = runHook("inject-subagent-context.py", {
      cwd: root,
      tool_name: "Agent",
      tool_input: { subagent_type: "hermes-coder", prompt: "do work" },
      session_id: "firewall-session",
    });
    expect(JSON.parse(missing.stdout).hookSpecificOutput.permissionDecision).toBe("deny");

    expect(create("job-hook-stale").status).toBe(0);
    const task = JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8"));
    task.plan_revision = 5;
    task.task_revision = 5;
    task.definition_of_done = ["A changed hook plan"];
    writeJson(path.join(taskDir, "task.json"), task);
    anchorTask();
    const stale = runHook("inject-subagent-context.py", {
      cwd: root,
      tool_name: "Agent",
      tool_input: { subagent_type: "hermes-coder", prompt: "job-hook-stale" },
      session_id: "firewall-session",
    });
    expect(JSON.parse(stale.stdout).hookSpecificOutput.permissionDecisionReason).toContain(
      "dispatch plan revision does not match",
    );

    writeJson(path.join(taskDir, "task.json"), baseTask());
    anchorTask();
    expect(create("job-async").status).toBe(0);
    const asyncResult = runHook("inject-subagent-context.py", {
      cwd: root,
      tool_name: "Agent",
      tool_input: {
        subagent_type: "hermes-coder",
        prompt: "job-async",
        run_in_background: true,
      },
      session_id: "firewall-session",
    });
    expect(JSON.parse(asyncResult.stdout).hookSpecificOutput.permissionDecisionReason).toContain(
      "must be synchronous",
    );
  });

  it("bounds SubagentStop rewrites and PostToolUse exposes only sanitized output", () => {
    expect(create("job-hook-result").status).toBe(0);
    const pre = runHook("inject-subagent-context.py", {
      cwd: root,
      tool_name: "Agent",
      tool_input: { subagent_type: "hermes-coder", prompt: "job-hook-result" },
      session_id: "firewall-session",
    });
    expect(pre.status).toBe(0);
    const started = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "SubagentStart",
      agent_id: "agent-hook-result",
      agent_type: "hermes-coder",
      session_id: "claude-agent-result-session",
    });
    expect(started.stdout).toContain("job-hook-result");

    const first = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "SubagentStop",
      agent_id: "agent-hook-result",
      agent_type: "hermes-coder",
      last_assistant_message: "not-json",
      session_id: "claude-agent-result-session",
    });
    expect(JSON.parse(first.stdout).decision).toBe("block");

    const second = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "SubagentStop",
      agent_id: "agent-hook-result",
      agent_type: "hermes-coder",
      last_assistant_message: "still-not-json",
      session_id: "claude-agent-result-session",
    });
    expect(second.stdout).toBe("");

    const post = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "PostToolUse",
      tool_name: "Agent",
      tool_input: { subagent_type: "hermes-coder", prompt: "job-hook-result" },
      tool_response: {
        status: "completed",
        agentId: "agent-hook-result",
        agentType: "hermes-coder",
        resolvedModel: "claude-sonnet-test",
        prompt: "RAW_PROMPT_SHOULD_NOT_RETURN",
        usage: { input_tokens: 10, output_tokens: 2 },
        content: [{ type: "text", text: "still-not-json" }],
      },
      session_id: "firewall-session",
    });
    const output = JSON.parse(post.stdout).hookSpecificOutput.updatedToolOutput as {
      status: string;
      agentId: string;
      usage: { input_tokens: number };
      prompt: string;
      resolvedModel: string;
      content: { text: string }[];
    };
    expect(output.status).toBe("completed");
    expect(output.agentId).toBe("agent-hook-result");
    expect(output.resolvedModel).toBe("claude-sonnet-test");
    expect(output.usage.input_tokens).toBe(10);
    expect(output.prompt).toContain("job-hook-result");
    expect(output.prompt).not.toContain("RAW_PROMPT_SHOULD_NOT_RETURN");
    expect(output.content[0].text).toContain("job-hook-result");
    expect(output.content[0].text).not.toContain("still-not-json");
    expect(JSON.stringify(output)).not.toContain("RAW_PROMPT_SHOULD_NOT_RETURN");

    const legacyPost = runHook(
      "hermes-runtime-guard.py",
      {
        cwd: root,
        hook_event_name: "PostToolUse",
        tool_name: "Agent",
        tool_input: { subagent_type: "hermes-coder", prompt: "job-hook-result" },
        tool_response: {
          status: "completed",
          agentId: "agent-hook-result",
          content: [{ type: "text", text: "legacy raw output" }],
        },
        session_id: "firewall-session",
      },
      {
        PATH: writeClaudeVersionStub(
          path.join(root, ".test-bin", "legacy-post-2.1.120"),
          "2.1.120",
        ),
      },
    );
    const legacyPayload = JSON.parse(legacyPost.stdout).hookSpecificOutput;
    expect(legacyPayload.updatedToolOutput).toBeUndefined();
    expect(legacyPayload.additionalContext).toContain("cannot replace built-in Agent output");
    expect(legacyPayload.additionalContext).toContain("2.1.121");
  });

  it("returns exact canonical identity values when a Claude result needs rewriting", () => {
    expect(create("job-schema-rewrite").status).toBe(0);
    expect(runHook("inject-subagent-context.py", {
      cwd: root,
      tool_name: "Agent",
      tool_input: { subagent_type: "hermes-coder", prompt: "job-schema-rewrite" },
      session_id: "firewall-session",
    }).status).toBe(0);
    expect(runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "SubagentStart",
      agent_id: "agent-schema-rewrite",
      agent_type: "hermes-coder",
      session_id: "claude-schema-rewrite-session",
    }).status).toBe(0);

    const invalid = validResult("job-schema-rewrite");
    invalid.schema = "hermes.result.v1";
    const stopped = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "SubagentStop",
      agent_id: "agent-schema-rewrite",
      agent_type: "hermes-coder",
      last_assistant_message: JSON.stringify(invalid),
      session_id: "claude-schema-rewrite-session",
    });
    const payload = JSON.parse(stopped.stdout) as { decision?: string; reason?: string };

    expect(payload.decision).toBe("block");
    expect(payload.reason).toContain("result_schema_mismatch");
    expect(payload.reason).toContain('schema="hermes-result/v1"');
    expect(payload.reason).toContain('job_id="job-schema-rewrite"');
    expect(payload.reason).toContain('role="coder"');
    expect(payload.reason).toContain('profile="implementation"');
    expect(payload.reason).toContain("verification may contain only status, run_refs, and commands");
    expect(payload.reason).toContain("use [] when none are registered");
    expect(payload.reason).not.toContain("hermes.result.v1");
  });

  it.each([
    ["job-missing-result", "agent-missing-result", false],
    ["job-mismatched-result", "agent-mismatched-result", true],
  ] as const)("bounds missing and mismatched SubagentStop results for %s", (
    jobId,
    agentId,
    mismatch,
  ) => {
    expect(create(jobId).status).toBe(0);
    const result = mismatch
      ? JSON.stringify({ ...validResult(jobId), job_id: "different-job" })
      : undefined;
    expect(runHook("inject-subagent-context.py", {
      cwd: root,
      tool_name: "Agent",
      tool_input: { subagent_type: "hermes-coder", prompt: jobId },
      session_id: "firewall-session",
    }).status).toBe(0);
    expect(runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "SubagentStart",
      agent_id: agentId,
      agent_type: "hermes-coder",
      session_id: `${agentId}-session`,
    }).status).toBe(0);

    const stopInput = {
      cwd: root,
      hook_event_name: "SubagentStop",
      agent_id: agentId,
      agent_type: "hermes-coder",
      ...(result === undefined ? {} : { last_assistant_message: result }),
      session_id: `${agentId}-session`,
    };
    const first = runHook("hermes-runtime-guard.py", stopInput);
    expect(JSON.parse(first.stdout).decision).toBe("block");
    const second = runHook("hermes-runtime-guard.py", stopInput);
    expect(second.stdout).toBe("");

    const dispatch = JSON.parse(fs.readFileSync(
      path.join(taskDir, "hermes", "dispatches", `${jobId}.dispatch.json`),
      "utf-8",
    ));
    expect(dispatch.status).toBe("blocked");
    expect(dispatch.invalid_result_attempts).toBe(2);
  });

  it("does not apply Hermes closure gates to non-Hermes SubagentStop", () => {
    const stopped = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "SubagentStop",
      agent_id: "ordinary-review-agent",
      agent_type: "trellis-code-review",
      session_id: "ordinary-review-session",
    });
    expect(stopped.status, stopped.stderr).toBe(0);
    expect(stopped.stdout).toBe("");
  });

  it("lets a Hermes subagent without an identity stop without accepting output", () => {
    expect(create("job-missing-agent-id").status).toBe(0);
    const stopped = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "SubagentStop",
      agent_type: "hermes-coder",
      last_assistant_message: JSON.stringify(validResult("job-missing-agent-id")),
      session_id: "missing-agent-id-session",
    });
    const payload = JSON.parse(stopped.stdout);
    expect(payload.continue).toBe(true);
    expect(payload.systemMessage).toContain("no agent_id binding");
    expect(fs.existsSync(path.join(
      taskDir,
      "hermes",
      "dispatches",
      "job-missing-agent-id.result.json",
    ))).toBe(false);
  });

  it("lets a stale bound subagent stop without accepting its result", () => {
    expect(create("job-stale-stop").status).toBe(0);
    expect(runHook("inject-subagent-context.py", {
      cwd: root,
      tool_name: "Agent",
      tool_input: { subagent_type: "hermes-coder", prompt: "job-stale-stop" },
      session_id: "firewall-session",
    }).status).toBe(0);
    const started = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "SubagentStart",
      agent_id: "agent-stale-stop",
      agent_type: "hermes-coder",
      session_id: "stale-child-session",
    });
    expect(started.status, started.stderr).toBe(0);
    expect(started.stdout).toContain("job-stale-stop");

    const task = JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8"));
    task.definition_of_done = ["A changed acceptance contract"];
    task.plan_revision += 1;
    task.task_revision = task.plan_revision;
    writeJson(path.join(taskDir, "task.json"), task);

    const stopped = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "SubagentStop",
      agent_id: "agent-stale-stop",
      agent_type: "hermes-coder",
      last_assistant_message: JSON.stringify(validResult("job-stale-stop")),
      session_id: "stale-child-session",
    });
    expect(stopped.status, stopped.stderr).toBe(0);
    expect(stopped.stdout).not.toBe("");
    const payload = JSON.parse(stopped.stdout);
    expect(payload.decision, stopped.stdout).not.toBe("block");
    expect(payload.systemMessage).toMatch(/stale_dispatch|plan_drift/);
    expect(fs.existsSync(path.join(
      taskDir,
      "hermes",
      "dispatches",
      "job-stale-stop.result.json",
    ))).toBe(false);
  });

  it("validates a Claude final result and replaces Agent output with its summary", () => {
    expect(create("job-hook-valid").status).toBe(0);
    runHook("inject-subagent-context.py", {
      cwd: root,
      tool_name: "Agent",
      tool_input: { subagent_type: "hermes-coder", prompt: "job-hook-valid" },
      session_id: "firewall-session",
    });
    const started = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "SubagentStart",
      agent_id: "agent-hook-valid",
      agent_type: "hermes-coder",
      session_id: "claude-agent-valid-session",
    });
    expect(started.stdout).toContain("job-hook-valid");
    const raw = JSON.stringify(validResult("job-hook-valid"));
    const stopped = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "SubagentStop",
      agent_id: "agent-hook-valid",
      agent_type: "hermes-coder",
      last_assistant_message: raw,
      session_id: "claude-agent-valid-session",
    });
    expect(stopped.stdout).toBe("");
    const post = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "PostToolUse",
      tool_name: "Agent",
      tool_input: { subagent_type: "hermes-coder", prompt: "job-hook-valid" },
      tool_response: {
        agentId: "agent-hook-valid",
        content: [{ type: "text", text: `${raw}\nRAW_SHOULD_NOT_RETURN` }],
      },
      session_id: "firewall-session",
    });
    const output = JSON.parse(post.stdout).hookSpecificOutput.updatedToolOutput as {
      content: { text: string }[];
    };
    expect(output.content[0].text).toContain("job-hook-valid");
    expect(output.content[0].text).not.toContain("RAW_SHOULD_NOT_RETURN");
    expect(output.content[0].text).not.toContain("audit");
  });

  it("converges a stored Claude result through SubagentStop before supersede", () => {
    const jobId = "job-hook-recover";
    expect(create(jobId).status).toBe(0);
    expect(runHook("inject-subagent-context.py", {
      cwd: root,
      hook_event_name: "PreToolUse",
      tool_name: "Agent",
      tool_input: { subagent_type: "hermes-coder", job_id: jobId, prompt: jobId },
      session_id: "recover-parent",
      tool_use_id: "recover-launch",
    }).status).toBe(0);
    expect(runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "SubagentStart",
      agent_id: "agent-hook-recover",
      agent_type: "hermes-coder",
      session_id: "recover-child",
      tool_call_id: "recover-bind",
    }).status).toBe(0);
    const raw = JSON.stringify(validResult(jobId));
    expect(apply(jobId, validResult(jobId)).status).toBe(0);

    writeJson(path.join(taskDir, "task.json"), baseTask());
    anchorTask();
    const pendingSupersede = run([
      "supersede", "--task", "demo", "--job-id", jobId, "--reason", "too early",
    ]);
    expect(pendingSupersede.status).toBe(1);
    expect(pendingSupersede.stderr).toContain("result_pending_convergence");

    const stopped = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "SubagentStop",
      agent_id: "agent-hook-recover",
      agent_type: "hermes-coder",
      last_assistant_message: raw,
      session_id: "recover-child",
      hook_run_id: "recover-result-call",
    });
    expect(stopped.status, stopped.stderr).toBe(0);
    expect(stopped.stdout).toBe("");
    const task = JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8"));
    expect(task.confirmed_dispatches).toContain(jobId);
    const result = JSON.parse(fs.readFileSync(
      path.join(taskDir, "hermes", "dispatches", `${jobId}.result.json`),
      "utf-8",
    ));
    expect(result.result_call_id).toBe("recover-result-call");
  });

  it("runs a Codex researcher through launch, lazy binding, read, write, result, and apply", () => {
    const researchPath = path.join(taskDir, "research", "bounded.md");
    expect(
      create("job-codex-research", "researcher", [
        "--profile", "codebase",
        "--work-package", "WP1",
        "--allowed-file", ".trellis/tasks/demo/research/**",
      ]).status,
    ).toBe(0);
    const advisory = run([
      "run", "--task", "demo", "--job-id", "job-codex-research", "--platform", "codex",
    ]);
    expect(advisory.status, advisory.stderr).toBe(0);
    const publicRun = JSON.parse(advisory.stdout) as {
      job_id: string;
      platform: string;
      launch: { task_name: string; message: string; fork_turns: string };
    };
    const taskName = publicRun.launch.task_name;
    expect(publicRun.job_id).toBe("job-codex-research");
    expect(publicRun.platform).toBe("codex");
    expect(publicRun.launch.message).toContain("job_id: job-codex-research");
    expect(publicRun.launch.fork_turns).toBe("none");

    const codexEnv = {
      CLAUDE_PROJECT_DIR: "",
      CODEX_PROJECT_DIR: root,
      TRELLIS_PLATFORM: "codex",
    };
    const launched = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "PreToolUse",
      tool_name: "spawn_agent",
      tool_input: publicRun.launch,
      session_id: "codex-parent-session",
    }, codexEnv);
    expect(launched.stdout).toContain("job-codex-research");
    const launchPayload = JSON.parse(launched.stdout) as {
      hookSpecificOutput: { updatedInput: Record<string, string> };
    };
    expect(launchPayload.hookSpecificOutput.updatedInput).toEqual({
      task_name: taskName,
      message: expect.stringContaining("job_id: job-codex-research"),
      fork_turns: "none",
    });
    expect(taskName).toMatch(/^[a-z0-9_]+$/);
    expect(taskName).not.toContain("-");
    expect(launchPayload.hookSpecificOutput.updatedInput.message).toBe(
      publicRun.launch.message,
    );

    const spawnResult = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "PostToolUse",
      tool_name: "spawn_agent",
      tool_input: launchPayload.hookSpecificOutput.updatedInput,
      tool_response: { task_name: taskName, nickname: "researcher" },
      session_id: "codex-parent-session",
    }, codexEnv);
    expect(spawnResult.stdout).toContain("job-codex-research");

    const read = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "PreToolUse",
      tool_name: "exec_command",
      tool_input: { command: "cat .trellis/tasks/demo/prd.md" },
      agent_id: "codex-research-agent",
      agent_type: "default",
      session_id: "codex-agent-research-session",
    }, codexEnv);
    expect(read.stdout).toBe("");

    const sedRead = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "PreToolUse",
      tool_name: "exec_command",
      tool_input: { command: "sed -n '1,5p' .trellis/tasks/demo/prd.md" },
      agent_id: "codex-research-agent",
      agent_type: "default",
      session_id: "codex-agent-research-session",
    }, codexEnv);
    expect(sedRead.stdout).toBe("");

    const parentSearch = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "PreToolUse",
      tool_name: "exec_command",
      tool_input: { command: "rg -n PRD -- .trellis/tasks/demo" },
      agent_id: "codex-research-agent",
      agent_type: "default",
      session_id: "codex-agent-research-session",
    }, codexEnv);
    expect(JSON.parse(parentSearch.stdout).hookSpecificOutput.permissionDecision).toBe("deny");

    for (const command of [
      "sed -i 's/a/b/' .trellis/tasks/demo/prd.md",
      "sed --in-place 's/a/b/' .trellis/tasks/demo/prd.md",
      "sed -f rewrite.sed .trellis/tasks/demo/prd.md",
      "grep -f patterns.txt -- .trellis/tasks/demo/prd.md",
      "rg --pre ./filter pattern -- .trellis/tasks/demo/prd.md",
      "./read-task.sh .trellis/tasks/demo/prd.md",
    ]) {
      const deniedRead = runHook("hermes-runtime-guard.py", {
        cwd: root,
        hook_event_name: "PreToolUse",
        tool_name: "exec_command",
        tool_input: { command },
        agent_id: "codex-research-agent",
        agent_type: "default",
        session_id: "codex-agent-research-session",
      }, codexEnv);
      expect(JSON.parse(deniedRead.stdout).hookSpecificOutput.permissionDecision).toBe("deny");
    }

    const bound = JSON.parse(fs.readFileSync(
      path.join(taskDir, "hermes", "dispatches", "job-codex-research.dispatch.json"),
      "utf-8",
    ));
    expect(bound.agent_id).toBe("codex-research-agent");
    expect(bound.host_session_id).toBe("codex-parent-session");
    expect(bound.child_session_id).toBe("codex-agent-research-session");
    expect(bound.agent_type).toBe("default");
    expect(bound.codex_agent_type).toBe("default");

    const write = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "PreToolUse",
      tool_name: "apply_patch",
      tool_input: {
        command: [
          "*** Begin Patch",
          "*** Add File: .trellis/tasks/demo/research/bounded.md",
          "+# Bounded research",
          "*** End Patch",
        ].join("\n"),
      },
      agent_id: "codex-research-agent",
      agent_type: "default",
      session_id: "codex-agent-research-session",
    }, codexEnv);
    expect(write.stdout).not.toContain('"permissionDecision": "deny"');
    fs.mkdirSync(path.dirname(researchPath), { recursive: true });
    fs.writeFileSync(researchPath, "# Bounded research\n", "utf-8");

    const allowedResearchSearch = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "PreToolUse",
      tool_name: "exec_command",
      tool_input: { command: "rg -n Bounded -- .trellis/tasks/demo/research" },
      agent_id: "codex-research-agent",
      agent_type: "default",
      session_id: "codex-agent-research-session",
    }, codexEnv);
    expect(allowedResearchSearch.stdout).toBe("");

    const raw = JSON.stringify(validResult("job-codex-research", {
      changed_files: [".trellis/tasks/demo/research/bounded.md"],
    }));
    const stopped = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "SubagentStop",
      agent_id: "codex-research-agent",
      agent_type: "default",
      last_assistant_message: raw,
      session_id: "codex-agent-research-session",
    }, codexEnv);
    expect(stopped.stdout).toBe("");
    expect(apply("job-codex-research", JSON.parse(raw)).status).toBe(0);
  });

  it("rejects an unbound Codex launch before spawn and lets an unbound agent stop", () => {
    expect(create("job-codex-unbound", "researcher").status).toBe(0);
    const codexEnv = {
      CLAUDE_PROJECT_DIR: "",
      CODEX_PROJECT_DIR: root,
      TRELLIS_PLATFORM: "codex",
    };
    const launch = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "PreToolUse",
      tool_name: "spawn_agent",
      tool_input: {
        task_name: codexTaskName("researcher", "job-codex-unbound"),
        message: "untrusted",
        fork_turns: "none",
      },
    }, codexEnv);
    expect(JSON.parse(launch.stdout).hookSpecificOutput.permissionDecision).toBe("deny");

    const stop = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "SubagentStop",
      agent_id: "never-bound",
      agent_type: "default",
      session_id: "codex-host-session",
    }, codexEnv);
    expect(JSON.parse(stop.stdout).decision).not.toBe("block");
    expect(stop.stdout).toContain("agent_binding_missing");
  });

  it("binds each Codex default agent before another dispatch launches", () => {
    expect(create("job-codex-parallel-a", "researcher").status).toBe(0);
    expect(create("job-codex-parallel-b", "researcher").status).toBe(0);
    const codexEnv = {
      CLAUDE_PROJECT_DIR: "",
      CODEX_PROJECT_DIR: root,
      TRELLIS_PLATFORM: "codex",
    };
    const launch = (jobId: string) => runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "PreToolUse",
      tool_name: "spawn_agent",
      tool_input: {
        task_name: codexTaskName("researcher", jobId),
        message: "untrusted",
        fork_turns: "none",
      },
      session_id: "codex-parallel-session",
    }, codexEnv);
    const acknowledge = (jobId: string) => runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "PostToolUse",
      tool_name: "spawn_agent",
      tool_input: {
        task_name: codexTaskName("researcher", jobId),
        message: "canonical prompt returned by PreToolUse",
        fork_turns: "none",
      },
      tool_response: {
        task_name: codexTaskName("researcher", jobId),
        nickname: "researcher",
      },
      session_id: "codex-parallel-session",
    }, codexEnv);
    const bindChild = (agentId: string) => runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "SubagentStart",
      agent_id: agentId,
      agent_type: "default",
      session_id: `codex-child-${agentId}`,
    }, codexEnv);

    expect(launch("job-codex-parallel-a").stdout).toContain("job-codex-parallel-a");
    expect(acknowledge("job-codex-parallel-a").stdout).toContain("job-codex-parallel-a");
    expect(bindChild("codex-parallel-a").stdout).toContain("job-codex-parallel-a");
    expect(launch("job-codex-parallel-b").stdout).toContain("job-codex-parallel-b");
    expect(acknowledge("job-codex-parallel-b").stdout).toContain("job-codex-parallel-b");
    expect(bindChild("codex-parallel-b").stdout).toContain("job-codex-parallel-b");
  });

  it("rejects a second Codex default-agent launch while the first is unbound", () => {
    expect(create("job-codex-ambiguous-a", "researcher").status).toBe(0);
    expect(create("job-codex-ambiguous-b", "researcher").status).toBe(0);
    const codexEnv = {
      CLAUDE_PROJECT_DIR: "",
      CODEX_PROJECT_DIR: root,
      TRELLIS_PLATFORM: "codex",
    };
    const launch = (jobId: string) => runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "PreToolUse",
      tool_name: "spawn_agent",
      tool_input: {
        task_name: codexTaskName("researcher", jobId),
        message: "untrusted",
        fork_turns: "none",
      },
      session_id: "codex-ambiguous-parent",
    }, codexEnv);
    expect(launch("job-codex-ambiguous-a").stdout).toContain("job-codex-ambiguous-a");
    const second = launch("job-codex-ambiguous-b");
    expect(JSON.parse(second.stdout).hookSpecificOutput.permissionDecision).toBe("deny");
    expect(second.stdout).toContain("agent_binding_ambiguous");
  });

  it("allows only the same Codex tool call to retry a launch and binding", () => {
    const jobId = "job-codex-tool-call";
    const taskName = codexTaskName("researcher", jobId);
    const codexEnv = {
      CLAUDE_PROJECT_DIR: "",
      CODEX_PROJECT_DIR: root,
      TRELLIS_PLATFORM: "codex",
    };
    expect(create(jobId, "researcher").status).toBe(0);
    const launchInput = {
      cwd: root,
      hook_event_name: "PreToolUse",
      tool_name: "spawn_agent",
      tool_input: { task_name: taskName, message: "untrusted", fork_turns: "none" },
      session_id: "same-parent-session",
      tool_call_id: "spawn-call-1",
    };
    const first = runHook("hermes-runtime-guard.py", launchInput, codexEnv);
    expect(JSON.parse(first.stdout).hookSpecificOutput.permissionDecision).toBe("allow");
    const retry = runHook("hermes-runtime-guard.py", launchInput, codexEnv);
    expect(JSON.parse(retry.stdout).hookSpecificOutput.permissionDecision).toBe("allow");

    const differentCall = runHook("hermes-runtime-guard.py", {
      ...launchInput,
      tool_call_id: "spawn-call-2",
    }, codexEnv);
    expect(JSON.parse(differentCall.stdout).hookSpecificOutput.permissionDecision).toBe("deny");
    expect(differentCall.stdout).toContain("dispatch_already_running");

    const bindingInput = {
      cwd: root,
      hook_event_name: "SubagentStart",
      agent_id: "codex-tool-call-agent",
      agent_type: "default",
      session_id: "codex-tool-call-child",
      tool_call_id: "bind-call-1",
    };
    expect(runHook("hermes-runtime-guard.py", bindingInput, codexEnv).status).toBe(0);
    expect(runHook("hermes-runtime-guard.py", bindingInput, codexEnv).status).toBe(0);
    const differentBinding = runHook("hermes-runtime-guard.py", {
      ...bindingInput,
      tool_call_id: "bind-call-2",
    }, codexEnv);
    expect(JSON.parse(differentBinding.stdout).hookSpecificOutput.additionalContext)
      .toContain("dispatch_already_bound");
    expect(differentBinding.stdout).toContain("dispatch_already_bound");

    const dispatch = JSON.parse(fs.readFileSync(
      path.join(taskDir, "hermes", "dispatches", `${jobId}.dispatch.json`),
      "utf-8",
    ));
    expect(dispatch.launch_count).toBe(1);
    expect(dispatch.binding_count).toBe(1);
    expect(dispatch.launch_tool_call_id).toBe("spawn-call-1");
    expect(dispatch.binding_tool_call_id).toBe("bind-call-1");
  });

  it("rejects a repeated hook launch when the host omits a tool call id", () => {
    const jobId = "job-codex-missing-call";
    const codexEnv = {
      CLAUDE_PROJECT_DIR: "",
      CODEX_PROJECT_DIR: root,
      TRELLIS_PLATFORM: "codex",
    };
    expect(create(jobId, "researcher").status).toBe(0);
    const input = {
      cwd: root,
      hook_event_name: "PreToolUse",
      tool_name: "spawn_agent",
      tool_input: {
        task_name: codexTaskName("researcher", jobId),
        message: "untrusted",
        fork_turns: "none",
      },
      session_id: "missing-call-parent",
    };
    expect(runHook("hermes-runtime-guard.py", input, codexEnv).status).toBe(0);
    const repeated = runHook("hermes-runtime-guard.py", input, codexEnv);
    expect(JSON.parse(repeated.stdout).hookSpecificOutput.permissionDecision).toBe("deny");
    expect(repeated.stdout).toContain("dispatch_already_running");
  });

  it("attaches a host call atomically after a CLI advisory Codex run", () => {
    const jobId = "job-cli-advisory-hook";
    const codexEnv = {
      CLAUDE_PROJECT_DIR: "",
      CODEX_PROJECT_DIR: root,
      TRELLIS_PLATFORM: "codex",
    };
    expect(create(jobId, "researcher").status).toBe(0);
    const runResult = run([
      "run", "--task", "demo", "--job-id", jobId, "--platform", "codex",
    ]);
    expect(runResult.status, runResult.stderr).toBe(0);
    const publicLaunch = JSON.parse(runResult.stdout).launch as {
      task_name: string;
      message: string;
      fork_turns: string;
    };
    const advisory = JSON.parse(fs.readFileSync(
      path.join(taskDir, "hermes", "dispatches", `${jobId}.dispatch.json`),
      "utf-8",
    ));
    expect(advisory.started_via).toBe("cli");
    expect(advisory.host_session_id).toBeNull();

    const launch = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "PreToolUse",
      tool_name: "spawn_agent",
      tool_input: publicLaunch,
      session_id: "cli-advisory-parent",
      tool_use_id: "cli-advisory-spawn",
    }, codexEnv);
    expect(JSON.parse(launch.stdout).hookSpecificOutput.permissionDecision).toBe("allow");
    const attached = JSON.parse(fs.readFileSync(
      path.join(taskDir, "hermes", "dispatches", `${jobId}.dispatch.json`),
      "utf-8",
    ));
    expect(attached.host_session_id).toBe("cli-advisory-parent");
    expect(attached.launch_tool_call_id).toBe("cli-advisory-spawn");
    expect(attached.host_attached_at).toEqual(expect.any(String));
  });

  it("binds blind reviewer reads to allowed refs and rejects worker context", () => {
    expect(create("job-review-source", "coder").status).toBe(0);
    expect(
      create("job-review-read", "reviewer", [
        "--profile", "quality",
        "--work-package", "WP1",
        "--parent-job-id", "job-review-source",
      ]).status,
    ).toBe(0);
    runHook("inject-subagent-context.py", {
      cwd: root,
      tool_name: "Agent",
      tool_input: { subagent_type: "hermes-reviewer", prompt: "job-review-read" },
      session_id: "firewall-session",
    });
    runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "SubagentStart",
      agent_id: "agent-review-read",
      agent_type: "hermes-reviewer",
      session_id: "claude-agent-review-session",
    });
    const allowed = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "PreToolUse",
      tool_name: "Read",
      tool_input: { file_path: path.join(taskDir, "prd.md") },
      agent_id: "agent-review-read",
      agent_type: "hermes-reviewer",
      session_id: "claude-agent-review-session",
    });
    expect(allowed.stdout).toBe("");
    const denied = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "PreToolUse",
      tool_name: "Read",
      tool_input: { file_path: path.join(taskDir, "hermes", "worker_records.jsonl") },
      agent_id: "agent-review-read",
      agent_type: "hermes-reviewer",
      session_id: "claude-agent-review-session",
    });
    expect(JSON.parse(denied.stdout).hookSpecificOutput.permissionDecision).toBe("deny");

    const directorySearch = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "PreToolUse",
      tool_name: "Grep",
      tool_input: { pattern: "worker", path: taskDir },
      agent_id: "agent-review-read",
      agent_type: "hermes-reviewer",
      session_id: "claude-agent-review-session",
    });
    expect(JSON.parse(directorySearch.stdout).hookSpecificOutput.permissionDecision).toBe("deny");
    expect(directorySearch.stdout).toContain("explicit files");
  });

  it("leaves legacy non-Hermes Trellis Agent behavior outside the bridge", () => {
    writeJson(path.join(taskDir, "task.json"), {
      id: "demo",
      title: "Legacy",
      status: "in_progress",
    });
    const result = runHook("inject-subagent-context.py", {
      cwd: root,
      tool_name: "Agent",
      tool_input: { subagent_type: "hermes-evaluator", prompt: "legacy-evidence" },
      session_id: "firewall-session",
    });
    expect(JSON.parse(result.stdout).hookSpecificOutput.permissionDecision).toBe("deny");
    const guard = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "PreToolUse",
      tool_name: "Write",
      tool_input: { file_path: "src/app.ts" },
      session_id: "firewall-session",
    });
    expect(guard.stdout).toBe("");
  });


  it("supersedes a blocked dispatch and restores the package mechanically", () => {
    expect(create("job-old").status).toBe(0);
    expect(apply("job-old", {}).status).toBe(1);
    expect(apply("job-old", {}).status).toBe(1);
    expect(create("job-replacement").status).toBe(0);
    const superseded = run([
      "supersede", "--task", "demo", "--job-id", "job-old",
      "--replacement-job-id", "job-replacement", "--reason", "replace invalid output",
    ]);
    expect(superseded.status, superseded.stderr).toBe(0);
    const task = JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8"));
    expect(task.work_packages[0].status).toBe("running");
    expect(task.work_packages[0].dispatch_blockers).toEqual([]);
    const oldDispatch = JSON.parse(
      fs.readFileSync(path.join(taskDir, "hermes", "dispatches", "job-old.dispatch.json"), "utf-8"),
    );
    const replacement = JSON.parse(
      fs.readFileSync(path.join(taskDir, "hermes", "dispatches", "job-replacement.dispatch.json"), "utf-8"),
    );
    expect(oldDispatch.status).toBe("superseded");
    expect(replacement.task_revision).toBe(task.plan_revision);
    const relaunched = run([
      "run", "--task", "demo", "--job-id", "job-old", "--platform", "codex",
    ]);
    expect(relaunched.status).toBe(1);
    expect(relaunched.stderr).toContain("dispatch_not_launchable");
  });

  it("blocks unfinished work but allows Stop after a formal audit records gaps", () => {
    expect(create("job-stop-gate", "planner").status).toBe(0);
    const unconfirmed = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "Stop",
      session_id: "firewall-session",
    });
    expect(JSON.parse(unconfirmed.stdout).reason).toContain("still unconfirmed");

    const repeatedStop = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "Stop",
      session_id: "firewall-session",
    });
    expect(JSON.parse(repeatedStop.stdout)).toEqual({
      continue: true,
      systemMessage: expect.stringContaining("stopping is allowed"),
    });

    const otherSession = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "Stop",
      session_id: "other-firewall-session",
    });
    expect(JSON.parse(otherSession.stdout).decision).toBe("block");

    expect(
      apply(
        "job-stop-gate",
        validResult("job-stop-gate", { changed_files: [] }),
      ).status,
    ).toBe(0);
    const undisposed = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "Stop",
      session_id: "firewall-session",
    });
    expect(JSON.parse(undisposed.stdout).reason).toContain("remain undisposed");

    const task = JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8"));
    task.work_packages[0].status = "done";
    task.current_work_package = null;
    task.hermes_phase = "review";
    writeJson(path.join(taskDir, "task.json"), task);
    const audit = spawnSync(
      PYTHON,
      [
        path.join(root, ".trellis", "scripts", "closure.py"),
        "audit", "--task", "demo", "--no-report",
      ],
      { cwd: root, encoding: "utf-8" },
    );
    expect(audit.status).toBe(1);
    expect(audit.stdout).toContain("has_gaps");
    const pendingClose = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "Stop",
      session_id: "firewall-session",
    });
    const stopPayload = JSON.parse(pendingClose.stdout);
    expect(stopPayload).toEqual({
      continue: true,
      systemMessage: expect.stringContaining("stopping is allowed"),
    });
    expect(JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8")).status).toBe(
      "in_progress",
    );

    expect(create("job-after-audit", "planner").status).toBe(0);
    const invalidated = runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "Stop",
      session_id: "firewall-session",
    });
    expect(JSON.parse(invalidated.stdout).reason).toContain("still unconfirmed");
  });

  it("invalidates a gap audit receipt after code or research output changes", () => {
    const task = JSON.parse(fs.readFileSync(path.join(taskDir, "task.json"), "utf-8"));
    task.work_packages[0].status = "done";
    task.current_work_package = null;
    task.hermes_phase = "review";
    writeJson(path.join(taskDir, "task.json"), task);

    const audit = () => spawnSync(
      PYTHON,
      [
        path.join(root, ".trellis", "scripts", "closure.py"),
        "audit", "--task", "demo", "--no-report",
      ],
      { cwd: root, encoding: "utf-8" },
    );
    expect(audit().status).toBe(1);
    expect(JSON.parse(runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "Stop",
      session_id: "firewall-session",
    }).stdout).continue).toBe(true);

    fs.appendFileSync(path.join(root, "src", "app.ts"), "// changed after audit\n");
    const codeChanged = JSON.parse(runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "Stop",
      session_id: "firewall-session",
    }).stdout);
    expect(codeChanged.decision).toBe("block");

    expect(audit().status).toBe(1);
    const researchDir = path.join(taskDir, "research");
    fs.mkdirSync(researchDir, { recursive: true });
    fs.writeFileSync(path.join(researchDir, "new-analysis.md"), "new analysis\n", "utf-8");
    const researchChanged = JSON.parse(runHook("hermes-runtime-guard.py", {
      cwd: root,
      hook_event_name: "Stop",
      session_id: "firewall-session",
    }).stdout);
    expect(researchChanged.decision).toBe("block");
  });
});
