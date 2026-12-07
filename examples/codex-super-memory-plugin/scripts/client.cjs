'use strict';

const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { createHash } = require('node:crypto');

const defaultUrl = 'http://127.0.0.1:19433';

function projectKey(directory) {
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
    const normalized = root.replace(/\\/g, '/').normalize('NFC');
    const identity = process.platform === 'win32' ? normalized.toLowerCase() : normalized;
    return `local-${createHash('sha256').update(identity).digest('hex').slice(0, 32)}`;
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
        context,
    ].filter(Boolean).join('\n\n');
}

module.exports = { clientSettings, contextText, projectKey, request };
