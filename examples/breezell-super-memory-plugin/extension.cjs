'use strict';

const path = require('node:path');
const { existsSync } = require('node:fs');
const { randomUUID } = require('node:crypto');
const vscode = require('vscode');
const bundledClient = path.join(__dirname, 'client.cjs');
const { clientSettings, completionPayload, contextText, projectKey, projectPaths, request,
    verificationCheck, verificationPayload } = require(existsSync(bundledClient)
    ? bundledClient : '../codex-super-memory-plugin/scripts/client.cjs');

const delegationContext = 'When delegating work, use the relevant OpenViking memories already in context. '
    + 'If the delegated task needs a different lookup, query ov_memories_recall with that task first when the tool is available. '
    + 'Include only the facts needed for the task as historical reference in spawn_subagent.task or launch_analysis.instruction. '
    + 'The child may have no recall tool. Ask it to verify relevant facts against the current workspace.';

function settings() {
    const config = vscode.workspace.getConfiguration('openvikingSuperMemory');
    return clientSettings({ enabled: config.get('enabled'), url: config.get('url') });
}

function workspaceFolder() {
    const folders = vscode.workspace.workspaceFolders ?? [];
    const active = vscode.window.activeTextEditor?.document.uri;
    return (active && vscode.workspace.getWorkspaceFolder(active)) || folders[0];
}

function workspaceProject() {
    const folder = workspaceFolder();
    return folder?.uri.scheme === 'file' ? projectKey(folder.uri.fsPath) : null;
}

function lastUser(messages) {
    const index = messages.findLastIndex((row) => row.kind === 'user');
    return index < 0 ? null : { row: messages[index], index };
}

function matchPrompt(row, prompt) {
    return !row.automatedBy && row.text?.trim() === prompt.trim();
}

function openFiles(attachments) {
    const files = (attachments ?? []).filter((item) => typeof item === 'string');
    for (const group of vscode.window.tabGroups?.all ?? []) {
        for (const tab of group.tabs) {
            for (const uri of [tab.input?.uri, tab.input?.original, tab.input?.modified]) {
                if (uri?.scheme === 'file' && vscode.workspace.getWorkspaceFolder(uri)) {
                    files.push(vscode.workspace.asRelativePath(uri, false));
                }
            }
        }
    }
    return [...new Set(files.map((file) => file.slice(0, 1000)))].slice(0, 20);
}

function verificationFromTool(row) {
    if (row.kind !== 'tool' || !['run_terminal_cmd', 'execute_command'].includes(row.name) ||
        !['done', 'failed'].includes(row.status) || typeof row.result !== 'string' ||
        row.resultLength > row.result.length) return null;
    // The host formats command metadata in a header and a completed process footer.
    if (!/^---\r?\npid: [^\r\n]+\r?\n/.test(row.result)) return null;
    const exit = /\r?\n---\r?\nexit_code: (\d+)\r?\nelapsed_ms: \d+(?:\r?\nended_at: [^\r\n]+)?\r?\n---\s*$/.exec(row.result);
    if (!exit) return null;
    const header = row.result.slice(4).split(/^---\s*$/m, 1)[0];
    const command = /^command: ("[^\r\n]+")\r?$/m.exec(header);
    try {
        return verificationCheck(command ? JSON.parse(command[1]) : row.params?.command, Number(exit[1]));
    } catch { return null; }
}

function activate(extension) {
    const api = vscode.breezell;
    const output = vscode.window.createOutputChannel('OpenViking Super Memory');
    const pending = new Map();
    const active = new Map();
    const recentPrompts = new Map();
    const savedPaths = new Map();
    let starting = Promise.resolve();
    const subscriptions = extension.subscriptions;
    subscriptions.push(output);
    if (vscode.workspace.onDidSaveTextDocument) subscriptions.push(vscode.workspace.onDidSaveTextDocument(({ uri }) => {
        const folder = uri.scheme === 'file' && vscode.workspace.getWorkspaceFolder(uri);
        if (!folder) return;
        const project = projectKey(folder.uri.fsPath);
        const paths = projectPaths(folder.uri.fsPath, [uri.fsPath]);
        if (paths.length) savedPaths.set(project, [...new Set([...(savedPaths.get(project) ?? []), ...paths])].slice(-5));
    }));

    const report = (operation, error) => {
        const status = /HTTP \d{3}/.exec(error?.message ?? '')?.[0];
        output.appendLine(`Super Memory ${operation} did not complete${status ? ` (${status})` : ''}.`);
    };
    const register = async (operation, create) => {
        try { subscriptions.push(await create()); } catch (error) { report(operation, error); }
    };

    subscriptions.push(vscode.commands.registerCommand('openvikingSuperMemory.status', async () => {
        try {
            const project = workspaceProject();
            if (!project) return vscode.window.showInformationMessage('Open a local folder to use OpenViking Super Memory.');
            await request(settings(), 'memories/recall', { project, scope: 'all', limit: 1 });
            return vscode.window.showInformationMessage('OpenViking Super Memory is connected.');
        } catch (error) {
            report('connection check', error);
            return vscode.window.showWarningMessage('OpenViking Super Memory is unavailable. Start the service and check the plugin settings.');
        }
    }));
    subscriptions.push(vscode.commands.registerCommand('openvikingSuperMemory.remember', async () => {
        try {
            const config = settings();
            const project = workspaceProject();
            if (!project || !config.enabled) return;
            const text = (await vscode.window.showInputBox({ prompt: 'Save a durable note to OpenViking for this project' }))?.trim();
            if (!text) return;
            await request(config, 'memories', { project, l0: text.slice(0, 200), l1: text.slice(0, 1000), l2: text.slice(0, 8000) });
            return vscode.window.showInformationMessage('Saved to OpenViking Super Memory.');
        } catch (error) {
            report('manual save', error);
            return vscode.window.showWarningMessage('OpenViking Super Memory could not save the note.');
        }
    }));
    if (!api?.chat) {
        output.appendLine('This Breezell host does not expose the plugin chat API.');
        return;
    }

    void register('send handler registration', () => api.chat.registerSendHandler(async ({ conversationId, text, attachments }) => {
        try {
            const config = settings();
            const project = workspaceProject();
            if (!config.enabled || !project || !text?.trim()) return;
            const created = Date.now();
            for (const [key, queue] of pending) {
                while (queue.length && created - queue[0].created > 15 * 60 * 1000) queue.shift();
                if (!queue.length) pending.delete(key);
            }
            const recent_turns = recentPrompts.get(conversationId) ?? [];
            if (conversationId) recentPrompts.set(conversationId, [...recent_turns, text.slice(0, 300)].slice(-4));
            const localTurn = randomUUID();
            const turn = { project, thread: `breezell:${conversationId || localTurn}`, turn: localTurn };
            const editor = vscode.window.activeTextEditor;
            const folder = workspaceFolder();
            const activeDoc = editor?.document.uri;
            const currentFile = activeDoc?.scheme === 'file' ? projectPaths(folder.uri.fsPath, [activeDoc.fsPath])[0] ?? '' : '';
            const symbols = currentFile && editor.document.getWordRangeAtPosition ? (editor.selections ?? []).flatMap(({ active }) => {
                const range = editor.document.getWordRangeAtPosition(active, /[\p{L}_][\p{L}\p{N}_]{2,99}/u);
                return range ? [editor.document.getText(range)] : [];
            }).slice(0, 5) : [];
            const key = JSON.stringify([conversationId || '', text.trim()]);
            const queue = pending.get(key) ?? [];
            const snapshot = request(config, 'turns/begin', { ...turn, query: text.slice(0, 8000), recent_turns,
                current_file: currentFile, open_files: openFiles(attachments), touched_paths: savedPaths.get(project) ?? [],
                symbols, semantic: config.semantic });
            const entry = { turn, prompt: text, snapshot, created };
            queue.push(entry);
            pending.set(key, queue);
            try {
                return { context: `${delegationContext}\n\n${contextText(await snapshot, project)}` };
            } catch (error) {
                report('recall', error);
                return { context: `${delegationContext}\n\n${contextText(null, project)}` };
            }
        } catch (error) { report('recall', error); }
    }));

    async function matchTurn(event, previous = starting) {
        let id;
        let conversation;
        try {
            id = await api.chat.conversationOfTurn(event.turnId);
            if (id) conversation = await api.chat.getConversation(id);
        } finally {
            // Pair in start-event order even when the conversation reads resolve out of order.
            await previous;
        }
        const user = lastUser(conversation?.messages ?? []);
        if (!user || user.row.automatedBy || !user.row.text?.trim()) return;
        const key = JSON.stringify([id, user.row.text.trim()]);
        const fallbackKey = JSON.stringify(['', user.row.text.trim()]);
        const fallback = pending.get(fallbackKey);
        // A delegated prompt must never claim a user send from an unidentified conversation.
        const matchKey = pending.get(key)?.length ? key : !conversation.subagent && fallback?.length === 1 ? fallbackKey : null;
        if (!matchKey) return;
        const queue = pending.get(matchKey);
        const { turn, prompt, snapshot } = queue.shift();
        if (!queue.length) pending.delete(matchKey);
        const snapshot_id = (await snapshot.catch(() => null))?.id;
        return { id, turn: { ...turn, prompt, snapshot_id }, userIndex: user.index };
    }

    async function acknowledge({ project, thread, turn, snapshot_id }) {
        const config = settings();
        if (config.enabled) await request(config, 'turns/injected', { project, thread, turn, snapshot_id });
    }

    subscriptions.push(api.chat.onDidStartTurn((event) => {
        starting = matchTurn(event).then((match) => {
            if (match?.turn.snapshot_id) void acknowledge(match.turn).catch((error) => report('injection acknowledgement', error));
            return match;
        }).catch((error) => report('conversation access', error));
        active.set(event.turnId, starting);
        if (active.size > 200) active.delete(active.keys().next().value);
    }));
    subscriptions.push(api.chat.onDidFinishTurn(async (event) => {
        try {
            const pairing = active.get(event.turnId);
            active.delete(event.turnId);
            const match = (await pairing) ?? (await matchTurn(event));
            if (!match) return;
            const { prompt, snapshot_id, project, thread, turn } = match.turn;
            const target = { project, thread, turn };
            const config = settings();
            if (!config.enabled) return;
            if (event.outcome !== 'completed') {
                await request(config, 'turns/reverse', target);
                return;
            }
            const conversation = await api.chat.getConversation(match.id);
            const messages = (conversation?.messages ?? []).slice(match.userIndex);
            if (!messages.length || messages[0].kind !== 'user' || !matchPrompt(messages[0], prompt)) return;
            const nextUser = messages.findIndex((row, index) => index > 0 && row.kind === 'user');
            const responses = messages.slice(1, nextUser < 0 ? undefined : nextUser);
            const reply = responses
                .filter((row) => row.kind === 'assistant' && row.text)
                .map((row) => row.text).join('\n\n').slice(0, 10000);
            await request(config, 'turns/complete', { ...target, snapshot_id, ...completionPayload(prompt, reply),
                ...verificationPayload(responses.map(verificationFromTool)) }, 15000);
        } catch (error) { report('turn capture', error); }
    }));
    function memoryTool(name, action) {
        void register(`${name} registration`, () => api.tools.register(name, { async invoke(input, token) {
            try {
                const config = settings();
                const project = workspaceProject();
                if (!config.enabled || !project) throw new Error('Open a local workspace');
                const controller = new AbortController();
                const listener = token.onCancellationRequested(() => controller.abort());
                try {
                    if (token.isCancellationRequested) controller.abort();
                    const { global, ...args } = input;
                    const [route, body, method] = action(args, global ? '' : project, config);
                    return JSON.stringify(await request(config, route, body, 10000, controller.signal, method));
                } finally { listener.dispose(); }
            } catch (error) {
                report(name, error);
                return { text: 'OpenViking could not complete this memory operation.', isError: true };
            }
        } }));
    }
    function memoryPath(id) {
        if (typeof id !== 'string' || !/^[a-f0-9]{32}$/.test(id)) throw new Error('Invalid memory ID');
        return `memories/${id}`;
    }
    memoryTool('ov_memories_recall', (args, project, config) => ['memories/recall', {
        ...args, project, scope: args.scope ?? 'all', semantic: args.semantic ?? config.semantic,
    }]);
    memoryTool('ov_remember', (args, project) => ['memories', { ...args, project: project || undefined }]);
    memoryTool('ov_set_resident', ({ id, pinned }, project) => [`${memoryPath(id)}/resident`, { project, pinned }, 'PUT']);
    memoryTool('ov_delete_memory', ({ id }, project) => [`${memoryPath(id)}?project=${encodeURIComponent(project)}`, undefined, 'DELETE']);
}

module.exports = { activate };
