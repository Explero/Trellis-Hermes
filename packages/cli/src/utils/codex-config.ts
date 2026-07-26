export const CODEX_CONFIG_BLOCK_START = "# TRELLIS:CODEX_CONFIG:START";
export const CODEX_CONFIG_BLOCK_END = "# TRELLIS:CODEX_CONFIG:END";
export const CODEX_MODEL_BLOCK_START = "# TRELLIS:CODEX_MODEL_DEFAULTS:START";
export const CODEX_MODEL_BLOCK_END = "# TRELLIS:CODEX_MODEL_DEFAULTS:END";
export const CODEX_TABLES_BLOCK_START = "# TRELLIS:CODEX_TABLES:START";
export const CODEX_TABLES_BLOCK_END = "# TRELLIS:CODEX_TABLES:END";

const LEGACY_MODEL_LINE = /^\s*model\s*=\s*"gpt-5\.6-sol"\s*$/;
const LEGACY_REASONING_LINE = /^\s*model_reasoning_effort\s*=\s*"high"\s*$/;
const MODEL_ASSIGNMENT = /^\s*model\s*=/;
const REASONING_ASSIGNMENT = /^\s*model_reasoning_effort\s*=/;
const TOML_TABLE_HEADER = /^\s*(\[\[[^[\]\r\n]+\]\]|\[[^[\]\r\n]+\])\s*(#.*)?$/;
const MULTI_AGENT_TABLE = "[features.multi_agent_v2]";
const LEGACY_HERMES_TABLE = "[hermes.context_firewall]";
const SIMPLE_DOTTED_KEY = /^[A-Za-z0-9_-]+(?:\s*\.\s*[A-Za-z0-9_-]+)*$/;

export interface CodexConfigMergeResult {
  content: string;
  changed: boolean;
  migratedLegacyDefaults: boolean;
}

interface BlockRange {
  start: number;
  end: number;
}

interface TopLevelModelAssignment {
  index: number;
  line: string;
  kind: "model" | "reasoning";
}

interface TomlTableHeader {
  canonical: string;
  index: number;
}

interface TomlTableScan {
  lines: string[];
  headers: TomlTableHeader[];
  outsideMultiline: boolean[];
  ambiguous: boolean;
}

interface TableLineRange {
  lines: string[];
  outsideMultiline: boolean[];
  start: number;
  end: number;
  header: TomlTableHeader;
}

type TomlMultilineString = "basic" | "literal";

function canonicalTableHeader(header: string): string | null {
  const array = header.startsWith("[[");
  const offset = array ? 2 : 1;
  const body = header.slice(offset, -offset).trim();
  if (!SIMPLE_DOTTED_KEY.test(body)) return null;

  const canonicalBody = body
    .split(".")
    .map((part) => part.trim())
    .join(".");
  return array ? `[[${canonicalBody}]]` : `[${canonicalBody}]`;
}

function isTrellisMarker(line: string): boolean {
  const trimmed = line.trim();
  return [
    CODEX_CONFIG_BLOCK_START,
    CODEX_CONFIG_BLOCK_END,
    CODEX_MODEL_BLOCK_START,
    CODEX_MODEL_BLOCK_END,
    CODEX_TABLES_BLOCK_START,
    CODEX_TABLES_BLOCK_END,
  ].includes(trimmed);
}

function isEscaped(line: string, index: number): boolean {
  let backslashes = 0;
  for (
    let cursor = index - 1;
    cursor >= 0 && line[cursor] === "\\";
    cursor -= 1
  ) {
    backslashes += 1;
  }
  return backslashes % 2 === 1;
}

function scanTomlStringLine(
  line: string,
  initialState: TomlMultilineString | null,
): { state: TomlMultilineString | null; ambiguous: boolean } {
  let state = initialState;
  let index = 0;

  while (index < line.length) {
    if (state === "basic") {
      if (line.startsWith('"""', index) && !isEscaped(line, index)) {
        state = null;
        index += 3;
      } else {
        index += 1;
      }
      continue;
    }
    if (state === "literal") {
      if (line.startsWith("'''", index)) {
        state = null;
        index += 3;
      } else {
        index += 1;
      }
      continue;
    }

    if (line[index] === "#") break;
    if (line.startsWith('"""', index)) {
      state = "basic";
      index += 3;
      continue;
    }
    if (line.startsWith("'''", index)) {
      state = "literal";
      index += 3;
      continue;
    }
    if (line[index] === '"') {
      index += 1;
      while (
        index < line.length &&
        (line[index] !== '"' || isEscaped(line, index))
      ) {
        index += 1;
      }
      if (index >= line.length) return { state, ambiguous: true };
      index += 1;
      continue;
    }
    if (line[index] === "'") {
      const end = line.indexOf("'", index + 1);
      if (end < 0) return { state, ambiguous: true };
      index = end + 1;
      continue;
    }
    index += 1;
  }

  return { state, ambiguous: false };
}

function scanTomlTables(content: string): TomlTableScan {
  const lines = content.split(/\r?\n/);
  const headers: TomlTableHeader[] = [];
  const outsideMultiline: boolean[] = [];
  let state: TomlMultilineString | null = null;
  let ambiguous = false;

  for (const [index, line] of lines.entries()) {
    outsideMultiline[index] = state === null;
    if (state === null) {
      const header = line.match(TOML_TABLE_HEADER);
      if (header) {
        const canonical = canonicalTableHeader(header[1]);
        if (canonical) {
          headers.push({ canonical, index });
        } else {
          ambiguous = true;
        }
      } else if (/^\s*\[/.test(line)) {
        ambiguous = true;
      }
    }

    const scanned = scanTomlStringLine(line, state);
    state = scanned.state;
    ambiguous ||= scanned.ambiguous;
  }

  return {
    lines,
    headers,
    outsideMultiline,
    ambiguous: ambiguous || state !== null,
  };
}

function tableRanges(scan: TomlTableScan, header: string): TableLineRange[] {
  return scan.headers
    .filter((item) => item.canonical === header)
    .map((item) => {
      const nextHeader = scan.headers.find(
        (candidate) => candidate.index > item.index,
      );
      let end = nextHeader?.index ?? scan.lines.length;
      for (let index = item.index + 1; index < end; index += 1) {
        if (
          scan.outsideMultiline[index] &&
          isTrellisMarker(scan.lines[index])
        ) {
          end = index;
          break;
        }
      }
      return {
        lines: scan.lines,
        outsideMultiline: scan.outsideMultiline,
        start: item.index,
        end,
        header: item,
      };
    });
}

function tableLineRange(
  content: string,
  header: string,
): TableLineRange | null {
  const scan = scanTomlTables(content);
  const ranges = tableRanges(scan, header);
  return !scan.ambiguous && ranges.length === 1 ? ranges[0] : null;
}

function replaceLines(content: string, lines: string[]): string {
  const result = lines.join("\n");
  return content.endsWith("\n") && !result.endsWith("\n")
    ? `${result}\n`
    : result;
}

function normalizedHermesTableValues(range: TableLineRange): string[] | null {
  const values: string[] = [];
  for (let index = range.start + 1; index < range.end; index += 1) {
    if (!range.outsideMultiline[index]) return null;
    const trimmed = range.lines[index].trim();
    if (trimmed.length === 0) continue;
    if (trimmed.startsWith("#")) continue;
    if (!/^native_authority\s*=\s*"protocol"\s*(?:#.*)?$/.test(trimmed)) {
      return null;
    }
    values.push('native_authority = "protocol"');
  }
  return values;
}

function isLegacyHermesTable(range: TableLineRange): boolean {
  const values = normalizedHermesTableValues(range);
  return values?.length === 1;
}

function hasSimpleUniqueKeys(range: TableLineRange): boolean {
  const keys = new Set<string>();
  for (let index = range.start + 1; index < range.end; index += 1) {
    if (!range.outsideMultiline[index]) return false;
    const trimmed = range.lines[index].trim();
    if (trimmed.length === 0 || trimmed.startsWith("#")) continue;
    const assignment = trimmed.match(/^([A-Za-z0-9_-]+)\s*=/);
    if (!assignment || keys.has(assignment[1])) return false;
    keys.add(assignment[1]);
  }
  return true;
}

function hasUnambiguousManagedTables(content: string): boolean {
  const scan = scanTomlTables(content);
  return (
    !scan.ambiguous &&
    tableRanges(scan, MULTI_AGENT_TABLE).length <= 1 &&
    tableRanges(scan, LEGACY_HERMES_TABLE).length <= 1 &&
    tableRanges(scan, MULTI_AGENT_TABLE).every(hasSimpleUniqueKeys) &&
    tableRanges(scan, LEGACY_HERMES_TABLE).every(hasSimpleUniqueKeys)
  );
}

function hasOnlyRemovableHermesTable(content: string): boolean {
  const scan = scanTomlTables(content);
  const ranges = tableRanges(scan, LEGACY_HERMES_TABLE);
  return (
    !scan.ambiguous &&
    ranges.length <= 1 &&
    (ranges.length === 0 || isLegacyHermesTable(ranges[0]))
  );
}

/** Remove only an exact historical Trellis Hermes table. */
function removeLegacyHermesTable(content: string): string {
  const range = tableLineRange(content, LEGACY_HERMES_TABLE);
  if (!range || !isLegacyHermesTable(range)) return content;

  const lines = [...range.lines];
  lines.splice(range.start, range.end - range.start);
  return replaceLines(content, lines);
}

/**
 * Repair only the Codex wait-time invariant in an existing table. This keeps
 * user-selected concurrency and timeout values while making legacy unmarked
 * project configs loadable by current Codex releases.
 */
function repairMultiAgentWaitInvariant(content: string): string {
  const range = tableLineRange(content, MULTI_AGENT_TABLE);
  if (!range) return content;

  const lines = [...range.lines];
  const minimumPattern = /^(\s*min_wait_timeout_ms\s*=\s*)(\d+)(.*)$/;
  const defaultPattern = /^(\s*default_wait_timeout_ms\s*=\s*)(\d+)(.*)$/;
  let minimumIndex = -1;
  let minimum = 0;
  let defaultIndex = -1;
  let defaultWait = 0;

  for (let index = range.start + 1; index < range.end; index += 1) {
    const minimumMatch = lines[index].match(minimumPattern);
    if (minimumMatch) {
      minimumIndex = index;
      minimum = Number(minimumMatch[2]);
    }
    const defaultMatch = lines[index].match(defaultPattern);
    if (defaultMatch) {
      defaultIndex = index;
      defaultWait = Number(defaultMatch[2]);
    }
  }

  if (minimumIndex < 0 || !Number.isSafeInteger(minimum) || minimum <= 0) {
    return content;
  }
  if (defaultIndex < 0) {
    const indentation = lines[minimumIndex].match(/^\s*/)?.[0] ?? "";
    lines.splice(
      minimumIndex + 1,
      0,
      `${indentation}default_wait_timeout_ms = ${minimum}`,
    );
    return replaceLines(content, lines);
  }
  if (defaultWait >= minimum) return content;

  const match = lines[defaultIndex].match(defaultPattern);
  if (!match) return content;
  lines[defaultIndex] = `${match[1]}${minimum}${match[3]}`;
  return replaceLines(content, lines);
}

function normalizeLegacyCodexConfig(content: string): string {
  return repairMultiAgentWaitInvariant(removeLegacyHermesTable(content));
}

function normalizeCodexConfigForComparison(content: string): string {
  return content
    .split(/\r?\n/)
    .filter((line) => line.trim().length > 0)
    .join("\n")
    .trim();
}

function markerRange(
  content: string,
  startMarker: string,
  endMarker: string,
): BlockRange | null {
  const start = content.indexOf(startMarker);
  if (
    start < 0 ||
    content.indexOf(startMarker, start + startMarker.length) !== -1
  ) {
    return null;
  }
  const endStart = content.indexOf(endMarker, start + startMarker.length);
  if (
    endStart < 0 ||
    content.indexOf(endMarker, endStart + endMarker.length) !== -1
  ) {
    return null;
  }
  return { start, end: endStart + endMarker.length };
}

function hasAnyTrellisMarker(content: string): boolean {
  return [
    CODEX_CONFIG_BLOCK_START,
    CODEX_CONFIG_BLOCK_END,
    CODEX_MODEL_BLOCK_START,
    CODEX_MODEL_BLOCK_END,
    CODEX_TABLES_BLOCK_START,
    CODEX_TABLES_BLOCK_END,
  ].some((marker) => content.includes(marker));
}

function replaceRange(
  content: string,
  range: BlockRange,
  replacement: string,
): string {
  return content.slice(0, range.start) + replacement + content.slice(range.end);
}

function topLevelModelAssignments(content: string): TopLevelModelAssignment[] {
  const assignments: TopLevelModelAssignment[] = [];
  const scan = scanTomlTables(content);
  if (scan.ambiguous) return assignments;
  let inTable = false;

  const headerLines = new Set(scan.headers.map((header) => header.index));
  for (const [index, line] of scan.lines.entries()) {
    if (headerLines.has(index)) {
      inTable = true;
      continue;
    }
    if (inTable || !scan.outsideMultiline[index]) continue;
    if (MODEL_ASSIGNMENT.test(line)) {
      assignments.push({ index, line, kind: "model" });
    } else if (REASONING_ASSIGNMENT.test(line)) {
      assignments.push({ index, line, kind: "reasoning" });
    }
  }

  return assignments;
}

function topLevelLegacyDefaultLines(content: string): {
  model: number;
  reasoning: number;
} | null {
  const assignments = topLevelModelAssignments(content);
  if (assignments.length !== 2) return null;

  const model = assignments.find(
    (assignment) =>
      assignment.kind === "model" && LEGACY_MODEL_LINE.test(assignment.line),
  );
  const reasoning = assignments.find(
    (assignment) =>
      assignment.kind === "reasoning" &&
      LEGACY_REASONING_LINE.test(assignment.line),
  );

  return model && reasoning
    ? { model: model.index, reasoning: reasoning.index }
    : null;
}

function customTopLevelModelLines(content: string): string[] | null {
  const assignments = topLevelModelAssignments(content);
  if (assignments.length === 0 || topLevelLegacyDefaultLines(content)) {
    return null;
  }
  return assignments.map((assignment) => assignment.line);
}

function modelBlock(template: string): string | null {
  const range = markerRange(
    template,
    CODEX_MODEL_BLOCK_START,
    CODEX_MODEL_BLOCK_END,
  );
  return range ? template.slice(range.start, range.end) : null;
}

function buildModelBlock(lines: string[]): string {
  return [CODEX_MODEL_BLOCK_START, ...lines, CODEX_MODEL_BLOCK_END].join("\n");
}

function preserveCustomModelBlock(template: string, source: string): string {
  const customLines = customTopLevelModelLines(source);
  if (!customLines) return template;

  const range = markerRange(
    template,
    CODEX_MODEL_BLOCK_START,
    CODEX_MODEL_BLOCK_END,
  );
  return range
    ? replaceRange(template, range, buildModelBlock(customLines))
    : template;
}

function removeModelBlock(content: string): string {
  const range = markerRange(
    content,
    CODEX_MODEL_BLOCK_START,
    CODEX_MODEL_BLOCK_END,
  );
  return range ? replaceRange(content, range, "") : content;
}

function migrateLegacyDefaults(
  existing: string,
  template: string,
): string | null {
  const defaults = topLevelLegacyDefaultLines(existing);
  const replacement = modelBlock(template);
  if (!defaults || !replacement) return null;

  const lines = existing.split(/\r?\n/);
  const insertAt = Math.min(defaults.model, defaults.reasoning);
  const remove = new Set([defaults.model, defaults.reasoning]);
  const result: string[] = [];
  for (const [index, line] of lines.entries()) {
    if (index === insertAt) {
      result.push(replacement);
    }
    if (!remove.has(index)) {
      result.push(line);
    }
  }
  return result.join("\n");
}

function mergeWholeConfigBlock(
  existing: string,
  template: string,
): string | null {
  const current = markerRange(
    existing,
    CODEX_CONFIG_BLOCK_START,
    CODEX_CONFIG_BLOCK_END,
  );
  const replacement = markerRange(
    template,
    CODEX_CONFIG_BLOCK_START,
    CODEX_CONFIG_BLOCK_END,
  );
  if (!current || !replacement) return null;

  const existingBlock = existing.slice(current.start, current.end);
  const existingPrefix = existing.slice(0, current.start);
  const hasUserModelBeforeBlock =
    topLevelModelAssignments(existingPrefix).length > 0;
  let nextBlock = template.slice(replacement.start, replacement.end);

  if (hasUserModelBeforeBlock) {
    nextBlock = removeModelBlock(nextBlock);
  } else {
    nextBlock = preserveCustomModelBlock(nextBlock, existingBlock);
  }

  const existingTables = scanTomlTables(existingBlock);
  const legacyWholeBlock =
    !existingTables.ambiguous && existingTables.headers.length > 0;
  const tables = markerRange(
    template,
    CODEX_TABLES_BLOCK_START,
    CODEX_TABLES_BLOCK_END,
  );
  if (legacyWholeBlock && tables) {
    const external = replaceRange(existing, current, "");
    nextBlock += `\n\n${managedTablesForExisting(
      template,
      external,
      existingBlock,
    )}`;
    const customHermes = preservedCustomHermesTable(existingBlock);
    if (customHermes) nextBlock += `\n\n${customHermes}`;
  }
  return replaceRange(existing, current, nextBlock);
}

function mergeTablesBlock(existing: string, template: string): string {
  const current = markerRange(
    existing,
    CODEX_TABLES_BLOCK_START,
    CODEX_TABLES_BLOCK_END,
  );
  const replacement = markerRange(
    template,
    CODEX_TABLES_BLOCK_START,
    CODEX_TABLES_BLOCK_END,
  );
  if (!current || !replacement) return existing;
  const currentBlock = existing.slice(current.start, current.end);
  const external = replaceRange(existing, current, "");
  let nextBlock = managedTablesForExisting(template, external, currentBlock);
  const customHermes = preservedCustomHermesTable(currentBlock);
  if (customHermes) nextBlock += `\n\n${customHermes}`;
  return replaceRange(existing, current, nextBlock);
}

function tableHeaders(content: string): Set<string> {
  return new Set(scanTomlTables(content).headers.map((item) => item.canonical));
}

function rawTable(range: TableLineRange): string {
  return range.lines.slice(range.start, range.end).join("\n").trimEnd();
}

function preservedCustomHermesTable(content: string): string | null {
  const range = tableLineRange(content, LEGACY_HERMES_TABLE);
  return range && !isLegacyHermesTable(range) ? rawTable(range) : null;
}

function managedTablesForExisting(
  template: string,
  external: string,
  preserved = "",
): string {
  const templateRange = markerRange(
    template,
    CODEX_TABLES_BLOCK_START,
    CODEX_TABLES_BLOCK_END,
  );
  if (!templateRange) return "";
  const existingHeaders = tableHeaders(external);
  const preservedMultiAgent = tableLineRange(preserved, MULTI_AGENT_TABLE);
  if (existingHeaders.size === 0 && !preservedMultiAgent) {
    return template.slice(templateRange.start, templateRange.end);
  }

  const templateBlock = template.slice(templateRange.start, templateRange.end);
  const scan = scanTomlTables(templateBlock);
  const sections: string[][] = [];
  for (const header of scan.headers) {
    const range = tableRanges(scan, header.canonical).find(
      (item) => item.start === header.index,
    );
    if (!range || existingHeaders.has(header.canonical)) continue;
    if (header.canonical === MULTI_AGENT_TABLE && preservedMultiAgent) {
      sections.push(rawTable(preservedMultiAgent).split("\n"));
    } else {
      sections.push(scan.lines.slice(range.start, range.end));
    }
  }
  return [
    CODEX_TABLES_BLOCK_START,
    ...sections.flat(),
    CODEX_TABLES_BLOCK_END,
  ].join("\n");
}

function firstTableLine(content: string): number {
  const scan = scanTomlTables(content);
  return scan.headers[0]?.index ?? scan.lines.length;
}

function withoutProjectDocDefault(block: string): string {
  return block
    .split(/\r?\n/)
    .filter((line) => !/^\s*project_doc_fallback_filenames\s*=/.test(line))
    .join("\n");
}

function mergeUnmarkedConfig(
  existing: string,
  template: string,
): string | null {
  const topRange = markerRange(
    template,
    CODEX_CONFIG_BLOCK_START,
    CODEX_CONFIG_BLOCK_END,
  );
  const tablesRange = markerRange(
    template,
    CODEX_TABLES_BLOCK_START,
    CODEX_TABLES_BLOCK_END,
  );
  if (!topRange || !tablesRange) return null;

  const lines = existing.split(/\r?\n/);
  const tableAt = firstTableLine(existing);
  const userTop = lines.slice(0, tableAt).join("\n").trim();
  const userTables = lines.slice(tableAt).join("\n").trim();
  let managedTop = template.slice(topRange.start, topRange.end);
  if (topLevelModelAssignments(userTop).length > 0) {
    managedTop = removeModelBlock(managedTop);
  }
  if (/^\s*project_doc_fallback_filenames\s*=/m.test(userTop)) {
    managedTop = withoutProjectDocDefault(managedTop);
  }
  const managedTables = managedTablesForExisting(template, existing);
  return (
    [userTop, managedTop.trim(), userTables, managedTables.trim()]
      .filter(Boolean)
      .join("\n\n") + "\n"
  );
}

function mergeModelDefaultsBlock(
  existing: string,
  template: string,
): string | null {
  const current = markerRange(
    existing,
    CODEX_MODEL_BLOCK_START,
    CODEX_MODEL_BLOCK_END,
  );
  const replacement = markerRange(
    template,
    CODEX_MODEL_BLOCK_START,
    CODEX_MODEL_BLOCK_END,
  );
  if (!current || !replacement) return null;

  const existingPrefix = existing.slice(0, current.start);
  const hasUserModelBeforeBlock =
    topLevelModelAssignments(existingPrefix).length > 0;
  const nextBlock = hasUserModelBeforeBlock
    ? ""
    : preserveCustomModelBlock(
        template.slice(replacement.start, replacement.end),
        existing.slice(current.start, current.end),
      );

  return replaceRange(existing, current, nextBlock);
}

/**
 * Preserve content outside Trellis markers. A user-selected model inside a
 * managed block survives template updates. An old unmarked exact default pair
 * is migrated in place; other unmarked configuration is left untouched.
 */
export function mergeTrellisCodexConfig(
  existing: string,
  template: string,
): CodexConfigMergeResult {
  const wholeBlock = mergeWholeConfigBlock(existing, template);
  if (wholeBlock !== null) {
    const merged = normalizeLegacyCodexConfig(
      mergeTablesBlock(wholeBlock, template),
    );
    return {
      content: merged,
      changed: merged !== existing,
      migratedLegacyDefaults: false,
    };
  }

  const defaultsBlock = mergeModelDefaultsBlock(existing, template);
  if (defaultsBlock !== null) {
    const normalized = normalizeLegacyCodexConfig(defaultsBlock);
    return {
      content: normalized,
      changed: normalized !== existing,
      migratedLegacyDefaults: false,
    };
  }

  if (hasAnyTrellisMarker(existing)) {
    return { content: existing, changed: false, migratedLegacyDefaults: false };
  }

  const migrated = migrateLegacyDefaults(existing, template);
  if (migrated !== null) {
    const normalized = normalizeLegacyCodexConfig(migrated);
    return {
      content: normalized,
      changed: normalized !== existing,
      migratedLegacyDefaults: true,
    };
  }
  const merged = mergeUnmarkedConfig(existing, template);
  const normalized =
    merged === null ? existing : normalizeLegacyCodexConfig(merged);
  return {
    content: normalized,
    changed: normalized !== existing,
    migratedLegacyDefaults: false,
  };
}

export function isLegacyCodexDefaultMigration(
  existing: string,
  candidate: string,
): boolean {
  const migrated = migrateLegacyDefaults(existing, candidate);
  return migrated !== null && migrated === candidate;
}

/** True when an update candidate only replaces Trellis-managed configuration. */
export function isTrellisCodexConfigMerge(
  existing: string,
  candidate: string,
): boolean {
  if (
    !hasUnambiguousManagedTables(existing) ||
    !hasUnambiguousManagedTables(candidate) ||
    !hasOnlyRemovableHermesTable(existing) ||
    !hasOnlyRemovableHermesTable(candidate)
  ) {
    return false;
  }

  const comparableExisting = normalizeCodexConfigForComparison(
    stripTrellisCodexConfig(normalizeLegacyCodexConfig(existing)),
  );
  const comparableCandidate = normalizeCodexConfigForComparison(
    stripTrellisCodexConfig(candidate),
  );
  return (
    comparableExisting === comparableCandidate ||
    isLegacyCodexDefaultMigration(existing, candidate)
  );
}

function removeLegacyDefaultLines(content: string): string {
  const defaults = topLevelLegacyDefaultLines(content);
  if (!defaults) return content;
  const remove = new Set([defaults.model, defaults.reasoning]);
  return content
    .split(/\r?\n/)
    .filter((_line, index) => !remove.has(index))
    .join("\n");
}

function customModelLinesFromBlock(content: string): string {
  return customTopLevelModelLines(content)?.join("\n") ?? "";
}

/**
 * Remove Trellis configuration while preserving a user-selected model. Older
 * unmarked files lose only the exact legacy default model pair.
 */
export function stripTrellisCodexConfig(content: string): string {
  const wholeBlock = markerRange(
    content,
    CODEX_CONFIG_BLOCK_START,
    CODEX_CONFIG_BLOCK_END,
  );
  let result = content;

  if (wholeBlock) {
    result = replaceRange(
      result,
      wholeBlock,
      customModelLinesFromBlock(
        content.slice(wholeBlock.start, wholeBlock.end),
      ),
    );
  } else {
    const defaultsBlock = markerRange(
      result,
      CODEX_MODEL_BLOCK_START,
      CODEX_MODEL_BLOCK_END,
    );
    if (defaultsBlock) {
      result = replaceRange(
        result,
        defaultsBlock,
        customModelLinesFromBlock(
          result.slice(defaultsBlock.start, defaultsBlock.end),
        ),
      );
    }
  }

  const tablesBlock = markerRange(
    result,
    CODEX_TABLES_BLOCK_START,
    CODEX_TABLES_BLOCK_END,
  );
  if (tablesBlock) {
    result = replaceRange(result, tablesBlock, "");
  }

  result = removeLegacyDefaultLines(result);
  const lines = result.split(/\r?\n/);
  const compacted: string[] = [];
  let previousBlank = true;
  for (const line of lines) {
    const blank = line.trim().length === 0;
    if (blank && previousBlank) continue;
    compacted.push(line);
    previousBlank = blank;
  }
  while (
    compacted.length > 0 &&
    compacted[compacted.length - 1].trim() === ""
  ) {
    compacted.pop();
  }
  return compacted.length > 0 ? `${compacted.join("\n")}\n` : "";
}
