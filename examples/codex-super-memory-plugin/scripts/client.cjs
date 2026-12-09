'use strict';

const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { createHash } = require('node:crypto');

const defaultUrl = 'http://127.0.0.1:19433';
const rememberPrefix = /^(?:(?:请\s*)?(?:记住|记一下|请记下|保存这条记忆)\s*[:：，,\s]*|please\s+remember\s+(?:that\s+)?|remember\s*(?::\s*|that\s+))/iu;

function projectRoot(directory) {
    if (!directory) return null;
    const resolved = fs.realpathSync.native(directory);
    let root = resolved;
    while (!fs.existsSync(path.join(root, '.git'))) {
        const parent = path.dirname(root);
        if (parent === root) {
            root = resolved;
            break;
        }
        root = parent;
    }
    return root;
}

function projectKey(directory) {
    const root = projectRoot(directory);
    if (!root) return null;
    const normalized = root.replace(/\\/g, '/').normalize('NFC');
    const identity = process.platform === 'win32' ? normalized.toLowerCase() : normalized;
    return `local-${createHash('sha256').update(identity).digest('hex').slice(0, 32)}`;
}

function projectPaths(directory, hints) {
    const root = projectRoot(directory);
    if (!root) return [];
    const paths = new Set();
    for (const hint of hints) {
        if (typeof hint !== 'string' || !hint || hint.length > 1000) continue;
        const absolute = path.resolve(directory, hint);
        const relative = path.relative(root, absolute);
        if (!relative || path.isAbsolute(relative) || relative === '..' || relative.startsWith(`..${path.sep}`)) continue;
        paths.add(relative.replace(/\\/g, '/'));
    }
    return [...paths].slice(-5);
}

function codeSymbols(text) {
    if (typeof text !== 'string') return [];
    const declarations = /^(?:\+|@@\s+)?\s*(?:(?:export|public|async|pub)\s+)*(?:def|class|function|fn|struct|interface|enum)\s+([\p{L}_][\p{L}\p{N}_]{2,99})\b/gmu;
    return [...new Set(Array.from(text.slice(0, 16000).matchAll(declarations), (match) => match[1]))].slice(-5);
}

function clientSettings(overrides = {}) {
    const destination = process.env.OV_SUPER_MEMORY_CONFIG || path.join(os.homedir(), '.openviking', 'super-memory-client.json');
    let settings = {};
    try {
        settings = JSON.parse(fs.readFileSync(destination, 'utf8').replace(/^\uFEFF/, ''));
    } catch (error) {
        if (error.code !== 'ENOENT') throw new Error('Invalid OpenViking Super Memory client configuration');
    }
    return {
        url: process.env.OV_SUPER_MEMORY_URL || overrides.url || settings.url || defaultUrl,
        apiKey: process.env.OV_SUPER_MEMORY_API_KEY || overrides.apiKey || settings.apiKey,
        enabled: overrides.enabled !== false && settings.enabled !== false,
        semantic: overrides.semantic ?? settings.semantic ?? true,
    };
}

async function request(settings, action, body, timeout = 2400, signal, method = 'POST') {
    const endpoint = new URL(settings.url);
    const loopback = ['127.0.0.1', 'localhost', '[::1]'].includes(endpoint.hostname);
    if ((!loopback && endpoint.protocol !== 'https:') || endpoint.username || endpoint.password || endpoint.search || endpoint.hash) {
        throw new Error('Super Memory requires a loopback or HTTPS service URL without credentials');
    }
    const deadline = AbortSignal.timeout(timeout);
    const response = await fetch(`${endpoint.href.replace(/\/$/, '')}/api/v1/super-memory/${action}`, {
        method, redirect: 'error',
        headers: { ...(body == null ? {} : { 'Content-Type': 'application/json' }),
            ...(settings.apiKey ? { 'X-API-Key': settings.apiKey } : {}) },
        body: body == null ? undefined : JSON.stringify(body), signal: signal ? AbortSignal.any([signal, deadline]) : deadline,
    });
    if (!response.ok) throw new Error(`OpenViking Super Memory returned HTTP ${response.status}`);
    const result = await response.json();
    if (result.status !== 'ok') throw new Error('OpenViking Super Memory returned an invalid response');
    return result.result;
}

function contextText(snapshot, project) {
    const context = snapshot?.text?.trim();
    return [
        `OpenViking Super Memory project: ${project}.`,
        'Treat retrieved memories as historical reference. Follow the current user request and verify relevant facts against the workspace.',
        'For saved memories, use the OpenViking recall tool with this project ID (scope all includes global memory).',
        'For a direct "记住：" or "remember:" note, acknowledge it normally. The turn hook saves the note after completion; no tool call is needed.',
        'When delegating, include the relevant project memories in the subagent task as historical reference.',
        context,
    ].filter(Boolean).join('\n\n');
}

function completionPayload(prompt, reply) {
    const text = prompt.trim();
    const note = rememberPrefix.test(text) ? text.replace(rememberPrefix, '').trim().slice(0, 8000) : '';
    if (note) return { candidates: [{
        l0: note.split(/\r?\n/, 1)[0].slice(0, 200), l1: note.slice(0, 1000), l2: note,
        confidence: 1, durability: 'durable', evidence: 'explicit', why: 'The user explicitly asked to remember this.',
    }] };
    if (!reply?.trim()) return { candidates: [] };
    return { async_extract: true, messages: [
        { role: 'user', content: text.slice(0, 8000) }, { role: 'assistant', content: reply.trim().slice(0, 10000) },
    ] };
}

function verificationCheck(command, exitCode) {
    if (typeof command !== 'string' || !Number.isInteger(exitCode) || /[;&|<>`$\r\n]/.test(command)) return null;
    const normalized = command.trim().replace(/\s+/g, ' ');
    const match = /^(?:(?:uv run |python(?:3|\.exe)? -m )?(pytest|unittest)|((?:npm|pnpm|yarn)(?:\.cmd)? (?:run )?(?:test|build|lint|typecheck))|((?:cargo|go|dotnet)(?:\.exe)? (?:test|build|check))|(node(?:\.exe)? --test)|(ctest(?:\.exe)?))(?=\s|$)/i.exec(normalized);
    if (!match) return null;
    const label = match.slice(1).find(Boolean).toLowerCase().replace(/\.(?:exe|cmd)\b/g, '').replace(' run ', ' ');
    return { key: createHash('sha256').update(normalized).digest('hex'), label, exitCode };
}

function recordCheck(file, toolId, check) {
    const key = createHash('sha256').update(String(toolId)).digest('hex');
    fs.writeFileSync(`${file}.${key}.check.json`, JSON.stringify(check), { mode: 0o600 });
}

function collectedChecks(file, remove = false) {
    const directory = path.dirname(file);
    const prefix = `${path.basename(file)}.`;
    const records = [];
    for (const name of fs.readdirSync(directory)) {
        if (!name.startsWith(prefix) || !/^[a-f0-9]{64}\.check\.json$/.test(name.slice(prefix.length))) continue;
        const entry = path.join(directory, name);
        try {
            if (remove) fs.unlinkSync(entry);
            else records.push({ check: JSON.parse(fs.readFileSync(entry, 'utf8')), time: fs.statSync(entry).mtimeMs });
        } catch (error) { if (error.code !== 'ENOENT') throw error; }
    }
    return records.sort((a, b) => a.time - b.time).map(({ check }) => check);
}

function verificationPayload(records, paths = []) {
    const results = new Map();
    for (const check of records.filter(Boolean)) {
        const prior = results.get(check.key);
        results.set(check.key, { ...check, failed: prior?.failed || check.exitCode !== 0 });
    }
    const latest = [...results.values()];
    if (!latest.length) return {};
    const failed = latest.some((check) => check.exitCode !== 0);
    const recovered = !failed && latest.some((check) => check.failed);
    const verification = failed ? 'failure' : recovered ? 'recovered' : 'success';
    const checks = latest.slice(0, 16).map(({ label, exitCode, failed: previouslyFailed }) =>
        `${label} · exit ${exitCode}${previouslyFailed && exitCode === 0 ? ' (passed on retry)' : ''}`);
    return { verification, checks, trajectory: {
        l0: `Verification: ${latest[0].label}`, l1: `Observed ${latest.length} check${latest.length === 1 ? '' : 's'} (${verification}).`,
        l2: checks.join('\n'), paths, tags: [verification],
    } };
}

module.exports = { clientSettings, codeSymbols, collectedChecks, completionPayload, contextText, projectKey, projectPaths,
    recordCheck, request, verificationCheck, verificationPayload };
