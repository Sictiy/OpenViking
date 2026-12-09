'use strict';

// Run against a disposable launcher instance. Only synthetic chat text is used.
const assert = require('node:assert/strict');
const { EventEmitter, once } = require('node:events');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const Module = require('node:module');
const { spawnSync } = require('node:child_process');

const failedRecallPrompt = '记住：召回暂时失败时也保存本条测试记忆';

function traceFetch(record) {
    const fetch = globalThis.fetch;
    globalThis.fetch = async (url, options) => {
        const endpoint = new URL(url);
        const action = endpoint.pathname.split('/api/v1/super-memory/')[1];
        const body = options.body == null ? undefined : JSON.parse(options.body);
        const response = action === 'turns/begin' && body?.query === failedRecallPrompt
            ? Response.json({ status: 'error' }, { status: 503 }) : await fetch(url, options);
        await record({
            action, search: endpoint.search,
            method: options.method, contentType: options.headers['Content-Type'],
            body,
            status: response.status, result: (await response.clone().json()).result,
        });
        return response;
    };
}

async function main() {
    const codexRoot = path.resolve(process.argv[2] || 'examples/codex-super-memory-plugin');
    const breezellRoot = path.resolve(process.argv[3] || 'examples/breezell-super-memory-plugin');
    const root = fs.mkdtempSync(path.join(os.tmpdir(), 'ov-plugin-smoke-'));
    const config = path.join(root, 'client.json');
    const settings = { url: process.env.OV_SUPER_MEMORY_URL || 'http://127.0.0.1:19439' };
    fs.writeFileSync(config, JSON.stringify(settings));
    process.env.OV_SUPER_MEMORY_CONFIG = config;
    const { clientSettings, projectKey } = require(path.join(codexRoot, 'scripts', 'client.cjs'));
    assert.equal(clientSettings().semantic, true);
    assert.equal(clientSettings({ semantic: false }).semantic, false);
    fs.writeFileSync(config, JSON.stringify({ ...settings, semantic: false }));
    assert.equal(clientSettings().semantic, false);
    assert.equal(clientSettings({ semantic: true }).semantic, true);
    fs.writeFileSync(config, JSON.stringify(settings));
    fs.mkdirSync(path.join(root, '.git'));
    const subdirectory = path.join(root, 'src');
    fs.mkdirSync(subdirectory);
    const project = projectKey(root);
    assert.equal(projectKey(subdirectory), project);
    const traceFile = path.join(root, 'codex-requests.jsonl');
    const codexEnv = { ...process.env, PLUGIN_DATA: path.join(root, 'hook-state'), OV_SUPER_MEMORY_SMOKE_TRACE: traceFile };
    const run = (script, input) => {
        const result = spawnSync(process.execPath, ['--require', __filename, path.join(codexRoot, 'scripts', script)], {
            input, env: codexEnv, encoding: 'utf8', timeout: 20000,
        });
        assert.equal(result.status, 0, result.stderr || result.error?.message);
        return result.stdout;
    };
    const hook = (hook_event_name, turn_id, fields) => JSON.parse(run('turn-hook.cjs', JSON.stringify({
        hook_event_name, turn_id, session_id: 'fixture-codex', cwd: subdirectory, ...fields,
    })));
    const codexRequests = () => fs.readFileSync(traceFile, 'utf8').trim().split('\n').map(JSON.parse);
    const mcp = (messages) => run('memory-mcp.cjs', messages.map((message, id) =>
        JSON.stringify({ jsonrpc: '2.0', id, ...message }) + '\n').join('')).trim().split('\n').map(JSON.parse);
    const call = (name, args) => ({ method: 'tools/call', params: { name, arguments: args } });
    const toolResult = ({ result, error }) => {
        assert(!error && result && !result.isError, JSON.stringify(error ?? result));
        return JSON.parse(result.content[0].text);
    };

    const wire = new EventEmitter();
    const breezellRequests = [];
    let holdNextBegin;
    traceFetch(async (entry) => {
        breezellRequests.push(entry);
        const hold = entry.action === 'turns/begin' && holdNextBegin;
        if (hold) holdNextBegin = undefined;
        wire.emit(entry.action, entry);
        if (hold) await hold;
    });
    const nextRequest = async (action) => {
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(new Error(`Missing ${action} request`)), 10000);
        try { return (await once(wire, action, { signal: controller.signal }))[0]; }
        finally { clearTimeout(timer); }
    };

    const handlers = {};
    const messages = [];
    const childMessages = [];
    const errors = [];
    const disposable = { dispose() {} };
    const folder = { uri: { scheme: 'file', fsPath: root } };
    const tab = (name) => ({ input: { uri: { scheme: 'file', fsPath: path.join(subdirectory, name) } } });
    const mock = {
        workspace: { workspaceFolders: [folder], getConfiguration: () => ({ get: () => undefined }),
            getWorkspaceFolder: (uri) => uri.fsPath.startsWith(root + path.sep) ? folder : undefined,
            asRelativePath: (uri) => path.relative(root, uri.fsPath).replace(/\\/g, '/') },
        window: { tabGroups: { all: [{ tabs: [tab('open.js'), tab('other.js')] }] },
            createOutputChannel: () => ({ ...disposable, appendLine: (line) => errors.push(line) }) },
        commands: { registerCommand: () => disposable },
        breezell: { chat: {
            registerSendHandler(callback) { handlers.send = callback; return disposable; },
            onDidStartTurn(callback) { handlers.start = callback; return disposable; },
            onDidFinishTurn(callback) { handlers.finish = callback; return disposable; },
            async conversationOfTurn(turnId) { return turnId.startsWith('child-') ? 'fixture-child' : 'fixture-breezell'; },
            async getConversation(id) {
                return id === 'fixture-child'
                    ? { subagent: { leadConversationId: 'fixture-breezell' }, messages: [...childMessages] }
                    : { messages: [...messages] };
            },
        }, tools: { register(name, tool) { handlers[name] = tool; return disposable; } } },
    };
    const load = Module._load;
    try {
        Module._load = function (specifier, ...args) { return specifier === 'vscode' ? mock : load.call(this, specifier, ...args); };
        require(path.join(breezellRoot, 'extension.cjs')).activate({ subscriptions: [] });
    } finally { Module._load = load; }

    const fromCodex = '朔风构建文件固定命名为 nord-build.zip';
    const codexPrompt = `记住：${fromCodex}`;
    assert(hook('UserPromptSubmit', 'codex-1', { prompt: codexPrompt }).hookSpecificOutput);
    assert.equal(codexRequests().find((entry) => entry.action === 'turns/begin').body.semantic, true);
    const childScope = hook('SubagentStart', 'codex-1', { agent_id: 'fixture-child' });
    assert(childScope.hookSpecificOutput.additionalContext.includes(project));
    assert.deepEqual(hook('PostToolUse', 'codex-1', {
        tool_name: 'apply_patch', tool_input: { command: '*** Update File: open.js\n+function trackedSymbol() {}\n*** Add File: ../../outside.js' },
        tool_response: 'Success. Updated the following files:\nM open.js',
    }), {});
    assert.deepEqual(hook('Stop', 'codex-1', { last_assistant_message: '已记住该项目约定。' }), {});
    const codexComplete = codexRequests().find((entry) => entry.action === 'turns/complete');
    assert.equal(codexComplete.body.candidates[0].l2, fromCodex);
    const breezellQuery = await handlers.send({ conversationId: 'fixture-breezell', text: fromCodex });
    assert(breezellQuery.context.includes(fromCodex), breezellQuery.context);
    assert.match(breezellQuery.context, /ov_memories_recall.*spawn_subagent\.task or launch_analysis\.instruction/s);

    const fromBreezell = '白松预览模式固定使用 willow-preview 配置';
    const prompt = `记住：${fromBreezell}`;
    const send = { conversationId: 'fixture-breezell', text: prompt, attachments: ['notes.md', 'src/open.js', 'notes.md'] };
    const held = Promise.withResolvers();
    holdNextBegin = held.promise;
    const firstRequest = nextRequest('turns/begin');
    const firstSend = handlers.send(send);
    let firstBegin;
    let secondBegin;
    try {
        firstBegin = await firstRequest;
        assert((await handlers.send(send)).context);
        secondBegin = breezellRequests.at(-1);
    } finally { held.resolve(); }
    assert((await firstSend).context);
    assert.equal(firstBegin.body.semantic, true);
    assert.deepEqual(firstBegin.body.recent_turns, [fromCodex]);
    assert.deepEqual(firstBegin.body.open_files, ['notes.md', 'src/open.js', 'src/other.js']);
    assert.deepEqual(secondBegin.body.recent_turns, [fromCodex, prompt]);
    assert.notEqual(firstBegin.result.id, secondBegin.result.id);

    const start = async (turnId, begin, text = prompt) => {
        messages.push({ kind: 'user', text });
        const injected = nextRequest('turns/injected');
        handlers.start({ turnId });
        const receipt = await injected;
        assert.equal(receipt.status, 200);
        assert.deepEqual(receipt.body, { project, thread: begin.body.thread, turn: begin.body.turn, snapshot_id: begin.result.id });
    };
    await start('breezell-1', firstBegin);
    messages.push({ kind: 'assistant', text: '已记住该项目设置。' });
    await start('breezell-2', secondBegin);
    messages.push({ kind: 'assistant', text: '已确认该项目设置。' });
    for (const [turnId, begin, reply] of [
        ['breezell-2', secondBegin, '已确认该项目设置。'], ['breezell-1', firstBegin, '已记住该项目设置。'],
    ]) {
        await handlers.finish({ turnId, outcome: 'completed' });
        const complete = breezellRequests.at(-1);
        assert.equal(complete.action, 'turns/complete');
        assert.equal(complete.status, 200);
        assert.equal(complete.body.turn, begin.body.turn);
        assert.equal(complete.body.snapshot_id, begin.result.id);
        assert.equal(complete.body.candidates[0].l2, fromBreezell);
    }

    // A delegated prompt cannot claim a pending user send whose conversation is unknown.
    await handlers.send({ text: codexPrompt });
    const beforeDelegation = breezellRequests.length;
    childMessages.push({ kind: 'user', text: codexPrompt }, { kind: 'assistant', text: '子任务已完成。' });
    handlers.start({ turnId: 'child-delegated' });
    await handlers.finish({ turnId: 'child-delegated', outcome: 'completed' });
    assert.equal(breezellRequests.length, beforeDelegation);

    const [pinned] = mcp([call('set_resident', { project, id: codexComplete.result.ids[0], pinned: true })]);
    toolResult(pinned);
    const fromChild = '雪松校验使用 cedar-check 配置';
    const childPrompt = `记住：${fromChild}`;
    const childContext = await handlers.send({ conversationId: 'fixture-child', text: childPrompt });
    assert(childContext.context.includes(fromCodex));
    const childBegin = breezellRequests.at(-1);
    childMessages.push({ kind: 'user', text: childBegin.body.query });
    const childReceipt = nextRequest('turns/injected');
    handlers.start({ turnId: 'child-direct' });
    assert.equal((await childReceipt).body.thread, 'breezell:fixture-child');
    childMessages.push({ kind: 'assistant', text: '已记住配置。' });
    await handlers.finish({ turnId: 'child-direct', outcome: 'completed' });
    assert.equal(breezellRequests.at(-1).action, 'turns/complete');
    assert.equal(breezellRequests.at(-1).status, 200);
    assert.equal(breezellRequests.at(-1).body.snapshot_id, childBegin.result.id);
    const childRecall = hook('UserPromptSubmit', 'codex-child-check', { prompt: fromChild });
    assert(childRecall.hookSpecificOutput.additionalContext.includes(fromChild));
    assert.deepEqual(hook('Interrupt', 'codex-child-check', {}), {});
    assert.deepEqual(errors, []);

    const recalled = hook('UserPromptSubmit', 'codex-2', { prompt: fromBreezell });
    assert(recalled.hookSpecificOutput.additionalContext.includes(fromBreezell));
    assert.deepEqual(codexRequests().find((entry) => entry.body?.turn === 'codex-2').body.recent_turns, [codexPrompt, fromChild]);
    assert.deepEqual(codexRequests().find((entry) => entry.body?.turn === 'codex-2').body.touched_paths, ['src/open.js']);
    assert.deepEqual(codexRequests().find((entry) => entry.body?.turn === 'codex-2').body.symbols, ['trackedSymbol']);
    const responses = mcp([
        { method: 'initialize', params: { protocolVersion: '2025-11-25' } }, { method: 'tools/list' },
        call('memories_recall', { project, query: fromBreezell }),
    ]);
    assert.equal(codexRequests().at(-1).body.semantic, true);
    const [lexicalRecall] = mcp([call('memories_recall', { project, query: fromBreezell, semantic: false })]);
    assert(JSON.stringify(toolResult(lexicalRecall)).includes(fromBreezell));
    assert.equal(codexRequests().at(-1).body.semantic, false);
    const token = { isCancellationRequested: false, onCancellationRequested: () => disposable };
    for (const input of [{ query: fromBreezell }, { query: fromBreezell, semantic: false }]) {
        const result = await handlers.ov_memories_recall.invoke(input, token);
        assert.equal(typeof result, 'string');
        assert(result.includes(fromBreezell));
        assert.equal(breezellRequests.at(-1).body.semantic, input.semantic ?? true);
    }
    const toolNote = { l0: 'Breezell MCP fixture', l1: 'Breezell MCP fixture', l2: 'Breezell MCP fixture' };
    const toolMemory = JSON.parse(await handlers.ov_remember.invoke(toolNote, token));
    assert.equal(breezellRequests.at(-1).body.project, project);
    const pinnedTool = JSON.parse(await handlers.ov_set_resident.invoke({ id: toolMemory.id, pinned: true }, token));
    assert.equal(pinnedTool.resident, true);
    assert.deepEqual(JSON.parse(await handlers.ov_delete_memory.invoke({ id: toolMemory.id }, token)), { deleted: true });
    const tools = responses.find((line) => line.id === 1).result.tools;
    const recall = tools.find((tool) => tool.name === 'memories_recall').inputSchema.properties;
    for (const field of ['exact', 'kind', 'sort', 'after', 'before', 'offset', 'shared_projects', 'semantic']) assert(recall[field], field);
    assert(recall.state.enum.includes('stale'));
    for (const name of ['remember', 'set_resident']) {
        assert(!tools.find((tool) => tool.name === name).inputSchema.required.includes('project'));
    }
    const deletion = tools.find((tool) => tool.name === 'delete_memory');
    assert.deepEqual(deletion.inputSchema.required, ['id']);
    assert.equal(deletion.inputSchema.properties.id.pattern, '^[a-f0-9]{32}$');
    assert.equal(deletion.annotations.destructiveHint, true);
    assert(JSON.stringify(toolResult(responses.find((line) => line.id === 2))).includes(fromBreezell));

    const globalNote = 'Synthetic global smoke test entry';
    const [saved] = mcp([call('remember', { l0: globalNote, l1: globalNote, l2: globalNote })]);
    const { id } = toolResult(saved);
    assert.match(id, /^[a-f0-9]{32}$/);
    assert(!Object.hasOwn(codexRequests().at(-1).body, 'project'));
    const [deleted] = mcp([call('delete_memory', { id })]);
    assert.deepEqual(toolResult(deleted), { deleted: true });
    const deleteRequest = codexRequests().at(-1);
    assert.equal(deleteRequest.action, `memories/${id}`);
    assert.equal(deleteRequest.search, '?project=');
    assert.equal(deleteRequest.method, 'DELETE');
    assert.equal(deleteRequest.body, undefined);
    assert.equal(deleteRequest.contentType, undefined);
    for (const exit of [1, 0]) hook('PostToolUse', 'codex-2', {
        tool_name: 'Bash', tool_use_id: `test-${exit}`,
        tool_input: { command: 'npm test -- --fixture' }, tool_response: { exit_code: exit },
    });
    hook('PostToolUse', 'codex-2', { tool_name: 'Bash', tool_use_id: 'unverified',
        tool_input: { command: 'npm run build' }, tool_response: 'Build passed.' });
    hook('Stop', 'codex-2', { last_assistant_message: 'The checks completed.' });
    assert.equal(codexRequests().at(-1).body.verification, 'recovered');
    assert.deepEqual(codexRequests().at(-1).body.checks, ['npm test · exit 0 (passed on retry)']);

    const antigravityRoot = path.resolve('dist/super-memory/antigravity/openviking-super-memory');
    const transcriptPath = path.join(root, 'brain', 'fixture-antigravity', '.system_generated', 'logs', 'transcript_full.jsonl');
    fs.mkdirSync(path.dirname(transcriptPath), { recursive: true });
    fs.writeFileSync(transcriptPath, '');
    const antigravityHook = (hookEventName, lastUserInput, fields, expectedError = '') => {
        const result = spawnSync(process.execPath, ['--require', __filename, path.join(antigravityRoot, 'scripts/turn-hook.cjs')], {
            env: codexEnv, encoding: 'utf8', timeout: 20000, input: JSON.stringify({
                hookEventName, lastUserInput, cwd: subdirectory, conversationId: 'fixture-antigravity', transcriptPath, ...fields,
            }),
        });
        assert.equal(result.status, 0, result.stderr || result.error?.message);
        assert.equal(result.stderr.trim(), expectedError);
        return JSON.parse(result.stdout);
    };
    const fromAntigravity = '青枫校验任务固定使用 maple-validation 配置';
    const antigravityPrompt = `记住：${fromAntigravity}`;
    const before = antigravityHook('PreInvocation', antigravityPrompt, { invocationNum: 0 });
    assert(before.injectSteps[0].systemMessage.systemMessage.includes(fromCodex));
    assert.deepEqual(antigravityHook('PreInvocation', antigravityPrompt, { invocationNum: 1 }), {});
    assert.deepEqual(antigravityHook('PostInvocation', antigravityPrompt, { invocationNum: 1 }), {});
    assert.equal(codexRequests().at(-1).action, 'turns/injected');
    assert.deepEqual(antigravityHook('PostToolUse', antigravityPrompt, { toolCall: { name: 'read_file', args: { Path: path.join(subdirectory, 'open.js') } } }), {});
    assert.equal(antigravityHook('Stop', antigravityPrompt, { fullyIdle: true, terminationReason: 'NO_TOOL_CALL' }).decision, 'allow');
    const [fromAntigravityResult] = mcp([call('memories_recall', { project, query: fromAntigravity })]);
    assert(toolResult(fromAntigravityResult).items.some((item) => item.l2 === fromAntigravity || item.l1 === fromAntigravity));

    const otherPrompt = '执行校验';
    antigravityHook('PreInvocation', otherPrompt, { invocationNum: 2 });
    assert.deepEqual(codexRequests().at(-1).body.recent_turns, [antigravityPrompt]);
    assert.deepEqual(codexRequests().at(-1).body.touched_paths, ['src/open.js']);
    antigravityHook('PostToolUse', otherPrompt, { stepIdx: 8, toolCall: { id: 'test-tool', name: 'run_command', args: { CommandLine: 'pytest -q' } } });
    fs.appendFileSync(transcriptPath, [
        { type: 'GENERIC', status: 'DONE', step_index: 8, content: 'Created At: fixture\nCompleted At: fixture\nCommand exited with code 0.\n\nCommand output:\nprivate test output' },
        { type: 'PLANNER_RESPONSE', source: 'MODEL', content: '校验通过。' },
    ].map(JSON.stringify).join('\n') + '\n');
    antigravityHook('Stop', otherPrompt, { fullyIdle: false, terminationReason: 'NO_TOOL_CALL' });
    assert.equal(codexRequests().at(-1).action, 'turns/begin');
    antigravityHook('Stop', otherPrompt, { fullyIdle: true, terminationReason: 'NO_TOOL_CALL' });
    assert.deepEqual(codexRequests().at(-1).body.messages, [
        { role: 'user', content: otherPrompt }, { role: 'assistant', content: '校验通过。' },
    ]);
    assert.deepEqual(codexRequests().at(-1).body.checks, ['pytest · exit 0']);
    assert.equal(codexRequests().at(-1).body.trajectory.l2, 'pytest · exit 0');
    const cancelled = '记住：取消的回合不应保存';
    antigravityHook('PreInvocation', cancelled, { invocationNum: 3 });
    antigravityHook('Stop', cancelled, { fullyIdle: true, terminationReason: 'USER_CANCELED' });
    assert.equal(codexRequests().at(-1).action, 'turns/reverse');
    const failedCodex = hook('UserPromptSubmit', 'codex-unavailable', { prompt: failedRecallPrompt });
    assert.match(failedCodex.systemMessage, /unavailable/);
    assert.deepEqual(hook('Stop', 'codex-unavailable', {}), {});
    assert.equal(codexRequests().at(-1).body.snapshot_id, undefined);
    assert.equal(codexRequests().at(-1).status, 200);

    const failedBreezell = await handlers.send({ conversationId: 'fixture-breezell', text: failedRecallPrompt });
    assert(failedBreezell.context.includes(project));
    messages.push({ kind: 'user', text: failedRecallPrompt });
    handlers.start({ turnId: 'breezell-unavailable' });
    await handlers.finish({ turnId: 'breezell-unavailable', outcome: 'completed' });
    assert.equal(breezellRequests.at(-1).body.snapshot_id, undefined);
    assert.equal(breezellRequests.at(-1).action, 'turns/complete');
    assert.equal(breezellRequests.at(-1).status, 200);
    antigravityHook('PreInvocation', failedRecallPrompt, { invocationNum: 4 },
        'OpenViking Super Memory recall failed. The completed turn can still be saved.');
    antigravityHook('Stop', failedRecallPrompt, { fullyIdle: true, terminationReason: 'NO_TOOL_CALL' });
    assert.equal(codexRequests().at(-1).body.snapshot_id, undefined);
    assert.equal(codexRequests().at(-1).status, 200);

    const breezellCheckPrompt = '运行构建检查';
    await handlers.send({ conversationId: 'fixture-breezell', text: breezellCheckPrompt });
    await start('breezell-verify', breezellRequests.at(-1), breezellCheckPrompt);
    const terminal = '---\npid: 99\ncommand: "npm run build"\nrunning_for_ms: 5\n---\nprivate output\n---\nexit_code: 1\nelapsed_ms: 5\n---\n';
    messages.push({ kind: 'tool', name: 'run_terminal_cmd', result: terminal, resultLength: terminal.length, status: 'done' });
    messages.push({ kind: 'assistant', text: 'Build failed.' });
    await handlers.finish({ turnId: 'breezell-verify', outcome: 'completed' });
    assert.equal(breezellRequests.at(-1).body.verification, 'failure');
    assert.deepEqual(breezellRequests.at(-1).body.checks, ['npm build · exit 1']);
    console.log('PASS shared recall, file hints, delegated context, explicit saves after recall failures, cancellation and tools');
}

if (require.main === module) main().catch((error) => { console.error(error); process.exitCode = 1; });
else if (process.env.OV_SUPER_MEMORY_SMOKE_TRACE) {
    traceFetch((entry) => fs.appendFileSync(process.env.OV_SUPER_MEMORY_SMOKE_TRACE, `${JSON.stringify(entry)}\n`));
}
