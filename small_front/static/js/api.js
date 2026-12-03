// Calls to the archive's JSON API.

import { cardPath } from './util.js';

export class ApiError extends Error {
    constructor(message, status, data) {
        super(message);
        this.status = status;
        this.data = data || {};
    }
}

async function getJson(url, signal) {
    let response;
    try {
        response = await fetch(url, { signal });
    } catch (error) {
        if (error.name === 'AbortError') throw error;
        throw new ApiError('The server could not be reached.', 0);
    }
    let data = null;
    try {
        data = await response.json();
    } catch (error) {
        // not JSON: fall through to the status check
    }
    if (!response.ok || (data && data.error && !Array.isArray(data))) {
        throw new ApiError((data && data.error) || `Request failed (HTTP ${response.status})`, response.status, data);
    }
    return data;
}

export function search(params, signal) {
    return getJson(`/api/search?${params}`, signal);
}

export function suggest(field, text, signal, limit = 12) {
    const params = new URLSearchParams({ field, q: text, limit: String(limit) });
    return getJson(`/api/suggest?${params}`, signal);
}

export function stats() {
    return getJson('/api/stats');
}

export function character(source, id) {
    return getJson(`/api/character/${cardPath(source, id)}`);
}

// Check a query without running it; resolves to {ok, query} or {ok: false, error, position}.
export function parseQuery(text, { simple = false, regex = false } = {}) {
    const params = new URLSearchParams({ q: text });
    if (simple) params.set('mode', 'simple');
    if (regex) params.set('regex', '1');
    return getJson(`/api/parse?${params}`);
}
