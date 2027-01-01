import { execFile } from "child_process";
import * as fs from "fs";
import * as path from "path";
import * as vscode from "vscode";
import {
  LanguageClient,
  LanguageClientOptions,
  ServerOptions,
  TransportKind,
} from "vscode-languageclient/node";

let client: LanguageClient | undefined;
let outputChannel: vscode.OutputChannel | undefined;
let statusBarItem: vscode.StatusBarItem | undefined;

interface LaunchSpec {
  command: string;
  args: string[];
  cwd?: string;
  /** The person chose this command or interpreter in `djust.lsp.*`. */
  configured?: boolean;
}

/** Whether the interpreter can import djust. It looks the package up, without importing it. */
function hasDjust(spec: LaunchSpec): Promise<boolean> {
  const probe = "import importlib.util, sys; sys.exit(importlib.util.find_spec('djust') is None)";
  return new Promise((resolve) => {
    execFile(spec.command, ["-c", probe], { cwd: spec.cwd, timeout: 10000 }, (error) =>
      resolve(error === null)
    );
  });
}

/**
 * Resolve the Python interpreter or explicit launch command for `djust lsp`.
 *
 * Resolution order:
 * 1. `djust.lsp.command` (explicit override, e.g. `["uv", "run", "djust", "lsp", "--stdio"]`)
 * 2. `djust.lsp.pythonPath`
 * 3. Workspace virtualenv (`.venv`, `venv`, `env`)
 * 4. VS Code / Cursor `python.defaultInterpreterPath`
 * 5. System `python3` / `python`
 */
function resolveLaunchSpec(workspaceFolder?: vscode.WorkspaceFolder): LaunchSpec {
  const cfg = vscode.workspace.getConfiguration("djust.lsp");
  const cwd = workspaceFolder?.uri.fsPath;

  const explicitCmd = cfg.get<string[]>("command", []);
  if (Array.isArray(explicitCmd) && explicitCmd.length > 0) {
    return {
      command: explicitCmd[0],
      args: explicitCmd.slice(1),
      cwd,
      configured: true,
    };
  }

  const configuredPython = (cfg.get<string>("pythonPath", "") || "").trim();
  if (configuredPython) {
    return {
      command: configuredPython,
      args: ["-m", "djust", "lsp", "--stdio"],
      cwd,
      configured: true,
    };
  }

  if (cwd) {
    const isWin = process.platform === "win32";
    const candidates = isWin
      ? [
          path.join(cwd, ".venv", "Scripts", "python.exe"),
          path.join(cwd, "venv", "Scripts", "python.exe"),
          path.join(cwd, "env", "Scripts", "python.exe"),
        ]
      : [
          path.join(cwd, ".venv", "bin", "python"),
          path.join(cwd, "venv", "bin", "python"),
          path.join(cwd, "env", "bin", "python"),
        ];
    for (const candidate of candidates) {
      if (fs.existsSync(candidate)) {
        return {
          command: candidate,
          args: ["-m", "djust", "lsp", "--stdio"],
          cwd,
        };
      }
    }
  }

  const pyCfg = vscode.workspace.getConfiguration("python");
  const defaultPy = (pyCfg.get<string>("defaultInterpreterPath", "") || "").trim();
  if (defaultPy && defaultPy !== "python") {
    return {
      command: defaultPy,
      args: ["-m", "djust", "lsp", "--stdio"],
      cwd,
    };
  }

  const fallback = process.platform === "win32" ? "python" : "python3";
  return {
    command: fallback,
    args: ["-m", "djust", "lsp", "--stdio"],
    cwd,
  };
}

function setStatus(text: string, tooltip: string): void {
  if (!statusBarItem) {
    return;
  }
  statusBarItem.text = text;
  statusBarItem.tooltip = tooltip;
  statusBarItem.show();
}

async function startClient(context: vscode.ExtensionContext): Promise<void> {
  const cfg = vscode.workspace.getConfiguration("djust.lsp");
  if (!cfg.get<boolean>("enabled", true)) {
    setStatus("$(circle-slash) djust", "djust Language Server disabled in settings");
    return;
  }

  const workspaceFolder = vscode.workspace.workspaceFolders?.[0];
  const spec = resolveLaunchSpec(workspaceFolder);

  // Most Django projects do not use djust: stay quiet there. Someone who set
  // the command or the interpreter wants to hear that it does not work.
  if (!spec.configured && !(await hasDjust(spec))) {
    outputChannel?.appendLine(
      `[djust-lsp] Not started: ${spec.command} has no djust. Set djust.lsp.pythonPath if djust is installed elsewhere.`
    );
    statusBarItem?.hide();
    return;
  }

  outputChannel?.appendLine(
    `[djust-lsp] Starting: ${spec.command} ${spec.args.join(" ")} (cwd=${spec.cwd ?? "none"})`
  );

  const serverOptions: ServerOptions = {
    command: spec.command,
    args: spec.args,
    transport: TransportKind.stdio,
    options: spec.cwd ? { cwd: spec.cwd } : undefined,
  };

  const clientOptions: LanguageClientOptions = {
    documentSelector: [
      { scheme: "file", language: "html" },
      { scheme: "file", language: "django-html" },
      { scheme: "file", language: "jinja-html" },
      { scheme: "file", language: "python" },
    ],
    synchronize: {
      fileEvents: [
        vscode.workspace.createFileSystemWatcher("**/*.py"),
        vscode.workspace.createFileSystemWatcher("**/*.html"),
      ],
    },
    outputChannel,
    traceOutputChannel: outputChannel,
  };

  client = new LanguageClient(
    "djust-lsp",
    "djust Language Server",
    serverOptions,
    clientOptions
  );

  setStatus("$(sync~spin) djust", "Starting djust Language Server...");

  try {
    await client.start();
    setStatus(
      "$(zap) djust",
      `djust Language Server active (${spec.command}). Click to show output.`
    );
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err);
    outputChannel?.appendLine(`[djust-lsp] Failed to start: ${message}`);
    setStatus("$(warning) djust", "djust Language Server failed to start");
    const action = await vscode.window.showWarningMessage(
      "djust Language Server could not start. Verify that `djust` is installed in your Python environment or configure `djust.lsp.pythonPath`.",
      "Open Settings",
      "Show Output"
    );
    if (action === "Open Settings") {
      await vscode.commands.executeCommand("workbench.action.openSettings", "djust.lsp");
    } else if (action === "Show Output") {
      outputChannel?.show(true);
    }
  }
}

async function stopClient(): Promise<void> {
  if (!client) {
    return;
  }
  const current = client;
  client = undefined;
  try {
    await current.stop();
  } catch {
    // Ignore shutdown errors if the process already exited.
  }
}

export async function activate(context: vscode.ExtensionContext): Promise<void> {
  outputChannel = vscode.window.createOutputChannel("djust Language Server");
  statusBarItem = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 95);
  statusBarItem.command = "djust.showOutput";
  context.subscriptions.push(outputChannel, statusBarItem);

  context.subscriptions.push(
    vscode.commands.registerCommand("djust.restartServer", async () => {
      outputChannel?.appendLine("[djust-lsp] Restarting language server...");
      await stopClient();
      await startClient(context);
    }),
    vscode.commands.registerCommand("djust.showOutput", () => {
      outputChannel?.show(true);
    }),
    vscode.workspace.onDidChangeConfiguration(async (event) => {
      if (event.affectsConfiguration("djust.lsp")) {
        await stopClient();
        await startClient(context);
      }
    })
  );

  await startClient(context);
}

export async function deactivate(): Promise<void> {
  await stopClient();
}
