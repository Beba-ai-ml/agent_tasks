// Agent Tasks frontend.
// Polling via recursive setTimeout (lesson: setInterval+async causes overlap).
// Drag&drop via SortableJS.

const COLUMNS = [
    { id: 'inbox',   title: 'Inbox' },
    { id: 'working', title: 'Working' },
    { id: 'review',  title: 'Review' },
    { id: 'done',    title: 'Done' },
    { id: 'failed',  title: 'Failed' },
    { id: 'blocked', title: 'Blocked' },
];

const POLL_MS = 2000;
let lastTasksJson = '';
let modalTaskId = null;
let modalAutoRefreshTimer = null;
let isDragging = false;
let lastDragEndTs = 0;

// ---- API ----
async function api(path, opts = {}) {
    const res = await fetch(path, {
        headers: { 'Content-Type': 'application/json' },
        ...opts,
    });
    if (!res.ok) {
        const text = await res.text().catch(() => '');
        throw new Error(`${res.status}: ${text || res.statusText}`);
    }
    if (res.status === 204) return null;
    return res.json();
}

// ---- Render ----
function renderBoard() {
    const board = document.getElementById('board');
    if (board.children.length === 0) {
        for (const col of COLUMNS) {
            const div = document.createElement('div');
            div.className = 'column';
            div.dataset.status = col.id;
            div.innerHTML = `
                <div class="column-head">
                    <div class="column-title">
                        <span class="badge"></span>
                        ${col.title}
                    </div>
                    <div class="column-count" data-count></div>
                </div>
                <div class="column-body" data-status="${col.id}"></div>
            `;
            board.appendChild(div);
            const body = div.querySelector('.column-body');
            // SortableJS per column
            new Sortable(body, {
                group: 'kanban',
                animation: 140,
                ghostClass: 'sortable-ghost',
                chosenClass: 'sortable-chosen',
                onStart: () => { isDragging = true; },
                onEnd: () => {
                    isDragging = false;
                    lastDragEndTs = Date.now();
                },
                onAdd: async (evt) => {
                    const card = evt.item;
                    const taskId = parseInt(card.dataset.id, 10);
                    const target = body.dataset.status;
                    try {
                        await api(`/api/tasks/${taskId}/move`, {
                            method: 'PATCH',
                            body: JSON.stringify({ to: target }),
                        });
                    } catch (e) {
                        alert(`Cannot move: ${e.message}`);
                        // revert by re-fetching
                        loadAndRender(true);
                    }
                },
            });
        }
    }
}

function fmtElapsed(s) {
    if (s == null) return '';
    if (s < 60) return `${s}s`;
    if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
    return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
}

function fmtRelative(iso) {
    if (!iso) return '';
    const t = new Date(iso + 'Z');
    const diff = Math.floor((Date.now() - t.getTime()) / 1000);
    if (diff < 60) return `${diff}s temu`;
    if (diff < 3600) return `${Math.floor(diff / 60)}m temu`;
    if (diff < 86400) return `${Math.floor(diff / 3600)}h temu`;
    return t.toLocaleDateString('pl-PL');
}

function escapeHtml(s) {
    if (!s) return '';
    return String(s)
        .replaceAll('&', '&amp;')
        .replaceAll('<', '&lt;')
        .replaceAll('>', '&gt;');
}

function cardHtml(t) {
    const elapsed = t.status === 'working' ? fmtElapsed(t.elapsed_s) : (t.elapsed_s != null ? fmtElapsed(t.elapsed_s) : '');
    const log = t.last_log_line ? `<div class="card-log">${escapeHtml(t.last_log_line)}</div>` : '';
    const cwd = (t.cwd && t.cwd !== '/home/beba') ? `<div class="card-cwd">${escapeHtml(t.cwd)}</div>` : '';
    return `
        <div class="card" data-id="${t.id}" data-status="${t.status}">
            <div class="card-title">${escapeHtml(t.title)}</div>
            <div class="card-meta">
                <span class="id">#${t.id}</span>
                ${elapsed ? `<span class="elapsed">${elapsed}</span>` : `<span>${fmtRelative(t.created_at)}</span>`}
            </div>
            ${log}
            ${cwd}
        </div>
    `;
}

function renderTasks(tasks) {
    // Group by status
    const byStatus = Object.fromEntries(COLUMNS.map(c => [c.id, []]));
    for (const t of tasks) {
        if (byStatus[t.status]) byStatus[t.status].push(t);
    }
    for (const col of COLUMNS) {
        const body = document.querySelector(`.column-body[data-status="${col.id}"]`);
        const count = document.querySelector(`.column[data-status="${col.id}"] [data-count]`);
        const items = byStatus[col.id];
        // sort: working/inbox by created asc (oldest first), others by finished/created desc
        if (col.id === 'inbox' || col.id === 'working') {
            items.sort((a, b) => (a.created_at || '').localeCompare(b.created_at || ''));
        } else {
            items.sort((a, b) => (b.finished_at || b.created_at || '').localeCompare(a.finished_at || a.created_at || ''));
        }
        body.innerHTML = items.map(cardHtml).join('');
        count.textContent = items.length;
    }
    bindCardClicks();
}

function bindCardClicks() {
    document.querySelectorAll('.card').forEach(el => {
        el.onclick = (e) => {
            // Suppress click that fires after a drop (250ms grace)
            if (isDragging || (Date.now() - lastDragEndTs) < 250) return;
            const id = parseInt(el.dataset.id, 10);
            if (!isNaN(id)) openModal(id);
        };
    });
}

// ---- Polling ----
async function loadAndRender(force = false) {
    // Don't clobber a drag in progress.
    if (isDragging) return;
    try {
        const tasks = await api('/api/tasks');
        const json = JSON.stringify(tasks);
        if (force || json !== lastTasksJson) {
            lastTasksJson = json;
            renderTasks(tasks);
        }
        setHealth(true);
    } catch (e) {
        setHealth(false, e.message);
    }
}

function setHealth(ok, msg = '') {
    const h = document.getElementById('health');
    const t = document.getElementById('health-text');
    h.classList.toggle('ok', !!ok);
    h.classList.toggle('bad', !ok);
    t.textContent = ok ? 'connected' : `disconnected (${msg})`;
}

function pollLoop() {
    loadAndRender().finally(() => {
        setTimeout(pollLoop, POLL_MS);
    });
}

// ---- New task form ----
document.getElementById('new-task-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const body = {
        title: fd.get('title').toString().trim(),
        prompt: fd.get('prompt').toString(),
        cwd: fd.get('cwd').toString().trim() || '/home/beba',
    };
    const btn = e.target.querySelector('button');
    btn.disabled = true;
    try {
        await api('/api/tasks', { method: 'POST', body: JSON.stringify(body) });
        e.target.reset();
        e.target.cwd.value = '/home/beba';
        loadAndRender(true);
    } catch (err) {
        alert(`Add failed: ${err.message}`);
    } finally {
        btn.disabled = false;
    }
});

// ---- Modal ----
async function openModal(taskId) {
    modalTaskId = taskId;
    document.getElementById('modal-backdrop').classList.remove('hidden');
    document.getElementById('modal-title').textContent = `Task #${taskId}`;
    document.getElementById('modal-body').textContent = 'Loading…';
    document.getElementById('modal-meta').innerHTML = '';
    await refreshModalLogs();
    // auto-refresh logs while modal is open
    if (modalAutoRefreshTimer) clearInterval(modalAutoRefreshTimer);
    modalAutoRefreshTimer = setInterval(refreshModalLogs, 2000);
}

function closeModal() {
    document.getElementById('modal-backdrop').classList.add('hidden');
    modalTaskId = null;
    if (modalAutoRefreshTimer) {
        clearInterval(modalAutoRefreshTimer);
        modalAutoRefreshTimer = null;
    }
}

async function refreshModalLogs() {
    if (modalTaskId == null) return;
    try {
        const [tasks, logs] = await Promise.all([
            api('/api/tasks'),
            api(`/api/tasks/${modalTaskId}/logs`),
        ]);
        const t = tasks.find(x => x.id === modalTaskId);
        if (t) {
            document.getElementById('modal-title').textContent = `#${t.id} — ${t.title}`;
            const meta = document.getElementById('modal-meta');
            meta.innerHTML = `
                <span class="k">Status</span><span>${t.status}</span>
                <span class="k">CWD</span><span>${escapeHtml(t.cwd)}</span>
                <span class="k">PID</span><span>${t.pid ?? '—'}</span>
                <span class="k">Exit</span><span>${t.exit_code ?? '—'}</span>
                <span class="k">Started</span><span>${t.started_at ? new Date(t.started_at + 'Z').toLocaleString() : '—'}</span>
                <span class="k">Finished</span><span>${t.finished_at ? new Date(t.finished_at + 'Z').toLocaleString() : '—'}</span>
            `;
            // toggle action buttons by status
            const killBtn = document.getElementById('modal-kill');
            const delBtn = document.getElementById('modal-delete');
            killBtn.style.display = (t.status === 'working') ? '' : 'none';
            delBtn.style.display = (t.status !== 'working' && t.status !== 'inbox') ? '' : 'none';
        }
        const body = document.getElementById('modal-body');
        const wasAtBottom = body.scrollTop + body.clientHeight >= body.scrollHeight - 30;
        body.textContent = logs.log || '<empty>';
        if (wasAtBottom) body.scrollTop = body.scrollHeight;
    } catch (e) {
        document.getElementById('modal-body').textContent = `Error loading logs: ${e.message}`;
    }
}

document.getElementById('modal-close').addEventListener('click', closeModal);
document.getElementById('modal-refresh').addEventListener('click', refreshModalLogs);
document.getElementById('modal-backdrop').addEventListener('click', (e) => {
    if (e.target.id === 'modal-backdrop') closeModal();
});
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeModal(); });

document.getElementById('modal-kill').addEventListener('click', async () => {
    if (!modalTaskId) return;
    if (!confirm(`Kill task #${modalTaskId}?`)) return;
    try {
        await api(`/api/tasks/${modalTaskId}/kill`, { method: 'POST' });
        await refreshModalLogs();
        loadAndRender(true);
    } catch (e) {
        alert(`Kill failed: ${e.message}`);
    }
});

document.getElementById('modal-delete').addEventListener('click', async () => {
    if (!modalTaskId) return;
    if (!confirm(`Delete task #${modalTaskId}? Logs will remain on disk.`)) return;
    try {
        await api(`/api/tasks/${modalTaskId}`, { method: 'DELETE' });
        closeModal();
        loadAndRender(true);
    } catch (e) {
        alert(`Delete failed: ${e.message}`);
    }
});

// ---- Init ----
renderBoard();
pollLoop();
