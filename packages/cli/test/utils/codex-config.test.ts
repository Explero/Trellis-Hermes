import { describe, expect, it } from "vitest";
import { getConfigTemplate } from "../../src/templates/codex/index.js";
import {
  CODEX_CONFIG_BLOCK_END,
  CODEX_CONFIG_BLOCK_START,
  CODEX_MODEL_BLOCK_END,
  CODEX_MODEL_BLOCK_START,
  CODEX_TABLES_BLOCK_END,
  CODEX_TABLES_BLOCK_START,
  isTrellisCodexConfigMerge,
  mergeTrellisCodexConfig,
  stripTrellisCodexConfig,
} from "../../src/utils/codex-config.js";

const TEMPLATE = getConfigTemplate().content;

function withoutMarkers(content: string): string {
  return content
    .replace(`${CODEX_CONFIG_BLOCK_START}\n`, "")
    .replace(`\n${CODEX_CONFIG_BLOCK_END}`, "")
    .replace(`${CODEX_MODEL_BLOCK_START}\n`, "")
    .replace(`\n${CODEX_MODEL_BLOCK_END}`, "")
    .replace(`${CODEX_TABLES_BLOCK_START}\n`, "")
    .replace(`\n${CODEX_TABLES_BLOCK_END}`, "");
}

describe("mergeTrellisCodexConfig", () => {
  it("refreshes managed settings without replacing a user-selected model", () => {
    const existing = `${TEMPLATE.replace(
      'model = "gpt-5.6-sol"',
      'model = "gpt-5.6-custom"',
    )
      .replace(
        'model_reasoning_effort = "high"',
        'model_reasoning_effort = "medium"',
      )
      .replace(
        "max_concurrent_threads_per_session = 3",
        "max_concurrent_threads_per_session = 1",
      )}
[local]
keep = true
`;
    const nextTemplate = TEMPLATE.replace(
      "max_concurrent_threads_per_session = 3",
      "max_concurrent_threads_per_session = 4",
    );

    const merged = mergeTrellisCodexConfig(existing, nextTemplate);

    expect(merged.content).toContain('model = "gpt-5.6-custom"');
    expect(merged.content).toContain('model_reasoning_effort = "medium"');
    expect(merged.content).toContain("max_concurrent_threads_per_session = 1");
    expect(merged.content).toContain("[local]\nkeep = true");
    expect(merged.migratedLegacyDefaults).toBe(false);
    expect(isTrellisCodexConfigMerge(existing, merged.content)).toBe(true);
  });

  it("migrates only the exact legacy default pair", () => {
    const legacy = withoutMarkers(TEMPLATE);
    const migrated = mergeTrellisCodexConfig(legacy, TEMPLATE);

    expect(migrated.migratedLegacyDefaults).toBe(true);
    expect(migrated.content).toContain(CODEX_MODEL_BLOCK_START);
    expect(migrated.content).toContain(CODEX_MODEL_BLOCK_END);
    expect(migrated.content).not.toContain(CODEX_CONFIG_BLOCK_START);
    expect(isTrellisCodexConfigMerge(legacy, migrated.content)).toBe(true);
  });

  it("installs managed settings around an unmarked user config without replacing its model", () => {
    const existing = `model = "my-project-model"
model_reasoning_effort = "low"

[project]
name = "example"
`;

    const merged = mergeTrellisCodexConfig(existing, TEMPLATE);
    expect(merged.changed).toBe(true);
    expect(merged.migratedLegacyDefaults).toBe(false);
    expect(merged.content).toContain('model = "my-project-model"');
    expect(merged.content).toContain('model_reasoning_effort = "low"');
    expect(merged.content).not.toContain('model = "gpt-5.6-sol"');
    expect(merged.content).toContain(CODEX_CONFIG_BLOCK_START);
    expect(merged.content).toContain(CODEX_TABLES_BLOCK_START);
    expect(merged.content).toContain('[project]\nname = "example"');
    expect(isTrellisCodexConfigMerge(existing, merged.content)).toBe(true);
  });

  it("does not alter malformed marker blocks", () => {
    const existing = `${CODEX_CONFIG_BLOCK_START}
model = "my-project-model"
`;

    expect(mergeTrellisCodexConfig(existing, TEMPLATE).content).toBe(existing);
  });

  it("does not duplicate a user-owned Codex table when adding managed settings", () => {
    const existing = `[features.multi_agent_v2]
enabled = false
max_concurrent_threads_per_session = 1
`;
    const merged = mergeTrellisCodexConfig(existing, TEMPLATE).content;

    expect(merged.match(/\[features\.multi_agent_v2\]/g)).toHaveLength(1);
    expect(merged).toContain("enabled = false");
    expect(merged).not.toContain("[hermes.context_firewall]");
  });

  it("recognizes a target table header with a trailing comment", () => {
    const existing = `[features.multi_agent_v2] # keep
enabled = false
max_concurrent_threads_per_session = 5
min_wait_timeout_ms = 480000
`;

    const merged = mergeTrellisCodexConfig(existing, TEMPLATE);
    expect(merged.content.match(/\[features\.multi_agent_v2\]/g)).toHaveLength(
      1,
    );
    expect(merged.content).toContain("[features.multi_agent_v2] # keep");
    expect(merged.content).toContain("default_wait_timeout_ms = 480000");
    expect(isTrellisCodexConfigMerge(existing, merged.content)).toBe(true);
  });

  it("does not treat a table-like line in a multiline string as a table", () => {
    const existing = `instructions = """
[hermes.context_firewall]
native_authority = "protocol"
"""
`;

    const merged = mergeTrellisCodexConfig(existing, TEMPLATE);
    expect(merged.content).toContain(existing.trim());
    expect(merged.content).toContain("[hermes.context_firewall]");
    expect(isTrellisCodexConfigMerge(existing, merged.content)).toBe(true);
  });

  it("preserves a customized legacy Hermes table and marks the merge unsafe", () => {
    const existing = `[hermes.context_firewall]
native_authority = "protocol"
user_override = true
`;

    const merged = mergeTrellisCodexConfig(existing, TEMPLATE);
    expect(merged.content).toContain("[hermes.context_firewall]");
    expect(merged.content).toContain("user_override = true");
    expect(isTrellisCodexConfigMerge(existing, merged.content)).toBe(false);
  });

  it("repairs legacy wait defaults without replacing user concurrency", () => {
    const existing = `[features.multi_agent_v2]
enabled = false
max_concurrent_threads_per_session = 7
min_wait_timeout_ms = 480000
default_wait_timeout_ms = 10000

[hermes.context_firewall]
native_authority = "protocol"
`;

    const merged = mergeTrellisCodexConfig(existing, TEMPLATE);
    expect(merged.content).toContain("max_concurrent_threads_per_session = 7");
    expect(merged.content).toContain("min_wait_timeout_ms = 480000");
    expect(merged.content).toContain("default_wait_timeout_ms = 480000");
    expect(merged.content).not.toContain("[hermes.context_firewall]");
    expect(isTrellisCodexConfigMerge(existing, merged.content)).toBe(true);
  });

  it("preserves custom multi-agent values from the legacy managed block", () => {
    const existing = `${CODEX_CONFIG_BLOCK_START}
model = "custom-model"
model_reasoning_effort = "medium"

[features.multi_agent_v2]
enabled = false
max_concurrent_threads_per_session = 7
min_wait_timeout_ms = 480000
default_wait_timeout_ms = 600000
max_wait_timeout_ms = 900000
${CODEX_CONFIG_BLOCK_END}
`;

    const merged = mergeTrellisCodexConfig(existing, TEMPLATE);
    expect(merged.content.match(/\[features\.multi_agent_v2\]/g)).toHaveLength(
      1,
    );
    expect(merged.content).toContain("enabled = false");
    expect(merged.content).toContain("max_concurrent_threads_per_session = 7");
    expect(merged.content).toContain("min_wait_timeout_ms = 480000");
    expect(merged.content).toContain("default_wait_timeout_ms = 600000");
    expect(merged.content).toContain("max_wait_timeout_ms = 900000");
    expect(isTrellisCodexConfigMerge(existing, merged.content)).toBe(true);
  });

  it("keeps managed table markers when migrating a custom-model legacy config", () => {
    const existing = `model = "custom-model"
model_reasoning_effort = "medium"

[features.multi_agent_v2]
enabled = true
min_wait_timeout_ms = 480000

[hermes.context_firewall]
native_authority = "protocol"
`;

    const first = mergeTrellisCodexConfig(existing, TEMPLATE);
    expect(first.content).toContain('model = "custom-model"');
    expect(first.content).toContain("default_wait_timeout_ms = 480000");
    expect(first.content).not.toContain("[hermes.context_firewall]");
    expect(first.content.match(/# TRELLIS:CODEX_TABLES:START/g)).toHaveLength(
      1,
    );
    expect(first.content.match(/# TRELLIS:CODEX_TABLES:END/g)).toHaveLength(1);
    expect(isTrellisCodexConfigMerge(existing, first.content)).toBe(true);

    const second = mergeTrellisCodexConfig(first.content, TEMPLATE);
    expect(second.content.match(/# TRELLIS:CODEX_TABLES:START/g)).toHaveLength(
      1,
    );
    expect(second.content.match(/# TRELLIS:CODEX_TABLES:END/g)).toHaveLength(1);
  });

  it("recognizes a complete legacy template with a custom model as a safe merge", () => {
    const existing =
      withoutMarkers(TEMPLATE)
        .replace('model = "gpt-5.6-sol"', 'model = "gpt-5.6-custom"')
        .replace(
          'model_reasoning_effort = "high"',
          'model_reasoning_effort = "medium"',
        )
        .replace("min_wait_timeout_ms = 120000", "min_wait_timeout_ms = 480000")
        .replace("default_wait_timeout_ms = 120000\n", "") +
      '\n[hermes.context_firewall]\nnative_authority = "protocol"\n';

    const merged = mergeTrellisCodexConfig(existing, TEMPLATE);

    expect(merged.content).toContain('model = "gpt-5.6-custom"');
    expect(merged.content).toContain('model_reasoning_effort = "medium"');
    expect(merged.content).toContain(
      "# Project-scoped Codex defaults for Trellis workflows.",
    );
    expect(merged.content).toContain("min_wait_timeout_ms = 480000");
    expect(merged.content).toContain("default_wait_timeout_ms = 480000");
    expect(merged.content).not.toContain("[hermes.context_firewall]");
    expect(isTrellisCodexConfigMerge(existing, merged.content)).toBe(true);
    expect(
      isTrellisCodexConfigMerge(
        existing,
        merged.content.replace(
          'model = "gpt-5.6-custom"',
          'model = "gpt-5.6-different"',
        ),
      ),
    ).toBe(false);
  });
});

describe("stripTrellisCodexConfig", () => {
  it("keeps a custom model while removing the managed block", () => {
    const custom = TEMPLATE.replace(
      'model = "gpt-5.6-sol"',
      'model = "gpt-5.6-custom"',
    );

    expect(stripTrellisCodexConfig(custom)).toBe(
      'model = "gpt-5.6-custom"\nmodel_reasoning_effort = "high"\n',
    );
  });
});
