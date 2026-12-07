'use strict';

const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { createHash, randomUUID } = require('node:crypto');
const { clientSettings, contextText, projectKey, request } = require('./client.cjs');

const stateDir = path.join(process.env.PLUGIN_DATA || path.join(os.homedir(), '.openviking'), 'antigravity-super-memory');
const digest = (text) => createHash('sha256').update(text).digest('hex');
const remember = /^(?:(?:请\s*)?(?:记住|记一下|请记下|保存这条记忆)\s*[:：，,\s]*|please\s+remember\s+(?:that\s+)?|remember\s*(?::\s*|that\s+))/iu;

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

function transcriptStart(input) {
    if (typeof input.transcriptPath !== 'string') return null;
    const suffix = path.join('brain', input.conversationId, '.system_generated', 'logs', 'transcript.jsonl');
    const value = input.transcriptPath.replace(/^~[/\\]/, `${os.homedir()}${path.sep}`);
    const file = path.normalize(value);
    if (!path.isAbsolute(file) || !file.endsWith(path.sep + suffix)) return null;
    const stat = fs.statSync(file, { throwIfNoEntry: false });
    if (stat && !stat.isFile()) return null;
    return { file, offset: stat?.size ?? 0 };
}

function assistantReply(input, start) {
    const transcript = transcriptStart(input);
    if (!start || !transcript || transcript.file !== start.file) return '';
    const bytes = transcript.offset - start.offset;
    if (bytes <= 0 || bytes > 256 * 1024) return '';
    const fd = fs.openSync(transcript.file, 'r');
    const buffer = Buffer.alloc(bytes);
    try {
        const read = fs.readSync(fd, buffer, 0, bytes, start.offset);
        // shortcut: only parse the known JSONL reply shape; verify new transcript formats before enabling extraction for them.
        for (const line of buffer.toString('utf8', 0, read).trimEnd().split('\n').reverse()) {
            let step;
            try { step = JSON.parse(line); } catch { continue; }
            if (step?.type === 'PLANNER_RESPONSE' && step.source === 'MODEL' && typeof step.content === 'string') {
                return step.content.trim().slice(0, 10000);
            }
        }
    } finally { fs.closeSync(fd); }
    return '';
}

async function handle(input, settings) {
    if (!settings.enabled || !/^[\w-]{1,100}$/.test(input.conversationId || '')) return {};
    const prompt = typeof input.lastUserInput === 'string' ? input.lastUserInput.trim() : '';
    if (!prompt) return {};
    const promptHash = digest(prompt);
    const file = path.join(stateDir, `${digest(input.conversationId)}.json`);
    const state = readState(file);
    const pending = state.pending;
    if (input.hookEventName === 'PreInvocation') {
        const folders = Array.isArray(input.workspacePaths) ? input.workspacePaths : [];
        const project = projectKey(input.cwd || (folders.length === 1 ? folders[0] : null));
        if (!project) return {};
        if (pending?.promptHash === promptHash && pending.turn.project === project &&
            Date.now() - pending.started < 24 * 60 * 60 * 1000) return {};
        const turn = { project, thread: `antigravity:${input.conversationId}`, turn: randomUUID() };
        const transcript = transcriptStart(input);
        const snapshot = await request(settings, 'turns/begin', { ...turn, query: prompt.slice(0, 8000), semantic: settings.semantic });
        const context = contextText(snapshot, project);
        const contextHash = digest(context);
        saveState(file, { contextHash, pending: { turn, promptHash, transcript, started: Date.now(), snapshot_id: snapshot.id } });
        if (state.contextHash === contextHash) return {};
        return { injectSteps: [{ systemMessage: { systemMessage: context } }] };
    }
    if (input.hookEventName !== 'Stop' || pending?.promptHash !== promptHash || input.fullyIdle === false) return {};
    const { turn, snapshot_id } = pending;
    if (input.terminationReason !== 'NO_TOOL_CALL') {
        await request(settings, 'turns/reverse', turn);
    } else {
        const note = remember.test(prompt) ? prompt.replace(remember, '').trim().slice(0, 8000) : '';
        const reply = assistantReply(input, pending.transcript);
        const payload = reply ? { async_extract: true, messages: [
            { role: 'user', content: prompt.slice(0, 8000) }, { role: 'assistant', content: reply },
        ] } : { candidates: note ? [{
            l0: note.split(/\r?\n/, 1)[0].slice(0, 200), l1: note.slice(0, 1000), l2: note,
            confidence: 1, durability: 'durable', evidence: 'explicit', why: 'The user explicitly asked to remember this.',
        }] : [] };
        await request(settings, 'turns/complete', { ...turn, snapshot_id, ...payload }, 15000);
    }
    if (readState(file).pending?.turn.turn === turn.turn) saveState(file, { contextHash: state.contextHash });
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
