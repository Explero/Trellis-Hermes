import { execFileSync, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

const PYTHON = process.platform === "win32" ? "python" : "python3";
const TEMPLATE_SCRIPTS = path.resolve(
  import.meta.dirname,
  "../../src/templates/trellis/scripts",
);

function hasPython(): boolean {
  try {
    execFileSync(PYTHON, ["--version"], { stdio: "ignore" });
    return true;
  } catch {
    return false;
  }
}

function task(overrides: Record<string, unknown> = {}) {
  return {
    id: "demo",
    title: "Lifecycle demo",
    status: "in_progress",
    hermes_phase: "running",
    closure_state: "open",
    closure_mode: "lean",
    intent: "Produce a verified result",
    in_scope: ["demo"],
    out_of_scope: [],
    definition_of_done: ["Result is verified"],
    work_packages: [
      {
        id: "WP1",
        title: "Verified result",
        outcome: "A verified result exists",
        done_when: ["Result is verified"],
        evidence_required: [],
        depends_on: [],
        status: "running",
        evidence_refs: [],
        blocker: null,
      },
    ],
    current_work_package: "WP1",
    next_action: "Complete WP1 outcome, then run closure.py package-check.",
    blockers: [],
    repair_count: 0,
    max_repair_count: 1,
    hermes_revision: 0,
    ...overrides,
  };
}

describe.skipIf(!hasPython())("Hermes task lifecycle reconciliation", () => {
  let root: string;
  let taskDir: string;
  let taskJson: string;

  beforeEach(() => {
    root = fs.mkdtempSync(path.join(os.tmpdir(), "trellis-lifecycle-"));
    taskDir = path.join(root, ".trellis", "tasks", "demo");
    taskJson = path.join(taskDir, "task.json");
    fs.mkdirSync(path.join(root, ".trellis", "scripts"), { recursive: true });
    fs.cpSync(TEMPLATE_SCRIPTS, path.join(root, ".trellis", "scripts"), {
      recursive: true,
    });
    fs.mkdirSync(taskDir, { recursive: true });
    fs.writeFileSync(path.join(root, ".trellis", ".developer"), "name=tester\n");
    fs.writeFileSync(
      path.join(root, ".trellis", "config.yaml"),
      "task_lifecycle:\n  enabled: true\nsession_auto_commit: false\n",
    );
  });

  afterEach(() => {
    fs.rmSync(root, { recursive: true, force: true });
  });

  function writeTask(value: Record<string, unknown>): void {
    fs.writeFileSync(taskJson, `${JSON.stringify(value, null, 2)}\n`);
  }

  function readTask(): ReturnType<typeof task> {
    return JSON.parse(
      fs.readFileSync(taskJson, "utf-8"),
    ) as ReturnType<typeof task>;
  }

  function reconcile(env: Record<string, string> = {}) {
    return spawnSync(
      PYTHON,
      [
        "-c",
        [
          "import json, sys",
          "from pathlib import Path",
          "sys.path.insert(0, '.trellis/scripts')",
          "from common.io import read_json",
          "from common.lifecycle import reconcile_task_lifecycle",
          "task_dir = Path('.trellis/tasks/demo')",
          "data = read_json(task_dir / 'task.json')",
          "result = reconcile_task_lifecycle(task_dir, data, root=Path('.').resolve(), actor='test', reason='test boundary')",
          "print(json.dumps(result))",
        ].join("; "),
      ],
      {
        cwd: root,
        encoding: "utf-8",
        env: { ...process.env, ...env },
      },
    );
  }

  it("repairs derived state once and remains idempotent", () => {
    writeTask(task({
      status: "completed",
      current_work_package: null,
      next_action: null,
    }));

    const first = reconcile();
    expect(first.status, first.stderr).toBe(0);
    const repaired = readTask();
    expect(repaired.status).toBe("in_progress");
    expect(repaired.current_work_package).toBe("WP1");
    expect(repaired.next_action).toContain("package-check");
    expect(
      (repaired as typeof repaired & { plan_anchor?: { origin?: string } }).plan_anchor,
    ).toMatchObject({ origin: "legacy_migration" });
    expect(repaired.hermes_revision).toBe(1);

    const second = reconcile();
    expect(second.status, second.stderr).toBe(0);
    expect(readTask().hermes_revision).toBe(1);
    const events = fs
      .readFileSync(path.join(taskDir, "hermes", "task-events.jsonl"), "utf-8")
      .trim()
      .split("\n");
    expect(events).toHaveLength(1);
    expect(events[0]).toContain('"event_type":"plan_anchor_initialized"');
  });

  it("is enabled by default and can be explicitly disabled", () => {
    writeTask(task({ status: "completed", current_work_package: null }));
    fs.writeFileSync(
      path.join(root, ".trellis", "config.yaml"),
      "session_auto_commit: false\n",
    );
    expect(reconcile().status).toBe(0);
    expect(readTask().status).toBe("in_progress");

    writeTask(task({
      status: "completed",
      current_work_package: null,
      hermes_revision: 0,
    }));
    expect(reconcile({ TRELLIS_TASK_LIFECYCLE: "0" }).status).toBe(0);
    const disabled = readTask();
    expect(disabled.status).toBe("completed");
    expect(disabled.hermes_revision).toBe(0);
  });

  it("upgrades a clean legacy plan anchor once and records the full snapshot", () => {
    writeTask(task());
    const legacy = spawnSync(
      PYTHON,
      [
        "-c",
        [
          "import json, sys",
          "from pathlib import Path",
          "sys.path.insert(0, '.trellis/scripts')",
          "from common.closure import create_plan_anchor, _plan_anchor_hash",
          "path = Path('.trellis/tasks/demo/task.json')",
          "data = json.loads(path.read_text(encoding='utf-8'))",
          "anchor = create_plan_anchor(data)",
          "anchor['schema'] = 'hermes-plan-anchor/v1'",
          "anchor['projection'].pop('plan_documents', None)",
          "anchor['projection'].pop('plan_change_ref', None)",
          "anchor['hash'] = _plan_anchor_hash(anchor['projection'])",
          "data['plan_anchor'] = anchor",
          "path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\\n', encoding='utf-8')",
        ].join("; "),
      ],
      { cwd: root, encoding: "utf-8" },
    );
    expect(legacy.status, legacy.stderr).toBe(0);

    expect(reconcile().status).toBe(0);
    const upgraded = readTask() as ReturnType<typeof task> & {
      plan_anchor: { schema: string; origin: string; projection: { plan_documents: unknown[] } };
    };
    expect(upgraded.plan_anchor.schema).toBe("hermes-plan-anchor/v3");
    expect(upgraded.plan_anchor.origin).toBe("schema_upgrade");
    expect(upgraded.plan_anchor.projection.plan_documents).toBeDefined();
    expect(upgraded.hermes_revision).toBe(1);
    const event = JSON.parse(
      fs.readFileSync(path.join(taskDir, "hermes", "task-events.jsonl"), "utf-8").trim(),
    ) as { event_type: string; plan_anchor?: { schema?: string } };
    expect(event.event_type).toBe("plan_anchor_initialized");
    expect(event.plan_anchor?.schema).toBe("hermes-plan-anchor/v3");

    expect(reconcile().status).toBe(0);
    expect(readTask().hermes_revision).toBe(1);
  });

  it("upgrades a clean v2 full-document anchor without treating notes as drift", () => {
    writeTask(task());
    fs.writeFileSync(
      path.join(taskDir, "prd.md"),
      "# PRD\n\n## Requirements\n\n- Fixed scope.\n\n## Notes\n\n- Execution detail.\n",
      "utf-8",
    );
    const legacy = spawnSync(
      PYTHON,
      [
        "-c",
        [
          "import json, sys",
          "from pathlib import Path",
          "sys.path.insert(0, '.trellis/scripts')",
          "from common.closure import create_plan_anchor, _plan_anchor_hash, _plan_document_hashes",
          "path = Path('.trellis/tasks/demo/task.json')",
          "data = json.loads(path.read_text(encoding='utf-8'))",
          "anchor = create_plan_anchor(data, path.parent)",
          "anchor['schema'] = 'hermes-plan-anchor/v2'",
          "anchor['projection']['plan_documents'] = _plan_document_hashes(path.parent, legacy_full_text=True)",
          "anchor['hash'] = _plan_anchor_hash(anchor['projection'])",
          "data['plan_anchor'] = anchor",
          "path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\\n', encoding='utf-8')",
        ].join("; "),
      ],
      { cwd: root, encoding: "utf-8" },
    );
    expect(legacy.status, legacy.stderr).toBe(0);

    expect(reconcile().status).toBe(0);
    const upgraded = readTask() as ReturnType<typeof task> & {
      plan_anchor: { schema: string; origin: string };
    };
    expect(upgraded.plan_anchor).toMatchObject({
      schema: "hermes-plan-anchor/v3",
      origin: "schema_upgrade",
    });
  });

  it("never accepts evidence, disposes a package, or closes a task", () => {
    writeTask(task({
      hermes_phase: "review",
      current_work_package: "WP1",
      work_packages: [
        {
          ...task().work_packages[0],
          status: "review",
          evidence_refs: ["artifacts/result.json"],
          confirmed_dispatches: ["job-1"],
        },
      ],
    }));
    expect(reconcile().status).toBe(0);
    const current = readTask();
    expect(current.work_packages[0].status).toBe("review");
    expect(current.closure_state).toBe("open");
    expect(current.status).toBe("in_progress");
  });

  it("does not recreate a plan anchor that disappeared after validation", () => {
    writeTask(task());
    expect(reconcile().status).toBe(0);
    const anchored = readTask() as ReturnType<typeof task> & {
      plan_anchor?: unknown;
    };
    delete anchored.plan_anchor;
    writeTask(anchored);

    expect(reconcile().status).toBe(0);
    const current = readTask() as ReturnType<typeof task> & {
      plan_anchor?: unknown;
    };
    expect(current.plan_anchor).toBeUndefined();
    expect(current.hermes_phase).toBe("blocked");
    expect(current.status).toBe("in_progress");
    expect(current.blockers.join(" ")).toContain("missing after prior validation");
  });

  it("reopens inconsistent close markers instead of completing the task", () => {
    writeTask(task({
      status: "completed",
      closure_state: "closed",
      hermes_phase: "review",
      current_work_package: null,
      work_packages: [{ ...task().work_packages[0], status: "done" }],
    }));
    expect(reconcile().status).toBe(0);
    const current = readTask();
    expect(current.closure_state).toBe("open");
    expect(current.hermes_phase).toBe("review");
    expect(current.status).toBe("in_progress");
  });

  it("does not accept matching close markers without a close event", () => {
    writeTask(task({
      status: "completed",
      closure_state: "closed",
      hermes_phase: "closed",
      current_work_package: null,
      work_packages: [{ ...task().work_packages[0], status: "done" }],
    }));

    expect(reconcile().status).toBe(0);
    const current = readTask();
    expect(current.closure_state).toBe("open");
    expect(current.hermes_phase).toBe("blocked");
    expect(current.status).toBe("in_progress");
    expect(current.blockers.join(" ")).toContain("task_closed event");
  });
});
