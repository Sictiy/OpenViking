'use strict';

const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { createHash, randomUUID } = require('node:crypto');
const { clientSettings, codeSymbols, collectedChecks, completionPayload, contextText, projectKey, projectPaths,
    recordCheck, request, verificationCheck, verificationPayload } = require('./client.cjs');

const stateDir = path.join(process.env.PLUGIN_DATA || path.join(os.homedir(), '.openviking'), 'antigravity-super-memory');
const digest = (text) => createHash('sha256').update(text).digest('hex');
const stateLifetime = 24 * 60 * 60 * 1000;

function readState(file) {
    try { return JSON.parse(fs.readFileSync(file, 'utf8')); }
    catch (error) { if (error.code !== 'ENOENT') throw error; return {}; }
}

function saveState(file, state) {
    fs.mkdirSync(stateDir, { recursive: true, mode: 0o700 });
    const temporary = `${file}.${randomUUID()}.tmp`;
    fs.writeFileSync(temporary, JSON.stringify(state), { mode: 0o600 });
    try { fs.renameSync(temporary, file); }
    finally { fs.rmSync(temporary, { force: true }); }
}

function removeExpiredState(now) {
    if (!fs.existsSync(stateDir)) return;
    for (const name of fs.readdirSync(stateDir)) {
        if (!/^[a-f0-9]{64}\.json(?:\.[\w-]+\.[a-f0-9]{64}\.check\.json)?$/.test(name)) continue;
        const file = path.join(stateDir, name);
        const stat = fs.statSync(file, { throwIfNoEntry: false });
        if (stat && now - stat.mtimeMs >= stateLifetime) fs.rmSync(file, { force: true });
    }
}

function transcriptStart(input) {
    if (typeof input.transcriptPath !== 'string') return null;
    const suffix = path.join('brain', input.conversationId, '.system_generated', 'logs');
    const value = input.transcriptPath.replace(/^~[/\\]/, `${os.homedir()}${path.sep}`);
    const file = path.normalize(value);
    if (!path.isAbsolute(file) || !path.dirname(file).endsWith(path.sep + suffix) ||
        !['transcript.jsonl', 'transcript_full.jsonl'].includes(path.basename(file))) return null;
    const stat = fs.statSync(file, { throwIfNoEntry: false });
    if (stat && !stat.isFile()) return null;
    return { file, offset: stat?.size ?? 0 };
}

function transcriptRows(transcript, start, limit) {
    const offset = Math.max(start, transcript.offset - limit);
    const bytes = transcript.offset - offset;
    if (bytes <= 0) return [];
    const fd = fs.openSync(transcript.file, 'r');
    const buffer = Buffer.alloc(bytes);
    try {
        const read = fs.readSync(fd, buffer, 0, bytes, offset);
        const rows = [];
        for (const line of buffer.toString('utf8', 0, read).trimEnd().split('\n').reverse()) {
            try { rows.push(JSON.parse(line)); } catch { /* The first row can be partial. */ }
        }
        return rows;
    } finally { fs.closeSync(fd); }
}

function currentTurnRows(input, start) {
    const transcript = transcriptStart(input);
    if (!start || !transcript || transcript.file !== start.file) return [];
    // shortcut: only parse the known JSONL reply shape; verify new transcript formats before enabling extraction for them.
    const rows = transcriptRows(transcript, start.offset, 256 * 1024);
    const boundary = rows.findIndex((step) => step?.type === 'USER_INPUT');
    return boundary < 0 ? rows : rows.slice(0, boundary);
}

function collectVerification(file, rows, paths) {
    const outcomes = new Map();
    for (const step of rows) {
        if (step?.type !== 'GENERIC' || step.status !== 'DONE' || typeof step.content !== 'string') continue;
        const exit = /^Created At: [^\r\n]+\r?\nCompleted At: [^\r\n]+\r?\nCommand exited with code (\d+)\./.exec(step.content);
        if (exit) outcomes.set(step.step_index, Number(exit[1]));
    }
    const checks = collectedChecks(file).flatMap((check) => {
        const exitCode = check.exitCode ?? outcomes.get(check.step);
        return Number.isInteger(exitCode) ? [{ ...check, exitCode }] : [];
    });
    return verificationPayload(checks, paths);
}

async function handle(input, settings) {
    if (!settings.enabled || !/^[\w-]{1,100}$/.test(input.conversationId || '')) return {};
    const now = Date.now();
    if (input.hookEventName === 'PreInvocation') removeExpiredState(now);
    const file = path.join(stateDir, `${digest(input.conversationId)}.json`);
    const state = readState(file);
    const pending = state.pending;
    const prompt = typeof input.lastUserInput === 'string' ? input.lastUserInput.trim() : '';
    const promptHash = prompt && digest(prompt);
    if (input.hookEventName === 'PreInvocation') {
        if (!prompt) return {};
        const folders = Array.isArray(input.workspacePaths) ? input.workspacePaths : [];
        const project = projectKey(input.cwd || (folders.length === 1 ? folders[0] : null));
        if (!project) return {};
        const transcript = transcriptStart(input);
        const userStep = transcript && transcriptRows(transcript, 0, 48 * 1024)
            .find((step) => step?.type === 'USER_INPUT')?.step_index;
        if (pending?.promptHash === promptHash && pending.turn.project === project &&
            (userStep == null || pending.userStep == null || userStep === pending.userStep) &&
            now - pending.started < stateLifetime) return {};
        const turn = { project, thread: `antigravity:${input.conversationId}`, turn: randomUUID() };
        const recent_turns = state.project === project ? state.recent ?? [] : [];
        const touched_paths = state.project === project ? state.paths ?? [] : [];
        const symbols = state.project === project ? state.symbols ?? [] : [];
        const next = { project, recent: recent_turns, paths: touched_paths, symbols, contextHash: state.contextHash,
            pending: { turn, promptHash, transcript, userStep, started: now } };
        saveState(file, next);
        let snapshot;
        try {
            snapshot = await request(settings, 'turns/begin', { ...turn, query: prompt.slice(0, 8000), recent_turns, touched_paths, symbols, semantic: settings.semantic });
        } catch {
            process.stderr.write('OpenViking Super Memory recall failed. The completed turn can still be saved.\n');
        }
        const context = contextText(snapshot, project);
        const contextHash = digest(context);
        next.contextHash = contextHash;
        next.pending.snapshot_id = snapshot?.id;
        next.pending.injected = Boolean(snapshot?.text && state.contextHash !== contextHash);
        saveState(file, next);
        if (state.contextHash === contextHash) return {};
        return { injectSteps: [{ systemMessage: { systemMessage: context } }] };
    }
    if (!pending || now - pending.started >= stateLifetime ||
        (promptHash && pending.promptHash !== promptHash)) return {};
    const { turn, snapshot_id } = pending;
    const checksFile = `${file}.${turn.turn}`;
    if (input.hookEventName === 'PostToolUse' && input.toolCall?.name === 'run_command' && input.toolCall.id) {
        const exit = /^exit status (\d+)$/.exec(input.error ?? '');
        const check = verificationCheck(input.toolCall.args?.CommandLine, 0);
        if (check && (exit || Number.isInteger(input.stepIdx))) recordCheck(checksFile, input.toolCall.id, {
            ...check, exitCode: exit ? Number(exit[1]) : null, step: input.stepIdx,
        });
        return {};
    }
    if (input.hookEventName === 'PostToolUse' && !input.error &&
        ['read_file', 'write_file', 'edit_file'].includes(input.toolCall?.name) && projectKey(input.cwd) === turn.project) {
        const paths = projectPaths(input.cwd, [input.toolCall.args?.Path]);
        if (paths.length) {
            const symbols = codeSymbols(input.toolCall.args?.Replacement ?? input.toolCall.args?.Content);
            saveState(file, { ...state, paths: [...new Set([...(state.paths ?? []), ...paths])].slice(-5),
                symbols: [...new Set([...(state.symbols ?? []), ...symbols])].slice(-5) });
        }
        return {};
    }
    if (input.hookEventName === 'PostInvocation' && pending.injected && !pending.acknowledged) {
        await request(settings, 'turns/injected', { ...turn, snapshot_id }, 1200);
        const current = readState(file);
        if (current.pending?.turn.turn === turn.turn) saveState(file, {
            ...current, pending: { ...current.pending, acknowledged: true },
        });
        return {};
    }
    if (input.hookEventName !== 'Stop' || input.fullyIdle === false) return {};
    if (input.terminationReason !== 'NO_TOOL_CALL') {
        if (snapshot_id) await request(settings, 'turns/reverse', turn);
    } else if (prompt) {
        let rows = [];
        try { rows = currentTurnRows(input, pending.transcript); }
        catch { process.stderr.write('OpenViking Super Memory could not read the assistant reply.\n'); }
        const reply = rows.find((step) => step?.type === 'PLANNER_RESPONSE' && step.source === 'MODEL' &&
            typeof step.content === 'string' && step.content.trim())?.content;
        await request(settings, 'turns/complete', { ...turn, snapshot_id, ...completionPayload(prompt, reply),
            ...collectVerification(checksFile, rows) }, 15000);
    }
    collectedChecks(checksFile, true);
    const current = readState(file);
    if (current.pending?.turn.turn === turn.turn) {
        const recent = input.terminationReason === 'NO_TOOL_CALL' && prompt
            ? [...(state.recent ?? []), prompt.slice(0, 300)].slice(-4) : state.recent;
        saveState(file, { project: turn.project, contextHash: current.contextHash, recent, paths: current.paths, symbols: current.symbols });
    }
    return {};
}

async function main() {
    const input = JSON.parse(fs.readFileSync(0, 'utf8'));
    const fallback = input.hookEventName === 'Stop' ? { decision: 'allow' } : {};
    try {
        process.stdout.write(JSON.stringify({ ...fallback, ...await handle(input, clientSettings()) }));
    } catch {
        process.stderr.write('OpenViking Super Memory hook could not complete. Check the service and client configuration.\n');
        process.stdout.write(JSON.stringify(fallback));
    }
}

main().catch(() => process.stdout.write('{}'));
