'use strict';

const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { createHash } = require('node:crypto');
const { clientSettings, codeSymbols, collectedChecks, completionPayload, contextText, projectKey, projectPaths,
    recordCheck, request, verificationCheck, verificationPayload } = require('./client.cjs');

const stateDir = process.env.PLUGIN_DATA || path.join(os.homedir(), '.openviking', 'super-memory-hook-data');

function stateFile(...ids) {
    const key = createHash('sha256').update(JSON.stringify(ids)).digest('hex');
    return path.join(stateDir, `${key}.json`);
}

function cleanup(now) {
    for (const name of fs.readdirSync(stateDir)) {
        if (!/^[a-f0-9]{64}\.json(?:\.[a-f0-9]{64}\.check\.json)?$/.test(name)) continue;
        try {
            const entry = path.join(stateDir, name);
            if (now - fs.statSync(entry).mtimeMs > 24 * 60 * 60 * 1000) fs.unlinkSync(entry);
        } catch (error) {
            if (error.code !== 'ENOENT') throw error;
        }
    }
}

function remove(file) {
    try { fs.unlinkSync(file); } catch (error) { if (error.code !== 'ENOENT') throw error; }
}

function readPaths(file) {
    try { return JSON.parse(fs.readFileSync(file, 'utf8')); }
    catch (error) { if (error.code !== 'ENOENT') throw error; return []; }
}

async function handle(input, settings) {
    if (!settings.enabled || !input.turn_id || !input.session_id) return {};
    const file = stateFile(input.session_id, input.turn_id);
    if (input.hook_event_name === 'UserPromptSubmit' && input.prompt?.trim()) {
        const project = projectKey(input.cwd);
        if (!project) return {};
        const turn = { project, thread: `codex:${input.session_id}`, turn: input.turn_id };
        fs.mkdirSync(stateDir, { recursive: true, mode: 0o700 });
        cleanup(Date.now());
        const historyFile = stateFile(input.session_id);
        let history = [];
        try { history = JSON.parse(fs.readFileSync(historyFile, 'utf8')); } catch (error) {
            if (error.code !== 'ENOENT') throw error;
        }
        history = history.filter((entry) => entry.turn !== input.turn_id);
        const recent_turns = history.map((entry) => entry.prompt);
        const prompt = input.prompt.slice(0, 8000);
        history.push({ turn: input.turn_id, prompt: prompt.slice(0, 300) });
        fs.writeFileSync(historyFile, JSON.stringify(history.slice(-4)), { mode: 0o600 });
        fs.writeFileSync(file, JSON.stringify({ ...turn, prompt }), { mode: 0o600 });
        const touched_paths = readPaths(stateFile(input.session_id, project, 'paths'));
        const symbols = readPaths(stateFile(input.session_id, project, 'symbols'));
        const snapshot = await request(settings, 'turns/begin', { ...turn, query: prompt, recent_turns, touched_paths, symbols, semantic: settings.semantic });
        fs.writeFileSync(file, JSON.stringify({ ...turn, snapshot_id: snapshot.id, prompt }), { mode: 0o600 });
        return { hookSpecificOutput: { hookEventName: 'UserPromptSubmit', additionalContext: contextText(snapshot, project) } };
    }
    let pending;
    try { pending = JSON.parse(fs.readFileSync(file, 'utf8')); } catch (error) {
        if (error.code === 'ENOENT') return {};
        throw error;
    }
    const { prompt, ...turn } = pending;
    if (input.hook_event_name === 'SubagentStart') {
        return { hookSpecificOutput: { hookEventName: 'SubagentStart', additionalContext: [
            `OpenViking Super Memory project: ${turn.project}.`,
            'If project history would help this task, use memories_recall with this project ID. Verify recalled facts against the workspace.',
        ].join('\n') } };
    }
    if (input.hook_event_name === 'PostToolUse' && input.tool_name === 'Bash') {
        const response = input.tool_response;
        const match = typeof response === 'string'
            ? /^Chunk ID: [^\r\n]+\r?\nWall time: [^\r\n]+\r?\nProcess exited with code (\d+)(?:\r?\n|$)/.exec(response) : null;
        const exitCode = match ? Number(match[1]) : response?.exit_code ?? response?.exitCode;
        const check = verificationCheck(input.tool_input?.command, exitCode);
        if (check && input.tool_use_id) recordCheck(file, input.tool_use_id, check);
    } else if (input.hook_event_name === 'PostToolUse' && input.tool_name === 'apply_patch') {
        const command = input.tool_input?.command;
        if (typeof command !== 'string' || projectKey(input.cwd) !== turn.project ||
            typeof input.tool_response !== 'string' || !/^Success\. Updated the following files:/m.test(input.tool_response)) return {};
        const hints = [...command.matchAll(/^\*\*\* (?:(?:Add|Delete|Update) File|Move to): ([^\r\n]+)$/gm)].map((match) => match[1]);
        const paths = projectPaths(input.cwd, hints);
        const pathsFile = stateFile(input.session_id, turn.project, 'paths');
        if (paths.length) fs.writeFileSync(pathsFile, JSON.stringify([...new Set([...readPaths(pathsFile), ...paths])].slice(-5)), { mode: 0o600 });
        const symbols = paths.length ? codeSymbols(command) : [];
        const symbolsFile = stateFile(input.session_id, turn.project, 'symbols');
        if (symbols.length) fs.writeFileSync(symbolsFile, JSON.stringify([...new Set([...readPaths(symbolsFile), ...symbols])].slice(-5)), { mode: 0o600 });
    } else if (input.hook_event_name === 'Interrupt') {
        const { snapshot_id, ...revision } = turn;
        if (snapshot_id) await request(settings, 'turns/reverse', revision, 1600);
        collectedChecks(file, true);
        remove(file);
    } else if (input.hook_event_name === 'Stop') {
        await request(settings, 'turns/complete', { ...turn, ...completionPayload(prompt, input.last_assistant_message),
            ...verificationPayload(collectedChecks(file)) }, 15000);
        collectedChecks(file, true);
        remove(file);
    }
    return {};
}

async function main() {
    const input = JSON.parse(fs.readFileSync(0, 'utf8'));
    try {
        const output = await handle(input, clientSettings());
        process.stdout.write(JSON.stringify(output));
    } catch {
        const systemMessage = input.hook_event_name === 'UserPromptSubmit'
            ? 'OpenViking Super Memory is unavailable. The conversation will continue.'
            : 'OpenViking Super Memory could not save this completed turn.';
        process.stdout.write(JSON.stringify(input.hook_event_name === 'Interrupt' ? {} : { systemMessage }));
    }
}

if (require.main === module) main().catch(() => { process.stdout.write('{}'); });
