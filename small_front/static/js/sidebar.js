// The filter sidebar: sources, tags, authors, card text, extras and "search in".

import { suggest } from './api.js';
import {
    FIELDS, addAuthor, changed, excludeTag, filterCount, includeTag, removeAuthor, removeTag, savePrefs, state,
} from './state.js';
import { attachSuggest } from './suggest.js';
import { $, escapeHtml, formatCount, sourceLabel } from './util.js';

const TOKEN_PRESETS = [
    { label: 'under 1k', min: null, max: 1000 },
    { label: '1k – 2k', min: 1000, max: 2000 },
    { label: '2k – 4k', min: 2000, max: 4000 },
    { label: 'over 4k', min: 4000, max: null },
];

let sourceCounts = {};
let popularTags = [];

// ---- Sources ---------------------------------------------------------------

function renderSources() {
    const sources = Object.keys(sourceCounts).sort((a, b) => sourceCounts[b] - sourceCounts[a]);
    const total = sources.reduce((sum, source) => sum + sourceCounts[source], 0);
    $('sourceList').innerHTML = `
        <label class="source-row">
            <input type="checkbox" data-source="" ${state.sources.length ? '' : 'checked'}>
            <span>All sources</span><span class="count">${formatCount(total)}</span>
        </label>` + sources.map(source => `
        <label class="source-row">
            <input type="checkbox" data-source="${escapeHtml(source)}" ${state.sources.includes(source) ? 'checked' : ''}>
            <span>${escapeHtml(sourceLabel(source))}</span><span class="count">${formatCount(sourceCounts[source])}</span>
        </label>`).join('');
}

function onSourceChange(event) {
    const source = event.target.dataset.source;
    if (source === undefined) return;
    if (source === '') {
        state.sources = [];
    } else if (event.target.checked) {
        state.sources = [...state.sources, source];
        // Every source ticked is the same as no restriction.
        if (state.sources.length === Object.keys(sourceCounts).length) state.sources = [];
    } else {
        state.sources = state.sources.filter(s => s !== source);
    }
    renderSources();
    changed();
}

// ---- Tags and authors -------------------------------------------------------

function renderTagChips() {
    const chips = [
        ...state.tags.map(tag => ({ tag, exclude: false })),
        ...state.xtags.map(tag => ({ tag, exclude: true })),
    ];
    const box = $('tagChips');
    box.hidden = !chips.length;
    box.innerHTML = chips.map(({ tag, exclude }) => `
        <span class="tag ${exclude ? 'is-exclude' : 'is-include'}">
            <button type="button" data-toggle="${escapeHtml(tag)}"
                    title="${exclude ? 'Excluded. Click to require this tag instead' : 'Required. Click to exclude this tag instead'}">${exclude ? '−' : '+'} ${escapeHtml(tag)}</button>
            <button type="button" class="tag-remove" data-remove="${escapeHtml(tag)}" aria-label="Remove ${escapeHtml(tag)}">×</button>
        </span>`).join('');

    const mode = $('tagMode');
    mode.hidden = state.tags.length < 2;
    mode.querySelectorAll('button').forEach(button => {
        button.setAttribute('aria-pressed', String((button.dataset.any === '1') === state.tagAny));
    });
    renderPopularTags();
}

function renderPopularTags() {
    const chosen = new Set([...state.tags, ...state.xtags]);
    $('popularTags').innerHTML = popularTags.filter(row => !chosen.has(row.value)).slice(0, 18).map(row => `
        <span class="tag" title="${formatCount(row.count)} cards">
            <button type="button" data-include="${escapeHtml(row.value)}">${escapeHtml(row.value)}</button>
            <button type="button" class="tag-minus" data-exclude="${escapeHtml(row.value)}" aria-label="Exclude ${escapeHtml(row.value)}">−</button>
        </span>`).join('');
}

function renderAuthorChips() {
    const box = $('authorChips');
    box.hidden = !state.authors.length;
    box.innerHTML = state.authors.map(author => `
        <span class="tag is-neutral">
            <span>${escapeHtml(author)}</span>
            <button type="button" class="tag-remove" data-remove="${escapeHtml(author)}" aria-label="Remove ${escapeHtml(author)}">×</button>
        </span>`).join('');
}

// ---- Extras ----------------------------------------------------------------

function renderTokenPresets() {
    $('tokenPresets').innerHTML = TOKEN_PRESETS.map((preset, index) => `
        <button type="button" class="chip" data-preset="${index}"
                aria-pressed="${state.tokensMin === preset.min && state.tokensMax === preset.max}">${preset.label}</button>`).join('');
}

function readTokens() {
    const read = input => {
        const value = parseInt(input.value, 10);
        return Number.isFinite(value) && value >= 0 ? value : null;
    };
    state.tokensMin = read($('tokensMin'));
    state.tokensMax = read($('tokensMax'));
    renderTokenPresets();
    changed();
}

// ---- Drawer (small screens) -------------------------------------------------

function setDrawer(open) {
    $('sidebar').classList.toggle('is-open', open);
    $('drawerBackdrop').hidden = !open;
    $('filtersToggle').setAttribute('aria-expanded', String(open));
}

// ---- Public -----------------------------------------------------------------

// Reflect the state in every control.
export function syncSidebar() {
    renderSources();
    renderTagChips();
    renderAuthorChips();
    $('textInput').value = state.text;
    $('tokensMin').value = state.tokensMin ?? '';
    $('tokensMax').value = state.tokensMax ?? '';
    renderTokenPresets();
    $('nsfwMode').querySelectorAll('button').forEach(button => {
        button.setAttribute('aria-pressed', String(button.dataset.nsfw === state.nsfw));
    });
    document.querySelectorAll('.field-chip').forEach(chip => {
        chip.setAttribute('aria-pressed', String(state.fields.includes(chip.dataset.field)));
    });
    const count = filterCount();
    $('filtersCount').hidden = !count;
    $('filtersCount').textContent = count;
}

// What the archive holds: card counts per source and which extra filters exist.
export function setStats(stats) {
    sourceCounts = stats.sources || {};
    renderSources();
    const extras = (stats.index && stats.index.extras) || {};
    $('tokensSection').hidden = !extras.tokens;
    $('safetySection').hidden = !extras.nsfw;
    if (stats.index && stats.index.built) {
        const built = new Date(stats.index.built);
        $('indexInfo').textContent = `${formatCount(stats.total)} cards · index built ${built.toLocaleDateString()}`;
    }
}

export function initSidebar({ onFieldsChange }) {
    $('sourceList').addEventListener('change', onSourceChange);

    attachSuggest({
        input: $('tagInput'), list: $('tagSuggestions'), field: 'tag',
        onPick: includeTag, onExclude: excludeTag,
        isSelected: tag => state.tags.includes(tag) || state.xtags.includes(tag),
    });
    $('tagChips').addEventListener('click', event => {
        const toggle = event.target.closest('[data-toggle]');
        const remove = event.target.closest('[data-remove]');
        if (toggle) {
            const tag = toggle.dataset.toggle;
            if (state.tags.includes(tag)) excludeTag(tag);
            else includeTag(tag);
        } else if (remove) {
            removeTag(remove.dataset.remove);
        }
    });
    $('tagMode').addEventListener('click', event => {
        const button = event.target.closest('button');
        if (!button) return;
        state.tagAny = button.dataset.any === '1';
        changed();
    });
    $('popularTags').addEventListener('click', event => {
        const include = event.target.closest('[data-include]');
        const exclude = event.target.closest('[data-exclude]');
        if (include) includeTag(include.dataset.include);
        else if (exclude) excludeTag(exclude.dataset.exclude);
    });
    suggest('tag', '', undefined, 40).then(rows => {
        popularTags = rows;
        renderPopularTags();
    }).catch(() => { /* the list is optional */ });

    attachSuggest({
        input: $('authorInput'), list: $('authorSuggestions'), field: 'author',
        onPick: addAuthor,
        isSelected: author => state.authors.includes(author),
    });
    $('authorChips').addEventListener('click', event => {
        const remove = event.target.closest('[data-remove]');
        if (remove) removeAuthor(remove.dataset.remove);
    });

    const applyText = () => {
        const text = $('textInput').value.trim();
        if (text === state.text) return;
        state.text = text;
        changed();
    };
    $('textInput').addEventListener('change', applyText);
    $('textInput').addEventListener('keydown', event => {
        if (event.key === 'Enter') {
            event.preventDefault();
            applyText();
        }
    });

    $('tokensMin').addEventListener('change', readTokens);
    $('tokensMax').addEventListener('change', readTokens);
    $('tokenPresets').addEventListener('click', event => {
        const button = event.target.closest('[data-preset]');
        if (!button) return;
        const preset = TOKEN_PRESETS[Number(button.dataset.preset)];
        const active = state.tokensMin === preset.min && state.tokensMax === preset.max;
        state.tokensMin = active ? null : preset.min;
        state.tokensMax = active ? null : preset.max;
        changed();
    });
    $('nsfwMode').addEventListener('click', event => {
        const button = event.target.closest('button');
        if (!button) return;
        state.nsfw = button.dataset.nsfw;
        changed();
    });

    document.querySelectorAll('.field-chip').forEach(chip => chip.addEventListener('click', () => {
        const field = chip.dataset.field;
        const selected = state.fields.includes(field)
            ? state.fields.filter(f => f !== field)
            : FIELDS.filter(f => f === field || state.fields.includes(f));
        if (!selected.length) return;   // the search box needs at least one field
        state.fields = selected;
        savePrefs();
        onFieldsChange();
    }));

    $('filtersToggle').addEventListener('click', () => setDrawer(!$('sidebar').classList.contains('is-open')));
    $('drawerClose').addEventListener('click', () => setDrawer(false));
    $('drawerBackdrop').addEventListener('click', () => setDrawer(false));
    document.addEventListener('keydown', event => {
        if (event.key === 'Escape' && $('sidebar').classList.contains('is-open')) setDrawer(false);
    });
}
