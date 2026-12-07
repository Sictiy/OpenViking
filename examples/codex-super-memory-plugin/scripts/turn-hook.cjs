'use strict';

const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { createHash } = require('node:crypto');
const { clientSettings, contextText, projectKey, request } = require('./client.cjs');

const stateDir = process.env.PLUGIN_DATA || path.join(os.homedir(), '.openviking', 'super-memory-hook-data');

function stateFile(...ids) {
    const key = createHash('sha256').update(JSON.stringify(ids)).digest('hex');
    return path.join(stateDir, `${key}.json`);
}

function cleanup(now) {
    for (const name of fs.readdirSync(stateDir)) {
        if (!/^[a-f0-9]{64}\.json$/.test(name)) continue;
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
        const snapshot = await request(settings, 'turns/begin', { ...turn, query: prompt, recent_turns, semantic: settings.semantic });
        fs.writeFileSync(file, JSON.stringify({ ...turn, snapshot_id: snapshot.id, prompt }), { mode: 0o600 });
        return { hookSpecificOutput: { hookEventName: 'UserPromptSubmit', additionalContext: contextText(snapshot, project) } };
    }
    let pending;
    try { pending = JSON.parse(fs.readFileSync(file, 'utf8')); } catch (error) {
        if (error.code === 'ENOENT') return {};
        throw error;
    }
    const { prompt, ...turn } = pending;
    if (input.hook_event_name === 'Interrupt') {
        remove(file);
        const { snapshot_id, ...revision } = turn;
        await request(settings, 'turns/reverse', revision, 1600);
    } else if (input.hook_event_name === 'Stop' && input.last_assistant_message?.trim()) {
        await request(settings, 'turns/complete', { ...turn, async_extract: true, messages: [
            { role: 'user', content: prompt },
            { role: 'assistant', content: input.last_assistant_message.slice(0, 10000) },
        ] }, 15000);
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
