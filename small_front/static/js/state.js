// The search as the page knows it: what is typed, which filters are on, the sort and the page.
// It is mirrored in the address bar, so links and the back button work.

export const FIELDS = ['name', 'author', 'tags', 'content'];
export const DEFAULT_FIELDS = ['name', 'author', 'tags'];
export const SORTS = ['best', 'new', 'old', 'name', 'popular'];
export const PER_PAGE = [24, 48, 96];

const PREFS_KEY = 'charArchive.searchOptions';

// Remembered between visits (when the address does not say otherwise)
const prefs = { fields: [...DEFAULT_FIELDS], perPage: 24 };
try {
    const saved = JSON.parse(localStorage.getItem(PREFS_KEY) || '{}');
    const fields = (saved.fields || []).filter(f => FIELDS.includes(f));
    if (fields.length) prefs.fields = FIELDS.filter(f => fields.includes(f));
    if (PER_PAGE.includes(saved.perPage)) prefs.perPage = saved.perPage;
} catch (e) { /* storage unavailable: keep the defaults */ }

function defaults() {
    return {
        q: '',              // the search box
        advanced: false,    // the box holds a query (AND / OR / fields) instead of plain words
        regex: false,       // ... whose terms are regular expressions
        fields: [...prefs.fields],
        sources: [],        // empty = every source
        tags: [],           // tags a card must have
        xtags: [],          // tags a card must not have
        tagAny: false,      // any of `tags` instead of all
        authors: [],
        text: '',           // words in the card text
        tokensMin: null,
        tokensMax: null,
        nsfw: '',           // '', 'hide' or 'only'
        sort: 'best',
        page: 1,
        perPage: prefs.perPage,
    };
}

export const state = defaults();

export function savePrefs() {
    prefs.fields = [...state.fields];
    prefs.perPage = state.perPage;
    try {
        localStorage.setItem(PREFS_KEY, JSON.stringify(prefs));
    } catch (e) { /* storage unavailable */ }
}

function number(value) {
    const n = parseInt(value, 10);
    return Number.isFinite(n) && n >= 0 ? n : null;
}

// Read the state from an address's query string.
export function readUrl(search = location.search) {
    const params = new URLSearchParams(search);
    Object.assign(state, defaults());
    state.q = params.get('q') || '';
    state.advanced = params.get('adv') === '1';
    state.regex = state.advanced && params.get('re') === '1';
    if (params.has('in')) {
        const fields = params.get('in').split(',');
        const valid = FIELDS.filter(f => fields.includes(f));
        if (valid.length) state.fields = valid;
    }
    state.sources = (params.get('src') || '').split(',').filter(Boolean);
    state.tags = params.getAll('tag').filter(Boolean);
    state.xtags = params.getAll('xtag').filter(Boolean);
    state.tagAny = params.get('any') === '1';
    state.authors = params.getAll('author').filter(Boolean);
    state.text = params.get('text') || '';
    state.tokensMin = number(params.get('tmin'));
    state.tokensMax = number(params.get('tmax'));
    state.nsfw = ['hide', 'only'].includes(params.get('nsfw')) ? params.get('nsfw') : '';
    state.sort = SORTS.includes(params.get('sort')) ? params.get('sort') : 'best';
    state.page = Math.max(1, number(params.get('page')) || 1);
    if (PER_PAGE.includes(number(params.get('pp')))) state.perPage = number(params.get('pp'));
}

function sameFields(a, b) {
    return a.length === b.length && a.every(f => b.includes(f));
}

// The state as an address (only what differs from the defaults). `path` is the page
// it belongs to: "/" for the list, /card/<source>/<id> while a card is open.
export function writeUrl(path = '/') {
    const params = new URLSearchParams();
    if (state.q) params.set('q', state.q);
    if (state.advanced) params.set('adv', '1');
    if (state.advanced && state.regex) params.set('re', '1');
    if (!sameFields(state.fields, DEFAULT_FIELDS)) params.set('in', state.fields.join(','));
    if (state.sources.length) params.set('src', state.sources.join(','));
    state.tags.forEach(tag => params.append('tag', tag));
    state.xtags.forEach(tag => params.append('xtag', tag));
    if (state.tagAny && state.tags.length > 1) params.set('any', '1');
    state.authors.forEach(author => params.append('author', author));
    if (state.text) params.set('text', state.text);
    if (state.tokensMin !== null) params.set('tmin', String(state.tokensMin));
    if (state.tokensMax !== null) params.set('tmax', String(state.tokensMax));
    if (state.nsfw) params.set('nsfw', state.nsfw);
    if (state.sort !== 'best') params.set('sort', state.sort);
    if (state.page > 1) params.set('page', String(state.page));
    if (state.perPage !== 24) params.set('pp', String(state.perPage));
    const query = params.toString();
    return path + (query ? `?${query}` : '');
}

// Parameters of /api/search for the current state.
export function apiParams() {
    const params = new URLSearchParams();
    params.set('q', state.q);
    if (state.advanced) {
        if (state.regex) params.set('regex', '1');
    } else {
        params.set('mode', 'simple');
    }
    params.set('fields', state.fields.join(','));
    if (state.sources.length) params.set('source', state.sources.join(','));
    state.tags.forEach(tag => params.append('tag', tag));
    state.xtags.forEach(tag => params.append('xtag', tag));
    if (state.tagAny && state.tags.length > 1) params.set('tag_mode', 'any');
    state.authors.forEach(author => params.append('author', author));
    if (state.text) params.set('text', state.text);
    if (state.tokensMin !== null) params.set('tokens_min', String(state.tokensMin));
    if (state.tokensMax !== null) params.set('tokens_max', String(state.tokensMax));
    if (state.nsfw) params.set('nsfw', state.nsfw);
    params.set('sort', state.sort);
    params.set('page', String(state.page));
    params.set('per_page', String(state.perPage));
    return params;
}

export function filterCount() {
    return (state.sources.length ? 1 : 0) + state.tags.length + state.xtags.length + state.authors.length
        + (state.text ? 1 : 0) + (state.tokensMin !== null || state.tokensMax !== null ? 1 : 0)
        + (state.nsfw ? 1 : 0);
}

export function clearFilters() {
    Object.assign(state, {
        sources: [], tags: [], xtags: [], tagAny: false, authors: [], text: '',
        tokensMin: null, tokensMax: null, nsfw: '',
    });
}

// ---- Changing the state ---------------------------------------------------

let listener = () => {};

// Called with {push} whenever the search has to run again.
export function onChange(callback) {
    listener = callback;
}

// A filter changed: go back to the first page and search again.
export function changed({ keepPage = false } = {}) {
    if (!keepPage) state.page = 1;
    listener({ push: true });
}

export function includeTag(tag) {
    tag = tag.trim().toLowerCase();
    if (!tag) return;
    state.xtags = state.xtags.filter(t => t !== tag);
    if (!state.tags.includes(tag)) state.tags.push(tag);
    changed();
}

export function excludeTag(tag) {
    tag = tag.trim().toLowerCase();
    if (!tag) return;
    state.tags = state.tags.filter(t => t !== tag);
    if (!state.xtags.includes(tag)) state.xtags.push(tag);
    changed();
}

export function removeTag(tag) {
    state.tags = state.tags.filter(t => t !== tag);
    state.xtags = state.xtags.filter(t => t !== tag);
    changed();
}

export function addAuthor(author) {
    author = author.trim();
    if (!author) return;
    if (!state.authors.some(a => a.toLowerCase() === author.toLowerCase())) state.authors.push(author);
    changed();
}

export function removeAuthor(author) {
    state.authors = state.authors.filter(a => a !== author);
    changed();
}
