import { spawnSync } from "node:child_process";
import { describe, expect, it } from "vitest";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  getAllAgents,
  getAllCodexSkills,
  getConfigTemplate,
  getHooksConfig,
} from "../../src/templates/codex/index.js";
import { resolveAllAsSkills } from "../../src/configurators/shared.js";
import { AI_TOOLS } from "../../src/types/ai-tools.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, "../../../..");
const PYTHON = process.platform === "win32" ? "python" : "python3";
const TEMPLATE_SCRIPTS = path.resolve(
  __dirname,
  "../../src/templates/trellis/scripts",
);

const EXPECTED_AGENT_NAMES = [
  "hermes-coder",
  "hermes-planner",
  "hermes-researcher",
  "hermes-reviewer",
  "hermes-runner",
  "trellis-check",
  "trellis-implement",
  "trellis-research",
];

// Shared skills are now sourced from common/ via resolveAllAsSkills
describe("codex shared skills (from common source)", () => {
  it("resolves all common templates for codex context", () => {
    const skills = resolveAllAsSkills(AI_TOOLS.codex.templateContext);
    expect(skills.length).toBeGreaterThan(0);
    for (const skill of skills) {
      expect(skill.content).toContain("description:");
      expect(skill.content).toContain(`name: ${skill.name}`);
    }
  });

  it("does not include platform-specific syntax in resolved output", () => {
    const skills = resolveAllAsSkills(AI_TOOLS.codex.templateContext);
    for (const skill of skills) {
      // Codex uses $ prefix, not /trellis:
      expect(skill.content).not.toContain("/trellis:");
      expect(skill.content).not.toContain(".cursor/");
    }
  });
});

describe("codex getAllAgents", () => {
  it("returns the expected custom agent set", () => {
    const agents = getAllAgents();
    const names = agents.map((agent) => agent.name);
    expect(names).toEqual(EXPECTED_AGENT_NAMES);
  });

  it("each agent has required fields (name, description, developer_instructions)", () => {
    for (const agent of getAllAgents()) {
      expect(agent.content.length).toBeGreaterThan(0);
      expect(agent.content).toContain("name = ");
      expect(agent.content).toContain("description = ");
      expect(agent.content).toContain("developer_instructions = ");
    }
  });

  it("keeps Hermes agents on the compact dispatch protocol", () => {
    const agents = new Map(getAllAgents().map((agent) => [agent.name, agent.content]));
    for (const role of ["planner", "researcher", "coder", "runner", "reviewer"]) {
      const content = agents.get(`hermes-${role}`);
      expect(content).toContain(`role: ${role}:<profile>`);
      expect(content).toMatch(/Profile|profile/);
      expect(content).toContain("multi_agent = false");
      expect(content).toContain("Result Envelope JSON");
      expect(content).not.toContain("sandbox_mode");
      expect(content).not.toContain("--mode strict");
      expect(content).not.toContain(".trellis/tasks/<task>/prd.md");
    }
  });

  it("assigns research reasoning and execution models consistently", () => {
    const agents = new Map(getAllAgents().map((agent) => [agent.name, agent.content]));
    for (const name of [
      "hermes-planner",
      "hermes-researcher",
      "hermes-reviewer",
      "trellis-check",
      "trellis-research",
    ]) {
      expect(agents.get(name)).toContain('model = "gpt-5.6-sol"');
      expect(agents.get(name)).toContain('model_reasoning_effort = "high"');
    }
    for (const name of ["hermes-coder", "hermes-runner", "trellis-implement"]) {
      expect(agents.get(name)).toContain('model = "gpt-5.6-terra"');
      expect(agents.get(name)).toContain('model_reasoning_effort = "max"');
    }
  });
});

describe("codex getAllCodexSkills (platform-specific)", () => {
  it("returns empty after parallel removal", () => {
    const skills = getAllCodexSkills();
    expect(skills).toEqual([]);
  });
});

describe("codex getConfigTemplate", () => {
  it("returns project config.toml content", () => {
    const config = getConfigTemplate();
    expect(config.targetPath).toBe("config.toml");
    expect(config.content).toContain("project_doc_fallback_filenames");
    expect(config.content).toContain("AGENTS.md");
    expect(config.content).toContain('model = "gpt-5.6-sol"');
    expect(config.content).toContain('model_reasoning_effort = "high"');
    expect(config.content).toContain("# TRELLIS:CODEX_CONFIG:START");
    expect(config.content).toContain("# TRELLIS:CODEX_CONFIG:END");
    expect(config.content).toContain("# TRELLIS:CODEX_MODEL_DEFAULTS:START");
    expect(config.content).toContain("# TRELLIS:CODEX_MODEL_DEFAULTS:END");
    expect(config.content).not.toContain("[hermes.context_firewall]");
    expect(config.content).not.toContain("strict_authority");

    const minimum = Number(
      config.content.match(/min_wait_timeout_ms\s*=\s*(\d+)/)?.[1],
    );
    const defaultWait = Number(
      config.content.match(/default_wait_timeout_ms\s*=\s*(\d+)/)?.[1],
    );
    expect(minimum).toBeGreaterThan(0);
    expect(defaultWait).toBeGreaterThanOrEqual(minimum);
  });
});

describe("codex hooks config", () => {
  it("registers Hermes runtime guard for Stop and SubagentStop", () => {
    const config = JSON.parse(getHooksConfig()) as {
      hooks: Record<
        string,
        { hooks: { command: string; timeout: number }[] }[]
      >;
    };

    for (const eventName of ["Stop", "SubagentStop"]) {
      const entries = config.hooks[eventName];
      expect(entries).toBeDefined();
      expect(entries[0].hooks[0].command).toContain("hermes-runtime-guard.py");
      expect(entries[0].hooks[0].timeout).toBeGreaterThanOrEqual(15);
    }
  });

  it("registers Hermes runtime guard for Agent launch, reads, and writes", () => {
    const config = JSON.parse(getHooksConfig()) as {
      hooks: {
        PreToolUse?: {
          matcher?: string;
          hooks: { command: string; timeout: number }[];
        }[];
      };
    };

    const entry = config.hooks.PreToolUse?.find((candidate) =>
      candidate.hooks.some((hook) =>
        hook.command.includes("hermes-runtime-guard.py"),
      ),
    );

    expect(entry).toBeDefined();
    expect(entry?.matcher).toContain("spawn_agent");
    expect(entry?.matcher).toContain("exec_command");
    expect(entry?.matcher).toContain("Read");
    expect(entry?.matcher).toContain("apply_patch");
    expect(entry?.hooks[0].timeout).toBeGreaterThanOrEqual(15);
  });

  it("matches Codex 0.145 default subagent lifecycle events", () => {
    const config = JSON.parse(getHooksConfig()) as {
      hooks: { SubagentStart?: { matcher?: string }[] };
    };
    expect(config.hooks.SubagentStart?.[0]?.matcher?.split("|")).toContain("default");
  });
});

// =============================================================================
// Issue #234 — Codex sub-agent recursion guard
// =============================================================================
//
// trellis-implement / trellis-check agent toml MUST contain a hard recursion
// guard that tells the sub-agent it is already the dispatched agent and must
// not spawn another trellis-implement / trellis-check sub-agent. Without this,
// SessionStart's "dispatch trellis-implement" guidance leaks into sub-agent
// sessions and causes infinite recursion (see PRD).
describe("codex sub-agent recursion guard (issue #234)", () => {
  for (const name of ["trellis-implement", "trellis-check"] as const) {
    it(`${name}.toml developer_instructions forbids spawning trellis-implement / trellis-check`, () => {
      const tomlPath = path.join(
        repoRoot,
        "packages/cli/src/templates/codex/agents",
        `${name}.toml`,
      );
      const content = fs.readFileSync(tomlPath, "utf-8");
      // Hard prohibition keyword
      expect(content).toMatch(/MUST NOT spawn/i);
      // Mentions both sibling agent kinds explicitly
      expect(content).toContain("trellis-implement");
      expect(content).toContain("trellis-check");
      // Mentions the leakage source so the reader knows why
      expect(content).toMatch(
        /SessionStart|dispatch.*main session|breadcrumb/i,
      );
    });
  }
});

describe("codex session-start.py compact SessionStart context", () => {
  const hookPath = path.join(
    repoRoot,
    "packages/cli/src/templates/codex/hooks/session-start.py",
  );

  it("uses compact task artifact guidance instead of sub-agent dispatch prose", () => {
    const content = fs.readFileSync(hookPath, "utf-8");
    expect(content).toContain("Trellis compact SessionStart context");
    expect(content).toContain("Task context order for implementation/check");
    expect(content).toContain("_build_hermes_main_agent_boot_guard");
    expect(content).toContain("<main-agent-boot-guard>");
    expect(content).toContain(
      ".trellis/hermes/HERMES_MAIN_AGENT_BOOT_GUARD.md",
    );
    expect(content).toContain("validated_dispatch_only");
    expect(content).toContain("design.md if present");
    expect(content).not.toContain("<sub-agent-notice>");
    expect(content).not.toContain("guides (inlined");
    expect(content).not.toContain(
      "Project spec indexes are listed by path below",
    );
  });

  it("shows the closure capsule instead of legacy planning guidance", () => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), "trellis-codex-closure-"));
    try {
      const taskDir = path.join(root, ".trellis", "tasks", "demo");
      fs.mkdirSync(taskDir, { recursive: true });
      fs.cpSync(TEMPLATE_SCRIPTS, path.join(root, ".trellis", "scripts"), {
        recursive: true,
      });
      fs.mkdirSync(path.join(root, ".trellis", ".runtime", "sessions"), {
        recursive: true,
      });
      fs.writeFileSync(
        path.join(root, ".trellis", ".runtime", "sessions", "codex-demo.json"),
        '{"current_task":".trellis/tasks/demo"}\n',
      );
      fs.writeFileSync(
        path.join(taskDir, "task.json"),
        `${JSON.stringify({
          id: "demo",
          title: "Closure demo",
          status: "planning",
          hermes_phase: "ready",
          closure_state: "open",
          closure_mode: "lean",
          intent: "Verify the active work package",
          in_scope: ["demo"],
          out_of_scope: [],
          definition_of_done: ["Focused validation passes"],
          work_packages: [
            {
              id: "WP1",
              title: "Verify result",
              outcome: "Focused validation passes",
              done_when: ["Focused validation passes"],
              evidence_required: [],
              depends_on: [],
              status: "ready",
              evidence_refs: [],
              blocker: null,
            },
          ],
          current_work_package: null,
          next_action: "Run closure.py package-start.",
          blockers: [],
          repair_count: 0,
          max_repair_count: 1,
          hermes_revision: 2,
        }, null, 2)}\n`,
      );
      const result = spawnSync(PYTHON, [hookPath], {
        cwd: root,
        encoding: "utf-8",
        input: JSON.stringify({ cwd: root }),
      });
      expect(result.status, result.stderr).toBe(0);
      expect(result.stdout).toContain("Status: HERMES CLOSURE");
      expect(result.stdout).toContain("Mode/Phase: lean / ready");
      expect(result.stdout).toContain("Start WP1 with closure.py package-start.");
      expect(result.stdout).not.toContain("Status: PLANNING");
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });
});
