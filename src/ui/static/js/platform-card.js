/* The Platform card on Settings, Advanced: connect this assistant to the Open Assistant
   Platform. The card stays hidden on assistants the platform runs itself. */

const platformCard = (() => {
    const BADGES = {
        connecting: ['Connecting', 'badge-neutral'],
        connected: ['Connected', 'badge-success'],
        reconnecting: ['Reconnecting', 'badge-warning'],
        paused: ['Paused', 'badge-warning'],
        update: ['Update needed', 'badge-warning'],
        duplicate: ['Paused', 'badge-warning'],
        revoked: ['Disconnected', 'badge-neutral'],
    };
    const POLL_MS = 5000;
    let current = null;
    let timer = null;

    const el = (id) => document.getElementById(id);
    const time = (iso) => new Date(iso).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    const day = (iso) => new Date(iso).toLocaleDateString([], { day: 'numeric', month: 'long', year: 'numeric' });

    function warningFor(status) {
        const team = status.team || 'your';
        if (status.state === 'reconnecting' && status.lost_at) {
            return `Connection lost at ${time(status.lost_at)}. Trying again automatically. Everything keeps working here.`;
        }
        if (status.state === 'paused') {
            return `The connection is paused because of a payment problem in the ${team} team. Everything keeps working here.`;
        }
        if (status.state === 'duplicate') {
            return 'Another copy of this assistant is connected. Disconnect one of them; only one can be on the platform.';
        }
        if (status.state === 'revoked') {
            return 'The platform no longer accepts this connection. Disconnect here, then create a new code on the platform.';
        }
        if (status.state === 'update' || status.update_by) {
            const when = status.update_by ? ` on ${day(status.update_by)}` : '';
            return `Update Open Assistant. This version stops connecting to the platform${when}.`;
        }
        return '';
    }

    function render(status) {
        current = status;
        el('section-platform').hidden = false;
        el('platform-connect-form').hidden = status.connected;
        el('platform-connected').hidden = !status.connected;
        el('platform-intro').hidden = status.connected;

        const badge = el('platform-badge');
        const [label, tone] = BADGES[status.state] || ['', ''];
        badge.hidden = !status.connected;
        badge.textContent = label;
        badge.className = `badge ${tone}`;

        if (!status.connected) return;
        const summary = el('platform-summary');
        summary.textContent = '';
        const bold = (text) => Object.assign(document.createElement('b'), { textContent: text });
        summary.append('Used by ', bold(status.team || 'your team'), ' as ', bold(status.name || 'this assistant'));
        if (status.since) summary.append(` since ${day(status.since)}`);
        summary.append('.');

        const warning = warningFor(status);
        el('platform-warning').textContent = warning;
        el('platform-warning').hidden = !warning;

        const open = el('platform-open');
        open.hidden = !/^https:\/\//.test(status.platform_url || '');
        if (!open.hidden) open.href = status.platform_url;
    }

    async function refresh() {
        try {
            render(await api.get('/api/platform/status'));
        } catch {
            el('section-platform').hidden = true;
            return;
        }
        clearTimeout(timer);
        if (current.connected) timer = setTimeout(refresh, POLL_MS);
    }

    async function connect() {
        const code = el('platform-code').value.trim();
        if (!code) return;
        const button = el('platform-connect-btn');
        const error = el('platform-error');
        error.hidden = true;
        button.disabled = true;
        button.textContent = 'Connecting…';
        let label = 'Connect';
        try {
            const response = await fetch('/api/platform/connect', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ code }),
            });
            const body = await response.json();
            if (response.ok) {
                el('platform-code').value = '';
                render(body);
                refresh();
            } else {
                error.textContent = typeof body.detail === 'string' ? body.detail : 'That is not a connection code.';
                error.hidden = false;
                if (response.status === 502) label = 'Try again';
            }
        } catch {
            error.textContent = 'Something went wrong. Try again.';
            error.hidden = false;
        } finally {
            button.disabled = false;
            button.textContent = label;
        }
    }

    async function disconnect() {
        const team = current?.team || 'your';
        const confirmed = await modal.ask(
            'Disconnect from the platform?',
            `The ${team} team can no longer use this assistant on the platform. Nothing is deleted here. `
            + 'This does not stop the subscription. Choose Disconnect on the Team page of the platform to do that.',
            { danger: true, confirmText: 'Disconnect' },
        );
        if (!confirmed) return;
        try {
            clearTimeout(timer);
            render(await api.post('/api/platform/disconnect'));
        } catch (error) {
            toast.error(error.message);
        }
    }

    document.addEventListener('DOMContentLoaded', refresh);
    return { connect, disconnect, refresh };
})();
