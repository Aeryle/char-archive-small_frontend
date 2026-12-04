// Small helpers shared by the page's modules.

export const SOURCE_LABELS = {
    chub: 'Chub',
    char_tavern: 'Character Tavern',
    risuai: 'RisuAI',
    nyaime: 'Nyaime',
    booru: 'Booru',
    webring: 'Webring',
    generic: 'Generic',
};

export function sourceLabel(source) {
    return SOURCE_LABELS[source] || source;
}

export function $(id) {
    return document.getElementById(id);
}

const HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

export function escapeHtml(text) {
    if (text === null || text === undefined) return '';
    return String(text).replace(/[&<>"']/g, ch => HTML_ESCAPES[ch]);
}

export function formatCount(n) {
    return Number(n || 0).toLocaleString();
}

// 1234 -> "1.2k", 1500000 -> "1.5M"
export function compactCount(n) {
    n = Number(n || 0);
    if (n >= 1e6) return (n / 1e6).toFixed(n >= 1e7 ? 0 : 1).replace(/\.0$/, '') + 'M';
    if (n >= 1e3) return (n / 1e3).toFixed(n >= 1e4 ? 0 : 1).replace(/\.0$/, '') + 'k';
    return String(Math.round(n));
}

// Tooltip for a card's download counter (each site counts its own way).
export function downloadsTitle(card) {
    return `${formatCount(card.popularity)} downloads on ${sourceLabel(card.source)} when the card was archived`;
}

export function debounce(fn, ms) {
    let timer = null;
    return (...args) => {
        clearTimeout(timer);
        timer = setTimeout(() => fn(...args), ms);
    };
}

// Clean up character card formatting for a short preview
export function cleanCardText(text) {
    if (!text) return '';
    return text
        // Remove [Character("Name") patterns
        .replace(/\[Character\s*\([^)]*\)\s*/gi, '')
        // Remove JSON-like key("value") patterns
        .replace(/\w+\s*\(\s*"[^"]*"\s*\)/g, '')
        // Remove opening brackets and braces at start
        .replace(/^[\[\{]+\s*/g, '')
        // Remove closing brackets and braces
        .replace(/[\]\}]+/g, ' ')
        // Remove standalone + signs
        .replace(/\s*\+\s*/g, ', ')
        // Clean up semicolons
        .replace(/\s*;\s*/g, '. ')
        // Remove {{user}} and {{char}} placeholders
        .replace(/\{\{(user|char)\}\}/gi, '')
        // Clean up multiple spaces
        .replace(/\s+/g, ' ')
        // Clean up multiple periods/commas
        .replace(/[.,]{2,}/g, '.')
        .trim();
}

// Mark the part of a suggestion that matches what was typed.
export function highlight(value, typed) {
    const index = typed ? value.toLowerCase().indexOf(typed.toLowerCase()) : -1;
    if (index < 0) return escapeHtml(value);
    return escapeHtml(value.slice(0, index))
        + '<mark>' + escapeHtml(value.slice(index, index + typed.length)) + '</mark>'
        + escapeHtml(value.slice(index + typed.length));
}

export function imageUrl(hash) {
    return hash ? `/image/${encodeURIComponent(hash)}` : '';
}

// Card ids may contain slashes (Character Tavern paths); keep them readable in URLs.
export function cardPath(source, id) {
    return `${encodeURIComponent(source)}/${String(id).split('/').map(encodeURIComponent).join('/')}`;
}

// The address of a card's page. The pair (source, id) is what identifies a card everywhere:
// here, in /api/character/... and in /api/card/...
export function cardUrl(source, id) {
    return `/card/${cardPath(source, id)}`;
}

// The card an address path names, as {source, id}, or null.
export function cardFromPath(path) {
    if (!path.startsWith('/card/')) return null;
    let parts;
    try {
        parts = path.slice('/card/'.length).split('/').map(decodeURIComponent);
    } catch (error) {
        return null;
    }
    const [source, ...rest] = parts;
    const id = rest.join('/');
    return source && id ? { source, id } : null;
}
