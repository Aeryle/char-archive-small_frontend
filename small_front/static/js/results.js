// The results column: count, active filters, card grid, pagination, notices.

import {
    addAuthor, changed, clearFilters, excludeTag, filterCount, includeTag, removeAuthor, removeTag, state,
} from './state.js';
import {
    $, cardUrl, cleanCardText, compactCount, downloadsTitle, escapeHtml, formatCount, imageUrl, sourceLabel,
} from './util.js';

const TAGS_ON_CARD = 4;

let shown = [];        // the cards of the current page
let openCard = () => {};

export function currentCards() {
    return shown;
}

// ---- Notices ----------------------------------------------------------------

export function showNotice(html, kind = 'error') {
    const notice = $('notice');
    notice.className = `notice notice-${kind} mb-4`;
    notice.innerHTML = html;
    notice.hidden = false;
}

export function hideNotice() {
    $('notice').hidden = true;
}

// ---- Active filters -----------------------------------------------------------

function activeFilters() {
    const chips = [];
    state.sources.forEach(source => chips.push({
        label: sourceLabel(source), kind: 'neutral', remove: () => { state.sources = state.sources.filter(s => s !== source); changed(); },
    }));
    state.tags.forEach(tag => chips.push({ label: `+ ${tag}`, kind: 'include', remove: () => removeTag(tag) }));
    state.xtags.forEach(tag => chips.push({ label: `− ${tag}`, kind: 'exclude', remove: () => removeTag(tag) }));
    state.authors.forEach(author => chips.push({ label: `by ${author}`, kind: 'neutral', remove: () => removeAuthor(author) }));
    if (state.text) {
        chips.push({ label: `text: ${state.text}`, kind: 'neutral', remove: () => { state.text = ''; changed(); } });
    }
    if (state.tokensMin !== null || state.tokensMax !== null) {
        const range = state.tokensMin === null ? `up to ${formatCount(state.tokensMax)}`
            : state.tokensMax === null ? `${formatCount(state.tokensMin)}+`
            : `${formatCount(state.tokensMin)} – ${formatCount(state.tokensMax)}`;
        chips.push({ label: `${range} tokens`, kind: 'neutral', remove: () => { state.tokensMin = state.tokensMax = null; changed(); } });
    }
    if (state.nsfw) {
        chips.push({ label: state.nsfw === 'hide' ? 'SFW only' : 'NSFW only', kind: 'neutral', remove: () => { state.nsfw = ''; changed(); } });
    }
    return chips;
}

let chipActions = [];

export function renderActiveFilters() {
    const chips = activeFilters();
    chipActions = chips.map(chip => chip.remove);
    const box = $('activeFilters');
    box.hidden = !chips.length;
    box.innerHTML = chips.map((chip, index) => `
        <span class="tag is-${chip.kind}">
            <span>${escapeHtml(chip.label)}</span>
            <button type="button" class="tag-remove" data-chip="${index}" aria-label="Remove filter ${escapeHtml(chip.label)}">×</button>
        </span>`).join('')
        + (chips.length > 1 || (chips.length && state.tagAny)
            ? '<button type="button" class="link text-sm ml-1" data-clear>Clear all</button>' : '')
        + (state.tagAny && state.tags.length > 1 ? '<span class="hint ml-1">any of the + tags</span>' : '');
}

// ---- Cards ----------------------------------------------------------------------

function cardHtml(card, index) {
    const name = card.name || 'Unnamed';
    const tags = (card.tags || []).slice(0, TAGS_ON_CARD);
    return `
        <article class="card" data-index="${index}">
            <a class="card-open" href="${escapeHtml(cardUrl(card.source, card.id))}" aria-label="Open ${escapeHtml(name)}">
                <div class="card-image">
                    ${card.image_hash
                        ? `<img src="${imageUrl(card.image_hash)}" alt="" loading="lazy" decoding="async">`
                        : '<div class="image-missing" aria-hidden="true">?</div>'}
                    <span class="badge absolute top-2 right-2">${escapeHtml(sourceLabel(card.source))}</span>
                    ${card.tokens !== null && card.tokens !== undefined
                        ? `<span class="badge absolute bottom-2 left-2" title="${formatCount(card.tokens)} tokens">${compactCount(card.tokens)} tok</span>` : ''}
                    ${card.popularity !== null && card.popularity !== undefined
                        ? `<span class="badge absolute bottom-2 right-2" title="${downloadsTitle(card)}">↓ ${compactCount(card.popularity)}</span>` : ''}
                </div>
                <h3 class="px-3 pt-3 font-semibold text-white truncate text-[0.95rem]" title="${escapeHtml(name)}">${escapeHtml(name)}</h3>
            </a>
            <div class="px-3 pb-3 flex-1 flex flex-col min-w-0">
                ${card.author
                    ? `<button type="button" class="link text-sm truncate max-w-full" data-author="${escapeHtml(card.author)}" title="Show cards by ${escapeHtml(card.author)}">${escapeHtml(card.author)}</button>`
                    : '<span class="text-sm text-gray-600">Unknown author</span>'}
                ${card.tagline ? `<p class="text-xs text-gray-400 mt-1.5 leading-relaxed clamp-2">${escapeHtml(cleanCardText(card.tagline))}</p>` : ''}
                ${tags.length ? `<div class="flex flex-wrap gap-1 mt-auto pt-2.5">${tags.map(tag => `
                    <span class="tag"><button type="button" data-tag="${escapeHtml(tag)}" title="Require this tag (Shift+click to exclude it)">${escapeHtml(tag)}</button></span>`).join('')}</div>` : ''}
            </div>
        </article>`;
}

export function showLoading() {
    const results = $('results');
    results.setAttribute('aria-busy', 'true');
    $('emptyState').hidden = true;
    // Keep the old cards visible but dimmed while a new page loads; skeletons only when empty.
    if (results.children.length) {
        results.style.opacity = '0.45';
        return;
    }
    results.innerHTML = Array.from({ length: 12 }, () => `
        <div class="rounded-[0.9rem] overflow-hidden border border-dark-border bg-dark-card">
            <div class="skeleton" style="aspect-ratio: 3 / 4"></div>
            <div class="p-3 space-y-2">
                <div class="skeleton h-4 rounded w-3/4"></div>
                <div class="skeleton h-3 rounded w-1/2"></div>
                <div class="skeleton h-3 rounded w-full"></div>
            </div>
        </div>`).join('');
}

function doneLoading() {
    const results = $('results');
    results.setAttribute('aria-busy', 'false');
    results.style.opacity = '';
}

// ---- Pagination ----------------------------------------------------------------------

function pageList(page, pages) {
    const wanted = new Set([1, 2, pages - 1, pages, page - 2, page - 1, page, page + 1, page + 2]);
    const list = [...wanted].filter(p => p >= 1 && p <= pages).sort((a, b) => a - b);
    const out = [];
    list.forEach((p, index) => {
        if (index && p - list[index - 1] > 1) out.push(null);     // a gap
        out.push(p);
    });
    return out;
}

function renderPagination(page, pages) {
    const nav = $('pagination');
    nav.hidden = pages <= 1;
    if (pages <= 1) {
        nav.innerHTML = '';
        return;
    }
    nav.innerHTML = `
        <button type="button" class="page-button" data-page="${page - 1}" ${page <= 1 ? 'disabled' : ''} aria-label="Previous page">‹ Prev</button>
        ${pageList(page, pages).map(p => p === null
            ? '<span class="px-1 text-gray-600" aria-hidden="true">…</span>'
            : `<button type="button" class="page-button" data-page="${p}" ${p === page ? 'aria-current="page"' : ''}>${formatCount(p)}</button>`).join('')}
        <button type="button" class="page-button" data-page="${page + 1}" ${page >= pages ? 'disabled' : ''} aria-label="Next page">Next ›</button>`;
}

// ---- Public -----------------------------------------------------------------------

export function showResults(data, { browsing }) {
    doneLoading();
    shown = data.results;
    const seconds = data.took_ms >= 100 ? ` · ${(data.took_ms / 1000).toFixed(1)} s` : '';
    $('resultCount').textContent = browsing
        ? `${formatCount(data.total)} cards${['best', 'new'].includes(state.sort) ? ', newest first' : ''}`
        : `${formatCount(data.total)} card${data.total === 1 ? '' : 's'} found${seconds}`;
    $('results').innerHTML = shown.map(cardHtml).join('');
    $('emptyState').hidden = shown.length > 0;
    if (!shown.length) {
        const more = [];
        if (!state.fields.includes('content') && state.q) more.push('turn on “Content” under Search in to also look inside the cards');
        if (filterCount()) more.push('remove a filter');
        $('emptyHint').textContent = more.length ? `Try a different search, or ${more.join(', or ')}.` : 'Try a different search.';
    }
    renderPagination(data.page, data.pages);
}

export function showFailure() {
    doneLoading();
    shown = [];
    $('results').innerHTML = '';
    $('resultCount').textContent = '';
    $('emptyState').hidden = true;
    $('pagination').hidden = true;
}

export function initResults({ onOpenCard }) {
    openCard = onOpenCard;

    $('results').addEventListener('click', event => {
        const tag = event.target.closest('[data-tag]');
        const author = event.target.closest('[data-author]');
        const card = event.target.closest('.card');
        if (tag) {
            if (event.shiftKey || event.altKey) excludeTag(tag.dataset.tag);
            else includeTag(tag.dataset.tag);
        } else if (author) {
            addAuthor(author.dataset.author);
        } else if (card && event.target.closest('.card-open')) {
            // A plain click opens the dialog; Ctrl / Shift / middle click follow the link as usual.
            if (event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
            event.preventDefault();
            openCard(Number(card.dataset.index));
        }
    });
    // A card image that fails to load becomes a placeholder.
    $('results').addEventListener('error', event => {
        if (event.target.tagName !== 'IMG') return;
        const placeholder = document.createElement('div');
        placeholder.className = 'image-missing';
        placeholder.setAttribute('aria-hidden', 'true');
        placeholder.textContent = '?';
        event.target.replaceWith(placeholder);
    }, true);

    $('activeFilters').addEventListener('click', event => {
        const chip = event.target.closest('[data-chip]');
        if (chip) {
            chipActions[Number(chip.dataset.chip)]();
        } else if (event.target.closest('[data-clear]')) {
            clearFilters();
            changed();
        }
    });

    $('pagination').addEventListener('click', event => {
        const button = event.target.closest('[data-page]');
        if (!button || button.disabled) return;
        state.page = Number(button.dataset.page);
        changed({ keepPage: true });
        window.scrollTo({ top: 0, behavior: 'smooth' });
    });
}
