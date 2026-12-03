// Autocomplete for the tag and author filters: a text input with a list of
// matching values (most used first) below it.

import { suggest } from './api.js';
import { debounce, escapeHtml, formatCount, highlight } from './util.js';

let serial = 0;

/**
 * input, list      the text input and the (initially hidden) list element
 * field            'tag' or 'author'
 * onPick(value)    a value was chosen
 * onExclude(value) the "exclude" button of a value was used (optional: no button without it)
 * isSelected(value) values for which this is true are left out of the list
 */
export function attachSuggest({ input, list, field, onPick, onExclude, isSelected = () => false }) {
    const prefix = `suggest${++serial}`;
    let options = [];
    let active = -1;
    let request = null;
    let typed = '';

    function close() {
        list.hidden = true;
        input.setAttribute('aria-expanded', 'false');
        input.removeAttribute('aria-activedescendant');
        active = -1;
    }

    function render() {
        if (!options.length) {
            list.innerHTML = `<div class="suggest-empty">${typed ? 'Nothing matches' : 'Start typing…'}</div>`;
        } else {
            list.innerHTML = options.map((option, index) => `
                <div class="suggest-option${index === active ? ' is-active' : ''}" role="option" id="${prefix}-${index}"
                     aria-selected="${index === active}" data-index="${index}">
                    <button type="button" class="pick" tabindex="-1">
                        <span class="value">${option.typed ? `Use “${escapeHtml(option.value)}”` : highlight(option.value, typed)}</span>
                        ${option.count ? `<span class="count">${formatCount(option.count)}</span>` : ''}
                    </button>
                    ${onExclude ? '<button type="button" class="minus" tabindex="-1" title="Exclude this tag" aria-label="Exclude">−</button>' : ''}
                </div>`).join('');
        }
        list.hidden = false;
        input.setAttribute('aria-expanded', 'true');
        if (active >= 0) {
            input.setAttribute('aria-activedescendant', `${prefix}-${active}`);
            const element = list.querySelector('.is-active');
            if (element) element.scrollIntoView({ block: 'nearest' });
        } else {
            input.removeAttribute('aria-activedescendant');
        }
    }

    async function load() {
        typed = input.value.trim();
        if (request) request.abort();
        request = new AbortController();
        try {
            const rows = await suggest(field, typed, request.signal, 14);
            options = rows.filter(row => !isSelected(row.value));
            // What was typed can always be used, even if nothing in the archive matches it yet.
            if (typed && !rows.some(row => row.value.toLowerCase() === typed.toLowerCase())) {
                options.push({ value: typed, count: 0, typed: true });
            }
            active = -1;
            if (document.activeElement === input) render();
        } catch (error) {
            if (error.name !== 'AbortError') close();
        }
    }

    function choose(value, exclude) {
        input.value = '';
        close();
        if (exclude && onExclude) onExclude(value);
        else onPick(value);
    }

    input.addEventListener('input', debounce(load, 130));
    input.addEventListener('focus', load);
    input.addEventListener('blur', () => setTimeout(close, 120));
    input.addEventListener('keydown', event => {
        if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
            if (list.hidden || !options.length) return;
            event.preventDefault();
            const step = event.key === 'ArrowDown' ? 1 : -1;
            active = (active + step + options.length + (active < 0 && step < 0 ? 1 : 0)) % options.length;
            render();
        } else if (event.key === 'Enter') {
            event.preventDefault();
            const value = active >= 0 ? options[active].value : input.value.trim();
            if (value) choose(value, event.shiftKey);
        } else if (event.key === 'Escape') {
            if (!list.hidden) {
                event.stopPropagation();
                close();
            }
        }
    });
    // Keep the focus in the input while the list is clicked.
    list.addEventListener('mousedown', event => event.preventDefault());
    list.addEventListener('click', event => {
        const row = event.target.closest('.suggest-option');
        if (!row) return;
        const option = options[Number(row.dataset.index)];
        if (option) choose(option.value, Boolean(event.target.closest('.minus')));
    });
}
