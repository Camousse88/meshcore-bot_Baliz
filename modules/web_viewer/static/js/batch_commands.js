(() => {
    const byId = (id) => document.getElementById(id);
    const panel = byId('batch-panel');
    const api = panel.dataset.api;
    const form = byId('batch-form');
    const pilot = byId('batch-pilot');
    const search = byId('batch-search');
    const targetList = byId('batch-targets');
    const history = byId('batch-history');
    const start = byId('batch-start');
    const next = byId('batch-continue');
    const error = byId('batch-error');
    let current = null;
    let timer;
    let posting = false;
    let running = false;
    let action = null;
    let historyHasActive = false;
    let countdowns = [];

    const labels = {
        checking_access: 'Checking access',
        access_confirmed: 'Admin access confirmed',
        access_unconfirmed: 'Admin access unconfirmed',
        access_denied: 'Admin access denied',
        sending: 'Sending',
        waiting_cli: 'Waiting for CLI reply',
        checking: 'Checking readback',
        accepted: 'Reply received · no readback',
        verified: 'Verified',
        rejected: 'Rejected by repeater',
        not_sent: 'Not sent',
        no_reply: 'No reply',
        mismatch: 'Readback did not match',
        check_not_sent: 'Readback not sent',
        check_rejected: 'Readback rejected',
        check_no_reply: 'No readback reply',
    };

    function showError(message) {
        error.textContent = message;
        error.classList.toggle('d-none', !message);
    }

    function selected() {
        return [...(targetList?.querySelectorAll('input:checked') || [])];
    }

    function updateStart() {
        start.disabled = posting || running || historyHasActive || !selected().length;
        start.textContent = pilot?.value ? 'Run pilot' : 'Run batch';
    }

    function updatePilot() {
        const previous = pilot.value;
        const selectedTargets = selected();
        pilot.replaceChildren(new Option('No pilot — run the batch directly', ''));
        for (const input of selectedTargets) {
            pilot.add(new Option(input.parentElement.textContent.trim(), input.value));
        }
        pilot.value = selectedTargets.some((input) => input.value === previous) ? previous : '';
        byId('batch-count').textContent = selectedTargets.length + ' selected';
        updateStart();
    }

    targetList?.addEventListener('change', updatePilot);
    pilot?.addEventListener('change', updateStart);
    search?.addEventListener('input', () => {
        const query = search.value.trim().toLowerCase();
        let matches = 0;
        for (const label of targetList.children) {
            const match = label.textContent.toLowerCase().includes(query);
            label.classList.toggle('d-none', !match);
            if (match) matches += 1;
        }
        byId('batch-no-match').classList.toggle('d-none', matches > 0);
    });

    byId('batch-check-add').addEventListener('click', () => {
        const row = byId('batch-check-template').content.firstElementChild.cloneNode(true);
        row.querySelector('button').addEventListener('click', () => row.remove());
        byId('batch-checks').append(row);
        row.querySelector('input').focus();
    });

    async function request(url = api, body) {
        const options = { cache: 'no-store', headers: { 'X-Requested-With': 'XMLHttpRequest' } };
        if (body !== undefined) {
            options.method = 'POST';
            options.headers['Content-Type'] = 'application/json';
            options.body = JSON.stringify(body);
        }
        const response = await fetch(url, options);
        if ([401, 403].includes(response.status)) throw new Error('Admin sign-in required or expired.');
        if (!response.headers.get('Content-Type')?.includes('application/json')) {
            throw new Error('Batch Commands is temporarily unavailable.');
        }
        const data = await response.json();
        if (!response.ok) throw new Error(data.error || 'Batch request failed.');
        return data;
    }

    async function refreshHistory() {
        const data = await request();
        history.replaceChildren(new Option('Recent runs', ''));
        for (const job of data.jobs) {
            const phase = job.phase === 'pilot' ? 'Pilot' : 'Batch';
            history.add(new Option(`#${job.id} · ${phase} · ${job.created_at} UTC`, job.id));
        }
        history.value = current || '';
        const active = data.jobs.find((job) => ['pending', 'processing'].includes(job.status));
        historyHasActive = Boolean(active);
        updateStart();
        return active?.id;
    }

    function updateCountdowns() {
        const now = performance.now();
        for (const { element, deadline, attempt, attempts, seconds } of countdowns) {
            const left = Math.max(0, Math.ceil((deadline - now) / 1000));
            element.textContent = `Attempt ${attempt}/${attempts} · ${left} s left of ${Math.ceil(seconds)} s`;
        }
    }

    setInterval(updateCountdowns, 250);

    function displaySkipped(entries) {
        const rows = byId('batch-skipped-rows');
        rows.replaceChildren();
        for (const entry of entries) {
            const row = rows.insertRow();
            row.insertCell().textContent = entry.target;
            row.insertCell().textContent = entry.line ? `Command ${entry.line}` : 'Admin access';
            const reason = row.insertCell();
            reason.textContent = [labels[entry.status] || entry.status, entry.reason].filter(Boolean).join(' · ');
            reason.className = 'text-break';
        }
        byId('batch-skipped-empty').classList.toggle('d-none', entries.length > 0);
        byId('batch-skipped-table').classList.toggle('d-none', entries.length === 0);
    }

    function display(job) {
        const result = job.result;
        running = ['pending', 'processing'].includes(job.status);
        const phase = job.phase === 'pilot' ? 'Pilot' : 'Batch';
        const statuses = {
            pending: 'Queued',
            processing: 'Running',
            interrupted: 'Interrupted · verify repeater state before starting another run',
            failed: 'Failed',
            pilot_passed: 'Pilot complete · review the replies before running the remaining repeaters',
            paused: 'Paused at the first unconfirmed command or repeater',
            finished: 'Finished',
            finished_with_skips: 'Finished with skipped repeaters',
        };
        const state = job.status === 'completed' ? result.state : job.status;
        const subject = job.phase === 'pilot' ? job.targets[0] : job.targets.length + ' repeaters';
        byId('batch-status').textContent = `${phase} #${job.id} · ${subject} · ${statuses[state] || state}`;
        if (job.error) showError(job.error);
        action = job.continuation;
        next.classList.toggle('d-none', !action);
        next.textContent = action === 'skip' ? 'Skip this repeater and continue' : 'Run remaining repeaters';
        next.disabled = posting;

        const rows = new Map();
        for (const entry of result.rows || []) {
            rows.set(entry.target_key + ':' + entry.line, entry);
        }
        const nodes = [];
        countdowns = [];
        for (const entry of rows.values()) {
            const row = document.createElement('tr');
            const fields = [
                entry.target, entry.line ? entry.line + '. ' + entry.command : 'Admin access',
                labels[entry.status] || entry.status,
                [entry.reply, entry.readback && ('> ' + entry.readback), entry.expected && ('Expected: ' + entry.expected), entry.check_reply].filter(Boolean).join('\n'),
            ];
            for (const [index, value] of fields.entries()) {
                const cell = row.insertCell();
                cell.textContent = value || '—';
                if (index === 1 || index === 3) cell.className = 'font-monospace text-break';
                if (index === 3) cell.style.whiteSpace = 'pre-wrap';
                if (index === 2 && entry.status === 'verified') cell.className = 'text-success fw-semibold';
            }
            if (running && Number.isFinite(entry.wait_until) && Number.isFinite(job.server_time)) {
                const countdown = document.createElement('span');
                countdown.className = 'd-block small text-muted text-nowrap';
                row.cells[2].append(countdown);
                countdowns.push({
                    element: countdown,
                    deadline: performance.now() + (entry.wait_until - job.server_time) * 1000,
                    attempt: entry.attempt,
                    attempts: entry.attempts,
                    seconds: entry.wait_seconds,
                });
            }
            nodes.push(row);
        }
        byId('batch-rows').replaceChildren(...nodes);
        byId('batch-log').classList.toggle('d-none', !nodes.length);
        displaySkipped(result.skipped || []);
        updateCountdowns();
        updateStart();
    }

    async function poll(id) {
        clearTimeout(timer);
        if (!id) return;
        try {
            const job = await request(api + '/' + id);
            if (current !== id) return;
            display(job);
            if (!running) await refreshHistory();
        } catch (err) {
            if (current === id) showError(err.message);
        }
        if (current === id && running) timer = setTimeout(() => poll(id), 2000);
    }

    function open(id) {
        current = id ? Number(id) : null;
        running = Boolean(current);
        action = null;
        countdowns = [];
        byId('batch-log').classList.add('d-none');
        displaySkipped([]);
        next.classList.add('d-none');
        showError('');
        updateStart();
        if (current) {
            history.value = current;
            poll(current);
        }
    }

    async function submit(url, data) {
        if (posting) return;
        posting = true;
        next.disabled = true;
        updateStart();
        showError('');
        try {
            const queued = await request(url, data);
            open(queued.id);
            await refreshHistory();
        } catch (err) {
            showError(err.message);
        } finally {
            posting = false;
            next.disabled = false;
            updateStart();
        }
    }

    form.addEventListener('submit', (event) => {
        event.preventDefault();
        if (start.disabled) return;
        const checks = [...document.querySelectorAll('.batch-check')].map((row) => {
            const [line, command, expected] = row.querySelectorAll('input');
            return { line: Number(line.value), command: command.value, expected: expected.value };
        });
        submit(api, {
            targets: selected().map((input) => input.value),
            pilot: pilot?.value || null,
            commands: byId('batch-commands').value,
            cli_attempts: Number(byId('batch-cli-attempts').value),
            skip_on_error: byId('batch-skip-on-error').checked,
            checks,
        });
    });

    next.addEventListener('click', () => {
        if (current && action) submit(api + '/' + current + '/continue', { action });
    });
    history.addEventListener('change', () => {
        if (history.value) open(history.value);
    });
    updateStart();
    refreshHistory().then((active) => {
        if (active && !current) open(active);
    }).catch((err) => showError(err.message));
})();
