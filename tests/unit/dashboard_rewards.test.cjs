const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const dashboard = fs.readFileSync(path.join(__dirname, '../../src/xian/dashboard/static/index.html'), 'utf8');
const scripts = Array.from(dashboard.matchAll(/<script>([\s\S]*?)<\/script>/g), match => match[1]);
const recipient = 'a'.repeat(64);
const validator = 'b'.repeat(64);

const nextTurn = () => new Promise(resolve => setImmediate(resolve));

function openExplorer(route, respond) {
    const elements = new Map();
    function element(id) {
        if (!elements.has(id)) {
            elements.set(id, {
                listeners: new Map(),
                addEventListener(type, listener) { this.listeners.set(type, listener); },
                classList: { add() {}, remove() {}, toggle() {} },
                dataset: {},
                setAttribute(key, value) { this[key] = value; },
                scrollIntoView() {},
                style: {},
            });
        }
        return elements.get(id);
    }
    const handlers = new Map();
    const historyEntries = [];
    const window = { addEventListener: (type, handler) => handlers.set(type, handler) };
    const timers = [];
    const location = new URL(route === null ? '/' : route ? '/explorer/' + route : '/explorer', 'http://localhost');
    vm.runInNewContext(scripts.join('\n'), {
        document: {
            documentElement: { dataset: {} },
            getElementById: element,
            querySelector: element,
            querySelectorAll: selector => {
                const groups = {
                    '.tab': ['tab', ['dashboard', 'explorer']],
                    '[data-explorer-view]': ['explorerView', ['blocks', 'contracts', 'addresses', 'events']],
                };
                if (!groups[selector]) return [];
                const [attribute, names] = groups[selector];
                return names.map(name => {
                    const control = element(name);
                    control.dataset[attribute] = name;
                    return control;
                });
            },
            addEventListener() {},
        },
        window,
        location,
        history: {
            replaceState() {},
            pushState(_state, _title, url) {
                location.href = new URL(url, location).href;
                historyEntries.push(location.pathname);
            },
        },
        URL, URLSearchParams, WebSocket: class {},
        setInterval(fn, ms) { timers.push({fn, ms}); return timers.length; },
        fetch: async url => {
            // Keep dashboard initialization paused after it opens the requested detail page.
            if (route !== null && url.pathname === '/api/config') return new Promise(() => {});
            const response = await respond(url.pathname);
            return { ok: true, json: async () => response };
        },
    });
    return { element, timers, location, historyEntries, popstate: handlers.get('popstate') };
}

async function renderExplorer(route, response) {
    const { element } = openExplorer(route, pathname => {
        assert.equal(pathname, `/api/${route}`);
        return response;
    });
    await nextTurn();
    const detail = element('explorer-detail');
    return detail.innerHTML;
}

test('shows native predecessor and execution roots without empty hash fields', async () => {
    const height = '12';
    const predecessor = 'A'.repeat(64);
    const parentRoot = 'B'.repeat(64);
    const executionRoot = 'C'.repeat(64);
    const { element } = openExplorer(`block/${height}`, pathname => {
        if (pathname === `/api/block/${height}`) return {
            block_id: { hash: 'D'.repeat(64) },
            block: { header: {
                height, app_hash: parentRoot, last_block_id: { hash: predecessor },
            } },
        };
        assert.equal(pathname, `/api/block_results/${height}`);
        return { height, app_hash_hex: executionRoot };
    });
    await nextTurn();
    const html = element('explorer-detail').innerHTML;
    assert.match(html, /href="\/explorer\/block\/11"/);
    assert.match(html, new RegExp(`Previous App Hash<\\/span><span class="data-val">${parentRoot}`));
    assert.match(html, new RegExp(`Execution App Hash<\\/span><span class="data-val">${executionRoot}`));
    assert.doesNotMatch(html, /Consensus Hash|Data Hash|Last Commit Hash/);
});

test('writes block numbers in English whatever the language of the browser', async () => {
    assert.equal((1234.5).toLocaleString(), '1.234,5', 'run with LC_ALL=de_DE.UTF-8');
    const { element } = openExplorer('block/1234567', pathname => pathname.startsWith('/api/block/')
        ? { block_id: {}, block: { header: { height: '1234567', last_block_id: {} } } }
        : { height: '1234567' });
    await nextTurn();
    const html = element('explorer-detail').innerHTML;
    for (const height of ['1,234,566', '1,234,567', '1,234,568']) assert.ok(html.includes(height), height);
});

function renderTransaction(receipt) {
    return renderExplorer(`tx/${'c'.repeat(64)}`, {
        height: '1',
        tx_result: { code: receipt.status, data_decoded: receipt },
    });
}

test('says why the node has no such block or transaction', async () => {
    for (const [route, id] of [['block', '99'], ['tx', recipient]]) {
        const { element } = openExplorer(`${route}/${id}`, () => ({
            error: { code: -32603, message: 'Internal error', data: `${route} (${id}) not <found>` },
        }));
        await nextTurn();
        await nextTurn();
        assert.match(element('explorer-detail').innerHTML, new RegExp(`Error: ${route} \\(${id}\\) not &lt;found&gt;`));
    }
});

test('opens on an address that is not valid UTF-8', async () => {
    const { element } = openExplorer('contract/%E0%A4', () => ({ error: 'no such contract' }));
    await nextTurn();
    await nextTurn();
    assert.match(element('explorer-detail').innerHTML, /no such contract/);
});

test('shows exact delegation pool credits and developer rewards from receipt records', async () => {
    const html = await renderTransaction({
        status: 0,
        rewards: { delegator_pool_reward: { validators: { __fixed__: '0.5' } } },
        reward_records: [
            { type: 'delegator_pool_reward', recipient_key: 'validators', validator_key: validator, value: { __fixed__: '0.123456789012345678901234567891' } },
            { type: 'developer_reward', recipient_key: recipient, source_contract: 'con_tea', value: { __fixed__: '0.25' } },
        ],
    });
    assert.match(html, /Delegator Pool/);
    assert.match(html, /href="\/explorer\/contract\/validators"/);
    assert.match(html, new RegExp(`href="/explorer/address/${validator}"`));
    assert.match(html, />0\.123456789012345678901234567891</);
    assert.match(html, /Developer/);
    assert.match(html, /href="\/explorer\/contract\/con_tea"/);
    assert.match(html, new RegExp(`href="/explorer/address/${recipient}"`));
    assert.match(html, />0\.25</);
    assert.doesNotMatch(html, />0\.5</);
});

test('shows grouped rewards on a failed legacy transaction', async () => {
    const html = await renderTransaction({
        status: 1,
        rewards: { validator_reward: { [recipient]: { __fixed__: '0.125' } }, developer_reward: {} },
        reward_records: [],
    });
    assert.match(html, /Failed \(code 1\)/);
    assert.match(html, />Validator</);
    assert.match(html, />0\.125</);
    assert.doesNotMatch(html, />Developer</);
});

test('keeps older array rewards including zero and unspecified amounts', async () => {
    const html = await renderTransaction({
        status: 0,
        rewards: [{ key: recipient, value: 0 }, { [validator]: '0.25' }, { key: 'unknown' }],
    });
    assert.match(html, new RegExp(`href="/explorer/address/${recipient}"`));
    assert.match(html, />0<\/td>/);
    assert.match(html, new RegExp(`href="/explorer/address/${validator}"`));
    assert.match(html, />0\.25<\/td>/);
    assert.match(html, /href="\/explorer\/address\/unknown"[^>]*>unknown<\/a><\/td><td[^>]*>—<\/td>/);
});

test('omits the rewards section for an unpaid transaction', async () => {
    const html = await renderTransaction({ status: 0, rewards: null, reward_records: null });
    assert.match(html, /Transaction Result/);
    assert.doesNotMatch(html, />Rewards</);
});

test('shows exact indexed reward totals in address and contract summaries', async () => {
    const summary = { total_rewards: { __fixed__: '0.123456789012345678901234567891' } };
    const addressHtml = await renderExplorer(`address/${recipient}`, { available: true, developer_rewards: summary });
    const contractHtml = await renderExplorer('contract/con_tea', { summary });
    assert.match(addressHtml, /Developer Rewards<\/span><span class="data-val">0\.123456789012345678901234567891</);
    assert.match(contractHtml, /Generated Rewards<\/span><span class="data-val">0\.123456789012345678901234567891</);
});

test('restores the explorer tab from the history URL while dropping a stale block result', async () => {
    let finishBlock;
    const pendingBlock = new Promise(resolve => { finishBlock = resolve; });
    const requests = [];
    const { element, location, historyEntries, popstate } = openExplorer('block/3', pathname => {
        requests.push(pathname);
        if (pathname === '/api/block/3') return pendingBlock;
        if (pathname === '/api/block_results/3') return { txs_results: [] };
        return { items: [] };
    });
    assert.match(element('explorer-detail').innerHTML, /Loading block 3/);

    location.pathname = '/explorer/contracts';
    popstate({ state: { view: 'list' } });
    finishBlock({ block: { header: { height: '3' } } });
    await nextTurn();

    assert.equal(element('explorer')['aria-current'], 'page');
    assert.equal(element('dashboard')['aria-current'], 'false');
    assert.equal(element('contracts')['aria-pressed'], 'true');
    assert.equal(element('blocks')['aria-pressed'], 'false');
    assert.deepEqual(historyEntries, []);
    assert.ok(requests.includes('/api/contracts'));
    assert.equal(element('explorer-detail').innerHTML, '');
    assert.equal(element('explorer-list').style.display, '');
});

test('links the block height and canonical transaction hash in explorer tables', async () => {
    const { element, location, popstate } = openExplorer('', pathname => {
        if (pathname === '/api/status') return { sync_info: { latest_block_height: '12' } };
        if (pathname === '/api/blockchain') return { block_metas: [
            { header: { height: '12' }, block_id: { hash: validator }, num_txs: 2 },
            { header: { height: '11' }, block_id: { hash: validator } },
        ] };
        if (pathname === '/api/block/12') return {
            block: { header: { height: '12' } },
            decoded_txs: [{ tx_hash: recipient }, {}],
        };
        if (pathname === '/api/block_results/12') return { txs_results: [] };
        throw new Error('Unexpected request ' + pathname);
    });
    await nextTurn();
    const blocks = element('explorer-blocks').innerHTML;
    assert.match(blocks, /<a href="\/explorer\/block\/12"[^>]*>12<\/a><\/td>\s*<td>2<\/td>/);
    assert.match(blocks, /<a href="\/explorer\/block\/11"[^>]*>11<\/a><\/td>\s*<td>0<\/td>/);
    location.pathname = '/explorer/block/12';
    popstate({});
    await nextTurn();
    const detail = element('explorer-detail').innerHTML;
    assert.match(detail, new RegExp('<a [^>]*href="/explorer/tx/' + recipient + '"[^>]*>'));
    assert.match(detail, /<td>2<\/td>/);
    assert.doesNotMatch(detail, /href="\/explorer\/tx\/(null|undefined)"/);
});

test('links what the chain itself changed to its block', async () => {
    const row = { tx_hash: 'SYSTEM_12', contract: 'validators', event: 'ValidatorJailed', block_height: 12 };
    const { element } = openExplorer('events', () => ({ available: true, items: [row] }));
    await nextTurn();
    await nextTurn();
    const events = element('explorer-events').innerHTML;
    assert.match(events, /<tr class="clickable" href="\/explorer\/block\/12"/);
    assert.doesNotMatch(events, /explorer\/tx/);

    const history = await renderExplorer('address/sys', { available: true, transactions: [row, { tx_hash: recipient }] });
    assert.match(history, /<a [^>]*href="\/explorer\/block\/12"[^>]*>SYSTEM_12<\/a>/);
    assert.match(history, new RegExp('<tr class="clickable" href="/explorer/tx/' + recipient + '"'));
    assert.doesNotMatch(history, /explorer\/tx\/SYSTEM/);
});

test('renders genesis as contract provenance and links a real creation receipt', async () => {
    const genesis = await renderExplorer('contract/token_factory', {
        summary: { last_tx_hash: 'GENESIS', submitted_at_block: 0 },
    });
    assert.match(genesis, /Creation Tx<\/span><span class="data-val">Chain genesis<\/span>/);
    assert.doesNotMatch(genesis, /href="\/explorer\/(tx\/GENESIS|block\/0)"/);

    const deployed = await renderExplorer('contract/con_tea', {
        summary: { last_tx_hash: recipient, submitted_at_block: 12 },
    });
    assert.ok(deployed.includes('href="/explorer/tx/' + recipient + '"'));
    assert.ok(deployed.includes('href="/explorer/block/12"'));
});

test('lists the state variables of a contract', async () => {
    const page = await renderExplorer('contract/con_token', {
        name: 'con_token', variables: { variables: ['owner'], hashes: ['balances', 'approvals'] },
    });
    assert.match(page, /State Variables \(3\)/);
    for (const name of ['owner', 'balances', 'approvals']) assert.match(page, new RegExp(`>${name}<`));
    assert.doesNotMatch(await renderExplorer('contract/con_empty', {
        name: 'con_empty', variables: { variables: [], hashes: [] },
    }), /State Variables/);
    assert.doesNotMatch(await renderExplorer('contract/con_missing', { name: 'con_missing', variables: null }), /State Variables/);
});

test('shows the indexed genesis entry without a transaction link in address history', async () => {
    const html = await renderExplorer('address/sys', {
        available: true,
        transactions: [{ tx_hash: 'GENESIS', block_height: 0 }],
    });
    assert.match(html, /<tr><td>—<\/td><td>Chain genesis<\/td>/);
    assert.doesNotMatch(html, /href="\/explorer\/tx\/GENESIS"/);
});

test('search reads a scalar state key directly instead of opening a contract with that name', async () => {
    const calls = [];
    const { element } = openExplorer('contract/con_tea', path => {
        calls.push(path);
        if (path.startsWith('/api/contract/')) return { name: path.split('/').pop() };
        return { response: { code: 0, info: 'int', value: 0 } };
    });
    await nextTurn();
    calls.length = 0;
    element('search-input').value = 'con_tea.total';
    await element('search-btn').listeners.get('click')();
    await nextTurn();
    assert.deepEqual(calls, ['/api/abci_query/get/con_tea.total']);
    const detail = element('explorer-detail').innerHTML;
    assert.match(detail, /<span>State: con_tea.total<\/span>/);
    assert.match(detail, />0</);
});

test('both state controls distinguish RPC and ABCI failures from missing state', async () => {
    for (const [result, message] of [
        [{ response: { code: 1, log: 'State unavailable' } }, /State unavailable/],
        [{ response: { code: 1 } }, /ABCI query failed/],
        [{ error: { code: -32603, message: 'RPC failed' } }, /Error: RPC failed/],
        [{ response: { code: 0, value: null } }, /No state found|key not found/],
        [{ response: { code: 0, value: { enabled: false } } }, /enabled.*false/],
        [{ value: 'ready' }, /ready/],
    ]) {
        const { element } = openExplorer('contract/con_tea', () => result);
        await nextTurn();
        for (const name of ['search', 'state']) {
            element(name + '-input').value = 'con_tea.balances:bob';
            await element(name + '-btn').listeners.get('click')();
            const output = name === 'state' ? element('state-result').textContent
                : element('explorer-detail').innerHTML;
            assert.match(output, message);
        }
    }
});

test('a late transaction lookup cannot navigate away from another search', async () => {
    const slow = Promise.withResolvers();
    const { element, location } = openExplorer('contract/con_tea', path =>
        path === '/api/tx/' + recipient ? slow.promise : { response: { value: 'latest value' } });
    await nextTurn();
    element('search-input').value = recipient;
    const first = element('search-btn').listeners.get('click')();
    assert.match(element('explorer-detail').innerHTML, /Loading transaction/);
    element('search-input').value = 'con_tea.total';
    await element('search-btn').listeners.get('click')();
    slow.resolve({ hash: recipient });
    await first;
    assert.equal(location.pathname, '/explorer/contract/con_tea');
    assert.match(element('explorer-detail').innerHTML, /latest value/);
});

test('late state replies cannot replace newer results in either control', async () => {
    for (const name of ['search', 'state']) {
        const slow = Promise.withResolvers();
        const { element } = openExplorer('contract/con_tea', path =>
            path.endsWith('first') ? slow.promise : { response: { value: 'latest value' } });
        await nextTurn();
        element(name + '-input').value = 'con_tea.balances:first';
        const first = element(name + '-btn').listeners.get('click')();
        if (name === 'search') assert.match(element('explorer-detail').innerHTML, /Loading state con_tea.balances:first/);
        element(name + '-input').value = 'con_tea.balances:second';
        await element(name + '-btn').listeners.get('click')();
        slow.resolve({ response: { value: 'stale value' } });
        await first;
        const output = name === 'state' ? element('state-result').textContent
            : element('explorer-detail').innerHTML;
        assert.match(output, /latest value/);
    }
});

test('switches explorer categories when search opens an address, contract, or transaction', async () => {
    let contractReads = 0;
    const { element, location } = openExplorer('', pathname => {
        if (pathname === '/api/status') return { sync_info: { latest_block_height: '12' } };
        if (pathname === '/api/blockchain') return { block_metas: [] };
        if (pathname === '/api/tx/' + recipient) return { error: 'transaction not found' };
        if (pathname === '/api/address/' + recipient) return { available: true };
        if (pathname === '/api/tx/' + 'e'.repeat(64)) return {};
        if (pathname === '/api/address/' + 'e'.repeat(64)) return { available: false };
        if (pathname === '/api/contract/con_tea') {
            contractReads++;
            return { name: 'con_tea' };
        }
        if (pathname === '/api/block/2') return { block_id: {}, block: { header: { height: '2' } } };
        if (pathname === '/api/block_results/2') return { height: '2' };
        if (pathname === '/api/tx/' + validator) return { hash: validator, tx_result: {} };
        throw new Error('Unexpected request ' + pathname);
    });
    await nextTurn();
    for (const [query, route, selected] of [
        ['2', 'block/2', 'blocks'],
        [recipient, 'address/' + recipient, 'addresses'],
        ['e'.repeat(64), 'address/' + 'e'.repeat(64), 'addresses'],
        ['con_tea', 'contract/con_tea', 'contracts'],
        [validator, 'tx/' + validator, 'blocks'],
    ]) {
        element('search-input').value = query;
        await element('search-btn').listeners.get('click')();
        await nextTurn();
        assert.equal(location.pathname, '/explorer/' + route);
        const categories = ['blocks', 'contracts', 'addresses', 'events'];
        assert.deepEqual(categories.filter(name => element(name)['aria-pressed'] === 'true'), [selected]);
    }
    assert.equal(contractReads, 1);
});

async function overview(data) {
    const { element, timers } = openExplorer(null, path => data[path.slice(5)] || {});
    await nextTurn();
    return {
        html: id => element(id).innerHTML,
        status: () => element('status-text').textContent,
        freshness: () => element('last-refresh').textContent,
        async poll(elapsed = Infinity) {
            for (const {fn, ms} of timers) if (ms <= elapsed) await fn();
            await nextTurn();
        },
    };
}

test('displays native readiness, signer observations, peers and batch timings', async () => {
    const data = {
        status: {
            sync_info: { latest_block_height: '102', catching_up: false },
            validator_info: { address: 'ABC', voting_power: '7', pub_key: { type: 'ml_dsa_65' } },
            signing: { mode: 'remote', expected: true, session_up: false, expected_since_height: 40,
                last_prevote_height: 101, last_precommit_height: 98, failures_total: 3 },
        },
        consensus: { height: '102' },
        validators: { block_height: '103', validators: [{ address: 'ABC', voting_power: '7' }] },
        net_info: { n_peers: '1', peers: [{ node_info: { moniker: '<alpha>', id: 'public-id' },
            is_outbound: false, remote_addr: '/ip4/127.0.0.1/tcp/4500' }] },
        monitoring: {
            perf: { enabled: true, snapshot: { global_metrics: { tx_native_execute: { avg_ms: 2.5 } } } },
            unconfirmed_txs: { n_txs: '30', total: '54', total_bytes: '4096' },
            bds: { error: 'timeout' },
        },
    };
    const { html, status, poll } = await overview(data);
    assert.equal(status(), 'ready');
    assert.match(html('signing-info'), /Remote/);
    assert.match(html('signing-info'), /Disconnected/);
    assert.match(html('signing-info'), /101[\s\S]*98[\s\S]*3/);
    assert.match(html('validator-set'), /self/);
    assert.match(html('peers-info'), /&lt;alpha&gt;[\s\S]*Inbound[\s\S]*4500/);
    assert.match(html('execution-health'), /54 tx[\s\S]*2.50 ms/);
    assert.match(html('bds-health'), /unavailable/);
    data.consensus = { error: { data: 'consensus has no recent committed block' } };
    data.net_info = { error: 'timeout' };
    data.validators = { error: 'pruned' };
    await poll();
    assert.equal(status(), 'not ready');
    assert.match(html('peers-info'), /unavailable/);
    assert.match(html('validator-set'), /unavailable/);
    assert.doesNotMatch(html('stats-row'), /not listening/);
});

test('replicas have no signing duty, disabled profiling has no empty timings', async () => {
    const { html, status } = await overview({
        status: { sync_info: { latest_block_height: '10', catching_up: true },
            validator_info: null, signing: { mode: 'replica', session_up: false, expected: false } },
        monitoring: { perf: { enabled: false }, bds: { enabled: false } },
    });
    assert.equal(status(), 'syncing');
    assert.match(html('stats-row'), /Replica/);
    assert.match(html('local-validator'), /replica/i);
    assert.doesNotMatch(html('signing-info'), /Disconnected|Failures/);
    assert.doesNotMatch(html('execution-health'), /Finalize Avg|Tx Execute/);
});

test('signing warnings allow activation grace and clear when duty stops', async () => {
    const signing = { mode: 'local', expected: true, expected_since_height: 92,
        last_prevote_height: 0, last_precommit_height: 0, failures_total: 0 };
    const sync = { latest_block_height: '102', catching_up: false };
    const data = { status: { sync_info: sync, signing, validator_info: { address: 'DEF' } },
        net_info: { n_peers: '0', peers: [], listening: true },
        validators: { validators: [{ address: 'DEF', voting_power: '9007199254740993' }] },
        monitoring: { bds: { enabled: true, status: { index_ready: true,
            current_block_height: 102, indexed: { indexed_height: 104 }, spool_pending_count: 7,
            spool_total_bytes: 4096, worker_running: true } } } };
    const { html, status, poll } = await overview(data);
    assert.equal(status(), 'readiness unknown');
    assert.match(html('signing-info'), /Sample height[\s\S]*102/);
    assert.doesNotMatch(html('signing-info'), /No precommit observed/);
    assert.match(html('validator-set'), /Total Power[\s\S]*9007199254740993/);
    assert.match(html('peers-info'), /No peers connected/);
    assert.match(html('bds-health'), /ahead by 2 blocks[\s\S]*7 files[\s\S]*4.00 KiB/);
    sync.latest_block_height = '103';
    await poll();
    assert.match(html('signing-info'), /No precommit observed for 11 heights/);
    signing.expected = false;
    data.status.validator_info = null;
    await poll();
    assert.doesNotMatch(html('signing-info'), /No precommit observed/);
    assert.match(html('stats-row'), /Inactive signer/);
    data.status = { error: 'offline' };
    await poll();
    assert.equal(status(), 'offline');
    assert.doesNotMatch(html('stats-row'), /Inactive signer/);
});

test('keeps exact contract amounts in validator, policy and vote panels', async () => {
    const stake = { __fixed__: '1000.00000000000001' };
    const weight = { __big_int__: '9007199254740993' };
    const { html } = await overview({
        status: { sync_info: { latest_block_height: '70' }, validator_info: { address: 'DEF' } },
        validator_dashboard: {
            local_account: validator,
            local_validator: { total_bond: stake, self_bond: stake, total_delegated: stake,
                total_slashed: stake, power: weight, requested_power: weight },
            policy: { min_self_bond: stake, min_total_bond: stake },
            open_votes: [{ type: 'add', arg: 'candidate', local_vote: 'yes',
                yes_weight: weight, required_yes_weight: weight }],
        },
    });
    for (const id of ['local-validator', 'validator-policy', 'validator-votes']) {
        assert.doesNotMatch(html(id), /\[object Object\]/);
    }
    assert.ok(html('local-validator').includes(stake.__fixed__));
    assert.ok(html('validator-policy').includes(stake.__fixed__));
    assert.ok(html('validator-votes').includes(weight.__big_int__));
    assert.match(html('validator-votes'), /<td>voted<\/td>/);
});

test('a fresh chain on the same RPC replaces the previous head', async () => {
    const data = { status: { node_info: { network: 'old-chain' },
        sync_info: { latest_block_height: '456', latest_block_hash: 'ABCD' } } };
    const { html, poll } = await overview(data);
    assert.match(html('node-info'), /ABCD/);
    data.status = { node_info: { network: 'new-chain' },
        sync_info: { latest_block_height: '2', latest_block_hash: 'DCBA' } };
    await poll();
    assert.match(html('node-info'), /DCBA/);
    assert.doesNotMatch(html('node-info'), /ABCD|456/);
});

test('outage and recovery refresh contract and execution cards on the first status poll', async () => {
    const data = {
        status: { sync_info: { latest_block_height: '8' } },
        validator_dashboard: { policy: { selection_mode: 'manual' } },
        monitoring: { unconfirmed_txs: { total: '12', total_bytes: '140' } },
    };
    const { html, poll, freshness } = await overview(data);
    assert.match(html('validator-policy'), /manual/);
    const saved = { ...data };
    for (const key of Object.keys(data)) data[key] = { error: 'offline' };
    await poll(5000);
    assert.match(freshness(), /last seen/);
    assert.doesNotMatch(html('validator-policy'), /manual/);
    assert.doesNotMatch(html('execution-health'), /12 tx/);
    Object.assign(data, saved);
    await poll(5000);
    assert.match(freshness(), /updated/);
    assert.match(html('validator-policy'), /manual/);
    assert.match(html('execution-health'), /12 tx/);
});
