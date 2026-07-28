import { describe, expect, it } from "vitest";
import { execFileSync, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const repoRoot = path.resolve(import.meta.dirname, "../../../../");
const scriptPath = path.join(
  repoRoot,
  "packages/cli/scripts/release-preflight.js",
);
const rootPkgPath = path.join(repoRoot, "package.json");
const cliPkgPath = path.join(repoRoot, "packages/cli/package.json");
const corePkgPath = path.join(repoRoot, "packages/core/package.json");

const packedCliRequiredFiles = [
  "package/README.md",
  "package/LICENSE",
  "package/COPYRIGHT",
  "package/package.json",
  "package/dist/templates/hermes-runtime-compatibility.json",
  "package/dist/templates/trellis/hermes/config.yaml",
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

const packedCoreRequiredFiles = [
  "package/README.md",
  "package/LICENSE",
  "package/COPYRIGHT",
  "package/package.json",
  "package/dist/index.js",
  "package/dist/index.d.ts",
  "package/dist/channel/index.js",
  "package/dist/channel/index.d.ts",
  "package/dist/mem/index.js",
  "package/dist/mem/index.d.ts",
  "package/dist/task/index.js",
  "package/dist/task/index.d.ts",
  "package/dist/testing/index.js",
  "package/dist/testing/index.d.ts",
];

function shListLines(lines: string[]): string {
  return lines.map((line) => `${line}\\n`).join("");
}

function withTempRegistryScript<T>(
  body: string,
  run: (mockPath: string) => T,
): T {
  const tmpDir = fs.mkdtempSync(
    path.join(os.tmpdir(), "trellis-release-preflight-"),
  );
  const mockPath = path.join(tmpDir, process.platform === "win32" ? "npm.cmd" : "npm");
  fs.writeFileSync(mockPath, body, { encoding: "utf-8", mode: 0o755 });
  try {
    return run(mockPath);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}

function withTempBinScripts<T>(
  scripts: { name: string; body: string }[],
  run: (binDir: string) => T,
): T {
  const tmpDir = fs.mkdtempSync(
    path.join(os.tmpdir(), "trellis-release-preflight-bin-"),
  );
  for (const script of scripts) {
    fs.writeFileSync(path.join(tmpDir, script.name), script.body, {
      encoding: "utf-8",
      mode: 0o755,
    });
  }
  try {
    return run(tmpDir);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}

function runVerifyPackedCore(manifestFiles: string[]): string {
  const corePkg = JSON.parse(fs.readFileSync(corePkgPath, "utf-8")) as {
    name: string;
    version: string;
  };
  const tarball = `${corePkg.name}-${corePkg.version}.tgz`;
  const pnpmBody = `#!/bin/sh
if [ "$1" = "pack" ] && [ "$2" = "--pack-destination" ]; then
  : > "$3/${tarball}"
  printf '${tarball}\\n'
  exit 0
fi
printf 'unexpected args: %s\\n' "$*" >&2
exit 1
`;
  const tarBody = `#!/bin/sh
if [ "$1" = "-tzf" ] && [ "$2" = "${tarball}" ]; then
  printf '${shListLines(manifestFiles)}'
  exit 0
fi
printf 'unexpected args: %s\\n' "$*" >&2
exit 1
`;

  return withTempBinScripts(
    [
      { name: "pnpm", body: pnpmBody },
      { name: "tar", body: tarBody },
    ],
    (binDir) =>
      execFileSync(process.execPath, [scriptPath, "verify-packed-core"], {
        cwd: repoRoot,
        encoding: "utf-8",
        env: {
          ...process.env,
          PATH: `${binDir}${path.delimiter}${process.env.PATH ?? ""}`,
        },
        stdio: ["pipe", "pipe", "pipe"],
      }),
  );
}

describe("release-preflight package metadata", () => {
  it("keeps project, packages, docs, and the upstream grant on AGPL-3.0-or-later", () => {
    const out = execFileSync(process.execPath, [scriptPath, "check-licenses"], {
      cwd: repoRoot,
      encoding: "utf-8",
    });

    expect(out).toContain("licenses agree on AGPL-3.0-or-later");
    for (const packagePath of [rootPkgPath, corePkgPath, cliPkgPath]) {
      const pkg = JSON.parse(fs.readFileSync(packagePath, "utf-8")) as {
        license?: string;
      };
      expect(pkg.license).toBe("AGPL-3.0-or-later");
    }
  });

  it("builds core before CLI through the lifecycle entry point", () => {
    const corePkg = JSON.parse(fs.readFileSync(corePkgPath, "utf-8")) as {
      name: string;
    };
    const cliPkg = JSON.parse(fs.readFileSync(cliPkgPath, "utf-8")) as {
      name: string;
    };
    const commandLog = path.join(
      os.tmpdir(),
      `trellis-prepare-packed-cli-${process.pid}-${Date.now()}.txt`,
    );
    const pnpmBody =
      process.platform === "win32"
        ? `@echo off\r\necho %*>>"${commandLog}"\r\nexit /b 0\r\n`
        : `#!/bin/sh\nprintf '%s\\n' "$*" >> '${commandLog}'\n`;

    withTempBinScripts(
      [{ name: process.platform === "win32" ? "pnpm.cmd" : "pnpm", body: pnpmBody }],
      (binDir) => {
        try {
          execFileSync(process.execPath, [scriptPath, "prepare-packed-cli"], {
            cwd: path.join(repoRoot, "packages/cli"),
            env: {
              ...process.env,
              PATH: `${binDir}${path.delimiter}${process.env.PATH ?? ""}`,
            },
          });
          expect(fs.readFileSync(commandLog, "utf-8").trim().split(/\r?\n/)).toEqual([
            `--filter ${corePkg.name} build`,
            `--filter ${cliPkg.name} build`,
          ]);
        } finally {
          fs.rmSync(commandLog, { force: true });
        }
      },
    );
  });
});

describe("release-preflight verify-packed-core", () => {
  it("requires package docs, manifest, and every dist entry", () => {
    const out = runVerifyPackedCore(packedCoreRequiredFiles);
    expect(out).toContain("packed core includes package docs and dist entries");
  });

  it.each(["package/README.md", "package/COPYRIGHT"])(
    "fails when the packed core is missing %s",
    (missingFile) => {
      const incompleteFiles = packedCoreRequiredFiles.filter(
        (file) => file !== missingFile,
      );
      expect(() => runVerifyPackedCore(incompleteFiles)).toThrowError(
        new RegExp(path.basename(missingFile)),
      );
    },
  );
});

describe("release-preflight verify-packed-cli", () => {
  it("extracts the packed manifest via relative tar paths", () => {
    const cliPkg = JSON.parse(fs.readFileSync(cliPkgPath, "utf-8")) as {
      name: string;
      version: string;
    };
    const corePkg = JSON.parse(fs.readFileSync(corePkgPath, "utf-8")) as {
      name: string;
    };
    const tarball = `${cliPkg.name}-${cliPkg.version}.tgz`;

    const pnpmBody =
      process.platform === "win32"
        ? `@echo off\r\nif "%1"=="pack" if "%2"=="--pack-destination" (\r\n  type nul > "%3\\${tarball}"\r\n  echo ${tarball}\r\n  exit /b 0\r\n)\r\necho unexpected args: %* 1>&2\r\nexit /b 1\r\n`
        : `#!/bin/sh\nif [ "$1" = "pack" ] && [ "$2" = "--pack-destination" ]; then\n  : > "$3/${tarball}"\n  printf '${tarball}\\n'\n  exit 0\nfi\nprintf 'unexpected args: %s\\n' "$*" >&2\nexit 1\n`;
    const tarBody =
      process.platform === "win32"
        ? `@echo off\r\nif "%1"=="-tzf" if "%2"=="${tarball}" (\r\n  ${packedCliRequiredFiles.map((file) => `echo ${file}`).join("\r\n  ")}\r\n  exit /b 0\r\n)\r\nif not "%1"=="-xzf" exit /b 1\r\nif not "%2"=="${tarball}" exit /b 1\r\nif not "%3"=="-C" exit /b 1\r\nif not "%4"=="extract" exit /b 1\r\nif not "%5"=="package/package.json" exit /b 1\r\nmkdir "extract\\package" >nul 2>nul\r\n> "extract\\package\\package.json" echo {"dependencies":{"${corePkg.name}":"${cliPkg.version}"}}\r\nexit /b 0\r\n`
        : `#!/bin/sh\nif [ "$1" = "-tzf" ] && [ "$2" = "${tarball}" ]; then\n  printf '${shListLines(packedCliRequiredFiles)}'\n  exit 0\nfi\nif [ "$1" != "-xzf" ] || [ "$2" != "${tarball}" ] || [ "$3" != "-C" ] || [ "$4" != "extract" ] || [ "$5" != "package/package.json" ]; then\n  printf 'unexpected args: %s\\n' "$*" >&2\n  exit 1\nfi\nmkdir -p extract/package\nprintf '{"dependencies":{"${corePkg.name}":"${cliPkg.version}"}}' > extract/package/package.json\n`;

    withTempBinScripts(
      [
        { name: process.platform === "win32" ? "pnpm.cmd" : "pnpm", body: pnpmBody },
        { name: process.platform === "win32" ? "tar.cmd" : "tar", body: tarBody },
      ],
      (binDir) => {
        const out = execFileSync(process.execPath, [scriptPath, "verify-packed-cli"], {
          cwd: repoRoot,
          encoding: "utf-8",
          env: {
            ...process.env,
            PATH: `${binDir}${path.delimiter}${process.env.PATH ?? ""}`,
          },
        });
        expect(out).toContain("packed CLI pins");
      },
    );
  });

  it("accepts absolute tarball paths from pnpm pack output", () => {
    const cliPkg = JSON.parse(fs.readFileSync(cliPkgPath, "utf-8")) as {
      name: string;
      version: string;
    };
    const corePkg = JSON.parse(fs.readFileSync(corePkgPath, "utf-8")) as {
      name: string;
    };
    const tmpRoot = fs.mkdtempSync(
      path.join(os.tmpdir(), "trellis-release-preflight-abs-"),
    );
    const tarball = path.join(tmpRoot, `${cliPkg.name}-${cliPkg.version}.tgz`);

    const pnpmBody =
      process.platform === "win32"
        ? `@echo off\r\nif "%1"=="pack" if "%2"=="--pack-destination" (\r\n  type nul > "${tarball.replace(/\//g, "\\")}"\r\n  echo ${tarball}\r\n  exit /b 0\r\n)\r\necho unexpected args: %* 1>&2\r\nexit /b 1\r\n`
        : `#!/bin/sh\nif [ "$1" = "pack" ] && [ "$2" = "--pack-destination" ]; then\n  : > "${tarball}"\n  printf '${tarball}\\n'\n  exit 0\nfi\nprintf 'unexpected args: %s\\n' "$*" >&2\nexit 1\n`;
    const tarBody =
      process.platform === "win32"
        ? `@echo off\r\nif "%1"=="-tzf" if "%2"=="${path.basename(tarball)}" (\r\n  ${packedCliRequiredFiles.map((file) => `echo ${file}`).join("\r\n  ")}\r\n  exit /b 0\r\n)\r\nif not "%1"=="-xzf" exit /b 1\r\nif not "%2"=="${path.basename(tarball)}" exit /b 1\r\nif not "%3"=="-C" exit /b 1\r\nif not "%4"=="extract" exit /b 1\r\nif not "%5"=="package/package.json" exit /b 1\r\nmkdir "extract\\package" >nul 2>nul\r\n> "extract\\package\\package.json" echo {"dependencies":{"${corePkg.name}":"${cliPkg.version}"}}\r\nexit /b 0\r\n`
        : `#!/bin/sh\nif [ "$1" = "-tzf" ] && [ "$2" = "${path.basename(tarball)}" ]; then\n  printf '${shListLines(packedCliRequiredFiles)}'\n  exit 0\nfi\nif [ "$1" != "-xzf" ] || [ "$2" != "${path.basename(tarball)}" ] || [ "$3" != "-C" ] || [ "$4" != "extract" ] || [ "$5" != "package/package.json" ]; then\n  printf 'unexpected args: %s\\n' "$*" >&2\n  exit 1\nfi\nmkdir -p extract/package\nprintf '{"dependencies":{"${corePkg.name}":"${cliPkg.version}"}}' > extract/package/package.json\n`;

    withTempBinScripts(
      [
        { name: process.platform === "win32" ? "pnpm.cmd" : "pnpm", body: pnpmBody },
        { name: process.platform === "win32" ? "tar.cmd" : "tar", body: tarBody },
      ],
      (binDir) => {
        try {
          const out = execFileSync(process.execPath, [scriptPath, "verify-packed-cli"], {
            cwd: repoRoot,
            encoding: "utf-8",
            env: {
              ...process.env,
              PATH: `${binDir}${path.delimiter}${process.env.PATH ?? ""}`,
            },
          });
          expect(out).toContain("packed CLI pins");
        } finally {
          fs.rmSync(tmpRoot, { recursive: true, force: true });
        }
      },
    );
  });

  it.each([
    {
      label: "a Hermes runtime template",
      missingFile: "package/dist/templates/trellis/scripts/hermes/runner.py",
    },
    { label: "COPYRIGHT", missingFile: "package/COPYRIGHT" },
    {
      label: "the handoff command template",
      missingFile: "package/dist/templates/common/commands/handoff.md",
    },
    {
      label: "the Codex hook registration template",
      missingFile: "package/dist/templates/codex/hooks.json",
    },
    {
      label: "the subagent context hook template",
      missingFile: "package/dist/templates/shared-hooks/inject-subagent-context.py",
    },
  ])("fails when packed CLI is missing $label", ({ missingFile }) => {
    const cliPkg = JSON.parse(fs.readFileSync(cliPkgPath, "utf-8")) as {
      name: string;
      version: string;
    };
    const corePkg = JSON.parse(fs.readFileSync(corePkgPath, "utf-8")) as {
      name: string;
    };
    const tarball = `${cliPkg.name}-${cliPkg.version}.tgz`;
    const incompleteFiles = packedCliRequiredFiles.filter(
      (file) => file !== missingFile,
    );

    const pnpmBody =
      process.platform === "win32"
        ? `@echo off\r\nif "%1"=="pack" if "%2"=="--pack-destination" (\r\n  type nul > "%3\\${tarball}"\r\n  echo ${tarball}\r\n  exit /b 0\r\n)\r\necho unexpected args: %* 1>&2\r\nexit /b 1\r\n`
        : `#!/bin/sh\nif [ "$1" = "pack" ] && [ "$2" = "--pack-destination" ]; then\n  : > "$3/${tarball}"\n  printf '${tarball}\\n'\n  exit 0\nfi\nprintf 'unexpected args: %s\\n' "$*" >&2\nexit 1\n`;
    const tarBody =
      process.platform === "win32"
        ? `@echo off\r\nif "%1"=="-tzf" if "%2"=="${tarball}" (\r\n  ${incompleteFiles.map((file) => `echo ${file}`).join("\r\n  ")}\r\n  exit /b 0\r\n)\r\nif not "%1"=="-xzf" exit /b 1\r\nif not "%2"=="${tarball}" exit /b 1\r\nif not "%3"=="-C" exit /b 1\r\nif not "%4"=="extract" exit /b 1\r\nif not "%5"=="package/package.json" exit /b 1\r\nmkdir "extract\\package" >nul 2>nul\r\n> "extract\\package\\package.json" echo {"dependencies":{"${corePkg.name}":"${cliPkg.version}"}}\r\nexit /b 0\r\n`
        : `#!/bin/sh\nif [ "$1" = "-tzf" ] && [ "$2" = "${tarball}" ]; then\n  printf '${shListLines(incompleteFiles)}'\n  exit 0\nfi\nif [ "$1" != "-xzf" ] || [ "$2" != "${tarball}" ] || [ "$3" != "-C" ] || [ "$4" != "extract" ] || [ "$5" != "package/package.json" ]; then\n  printf 'unexpected args: %s\\n' "$*" >&2\n  exit 1\nfi\nmkdir -p extract/package\nprintf '{"dependencies":{"${corePkg.name}":"${cliPkg.version}"}}' > extract/package/package.json\n`;

    withTempBinScripts(
      [
        { name: process.platform === "win32" ? "pnpm.cmd" : "pnpm", body: pnpmBody },
        { name: process.platform === "win32" ? "tar.cmd" : "tar", body: tarBody },
      ],
      (binDir) => {
        expect(() =>
          execFileSync(process.execPath, [scriptPath, "verify-packed-cli"], {
            cwd: repoRoot,
            encoding: "utf-8",
            env: {
              ...process.env,
              PATH: `${binDir}${path.delimiter}${process.env.PATH ?? ""}`,
            },
            stdio: ["pipe", "pipe", "pipe"],
          }),
        ).toThrowError(new RegExp(path.basename(missingFile).replace(".", "\\.")));
      },
    );
  });
});

describe("release-preflight check-versions", () => {
  it("compiles Hermes Python templates with an isolated pycache prefix", () => {
    const pycachePrefixPath = path.join(
      os.tmpdir(),
      `trellis-release-preflight-pycache-${process.pid}-${Date.now()}.txt`,
    );
    const pythonBody =
      process.platform === "win32"
        ? `@echo off\r\nif "%1"=="-m" if "%2"=="py_compile" (\r\n  if "%PYTHONPYCACHEPREFIX%"=="" exit /b 2\r\n  echo %PYTHONPYCACHEPREFIX%>"${pycachePrefixPath}"\r\n  exit /b 0\r\n)\r\necho unexpected args: %* 1>&2\r\nexit /b 1\r\n`
        : `#!/bin/sh\nif [ "$1" = "-m" ] && [ "$2" = "py_compile" ]; then\n  if [ -z "$PYTHONPYCACHEPREFIX" ]; then\n    exit 2\n  fi\n  printf '%s' "$PYTHONPYCACHEPREFIX" > '${pycachePrefixPath}'\n  exit 0\nfi\nprintf 'unexpected args: %s\\n' "$*" >&2\nexit 1\n`;

    withTempBinScripts(
      [
        {
          name: process.platform === "win32" ? "python3.cmd" : "python3",
          body: pythonBody,
        },
      ],
      (binDir) => {
        try {
          const out = execFileSync(process.execPath, [scriptPath, "check-versions"], {
            cwd: repoRoot,
            encoding: "utf-8",
            env: {
              ...process.env,
              PATH: `${binDir}${path.delimiter}${process.env.PATH ?? ""}`,
            },
          });

          expect(out).toContain("Hermes Python templates compile");
          const pycachePrefix = fs.readFileSync(pycachePrefixPath, "utf-8");
          expect(pycachePrefix).toContain("research-trellis-pycompile-");
          expect(pycachePrefix).not.toContain("packages/cli/src/templates");
        } finally {
          fs.rmSync(pycachePrefixPath, { force: true });
        }
      },
    );
  });
});

describe("release-preflight npm-tag", () => {
  it("prints the prerelease channel for beta versions", () => {
    const out = execFileSync(process.execPath, [scriptPath, "npm-tag"], {
      cwd: repoRoot,
      encoding: "utf-8",
    });
    expect(out.trim()).toBe("beta");
  });
});

describe("release-preflight publish-plan", () => {
  it("plans prerelease versions on their prerelease channel", () => {
    const body =
      process.platform === "win32"
        ? `@echo off\r\nif "%1"=="view" (\r\n  echo npm ERR! code E404 1>&2\r\n  echo npm ERR! 404 Not Found 1>&2\r\n  exit /b 1\r\n)\r\necho unexpected args: %* 1>&2\r\nexit /b 1\r\n`
        : `#!/bin/sh\nif [ "$1" = "view" ]; then\n  printf 'npm ERR! code E404\nnpm ERR! 404 Not Found\n' >&2\n  exit 1\nfi\nprintf 'unexpected args: %s\\n' "$*" >&2\nexit 1\n`;

    withTempRegistryScript(body, (mockPath) => {
      const out = execFileSync(
        process.execPath,
        [scriptPath, "publish-plan", "--json"],
        {
          cwd: repoRoot,
          encoding: "utf-8",
          env: {
            ...process.env,
            PATH: `${path.dirname(mockPath)}${path.delimiter}${process.env.PATH ?? ""}`,
          },
        },
      );
      const plan = JSON.parse(out) as { tag: string };
      expect(plan.tag).toBe("beta");
    });
  });
});

describe("release-preflight verify-npm", () => {
  it("retries until package version and dist-tag become visible", () => {
    const cliPkg = JSON.parse(fs.readFileSync(cliPkgPath, "utf-8")) as {
      name: string;
      version: string;
    };
    const tag = "beta";
    const counterPath = path.join(
      os.tmpdir(),
      `trellis-release-preflight-npm-counter-${process.pid}-${Date.now()}.txt`,
    );

    const body =
      process.platform === "win32"
        ? `@echo off\r\nsetlocal EnableDelayedExpansion\r\nif "%1"=="view" (\r\n  set COUNT=0\r\n  if exist "${counterPath}" set /p COUNT=<"${counterPath}"\r\n  set /a COUNT=!COUNT!+1\r\n  > "${counterPath}" echo !COUNT!\r\n  if "%2"=="${cliPkg.name}@${cliPkg.version}" if "%3"=="version" (\r\n    if !COUNT! LSS 3 (\r\n      echo null\r\n      exit /b 0\r\n    )\r\n    echo "${cliPkg.version}"\r\n    exit /b 0\r\n  )\r\n  if "%2"=="${cliPkg.name}@${tag}" if "%3"=="version" (\r\n    if !COUNT! LSS 4 (\r\n      echo null\r\n      exit /b 0\r\n    )\r\n    echo "${cliPkg.version}"\r\n    exit /b 0\r\n  )\r\n)\r\necho unexpected args: %* 1>&2\r\nexit /b 1\r\n`
        : `#!/bin/sh\nif [ "$1" = "view" ]; then\n  count=0\n  if [ -f '${counterPath}' ]; then\n    count=$(cat '${counterPath}')\n  fi\n  count=$((count + 1))\n  printf '%s' "$count" > '${counterPath}'\n  if [ "$2" = "${cliPkg.name}@${cliPkg.version}" ] && [ "$3" = "version" ]; then\n    if [ "$count" -lt 3 ]; then\n      printf 'null'\n      exit 0\n    fi\n    printf '"${cliPkg.version}"'\n    exit 0\n  fi\n  if [ "$2" = "${cliPkg.name}@${tag}" ] && [ "$3" = "version" ]; then\n    if [ "$count" -lt 4 ]; then\n      printf 'null'\n      exit 0\n    fi\n    printf '"${cliPkg.version}"'\n    exit 0\n  fi\nfi\nprintf 'unexpected args: %s\\n' "$*" >&2\nexit 1\n`;

    withTempRegistryScript(body, (mockPath) => {
      try {
        const out = execFileSync(
          process.execPath,
          [scriptPath, "verify-npm", "--package", "cli"],
          {
            cwd: repoRoot,
            encoding: "utf-8",
            env: {
              ...process.env,
              PATH: `${path.dirname(mockPath)}${path.delimiter}${process.env.PATH ?? ""}`,
            },
          },
        );
        expect(out).toContain(`${cliPkg.name}@${cliPkg.version} visible on npm tag`);
      } finally {
        fs.rmSync(counterPath, { force: true });
      }
    });
  }, 30000);
});

describe("release-preflight verify-published-cli-manifest", () => {
  it("passes when published CLI metadata pins core to exact version", () => {
    const cliPkg = JSON.parse(fs.readFileSync(cliPkgPath, "utf-8")) as {
      name: string;
      version: string;
    };
    const corePkg = JSON.parse(fs.readFileSync(corePkgPath, "utf-8")) as {
      name: string;
    };

    const body =
      process.platform === "win32"
        ? `@echo off\r\nif "%1"=="view" if "%2"=="${cliPkg.name}@${cliPkg.version}" if "%3"=="dependencies" (\r\n  echo {"${corePkg.name}":"${cliPkg.version}"}\r\n  exit /b 0\r\n)\r\necho unexpected args: %* 1>&2\r\nexit /b 1\r\n`
        : `#!/bin/sh\nif [ "$1" = "view" ] && [ "$2" = "${cliPkg.name}@${cliPkg.version}" ] && [ "$3" = "dependencies" ]; then\n  printf '{"${corePkg.name}":"${cliPkg.version}"}'\n  exit 0\nfi\nprintf 'unexpected args: %s\\n' "$*" >&2\nexit 1\n`;

    withTempRegistryScript(body, (mockPath) => {
      const out = execFileSync(
        process.execPath,
        [scriptPath, "verify-published-cli-manifest"],
        {
          cwd: repoRoot,
          encoding: "utf-8",
          env: {
            ...process.env,
            PATH: `${path.dirname(mockPath)}${path.delimiter}${process.env.PATH ?? ""}`,
          },
        },
      );
      expect(out).toContain("published CLI metadata pins");
    });
  });

  it("retries until published CLI metadata becomes visible", () => {
    const cliPkg = JSON.parse(fs.readFileSync(cliPkgPath, "utf-8")) as {
      name: string;
      version: string;
    };
    const corePkg = JSON.parse(fs.readFileSync(corePkgPath, "utf-8")) as {
      name: string;
    };
    const counterPath = path.join(os.tmpdir(), `trellis-release-preflight-counter-${process.pid}-${Date.now()}.txt`);

    const body =
      process.platform === "win32"
        ? `@echo off\r\nsetlocal EnableDelayedExpansion\r\nif "%1"=="view" if "%2"=="${cliPkg.name}@${cliPkg.version}" if "%3"=="dependencies" (\r\n  set COUNT=0\r\n  if exist "${counterPath}" set /p COUNT=<"${counterPath}"\r\n  set /a COUNT=!COUNT!+1\r\n  > "${counterPath}" echo !COUNT!\r\n  if !COUNT! LSS 3 (\r\n    echo {}\r\n    exit /b 0\r\n  )\r\n  echo {"${corePkg.name}":"${cliPkg.version}"}\r\n  exit /b 0\r\n)\r\necho unexpected args: %* 1>&2\r\nexit /b 1\r\n`
        : `#!/bin/sh\nif [ "$1" = "view" ] && [ "$2" = "${cliPkg.name}@${cliPkg.version}" ] && [ "$3" = "dependencies" ]; then\n  count=0\n  if [ -f '${counterPath}' ]; then\n    count=$(cat '${counterPath}')\n  fi\n  count=$((count + 1))\n  printf '%s' "$count" > '${counterPath}'\n  if [ "$count" -lt 3 ]; then\n    printf '{}'\n    exit 0\n  fi\n  printf '{"${corePkg.name}":"${cliPkg.version}"}'\n  exit 0\nfi\nprintf 'unexpected args: %s\\n' "$*" >&2\nexit 1\n`;

    withTempRegistryScript(body, (mockPath) => {
      try {
        const out = execFileSync(
          process.execPath,
          [scriptPath, "verify-published-cli-manifest"],
          {
            cwd: repoRoot,
            encoding: "utf-8",
            env: {
              ...process.env,
              PATH: `${path.dirname(mockPath)}${path.delimiter}${process.env.PATH ?? ""}`,
            },
          },
        );
        expect(out).toContain("published CLI metadata pins");
      } finally {
        fs.rmSync(counterPath, { force: true });
      }
    });
  }, 30000);

  it("fails when published CLI metadata still contains workspace dependency", () => {
    const cliPkg = JSON.parse(fs.readFileSync(cliPkgPath, "utf-8")) as {
      name: string;
      version: string;
    };
    const corePkg = JSON.parse(fs.readFileSync(corePkgPath, "utf-8")) as {
      name: string;
    };

    const body =
      process.platform === "win32"
        ? `@echo off\r\nif "%1"=="view" if "%2"=="${cliPkg.name}@${cliPkg.version}" if "%3"=="dependencies" (\r\n  echo {"${corePkg.name}":"workspace:*"}\r\n  exit /b 0\r\n)\r\necho unexpected args: %* 1>&2\r\nexit /b 1\r\n`
        : `#!/bin/sh\nif [ "$1" = "view" ] && [ "$2" = "${cliPkg.name}@${cliPkg.version}" ] && [ "$3" = "dependencies" ]; then\n  printf '{"${corePkg.name}":"workspace:*"}'\n  exit 0\nfi\nprintf 'unexpected args: %s\\n' "$*" >&2\nexit 1\n`;

    withTempRegistryScript(body, (mockPath) => {
      expect(() =>
        execFileSync(
          process.execPath,
          [scriptPath, "verify-published-cli-manifest"],
          {
            cwd: repoRoot,
            encoding: "utf-8",
            env: {
              ...process.env,
              PATH: `${path.dirname(mockPath)}${path.delimiter}${process.env.PATH ?? ""}`,
            },
            stdio: ["pipe", "pipe", "pipe"],
          },
        ),
      ).toThrowError(/published CLI metadata.*workspace:\*/s);
    });
  });
});

describe("check-docs-changelog", () => {
  it("skips when docs-site is absent from the checkout", () => {
    const tmpRoot = fs.mkdtempSync(
      path.join(os.tmpdir(), "trellis-check-docs-changelog-"),
    );
    const cliDir = path.join(tmpRoot, "packages", "cli");
    const scriptsDir = path.join(cliDir, "scripts");
    const checkScriptPath = path.join(scriptsDir, "check-docs-changelog.js");

    fs.mkdirSync(scriptsDir, { recursive: true });
    fs.writeFileSync(
      path.join(cliDir, "package.json"),
      JSON.stringify({ version: "0.6.0-beta.23" }, null, 2),
      "utf-8",
    );
    fs.copyFileSync(
      path.join(repoRoot, "packages/cli/scripts/check-docs-changelog.js"),
      checkScriptPath,
    );
    fs.copyFileSync(
      path.join(repoRoot, "packages/cli/scripts/bump-versions.js"),
      path.join(scriptsDir, "bump-versions.js"),
    );

    try {
      const result = spawnSync(
        process.execPath,
        [checkScriptPath, "--type", "beta"],
        {
          cwd: tmpRoot,
          encoding: "utf-8",
        },
      );

      expect(result.status).toBe(0);
      expect(result.stderr).toContain("docs-site/");
      expect(result.stderr).toContain("skipping changelog guard");
    } finally {
      fs.rmSync(tmpRoot, { recursive: true, force: true });
    }
  });
});
