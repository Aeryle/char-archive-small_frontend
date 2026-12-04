// The card details dialog.

import { character } from './api.js';
import { addAuthor, excludeTag, includeTag } from './state.js';
import {
    $, cardFromPath, cardPath, cardUrl, compactCount, downloadsTitle, escapeHtml, formatCount, imageUrl, sourceLabel,
} from './util.js';

const SECTIONS = [
    { title: 'Description', keys: ['description', 'char_persona'], open: true },
    { title: 'Personality', keys: ['personality'] },
    { title: 'Scenario', keys: ['scenario', 'world_scenario'] },
    { title: 'First message', keys: ['first_mes', 'char_greeting'], open: true },
    { title: 'Example messages', keys: ['mes_example', 'example_dialogue'] },
    { title: 'Creator notes', keys: ['creator_notes'] },
    { title: 'System prompt', keys: ['system_prompt'] },
    { title: 'Post-history instructions', keys: ['post_history_instructions'] },
];
// Sections longer than this start collapsed behind "Show all".
const LONG_TEXT = 1200;
// Card links used to be /#/card/<source>/<id>; they still work.
const OLD_HASH_PREFIX = '#/card/';
const PAGE_TITLE = document.title;

let cards = [];          // the result list the dialog steps through
let position = -1;
let current = null;      // {source, id}
let returnFocus = null;
let request = 0;

function text(value) {
    return typeof value === 'string' ? value : '';
}

// The card's own tags as written, followed by the tags only the search index
// has for it (those the source site lists but the card does not).
function cardTags(data, indexed) {
    let tags = data.tags;
    if (typeof tags === 'string') tags = tags.split(',');
    if (!Array.isArray(tags)) tags = [];
    const seen = new Set();
    return tags.filter(tag => typeof tag === 'string').map(tag => tag.replace(/[\r\n\t]/g, ' ').trim())
        .concat(Array.isArray(indexed) ? indexed : [])
        .filter(tag => {
            const key = tag.toLowerCase();
            if (!tag || tag.length > 100 || seen.has(key)) return false;
            seen.add(key);
            return true;
        });
}

function section(title, body, open, index) {
    const long = body.length > LONG_TEXT;
    return `
        <details class="detail-section" ${open ? 'open' : ''}>
            <summary>${escapeHtml(title)}<span class="size">${formatCount(body.length)} characters</span></summary>
            <div class="detail-text${long ? ' is-collapsed' : ''}" id="detailText${index}">${escapeHtml(body)}</div>
            ${long ? `<div class="px-3 pb-3"><button type="button" class="link text-sm" data-expand="detailText${index}">Show all</button></div>` : ''}
        </details>`;
}

function render(card, row) {
    const definition = card.definition && typeof card.definition === 'object' ? card.definition : {};
    const data = definition.data && typeof definition.data === 'object' ? definition.data : definition;
    // What the search index holds for the card; the row of the result list as a fallback.
    const info = card.index || row || {};
    const name = info.name || text(card.name) || text(data.name) || 'Unnamed character';
    const author = info.author || text(card.author) || text(data.creator);
    const tags = cardTags(data, card.index ? card.index.tags : null);
    const path = cardPath(current.source, current.id);
    const hash = card.image_hash;
    document.title = `${name} · ${PAGE_TITLE}`;

    const sections = [];
    SECTIONS.forEach(({ title, keys, open }) => {
        const body = keys.map(key => text(data[key])).find(value => value.trim());
        if (body) sections.push([title, body, Boolean(open)]);
    });
    const greetings = Array.isArray(data.alternate_greetings)
        ? data.alternate_greetings.filter(g => typeof g === 'string' && g.trim()) : [];
    greetings.forEach((greeting, index) => {
        sections.splice(Math.min(sections.length, 4 + index), 0, [`Alternate greeting ${index + 1}`, greeting, false]);
    });

    const badges = [`<span class="badge badge-accent">${escapeHtml(sourceLabel(current.source))}</span>`];
    if (card.added) badges.push(`<span class="badge">added ${new Date(card.added).toLocaleDateString()}</span>`);
    if (info.tokens !== null && info.tokens !== undefined) badges.push(`<span class="badge">${formatCount(info.tokens)} tokens</span>`);
    if (info.popularity !== null && info.popularity !== undefined) {
        badges.push(`<span class="badge" title="${downloadsTitle({ popularity: info.popularity, source: current.source })}">↓ ${compactCount(info.popularity)} downloads</span>`);
    }
    if (info.nsfw) badges.push('<span class="badge">NSFW</span>');

    $('modalContent').innerHTML = `
        <div class="flex flex-col md:flex-row gap-6 md:gap-8">
            <div class="md:w-72 md:shrink-0">
                <div class="rounded-xl overflow-hidden border border-dark-border bg-dark-surface">
                    ${hash ? `<img src="${imageUrl(hash)}" alt="${escapeHtml(name)}" class="w-full" id="modalImage">`
                           : '<div class="image-missing" style="aspect-ratio: 3 / 4" aria-hidden="true">?</div>'}
                </div>
                <div class="grid grid-cols-2 gap-2 mt-3">
                    <a class="btn btn-primary" href="/api/card/${path}" download title="Download the card as a PNG with the character data embedded">PNG card</a>
                    <a class="btn" href="/api/card/${path}/json" download title="Download the character definition as JSON">JSON</a>
                    ${hash ? `<a class="btn" href="${imageUrl(hash)}" target="_blank" rel="noopener" title="Open the full-size image">Image</a>` : '<span></span>'}
                    <button type="button" class="btn" data-copy-link title="Copy a link to this card">Copy link</button>
                </div>
            </div>
            <div class="min-w-0 flex-1 text-left">
                <h2 id="modalTitle" class="text-2xl sm:text-3xl font-bold text-white pr-28 break-words">${escapeHtml(name)}</h2>
                <p class="mt-1 text-gray-400">
                    ${author ? `by <button type="button" class="link font-medium" data-author="${escapeHtml(author)}" title="Show cards by this author">${escapeHtml(author)}</button>` : 'Unknown author'}
                </p>
                <div class="flex flex-wrap gap-1.5 mt-3">${badges.join('')}</div>
                ${tags.length ? `
                    <div class="flex flex-wrap gap-1.5 mt-4" aria-label="Tags">
                        ${tags.map(tag => `
                            <span class="tag">
                                <button type="button" data-tag="${escapeHtml(tag)}" title="Search for cards with this tag">${escapeHtml(tag)}</button>
                                <button type="button" class="tag-minus" data-xtag="${escapeHtml(tag)}" title="Hide cards with this tag" aria-label="Exclude ${escapeHtml(tag)}">−</button>
                            </span>`).join('')}
                    </div>` : ''}
                <div class="mt-5 space-y-2.5">
                    ${sections.length ? sections.map(([title, body, open], index) => section(title, body, open, index)).join('')
                                      : '<p class="text-gray-500 text-sm">This card has no text.</p>'}
                </div>
            </div>
        </div>`;
}

function updateNav() {
    $('modalPrev').disabled = position <= 0;
    $('modalNext').disabled = position < 0 || position >= cards.length - 1;
    $('modalPrev').hidden = $('modalNext').hidden = position < 0;
}

// The address of the page as it is now: the open card's, or the list's.
export function pagePath() {
    return current ? cardUrl(current.source, current.id) : '/';
}

async function load(source, id, row) {
    current = { source, id };
    updateNav();
    $('modalContent').innerHTML = `
        <div class="flex flex-col md:flex-row gap-6 md:gap-8">
            <div class="md:w-72 md:shrink-0"><div class="skeleton rounded-xl" style="aspect-ratio: 3 / 4"></div></div>
            <div class="flex-1 space-y-3"><div class="skeleton h-8 w-2/3 rounded"></div><div class="skeleton h-4 w-1/3 rounded"></div><div class="skeleton h-40 rounded-xl"></div></div>
        </div>`;
    const ticket = ++request;
    try {
        const card = await character(source, id);
        if (ticket === request) render(card, row);
    } catch (error) {
        if (ticket === request) {
            $('modalContent').innerHTML = `<div class="py-12 text-center text-red-400">${escapeHtml(error.message || 'Failed to load the card')}</div>`;
        }
    }
    $('modal').scrollTop = 0;
}

function show(source, id, row) {
    if ($('modal').hidden) {
        returnFocus = document.activeElement;
        $('modal').hidden = false;
        document.body.style.overflow = 'hidden';
        $('modalClose').focus();
    }
    load(source, id, row);
}

function indexOf(card) {
    return card ? cards.findIndex(c => c.source === card.source && String(c.id) === String(card.id)) : -1;
}

// The result list the dialog steps through with previous / next.
export function setCardList(list) {
    cards = list;
    position = indexOf(current);
    updateNav();
}

// Open a card of the given result list. It gets its own history entry, so Back closes it.
export function openFromList(list, index) {
    cards = list;
    position = index;
    show(list[index].source, list[index].id, list[index]);
    history.pushState({ card: true }, '', pagePath() + location.search);
}

// Close the dialog. Unless told otherwise the address goes back to the list as well.
export function closeCard({ navigate = true } = {}) {
    if ($('modal').hidden) return;
    $('modal').hidden = true;
    document.body.style.overflow = '';
    document.title = PAGE_TITLE;
    request++;
    current = null;
    position = -1;
    if (returnFocus && document.contains(returnFocus)) returnFocus.focus();
    if (!navigate || !cardFromPath(location.pathname)) return;
    // Opened from the list on this page: the list is the previous history entry.
    // Otherwise the card was the page that was loaded, and the list takes its place.
    if (history.state && history.state.card) history.back();
    else history.replaceState(null, '', '/' + location.search);
}

function step(delta) {
    const next = position + delta;
    if (position < 0 || next < 0 || next >= cards.length) return;
    position = next;
    load(cards[next].source, cards[next].id, cards[next]);
    history.replaceState(history.state, '', pagePath() + location.search);
}

// Make the dialog match the address: open the card of /card/<source>/<id>, or close it.
export function openFromAddress() {
    if (location.hash.startsWith(OLD_HASH_PREFIX)) {
        const old = cardFromPath('/card/' + location.hash.slice(OLD_HASH_PREFIX.length));
        if (old) history.replaceState(null, '', cardUrl(old.source, old.id) + location.search);
    }
    const card = cardFromPath(location.pathname);
    if (!card) {
        closeCard({ navigate: false });
        return;
    }
    if (current && current.source === card.source && current.id === card.id) return;
    position = indexOf(card);
    show(card.source, card.id, position >= 0 ? cards[position] : null);
}

export function initModal() {
    $('modalClose').addEventListener('click', () => closeCard());
    $('modal').addEventListener('click', event => {
        // A click on the area around the panel closes the dialog. Test for that area itself:
        // "not inside the panel" is also true of a button that removed itself while handling
        // the click, which is how "Show all" used to close the dialog.
        if (event.target === $('modal') || event.target === $('modalBackdrop')) closeCard();
    });
    $('modalPrev').addEventListener('click', () => step(-1));
    $('modalNext').addEventListener('click', () => step(1));
    document.addEventListener('keydown', event => {
        if ($('modal').hidden) return;
        if (event.key === 'Escape') closeCard();
        else if (event.key === 'ArrowLeft') step(-1);
        else if (event.key === 'ArrowRight') step(1);
    });

    $('modalContent').addEventListener('click', event => {
        const tag = event.target.closest('[data-tag]');
        const xtag = event.target.closest('[data-xtag]');
        const author = event.target.closest('[data-author]');
        const expand = event.target.closest('[data-expand]');
        const copy = event.target.closest('[data-copy-link]');
        if (tag || xtag || author) {
            // The search that follows writes the address.
            closeCard({ navigate: false });
            if (tag) includeTag(tag.dataset.tag);
            else if (xtag) excludeTag(xtag.dataset.xtag);
            else addAuthor(author.dataset.author);
        } else if (expand) {
            $(expand.dataset.expand).classList.remove('is-collapsed');
            expand.parentElement.remove();
        } else if (copy) {
            const done = () => {
                copy.textContent = 'Copied';
                setTimeout(() => { copy.textContent = 'Copy link'; }, 1500);
            };
            if (navigator.clipboard) navigator.clipboard.writeText(location.origin + pagePath()).then(done, () => {});
        }
    });
    $('modalContent').addEventListener('error', event => {
        if (event.target.id !== 'modalImage') return;
        const placeholder = document.createElement('div');
        placeholder.className = 'image-missing';
        placeholder.style.aspectRatio = '3 / 4';
        placeholder.textContent = '?';
        event.target.replaceWith(placeholder);
    }, true);

    openFromAddress();
}
