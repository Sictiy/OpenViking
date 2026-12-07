'use strict';

const readline = require('node:readline');
const { clientSettings, request } = require('./client.cjs');

const string = { type: 'string' };
const memoryIdPattern = /^[a-f0-9]{32}$/;
const memoryId = { ...string, pattern: memoryIdPattern.source };
const project = { ...string, description: 'OpenViking project ID from the turn context.' };
const optionalProject = { ...string, description: 'OpenViking project ID. Omit for a global memory.' };
const priority = { type: 'string', enum: ['P0', 'P1', 'P2'] };
const recall = { type: 'object', required: ['project'], properties: {
    project, query: string, queries: { type: 'array', items: string, maxItems: 8 },
    ids: { type: 'array', items: string, maxItems: 8 }, within: string,
    exact: { type: 'array', items: string, maxItems: 8 },
    kind: { type: 'string', enum: ['memory', 'skill', 'resource', 'trajectory', 'experience'] },
    scope: { type: 'string', enum: ['workspace', 'global', 'all'] },
    level: { type: 'string', enum: ['l0', 'l1', 'l2'] }, priority,
    state: { type: 'string', enum: ['all', 'active', 'dormant', 'stale'] },
    sort: { type: 'string', enum: ['relevance', 'newest', 'oldest'] },
    after: { type: 'number' }, before: { type: 'number' },
    offset: { type: 'integer', minimum: 0 },
    limit: { type: 'integer', minimum: 1, maximum: 50 },
    shared_projects: { type: 'array', items: string, maxItems: 20 }, semantic: { type: 'boolean' },
}, additionalProperties: false };
const tools = [
    { name: 'memories_recall', description: 'Search OpenViking project memories or open full details by ID.', inputSchema: recall,
        annotations: { readOnlyHint: true, destructiveHint: false, openWorldHint: false } },
    { name: 'remember', description: 'Save a durable project or global memory when the user explicitly asks.', inputSchema: {
        type: 'object', required: ['l0', 'l1', 'l2'], properties: { project: optionalProject, l0: string, l1: string, l2: string, priority }, additionalProperties: false,
    }, annotations: { readOnlyHint: false, destructiveHint: false, openWorldHint: false } },
    { name: 'set_resident', description: 'Pin or unpin a memory for automatic inclusion when requested by the user.', inputSchema: {
        type: 'object', required: ['id', 'pinned'], properties: { project: optionalProject, id: memoryId, pinned: { type: 'boolean' } }, additionalProperties: false,
    }, annotations: { readOnlyHint: false, destructiveHint: false, idempotentHint: true, openWorldHint: false } },
    { name: 'delete_memory', description: 'Delete a saved memory when requested by the user.', inputSchema: {
        type: 'object', required: ['id'], properties: { project: optionalProject, id: memoryId }, additionalProperties: false,
    }, annotations: { readOnlyHint: false, destructiveHint: true, openWorldHint: false } },
];

function send(id, value) {
    process.stdout.write(`${JSON.stringify({ jsonrpc: '2.0', id, ...value })}\n`);
}

async function handle(message) {
    const { id, method, params } = message;
    if (!Object.hasOwn(message, 'id')) return;
    if (method === 'initialize') {
        const accepted = ['2024-11-05', '2025-03-26', '2025-06-18', '2025-11-25'];
        const protocolVersion = accepted.includes(params?.protocolVersion) ? params.protocolVersion : accepted.at(-1);
        return send(id, { result: { protocolVersion, capabilities: { tools: {} }, serverInfo: { name: 'openviking-super-memory', version: '0.1.0' } } });
    }
    if (method === 'ping') return send(id, { result: {} });
    if (method === 'tools/list') return send(id, { result: { tools } });
    if (method !== 'tools/call') return send(id, { error: { code: -32601, message: 'Unsupported method' } });
    const args = params?.arguments ?? {};
    let action = { memories_recall: 'memories/recall', remember: 'memories' }[params?.name];
    let body = args;
    let httpMethod = 'POST';
    if (typeof args.id === 'string' && memoryIdPattern.test(args.id)) {
        if (params?.name === 'set_resident') {
            action = `memories/${args.id}/resident`;
            body = { project: args.project ?? '', pinned: args.pinned };
            httpMethod = 'PUT';
        } else if (params?.name === 'delete_memory') {
            action = `memories/${args.id}?project=${encodeURIComponent(args.project ?? '')}`;
            body = undefined;
            httpMethod = 'DELETE';
        }
    }
    if (typeof action !== 'string') return send(id, { error: { code: -32602, message: 'Unknown tool or invalid memory ID' } });
    try {
        const settings = clientSettings();
        if (!settings.enabled) throw new Error('Super Memory is disabled');
        if (params.name === 'memories_recall' && args.semantic === undefined) {
            body = { ...args, semantic: settings.semantic };
        }
        const result = await request(settings, action, body, 10000, undefined, httpMethod);
        send(id, { result: { content: [{ type: 'text', text: JSON.stringify(result) }] } });
    } catch (error) {
        const status = /HTTP \d{3}/.exec(error.message)?.[0];
        send(id, { result: { isError: true, content: [{ type: 'text', text: `OpenViking Super Memory request failed${status ? ` (${status})` : ''}. Check the local service and configuration.` }] } });
    }
}

const input = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
input.on('line', (line) => {
    let message;
    try { message = JSON.parse(line); } catch { return send(null, { error: { code: -32700, message: 'Invalid JSON' } }); }
    if (!message || typeof message.method !== 'string') return send(message?.id ?? null, { error: { code: -32600, message: 'Invalid request' } });
    handle(message).catch(() => send(message.id, { error: { code: -32603, message: 'Internal error' } }));
});
