'use strict';

const path = require('node:path');
const { existsSync } = require('node:fs');
const { randomUUID } = require('node:crypto');
const vscode = require('vscode');
const bundledClient = path.join(__dirname, 'client.cjs');
const { clientSettings, contextText, projectKey, request } = require(existsSync(bundledClient)
    ? bundledClient : '../codex-super-memory-plugin/scripts/client.cjs');

const delegationContext = 'When delegating work, use the relevant OpenViking memories already in context. '
    + 'If the delegated task needs a different lookup, query ov_memories_recall with that task first when the tool is available. '
    + 'Include only the facts needed for the task as historical reference in spawn_subagent.task or launch_analysis.instruction. '
    + 'The child may have no recall tool. Ask it to verify relevant facts against the current workspace.';

function settings() {
    const config = vscode.workspace.getConfiguration('openvikingSuperMemory');
    return clientSettings({ enabled: config.get('enabled'), url: config.get('url') });
}

function workspaceProject() {
    const folders = vscode.workspace.workspaceFolders ?? [];
    const active = vscode.window.activeTextEditor?.document.uri;
    const folder = (active && vscode.workspace.getWorkspaceFolder(active)) || folders[0];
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

function activate(extension) {
    const api = vscode.breezell;
    const output = vscode.window.createOutputChannel('OpenViking Super Memory');
    const pending = new Map();
    const active = new Map();
    const recentPrompts = new Map();
    let starting = Promise.resolve();
    const subscriptions = extension.subscriptions;
    subscriptions.push(output);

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
            const activeDoc = vscode.window.activeTextEditor?.document.uri;
            const currentFile = activeDoc?.scheme === 'file' ? vscode.workspace.asRelativePath(activeDoc, false).slice(0, 1000) : '';
            const key = JSON.stringify([conversationId || '', text.trim()]);
            const queue = pending.get(key) ?? [];
            const snapshot = request(config, 'turns/begin', { ...turn, query: text.slice(0, 8000), recent_turns,
                current_file: currentFile, open_files: openFiles(attachments), semantic: config.semantic });
            const entry = { turn, prompt: text, snapshot, created };
            queue.push(entry);
            pending.set(key, queue);
            try {
                return { context: `${delegationContext}\n\n${contextText(await snapshot, project)}` };
            } catch (error) {
                const index = queue.indexOf(entry);
                if (index >= 0) queue.splice(index, 1);
                throw error;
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
        const { id: snapshot_id } = await snapshot;
        return { id, turn: { ...turn, prompt, snapshot_id }, userIndex: user.index };
    }

    async function acknowledge({ project, thread, turn, snapshot_id }) {
        const config = settings();
        if (config.enabled) await request(config, 'turns/injected', { project, thread, turn, snapshot_id });
    }

    subscriptions.push(api.chat.onDidStartTurn((event) => {
        starting = matchTurn(event).then((match) => {
            if (match) void acknowledge(match.turn).catch((error) => report('injection acknowledgement', error));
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
            const reply = messages.slice(1, nextUser < 0 ? undefined : nextUser)
                .filter((row) => row.kind === 'assistant' && row.text)
                .map((row) => row.text).join('\n\n').slice(0, 10000);
            if (!reply) return;
            await request(config, 'turns/complete', { ...target, snapshot_id, async_extract: true, messages: [
                { role: 'user', content: prompt.slice(0, 8000) }, { role: 'assistant', content: reply },
            ] }, 15000);
        } catch (error) { report('turn capture', error); }
    }));
    void register('agent tool registration', () => api.tools.register('ov_memories_recall', {
        async invoke(input, token) {
            try {
                const config = settings();
                const project = workspaceProject();
                if (!config.enabled || !project) throw new Error('Open a local workspace');
                const controller = new AbortController();
                const listener = token.onCancellationRequested(() => controller.abort());
                try {
                    if (token.isCancellationRequested) controller.abort();
                    return JSON.stringify(await request(config, 'memories/recall', {
                        ...input, project, scope: input.scope ?? 'all',
                        semantic: input.semantic === undefined ? config.semantic : input.semantic,
                    }, 10000, controller.signal));
                } finally { listener.dispose(); }
            } catch (error) {
                report('agent recall', error);
                return { text: 'OpenViking memory is unavailable for this workspace.', isError: true };
            }
        },
    }));
}

module.exports = { activate };
