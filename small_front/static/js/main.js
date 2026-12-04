// Character Archive: wires the search box, the filter sidebar, the results and the card dialog together.

import * as api from './api.js';
import { initAdvanced, searchText, setQueryTexts, showQueryError, syncSearchBox } from './advanced.js';
import { closeCard, initModal, openFromAddress, openFromList, pagePath, setCardList } from './modal.js';
import {
    currentCards, hideNotice, initResults, renderActiveFilters, showFailure, showLoading, showNotice, showResults,
} from './results.js';
import { initSidebar, setStats, syncSidebar } from './sidebar.js';
import { apiParams, changed, filterCount, onChange, readUrl, savePrefs, state, writeUrl } from './state.js';
import { $, escapeHtml } from './util.js';

const SORT_LABELS = { best: 'Best match', new: 'Newest', old: 'Oldest', name: 'Name A–Z', popular: 'Most downloaded' };

let pending = null;          // AbortController of the search in flight
let searched = null;         // the query string of the last search that was started
let sorts = ['best', 'new', 'old', 'name'];

function renderSorts() {
    $('sortSelect').innerHTML = sorts.map(sort => `<option value="${sort}">${SORT_LABELS[sort]}</option>`).join('');
    $('sortSelect').value = sorts.includes(state.sort) ? state.sort : 'best';
}

// Reflect the state in every control.
function syncAll() {
    syncSearchBox();
    syncSidebar();
    renderActiveFilters();
    renderSorts();
    $('perPageSelect').value = String(state.perPage);
}

function indexNotice(data) {
    showNotice(`${escapeHtml(data.index === 'missing'
        ? 'The search index has not been built yet.'
        : 'The search index was built by an older version and has to be rebuilt.')}
        Run <code>${escapeHtml(data.command || 'python build_search_index.py')}</code> and reload this page.`, 'warning');
}

// Run the search described by the state (only the latest one may update the page).
async function runSearch({ push }) {
    if (pending) pending.abort();
    const controller = pending = new AbortController();

    const url = writeUrl(pagePath());
    if (push && url !== location.pathname + location.search) history.pushState(null, '', url);
    else history.replaceState(history.state, '', url);
    searched = location.search;

    syncSidebar();
    renderActiveFilters();
    hideNotice();
    showLoading();

    try {
        const data = await api.search(apiParams(), controller.signal);
        if (controller !== pending) return;
        setQueryTexts(data.query, data.filters_query);
        showResults(data, { browsing: !state.q && !filterCount() });
        setCardList(currentCards());
    } catch (error) {
        if (error.name === 'AbortError' || controller !== pending) return;
        showFailure();
        const data = error.data || {};
        if (error.status === 503 && data.index) {
            indexNotice(data);
        } else if (error.status === 400 && data.param === 'q' && state.advanced) {
            showQueryError(error.message, data.position);
        } else {
            showNotice(escapeHtml(error.message || 'Search failed.'));
            if (!(error instanceof api.ApiError)) console.error(error);
        }
    }
}

function submit() {
    state.q = searchText();
    changed();
}

async function loadStats() {
    try {
        const stats = await api.stats();
        setStats(stats);
        if (stats.index && stats.index.extras && stats.index.extras.popularity) {
            sorts = ['best', 'new', 'old', 'name', 'popular'];
            renderSorts();
        }
    } catch (error) {
        console.error('Failed to load stats:', error);
    }
}

function init() {
    onChange(runSearch);

    initSidebar({
        // "Search in" only matters when something is typed.
        onFieldsChange: () => {
            syncAll();
            if (state.q) changed();
            else history.replaceState(history.state, '', writeUrl(pagePath()));
        },
    });
    initAdvanced({ onSubmit: submit });
    initResults({ onOpenCard: index => openFromList(currentCards(), index) });
    initModal();

    $('searchForm').addEventListener('submit', event => {
        event.preventDefault();
        submit();
    });
    $('sortSelect').addEventListener('change', () => {
        state.sort = $('sortSelect').value;
        changed();
    });
    $('perPageSelect').addEventListener('change', () => {
        state.perPage = Number($('perPageSelect').value);
        savePrefs();
        changed();
    });
    $('homeLink').addEventListener('click', event => {
        if (event.ctrlKey || event.metaKey || event.shiftKey) return;
        event.preventDefault();
        closeCard({ navigate: false });
        history.pushState(null, '', '/');
        readUrl('');
        syncAll();
        runSearch({ push: false });
        window.scrollTo({ top: 0 });
    });

    // "/" jumps to the search box.
    document.addEventListener('keydown', event => {
        if (event.key !== '/' || event.ctrlKey || event.metaKey || event.altKey) return;
        if (/^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName) || !$('modal').hidden) return;
        event.preventDefault();
        (state.advanced ? $('queryInput') : $('searchInput')).focus();
    });

    // Back / forward: the address is the state. Opening or closing a card changes only
    // the path, and then the list behind it is still the right one.
    window.addEventListener('popstate', () => {
        openFromAddress();
        if (location.search === searched) return;
        readUrl();
        syncAll();
        runSearch({ push: false });
    });

    readUrl();
    syncAll();
    loadStats();
    runSearch({ push: false });
    if ($('modal').hidden) $('searchInput').focus({ preventScroll: true });
}

init();
