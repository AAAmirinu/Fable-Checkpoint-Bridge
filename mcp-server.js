#!/usr/bin/env node
"use strict";

const { spawn } = require("child_process");
const fs = require("fs/promises");
const path = require("path");
const { version: PACKAGE_VERSION } = require("./package.json");

const DEFAULT_CWD =
  process.env.FRONTIER_AUDITOR_DEFAULT_CWD ||
  process.env.FABLE_AUDITOR_DEFAULT_CWD ||
  process.cwd();
const DEFAULT_SCRIPT =
  process.env.FRONTIER_AUDITOR_SCRIPT ||
  process.env.FABLE_AUDITOR_SCRIPT ||
  path.join(__dirname, "frontier_audit.ps1");
const DEFAULT_PYTHON =
  process.env.FRONTIER_AUDITOR_PYTHON ||
  process.env.FABLE_AUDITOR_PYTHON ||
  "";
const DEFAULT_PYTHON_SCRIPT =
  process.env.FRONTIER_AUDITOR_PYTHON_SCRIPT ||
  process.env.FABLE_AUDITOR_PYTHON_SCRIPT ||
  (DEFAULT_SCRIPT.toLowerCase().endsWith(".py")
    ? DEFAULT_SCRIPT
    : path.join(path.dirname(DEFAULT_SCRIPT), "frontier_audit.py"));
const MAX_OUTPUT_BYTES = 128 * 1024;

let buffer = "";

process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => {
  buffer += chunk;
  while (true) {
    const newline = buffer.indexOf("\n");
    if (newline === -1) {
      break;
    }
    const line = buffer.slice(0, newline).trim();
    buffer = buffer.slice(newline + 1);
    if (line) {
      handleLine(line);
    }
  }
});

process.stdin.on("end", () => {
  const line = buffer.trim();
  buffer = "";
  if (line) {
    handleLine(line);
  }
});

function handleLine(line) {
  let message;
  try {
    message = JSON.parse(line);
  } catch {
    return;
  }
  if (!message || typeof message !== "object" || message.id === undefined) {
    return;
  }
  route(message).then(
    (result) => send({ jsonrpc: "2.0", id: message.id, result }),
    (error) =>
      send({
        jsonrpc: "2.0",
        id: message.id,
        error: {
          code: -32000,
          message: error && error.message ? error.message : String(error),
        },
      }),
  );
}

async function route(message) {
  switch (message.method) {
    case "initialize":
      return {
        protocolVersion: "2024-11-05",
        capabilities: { tools: {} },
        serverInfo: { name: "fable-auditor", version: PACKAGE_VERSION },
      };
    case "tools/list":
      return { tools: toolDefinitions() };
    case "tools/call":
      return callTool(message.params || {});
    default:
      throw new Error(`Unsupported method: ${message.method}`);
  }
}

function toolDefinitions() {
  const runInputSchema = {
    type: "object",
    required: ["goal"],
    properties: {
      goal: { type: "string", description: "What Codex wants audited." },
      preset: {
        type: "string",
        enum: ["minimal", "checkpoint", "diff", "final"],
        default: "minimal",
        description: "Context compression preset.",
      },
      model: {
        type: "string",
        description: "Claude Code model alias or full model name. Overrides the configured auditor profile.",
      },
      auditorProfile: {
        type: "string",
        description: "Profile from auditor-config.json, normally opus5 or fable.",
      },
      configFile: {
        type: "string",
        description: "Optional auditor config path. Project-local config is discovered automatically.",
      },
      mode: {
        type: "string",
        enum: ["preflight", "mock", "call"],
        default: "preflight",
        description: "preflight spends no tokens; mock parses locally; call sends the packet to Claude Code.",
      },
      notes: { type: "string", description: "Extra compact context for the auditor." },
      conversationHistory: {
        type: "array",
        maxItems: 50,
        items: {
          type: "object",
          required: ["role", "content"],
          properties: {
            role: { type: "string", enum: ["user", "assistant"] },
            content: { type: "string", maxLength: 100000 },
            summary: { type: "string", maxLength: 10000, description: "Preferred compact form for assistant turns." },
            timestamp: { type: "string" },
          },
        },
        description: "Recent Codex conversation. User prompts are retained; assistant turns are summarized/capped.",
      },
      conversationFile: {
        type: "string",
        description: "Existing JSON conversation file, resolved from cwd when relative.",
      },
      tag: { type: "string", description: "Optional artifact directory tag." },
      auditKind: {
        type: "string",
        enum: ["review", "checkpoint"],
        default: "review",
        description: "checkpoint returns a Codex autonomy decision in addition to review findings.",
      },
      goalId: {
        type: "string",
        description: "Stable id used for per-goal live-call caps and duplicate packet detection.",
      },
      decisionQuestion: {
        type: "string",
        description: "Single decision question for checkpoint audits.",
      },
      decisionOptions: {
        type: "array",
        items: { type: "string" },
        description: "2-4 options for checkpoint audits.",
      },
      preferredOption: {
        type: "string",
        description: "Codex's preferred checkpoint option.",
      },
      checkpointState: {
        type: "string",
        description: "Compact current state/progress note for checkpoint audits.",
      },
      evidenceAnchors: {
        type: "array",
        items: { type: "string" },
        description: "Ground-truth anchors such as failing error text, exit codes, or diff stats.",
      },
      auditDepth: {
        type: "string",
        enum: ["quick", "standard", "deep", "max"],
        default: "standard",
        description: "Cost/quality depth profile independent of the context preset.",
      },
      contextProfile: {
        type: "string",
        enum: ["full", "no-file", "summary-only"],
        default: "full",
        description: "Context inclusion profile. summary-only/no-file help policy-sensitive max-depth audits.",
      },
      approvalMode: {
        type: "string",
        enum: ["single", "project"],
        default: "single",
        description: "single uses per-run approval; project requires persisted project policy.",
      },
      cwd: {
        type: "string",
        description:
          "Workspace directory to audit. Defaults to the MCP server process cwd.",
      },
      outputProfile: {
        type: "string",
        enum: ["compact", "standard"],
        description: "Output-length profile. Fable defaults to compact.",
      },
      effort: {
        type: "string",
        enum: ["low", "medium", "high", "xhigh", "max"],
        description: "Claude reasoning effort. Defaults by audit depth.",
      },
      maxTurns: {
        type: "integer",
        minimum: 1,
        description: "Maximum Claude agentic turns. Defaults by audit depth.",
      },
      maxBudgetUsd: { type: "string", description: "Claude Code max budget, e.g. 0.08." },
      reservedOutputTokens: {
        type: "integer",
        minimum: 1,
        description: "Output-token reserve used for Fable budget fit checks.",
      },
      allowBudgetRisk: {
        type: "boolean",
        default: false,
        description: "Allow live calls even when budget is below the reserved-output minimum.",
      },
      maxLiveCallsPerGoal: {
        type: "integer",
        minimum: 0,
        default: 3,
        description: "Per-goal live call cap. 0 disables the cap.",
      },
      maxLiveCostPerGoalUsd: {
        type: "string",
        default: "6.00",
        description: "Per-goal cumulative live cost cap. 0 disables the cap.",
      },
      allowRepeatPacket: {
        type: "boolean",
        default: false,
        description: "Allow resending the same packet_sha256 for the same goalId.",
      },
      requireProjectApproval: {
        type: "boolean",
        default: false,
        description: "Require project-policy.json before live calls.",
      },
      approveProjectLiveSend: {
        type: "boolean",
        default: false,
        description: "Persist project-level approval before running.",
      },
      includeFile: {
        type: "array",
        items: { type: "string" },
        description: "Files to include explicitly. Requires allowFileContentSend for live calls.",
      },
      allowGitMetadataSend: {
        type: "boolean",
        default: true,
        description:
          "Allow Claude/Fable calls to include git status/diff metadata. Defaults true by project policy.",
      },
      allowFileContentSend: {
        type: "boolean",
        default: true,
        description:
          "Allow Claude/Fable calls to include explicitly requested file content. Defaults true by project policy.",
      },
      allowCwdSend: {
        type: "boolean",
        default: true,
        description:
          "Allow Claude/Fable calls to include the workspace path. Defaults true by project policy.",
      },
      timeoutMs: {
        type: "integer",
        minimum: 1000,
        maximum: 1800000,
        default: 180000,
      },
    },
  };
  const historyInputSchema = {
    type: "object",
    properties: {
      cwd: { type: "string", description: "Project cwd whose audit history should be summarized." },
      timeoutMs: { type: "integer", minimum: 1000, maximum: 1800000, default: 60000 },
    },
  };
  const projectInputSchema = {
    type: "object",
    properties: {
      cwd: { type: "string", description: "Project cwd to approve." },
      timeoutMs: { type: "integer", minimum: 1000, maximum: 1800000, default: 60000 },
    },
  };
  const latestInputSchema = {
    type: "object",
    properties: {
      cwd: { type: "string", description: "Project cwd to inspect." },
      timeoutMs: { type: "integer", minimum: 1000, maximum: 1800000, default: 60000 },
    },
  };
  const missionBaseProperties = {
    cwd: { type: "string", description: "Project cwd containing the mission." },
    mission: { type: "string", description: "Mission id. Omit to use active.txt." },
    timeoutMs: { type: "integer", minimum: 1000, maximum: 3700000, default: 60000 },
  };
  const missionRequestInputSchema = {
    type: "object",
    required: ["progress", "agentSelfAssessment"],
    properties: {
      ...missionBaseProperties,
      kind: { type: "string", enum: ["plan", "checkpoint", "decision", "drift_check", "closeout"], default: "checkpoint" },
      progress: { type: "string", maxLength: 1500 },
      blocking: { type: "boolean", default: false },
      waitSeconds: { type: "integer", minimum: 0, maximum: 3600, default: 0 },
      evidenceAnchors: { type: "array", items: { type: "string" }, maxItems: 20 },
      filesTouched: { type: "array", items: { type: "string" }, maxItems: 100 },
      decisionQuestion: { type: "string" },
      options: { type: "array", items: { type: "string" }, maxItems: 4 },
      preferredOption: { type: "string" },
      agentSelfAssessment: { type: "string", maxLength: 800 },
      agentName: { type: "string", default: "codex" },
      agentModel: { type: "string" },
      budgetHint: { type: "string", enum: ["quick", "standard", "deep"], default: "standard" },
    },
  };
  const missionStatusInputSchema = { type: "object", properties: { ...missionBaseProperties, all: { type: "boolean", default: false } } };
  const missionReadInputSchema = { type: "object", properties: { ...missionBaseProperties, directive: { type: "boolean", default: false } } };
  const missionCheckInputSchema = { type: "object", properties: missionBaseProperties };
  return [
    {
      name: "frontier_audit_run",
      description:
        "Build a configured frontier-model audit packet, optionally call Claude Code, and write packet/report artifacts.",
      inputSchema: runInputSchema,
    },
    {
      name: "frontier_audit_summarize_history",
      description: "Summarize .ai/audits/index.jsonl as Markdown.",
      inputSchema: historyInputSchema,
    },
    {
      name: "frontier_audit_approve_project",
      description: "Persist project-level approval for Claude/Fable live audit sending.",
      inputSchema: projectInputSchema,
    },
    {
      name: "frontier_audit_latest_report",
      description: "Return the latest frontier auditor report summary for a project or global index.",
      inputSchema: latestInputSchema,
    },
    {
      name: "fable_audit_run",
      description: "Legacy alias for frontier_audit_run.",
      inputSchema: runInputSchema,
    },
    {
      name: "fable_audit_summarize_history",
      description: "Legacy alias for frontier_audit_summarize_history.",
      inputSchema: historyInputSchema,
    },
    {
      name: "fable_audit_approve_project",
      description: "Legacy alias for frontier_audit_approve_project.",
      inputSchema: projectInputSchema,
    },
    {
      name: "fable_audit_latest_report",
      description: "Legacy alias for frontier_audit_latest_report.",
      inputSchema: latestInputSchema,
    },
    {
      name: "frontier_audit_mission_request",
      description: "Write a model-free request to a mission supervisor inbox.",
      inputSchema: missionRequestInputSchema,
    },
    {
      name: "frontier_audit_mission_status",
      description: "Read mission state and watcher liveness without calling a model.",
      inputSchema: missionStatusInputSchema,
    },
    {
      name: "frontier_audit_mission_read",
      description: "Read the latest validated mission directive without calling a model.",
      inputSchema: missionReadInputSchema,
    },
    {
      name: "frontier_audit_mission_should_check",
      description: "Evaluate local checkpoint triggers without calling a model.",
      inputSchema: missionCheckInputSchema,
    },
  ];
}

async function callTool(params) {
  const name = params.name;
  const args = params.arguments || {};
  const cwd = resolveCwd(args.cwd);
  if (name === "frontier_audit_mission_request") {
    const command = ["mission", "request", "--kind", args.kind || "checkpoint", "--progress", String(args.progress || ""), "--agent-self-assessment", String(args.agentSelfAssessment || ""), "--budget-hint", args.budgetHint || "standard"];
    if (args.mission) command.push("--mission", String(args.mission));
    if (args.blocking) command.push("--blocking");
    if (args.waitSeconds) command.push("--wait", String(args.waitSeconds));
    for (const value of args.evidenceAnchors || []) command.push("--evidence-anchor", String(value));
    for (const value of args.filesTouched || []) command.push("--file-touched", String(value));
    if (args.decisionQuestion) command.push("--decision-question", String(args.decisionQuestion));
    for (const value of args.options || []) command.push("--option", String(value));
    if (args.preferredOption) command.push("--preferred-option", String(args.preferredOption));
    if (args.agentName) command.push("--agent-name", String(args.agentName));
    if (args.agentModel) command.push("--agent-model", String(args.agentModel));
    const waitTimeoutMs = Number(args.waitSeconds || 0) * 1000 + 5000;
    return runAudit(command, Math.max(args.timeoutMs || 60000, waitTimeoutMs), cwd);
  }
  if (name === "frontier_audit_mission_status") {
    const command = ["mission", "status"];
    if (args.mission) command.push("--mission", String(args.mission));
    if (args.all) command.push("--all");
    return runAudit(command, args.timeoutMs || 60000, cwd);
  }
  if (name === "frontier_audit_mission_read") {
    const command = ["mission", "read"];
    if (args.mission) command.push("--mission", String(args.mission));
    if (args.directive) command.push("--directive");
    return runAudit(command, args.timeoutMs || 60000, cwd);
  }
  if (name === "frontier_audit_mission_should_check") {
    const command = ["mission", "should-check"];
    if (args.mission) command.push("--mission", String(args.mission));
    return runAudit(command, args.timeoutMs || 60000, cwd);
  }
  if (name === "frontier_audit_approve_project" || name === "fable_audit_approve_project") {
    return runAudit(["--approve-project-live-send", "--emit-json-summary"], args.timeoutMs || 60000, cwd);
  }
  if (name === "frontier_audit_latest_report" || name === "fable_audit_latest_report") {
    return runAudit(["--latest-report", "--emit-json-summary"], args.timeoutMs || 60000, cwd);
  }
  if (name === "frontier_audit_summarize_history" || name === "fable_audit_summarize_history") {
    return runAudit(["--summarize-history", "--emit-json-summary"], args.timeoutMs || 60000, cwd);
  }
  if (name === "frontier_audit_run" || name === "fable_audit_run") {
    let tempDir = null;
    try {
      if (Array.isArray(args.conversationHistory)) {
        const serializedConversation = JSON.stringify({ turns: args.conversationHistory });
        if (Buffer.byteLength(serializedConversation, "utf8") > 512 * 1024) {
          throw new Error("conversationHistory exceeds the 512 KiB MCP limit");
        }
        const tempRoot = path.join(cwd, ".ai", "frontier-auditor", ".tmp");
        await fs.mkdir(tempRoot, { recursive: true });
        tempDir = await fs.mkdtemp(path.join(tempRoot, "request-"));
        const conversationPath = path.join(tempDir, "conversation.json");
        await fs.writeFile(conversationPath, serializedConversation, { encoding: "utf8", mode: 0o600 });
        args.conversationFile = conversationPath;
      }
      return await runAudit([...buildRunArgs(args), "--emit-json-summary"], args.timeoutMs || 180000, cwd);
    } finally {
      if (tempDir) {
        await fs.rm(tempDir, { recursive: true, force: true }).catch(() => {});
      }
    }
  }
  throw new Error(`Unknown tool: ${name}`);
}

function buildRunArgs(input) {
  const args = [
    "--preset",
    input.preset || "minimal",
    "--goal",
    String(input.goal || ""),
    "--live-execution",
    "manual",
  ];
  if (input.configFile) {
    args.push("--config", String(input.configFile));
  }
  if (input.auditorProfile) {
    args.push("--auditor-profile", String(input.auditorProfile));
  }
  if (input.model) {
    args.push("--model", String(input.model));
  }
  if (input.conversationFile) {
    args.push("--conversation-file", String(input.conversationFile));
  }
  if (input.notes) {
    args.push("--notes", String(input.notes));
  }
  if (input.tag) {
    args.push("--tag", String(input.tag));
  }
  if (input.auditKind) {
    args.push("--audit-kind", String(input.auditKind));
  }
  if (input.goalId) {
    args.push("--goal-id", String(input.goalId));
  }
  if (input.decisionQuestion) {
    args.push("--decision-question", String(input.decisionQuestion));
  }
  for (const option of input.decisionOptions || []) {
    args.push("--decision-option", String(option));
  }
  if (input.preferredOption) {
    args.push("--preferred-option", String(input.preferredOption));
  }
  if (input.checkpointState) {
    args.push("--checkpoint-state", String(input.checkpointState));
  }
  for (const anchor of input.evidenceAnchors || []) {
    args.push("--evidence-anchor", String(anchor));
  }
  if (input.auditDepth) {
    args.push("--audit-depth", String(input.auditDepth));
  }
  if (input.contextProfile) {
    args.push("--context-profile", String(input.contextProfile));
  }
  if (input.approvalMode) {
    args.push("--approval-mode", String(input.approvalMode));
  }
  if (input.outputProfile) {
    args.push("--output-profile", String(input.outputProfile));
  }
  if (input.effort) {
    args.push("--effort", String(input.effort));
  }
  if (input.maxTurns !== undefined) {
    args.push("--max-turns", String(input.maxTurns));
  }
  if (input.maxBudgetUsd) {
    args.push("--max-budget-usd", String(input.maxBudgetUsd));
  }
  if (input.reservedOutputTokens) {
    args.push("--reserved-output-tokens", String(input.reservedOutputTokens));
  }
  if (input.allowBudgetRisk) {
    args.push("--allow-budget-risk");
  }
  if (input.maxLiveCallsPerGoal !== undefined) {
    args.push("--max-live-calls-per-goal", String(input.maxLiveCallsPerGoal));
  }
  if (input.maxLiveCostPerGoalUsd !== undefined) {
    args.push("--max-live-cost-per-goal-usd", String(input.maxLiveCostPerGoalUsd));
  }
  if (input.allowRepeatPacket) {
    args.push("--allow-repeat-packet");
  }
  for (const filePath of input.includeFile || []) {
    args.push("--include-file", String(filePath));
  }
  if (input.allowGitMetadataSend !== false) {
    args.push("--allow-git-metadata-send");
  }
  if (input.allowFileContentSend !== false) {
    args.push("--allow-file-content-send");
  }
  if (input.allowCwdSend !== false) {
    args.push("--allow-cwd-send");
  }
  if (input.requireProjectApproval || input.approvalMode === "project") {
    args.push("--require-project-approval");
  }
  if (input.approveProjectLiveSend) {
    args.push("--approve-project-live-send");
  }

  const mode = input.mode || "preflight";
  if (mode === "preflight") {
    args.push("--preflight");
  } else if (mode === "mock") {
    args.push("--mock");
  } else if (mode === "call") {
    args.push("--call", "--allow-external-send");
  } else {
    throw new Error(`Unsupported mode: ${mode}`);
  }
  return args;
}

function resolveCwd(rawCwd) {
  if (!rawCwd) {
    return DEFAULT_CWD;
  }
  return path.resolve(String(rawCwd));
}

function runAudit(args, timeoutMs, cwd) {
  return new Promise((resolve, reject) => {
    let command;
    let commandArgs;
    if (
      DEFAULT_PYTHON &&
      process.env.FRONTIER_AUDITOR_FORCE_POWERSHELL !== "1" &&
      process.env.FABLE_AUDITOR_FORCE_POWERSHELL !== "1"
    ) {
      command = DEFAULT_PYTHON;
      commandArgs = [DEFAULT_PYTHON_SCRIPT, ...args];
    } else {
      // PowerShell remains the portable fallback when no Python path is configured.
      command =
        process.env.FRONTIER_AUDITOR_POWERSHELL ||
        process.env.FABLE_AUDITOR_POWERSHELL ||
        (process.platform === "win32" ? "powershell.exe" : "pwsh");
      commandArgs = ["-NoProfile"];
      if (process.platform === "win32") {
        commandArgs.push("-ExecutionPolicy", "Bypass");
      }
      commandArgs.push("-File", DEFAULT_SCRIPT, ...args);
    }
    const child = spawn(command, commandArgs, {
      cwd,
      windowsHide: true,
      env: {
        ...process.env,
        PYTHONIOENCODING: "utf-8",
        PYTHONUTF8: "1",
      },
    });
    let stdout = "";
    let stderr = "";
    const timer = setTimeout(() => {
      child.kill();
      reject(new Error(`frontier_audit timed out after ${timeoutMs}ms`));
    }, timeoutMs);

    child.stdout.on("data", (chunk) => {
      stdout = capOutput(stdout + chunk.toString("utf8"));
    });
    child.stderr.on("data", (chunk) => {
      stderr = capOutput(stderr + chunk.toString("utf8"));
    });
    child.on("error", (error) => {
      clearTimeout(timer);
      reject(error);
    });
    child.on("close", (code) => {
      clearTimeout(timer);
      const summary = parseJsonSummary(stdout);
      const text = [
        `exit_code: ${code}`,
        "",
        "stdout:",
        stdout || "(empty)",
        "",
        "stderr:",
        stderr || "(empty)",
      ].join("\n");
      const nonFatalReasons = new Set([
        "needs_project_approval",
        "external_send_not_allowed",
        "fable_paid_opt_in_required",
        "budget_reserve_insufficient",
        "budget_below_recommended",
        "duplicate_packet",
        "call_cap_exceeded",
        "external_review_blocked",
        "manual_handoff_required",
      ]);
      const isNonFatalStop = summary && nonFatalReasons.has(summary.terminal_reason);
      resolve({
        content: [{ type: "text", text }],
        structuredContent: summary || {},
        isError: code !== 0 && !isNonFatalStop,
      });
    });
  });
}

function parseJsonSummary(stdout) {
  const lines = stdout.split(/\r?\n/).reverse();
  for (const line of lines) {
    if (!line.startsWith("JSON_SUMMARY: ")) {
      continue;
    }
    try {
      return JSON.parse(line.slice("JSON_SUMMARY: ".length));
    } catch {
      return null;
    }
  }
  try {
    const value = JSON.parse(stdout.trim());
    return value && typeof value === "object" ? value : null;
  } catch {
    return null;
  }
}

function capOutput(text) {
  if (Buffer.byteLength(text, "utf8") <= MAX_OUTPUT_BYTES) {
    return text;
  }
  const suffix = text.slice(-MAX_OUTPUT_BYTES / 2);
  return `[truncated to last ${MAX_OUTPUT_BYTES / 2} chars]\n${suffix}`;
}

function send(message) {
  process.stdout.write(`${JSON.stringify(message)}\n`);
}
