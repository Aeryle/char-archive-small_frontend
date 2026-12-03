// The search box and its advanced mode: a query editor with insert buttons,
// a regex switch, a syntax cheat sheet and the filters shown as query text.

import { parseQuery } from './api.js';
import { changed, clearFilters, state } from './state.js';
import { $ } from './util.js';

const FIELD_NAMES = { name: 'names', author: 'authors', tags: 'tags', content: 'card text' };

let wholeQuery = '';       // the last search, filters included, as query text

function box() {
    return state.advanced ? $('queryInput') : $('searchInput');
}

export function searchText() {
    return box().value.trim();
}

function placeholder() {
    const names = state.fields.map(field => FIELD_NAMES[field]);
    const list = names.length > 1 ? `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}` : names[0];
    return `Search ${list}…`;
}

function grow() {
    const input = $('queryInput');
    input.style.height = 'auto';
    input.style.height = `${input.scrollHeight + 2}px`;
}

// The sticky sidebar starts below the header, whose height changes with the advanced panel.
function updateHeaderOffset() {
    document.documentElement.style.setProperty('--header-offset', `${$('header').offsetHeight}px`);
}

export function hideQueryError() {
    $('queryError').hidden = true;
    $('queryInput').classList.remove('is-invalid');
}

// Show a syntax error and select the character it points at.
export function showQueryError(message, position) {
    $('queryError').textContent = message;
    $('queryError').hidden = false;
    const input = $('queryInput');
    input.classList.add('is-invalid');
    if (position) {
        const end = Math.min(input.value.length, position);
        input.focus();
        input.setSelectionRange(Math.max(0, end - 1), end);
    }
    updateHeaderOffset();
}

// Reflect the state in the search box and the advanced panel.
export function syncSearchBox() {
    $('searchInput').hidden = state.advanced;
    $('queryInput').hidden = !state.advanced;
    $('advancedPanel').hidden = !state.advanced;
    $('advancedToggle').setAttribute('aria-pressed', String(state.advanced));
    $('regexToggle').setAttribute('aria-pressed', String(state.regex));
    $('searchInput').placeholder = placeholder();
    box().value = state.q;
    hideQueryError();
    if (state.advanced) grow();
    updateHeaderOffset();
}

// After a search: the whole search and the sidebar filters as query text.
export function setQueryTexts(whole, filters) {
    wholeQuery = whole || '';
    $('filtersAsQuery').hidden = !filters;
    $('filtersQueryText').textContent = filters || '';
    updateHeaderOffset();
}

function insert(button) {
    const input = $('queryInput');
    const { selectionStart: start, selectionEnd: end, value } = input;
    if (button.dataset.wrap) {
        const [open, close] = button.dataset.wrap;
        const selected = value.slice(start, end);
        input.setRangeText(open + selected + close, start, end, 'end');
        if (!selected) input.setSelectionRange(start + 1, start + 1);
    } else {
        let text = button.dataset.insert;
        // " AND " after a space, or at the very start, needs no leading space.
        if (text.startsWith(' ') && (start === 0 || /\s/.test(value[start - 1]))) text = text.slice(1);
        input.setRangeText(text, start, end, 'end');
    }
    input.focus();
    grow();
    hideQueryError();
}

export function initAdvanced({ onSubmit }) {
    $('advancedToggle').addEventListener('click', async () => {
        const text = searchText();
        if (!state.advanced) {
            // Keep the meaning of the plain words: "to be or not" becomes to be "or" "not".
            let query = text;
            if (text) {
                try {
                    const parsed = await parseQuery(text, { simple: true });
                    if (parsed.ok) query = parsed.query;
                } catch (error) { /* keep the text as typed */ }
            }
            state.advanced = true;
            state.q = query;
        } else {
            state.advanced = false;
            state.regex = false;
            state.q = text;
        }
        syncSearchBox();
        box().focus();
        changed();
    });

    $('advancedPanel').addEventListener('click', event => {
        const button = event.target.closest('[data-insert], [data-wrap]');
        if (button) insert(button);
    });

    $('regexToggle').addEventListener('click', () => {
        state.regex = !state.regex;
        state.q = searchText();
        syncSearchBox();
        changed();
    });

    $('helpToggle').addEventListener('click', () => {
        const help = $('syntaxHelp');
        help.hidden = !help.hidden;
        $('helpToggle').setAttribute('aria-expanded', String(!help.hidden));
        updateHeaderOffset();
    });

    $('copyQuery').addEventListener('click', () => {
        if (!navigator.clipboard) return;
        navigator.clipboard.writeText(wholeQuery).then(() => {
            $('copyQuery').textContent = 'Copied';
            setTimeout(() => { $('copyQuery').textContent = 'Copy'; }, 1500);
        }, () => {});
    });

    // Move the sidebar filters into the query text, where they can be edited freely.
    $('editAsQuery').addEventListener('click', () => {
        state.q = wholeQuery;
        clearFilters();
        syncSearchBox();
        $('queryInput').focus();
        changed();
    });

    const input = $('queryInput');
    input.addEventListener('input', () => {
        grow();
        hideQueryError();
        updateHeaderOffset();
    });
    input.addEventListener('keydown', event => {
        if (event.key === 'Enter' && !event.shiftKey) {
            event.preventDefault();
            onSubmit();
        }
    });

    if ('ResizeObserver' in window) new ResizeObserver(updateHeaderOffset).observe($('header'));
    window.addEventListener('resize', updateHeaderOffset);
}
