(() => {
    const panel = document.getElementById('submission-rejudge-panel');
    const table = document.getElementById('submissions-table');
    if (!panel || !table) return;

    const action = document.getElementById('submission-rejudge-action');
    const go = document.getElementById('submission-rejudge-go');
    const count = document.getElementById('submission-rejudge-count');
    const message = document.getElementById('submission-rejudge-message');
    const csrf = panel.querySelector('[name=csrfmiddlewaretoken]').value;
    const storageKey = 'submission-rejudge-selection:' + panel.dataset.user;
    const selected = readSelection();
    const refreshing = new Set();
    let busy = false;

    function readSelection() {
        try {
            const ids = JSON.parse(sessionStorage.getItem(storageKey));
            return new Set(Array.isArray(ids) ? ids.filter(id => typeof id === 'string' && /^[0-9]+$/.test(id)) : []);
        } catch {
            return new Set();
        }
    }

    function selectableRows() {
        return [...table.querySelectorAll('.submission-row')].filter(row =>
            row.querySelector('[data-rejudge-pending="0"]'));
    }

    function renderSelection() {
        for (const row of table.querySelectorAll('.submission-row')) {
            const selectable = !!row.querySelector('[data-rejudge-pending]');
            row.classList.toggle('rejudge-selectable', selectable);
            row.classList.toggle('rejudge-selected', selectable && selected.has(row.id));
            if (selectable) {
                row.tabIndex = 0;
            } else if (row.childElementCount) {
                row.removeAttribute('tabindex');
                selected.delete(row.id);
            }
        }
        count.textContent = selected.size;
        go.disabled = busy || !selected.size;
    }

    function saveSelection() {
        renderSelection();
        try {
            sessionStorage.setItem(storageKey, JSON.stringify([...selected]));
        } catch {
            // Selection remains available on the current page when storage is disabled.
        }
    }

    function toggleRow(row) {
        if (!row?.querySelector('[data-rejudge-pending="0"]')) return;
        if (selected.has(row.id)) selected.delete(row.id);
        else selected.add(row.id);
        saveSelection();
    }

    function refreshRow(id) {
        const row = document.getElementById(id);
        if (!table.contains(row) || refreshing.has(id)) return;
        refreshing.add(id);
        $.get(panel.dataset.rowUrl, {id, show_problem: panel.dataset.showProblem})
            .done(html => {
                row.innerHTML = html;
                register_time($(row).find('.time-with-rel'));
            })
            .always(() => refreshing.delete(id));
    }

    function refreshPending() {
        if (document.hidden) return;
        for (const row of selectableRows()) {
            if (row.querySelector('[data-rejudge-pending="1"]')) refreshRow(row.id);
        }
    }

    $(action).select2({theme: panel.dataset.theme, minimumResultsForSearch: Infinity, width: '100%'});

    table.addEventListener('click', event => {
        if (event.target.closest('a, button, input, label, select')) return;
        toggleRow(event.target.closest('.submission-row'));
    });
    table.addEventListener('keydown', event => {
        if (!event.target.matches('.submission-row.rejudge-selectable') ||
            ![' ', 'Enter'].includes(event.key)) return;
        event.preventDefault();
        toggleRow(event.target);
    });

    document.getElementById('submission-rejudge-select').addEventListener('click', () => {
        for (const row of selectableRows()) selected.add(row.id);
        saveSelection();
    });
    document.getElementById('submission-rejudge-clear').addEventListener('click', () => {
        selected.clear();
        saveSelection();
    });

    window.addEventListener('storage', event => {
        if (event.key !== storageKey) return;
        selected.clear();
        for (const id of readSelection()) selected.add(id);
        renderSelection();
    });

    go.addEventListener('click', async () => {
        const ids = [...selected];
        if (ids.length > Number(panel.dataset.limit)) {
            alert(panel.dataset.tooLarge.replace('{limit}', panel.dataset.limit));
            return;
        }
        if (!confirm(panel.dataset.confirm.replace('{count}', ids.length))) return;

        busy = true;
        renderSelection();
        message.textContent = '';
        try {
            const body = new URLSearchParams();
            for (const id of ids) body.append('ids', id);
            const response = await fetch(panel.dataset.url, {
                method: 'POST',
                headers: {'X-CSRFToken': csrf},
                body,
            });
            const data = await response.json();
            if (!response.ok) throw new Error(data.error || panel.dataset.error);
            for (const id of ids) selected.delete(id);
            saveSelection();
            for (const id of ids) refreshRow(id);
            const skipped = ids.length - data.scheduled.length;
            message.textContent = skipped
                ? data.message + ' ' + panel.dataset.skipped.replace('{count}', skipped)
                : data.message;
            alert(message.textContent);
        } catch (error) {
            alert(error instanceof SyntaxError ? panel.dataset.error : error.message);
        } finally {
            busy = false;
            renderSelection();
        }
    });

    new MutationObserver(renderSelection).observe(table, {childList: true, subtree: true});
    saveSelection();
    setInterval(refreshPending, 2500);
})();
