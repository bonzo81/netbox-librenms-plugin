/**
 * librenms_sync.js
 *
 * Handles LibreNMS data synchronization for devices/VMs:
 * - Interface, cable, and IP address comparison tables
 * - Virtual chassis member selection and verification
 * - VRF assignment and verification
 * - Bulk operations and filtering
 * - Cache countdown timers
 *
 * Dependencies: Bootstrap 5, TomSelect, HTMX 2.x
 */

// ============================================
// CONSTANTS
// ============================================

const TOMSELECT_INIT_DELAY_MS = 100;
const COUNTDOWN_UPDATE_INTERVAL_MS = 1000;
const SYNC_CACHE_STATUS_TIMEOUT_MS = 15000;
const STALE_SYNC_CACHE_STATUS = Symbol('stale sync cache status');

/**
 * Return the CSRF token value, or null when the hidden input is missing/empty.
 * Callers MUST bail (running any needed UI cleanup) on null instead of reading
 * `.value` off a missing element, which throws a TypeError and breaks the handler.
 * @returns {string|null}
 */
function getCsrfToken() {
    const input = document.querySelector('[name=csrfmiddlewaretoken]');
    return input && input.value ? input.value : null;
}

/**
 * Return the LibreNMS server key of the sync page, or '' for the default server.
 *
 * The server panel renders a server_key input for every other server, so a page-wide input
 * lookup can name the wrong server. The page names its own server on #librenms-sync-tabs.
 */
function syncServerKey() {
    return document.getElementById('librenms-sync-tabs')?.dataset.serverKey || '';
}

/**
 * Show a Bootstrap modal, using native Bootstrap Modal when available,
 * falling back to manual DOM manipulation otherwise.
 * Matches the ModalManager pattern in librenms_import.js.
 * @param {HTMLElement} el - The modal element to show
 */
function showModal(el) {
    if (!el) return;

    // Register click-outside (backdrop) and dismiss-button handlers once per element.
    // These are needed regardless of whether Bootstrap is available — Tabler/NetBox
    // may not always wire up native Bootstrap backdrop-click behaviour for modals
    // opened programmatically.  Matches the safety-net pattern in librenms_import.js.
    if (!el._syncDismissHandlersBound) {
        // Click on the modal overlay (outside .modal-dialog) → close
        el.addEventListener('click', function (e) {
            if (e.target === el) {
                hideModal(el);
            }
        });
        // data-bs-dismiss="modal" buttons → close
        el.addEventListener('click', function (e) {
            if (e.target.closest('[data-bs-dismiss="modal"]')) {
                hideModal(el);
            }
        });
        el._syncDismissHandlersBound = true;
    }

    stopFilters();

    // Try Bootstrap 5 native (preferred — handles dismiss, backdrop, keyboard)
    if (typeof bootstrap !== 'undefined' && bootstrap.Modal) {
        const instance = bootstrap.Modal.getInstance(el) || new bootstrap.Modal(el);
        instance.show();
        return;
    }

    // Fallback: manual DOM manipulation
    const openBelow = Array.from(document.querySelectorAll('.modal.show')).filter((modal) => modal !== el);
    // Focus goes back to the opener on close, so a key such as Escape reaches the modal below again.
    el._syncReturnFocus = document.activeElement;
    el.classList.add('show');
    el.style.display = 'block';
    el.setAttribute('aria-modal', 'true');
    el.removeAttribute('aria-hidden');
    document.body.classList.add('modal-open');
    if (openBelow.length) {
        // A modal over an open modal gets its own backdrop, and both stack above the modal below.
        const top = Math.max(...openBelow.map((modal) => Number(getComputedStyle(modal).zIndex) || 1055));
        const stacked = document.createElement('div');
        stacked.className = 'modal-backdrop fade show';
        stacked.style.zIndex = String(top + 5);
        el.style.zIndex = String(top + 10);
        el.before(stacked);
        el._syncStackedBackdrop = stacked;
        return;
    }
    let backdrop = document.querySelector('.modal-backdrop');
    if (!backdrop) {
        backdrop = document.createElement('div');
        backdrop.className = 'modal-backdrop fade show';
        document.body.appendChild(backdrop);
    }

    // Backdrop element click → close (only needed in manual fallback).
    // Bind once per backdrop so repeated showModal() calls do not stack handlers.
    if (!backdrop._syncBackdropClickBound) {
        backdrop.addEventListener('click', function () {
            const openModals = document.querySelectorAll('.modal.show');
            if (openModals.length) {
                hideModal(openModals[openModals.length - 1]);
            }
        });
        backdrop._syncBackdropClickBound = true;
    }
}

/**
 * Hide a Bootstrap modal, using native Bootstrap Modal when available,
 * falling back to manual DOM cleanup otherwise.
 * @param {HTMLElement} el - The modal element to hide
 */
function hideModal(el) {
    if (!el) return;

    // Try Bootstrap 5 native (preferred)
    if (typeof bootstrap !== 'undefined' && bootstrap.Modal) {
        const instance = bootstrap.Modal.getInstance(el);
        if (instance) {
            instance.hide();
            return;
        }
    }

    // Fallback: manual DOM cleanup
    el.classList.remove('show');
    el.style.display = 'none';
    el.setAttribute('aria-hidden', 'true');
    el.removeAttribute('aria-modal');
    el.style.removeProperty('z-index');
    el._syncStackedBackdrop?.remove();
    el._syncStackedBackdrop = null;
    if (el.contains(document.activeElement) && el._syncReturnFocus?.isConnected) el._syncReturnFocus.focus();
    el._syncReturnFocus = null;
    // A modal still open below keeps its backdrop and the scroll lock.
    if (document.querySelector('.modal.show')) return;
    document.querySelectorAll('.modal-backdrop').forEach((backdrop) => backdrop.remove());
    document.body.classList.remove('modal-open');
    document.body.style.removeProperty('padding-right');
    document.body.style.removeProperty('overflow');
}

// Helper to read CSRF token from cookies
function getCookie(name) {
    let cookieValue = null;
    if (document.cookie && document.cookie !== '') {
        const cookies = document.cookie.split(';');
        for (let i = 0; i < cookies.length; i++) {
            const cookie = cookies[i].trim();
            if (cookie.substring(0, name.length + 1) === (name + '=')) {
                cookieValue = decodeURIComponent(cookie.substring(name.length + 1));
                break;
            }
        }
    }
    return cookieValue;
}

/**
 * Extract a human-readable error message from a non-2xx fetch Response.
 * Attempts JSON parse first, checking error/message/detail fields.
 * Falls back to raw response text. Truncates to 300 characters.
 * @param {Response} response
 * @returns {Promise<string>}
 */
function fetchErrorMessage(response) {
    return response.text().then(t => {
        const ct = (response.headers.get('Content-Type') || '').toLowerCase();
        let msg = t || `HTTP ${response.status}`;
        if (ct.includes('application/json')) {
            try { const d = JSON.parse(t); msg = d.error || d.message || d.detail || msg; } catch (_) {}
        }
        if (msg.length > 300) msg = msg.slice(0, 300) + '...';
        return msg;
    });
}

/**
 * Reject a failed fetch() answer; only a JSON response supplies a refusal reason.
 *
 * @param {Response} response
 * @param {string} label - The prefix of the logged message
 * @returns {Promise<never>}
 */
function rejectWithRefusal(response, label) {
    const contentType = (response.headers.get('Content-Type') || '').toLowerCase();
    if (!contentType.includes('application/json')) {
        return Promise.reject(new Error(`${label} ${response.status}`));
    }
    return fetchErrorMessage(response).then(msg => {
        const error = new Error(`${label} ${response.status}: ${msg}`);
        error.refusal = msg;
        throw error;
    });
}

/**
 * Return *text* trimmed and ending in a full stop, so a next sentence does not run into it.
 *
 * @param {string} text
 * @returns {string}
 */
function withFullStop(text) {
    const sentence = String(text).trim();
    return /[.!?]$/.test(sentence) ? sentence : sentence + '.';
}

/**
 * Show an error in NetBox's standard Django-message toast area.
 *
 * @param {string} message
 */
function showErrorToast(message) {
    const container = document.getElementById('django-messages');
    const text = String(message || 'Server error').trim();

    if (!container) {
        console.error('LibreNMS plugin error:', text);
        return;
    }

    const toast = document.createElement('div');
    toast.className = 'toast toast-dark border-0 shadow-sm';
    toast.setAttribute('role', 'alert');
    toast.setAttribute('aria-live', 'assertive');
    toast.setAttribute('aria-atomic', 'true');
    toast.setAttribute('data-bs-delay', '12000');

    const header = document.createElement('div');
    header.className = 'toast-header text-bg-danger';
    const icon = document.createElement('i');
    icon.className = 'mdi mdi-alert-circle me-1';
    header.appendChild(icon);
    header.appendChild(document.createTextNode(' Error'));
    const closeButton = document.createElement('button');
    closeButton.type = 'button';
    closeButton.className = 'btn-close me-0 m-auto';
    closeButton.setAttribute('data-bs-dismiss', 'toast');
    closeButton.setAttribute('aria-label', 'Close');
    header.appendChild(closeButton);

    const body = document.createElement('div');
    body.className = 'toast-body';
    body.textContent = text;

    toast.appendChild(header);
    toast.appendChild(body);
    container.appendChild(toast);
    // NetBox bundles Bootstrap as an ES module, so `window.bootstrap` is not
    // available to plugin scripts. Display the standard toast markup directly.
    toast.classList.add('show');
    closeButton.addEventListener('click', () => toast.remove());
    window.setTimeout(() => toast.remove(), 12000);
}

/**
 * Extract device/VM ID and type from current URL pathname.
 * Supports multiple URL patterns:
 * - /dcim/devices/{id}/
 * - /virtualization/virtual-machines/{id}/
 * - /plugins/librenms_plugin/device/{id}/
 * - /plugins/librenms_plugin/vm/{id}/
 * - /plugins/librenms_plugin/virtualmachine/{id}/
 *
 * @returns {Object|null} Object with {id: string, type: 'device'|'virtualmachine'} or null if not found
 */
function getDeviceIdFromUrl() {
    const pathname = window.location.pathname;
    const pathParts = pathname.split('/');

    // Try device patterns
    const deviceIdMatch = pathname.match(/\/devices\/(\d+)\//);
    if (deviceIdMatch) {
        return { id: deviceIdMatch[1], type: 'device' };
    }

    // Try virtual machine patterns
    const vmIdMatch = pathname.match(/\/virtual-machines\/(\d+)\//);
    if (vmIdMatch) {
        return { id: vmIdMatch[1], type: 'virtualmachine' };
    }

    // Try plugin device pattern
    const pluginDeviceMatch = pathname.match(/\/plugins\/librenms_plugin\/device\/(\d+)\//);
    if (pluginDeviceMatch) {
        return { id: pluginDeviceMatch[1], type: 'device' };
    }

    // Try plugin VM patterns
    const pluginVMMatch = pathname.match(/\/plugins\/librenms_plugin\/vm\/(\d+)\//);
    if (pluginVMMatch) {
        return { id: pluginVMMatch[1], type: 'virtualmachine' };
    }

    // Try plugin virtualmachine pattern (alternate)
    const pluginVirtualMachineMatch = pathname.match(/\/plugins\/librenms_plugin\/virtualmachine\/(\d+)\//);
    if (pluginVirtualMachineMatch) {
        return { id: pluginVirtualMachineMatch[1], type: 'virtualmachine' };
    }

    // Also check path parts for edge cases
    const deviceIndex = pathParts.indexOf('devices');
    const vmIndex = pathParts.indexOf('virtual-machines');
    const pluginDeviceIndex = pathParts.indexOf('device');
    const pluginVMIndex = pathParts.indexOf('virtualmachine');

    if (deviceIndex !== -1 && deviceIndex + 1 < pathParts.length) {
        const id = pathParts[deviceIndex + 1];
        if (/^\d+$/.test(id)) return { id, type: 'device' };
    } else if (vmIndex !== -1 && vmIndex + 1 < pathParts.length) {
        const id = pathParts[vmIndex + 1];
        if (/^\d+$/.test(id)) return { id, type: 'virtualmachine' };
    } else if (pluginDeviceIndex !== -1 && pluginDeviceIndex + 1 < pathParts.length) {
        const id = pathParts[pluginDeviceIndex + 1];
        if (/^\d+$/.test(id)) return { id, type: 'device' };
    } else if (pluginVMIndex !== -1 && pluginVMIndex + 1 < pathParts.length) {
        const id = pathParts[pluginVMIndex + 1];
        if (/^\d+$/.test(id)) return { id, type: 'virtualmachine' };
    }

    return null;
}

// ============================================
// CACHE COUNTDOWN TIMERS
// ============================================

// Show the remaining cache lifetime below Refresh.
function initializeCountdown(elementId) {
    const countdownElement = document.getElementById(elementId);
    if (!countdownElement) return;
    const expiry = new Date(countdownElement.dataset.expiry).getTime();
    const timeout = Number(countdownElement.dataset.timeout);
    // Count on the server clock that rendered the expiry; keep the first offset, because every htmx swap restarts the countdown.
    if (countdownElement.dataset.clockOffset === undefined) {
        const serverNow = new Date(countdownElement.dataset.serverNow).getTime();
        countdownElement.dataset.clockOffset = String(Number.isFinite(serverNow) ? serverNow - Date.now() : 0);
    }
    const clockOffset = Number(countdownElement.dataset.clockOffset);
    let countdownInterval;

    function updateCountdown() {
        if (!countdownElement.isConnected) {
            clearInterval(countdownInterval);
            return;
        }
        const distance = expiry - (Date.now() + clockOffset);
        const remaining = Math.max(0, Math.ceil(distance / 1000));
        const text = remaining > 0
            ? `Cached data expires in ${Math.floor(remaining / 60)}m ${remaining % 60}s. Refresh to fetch it again.`
            : 'Cached data expired. Refresh to fetch it again.';
        const fill = countdownElement.querySelector('.sync-cache-fill');
        if (fill) fill.style.width = `${Math.max(0, Math.min(100, distance / (timeout * 1000) * 100))}%`;
        countdownElement.classList.toggle('is-warning', remaining > 0 && remaining < 60);
        countdownElement.classList.toggle('is-expired', remaining === 0);
        countdownElement.setAttribute('aria-valuenow', String(Math.min(timeout, remaining)));
        countdownElement.setAttribute('aria-valuetext', text);
        countdownElement.title = text;
        const description = countdownElement.querySelector('.sync-cache-remaining');
        if (description) description.textContent = remaining < 60 ? `${remaining}s` : `${Math.ceil(remaining / 60)}m`;
        if (remaining === 0) {
            clearInterval(countdownInterval);
            expireSyncTabFromElement(countdownElement);
        }
    }

    countdownInterval = setInterval(updateCountdown, COUNTDOWN_UPDATE_INTERVAL_MS);
    updateCountdown();
    return countdownInterval;
}

// ============================================
// CROSS-TAB CACHE CONSISTENCY
// ============================================

/** Read the tabs of the page and the valid states; a tab swap can bring other tabs. */
function renderedSyncCacheContract() {
    let serialized = {};
    try {
        serialized = JSON.parse(document.getElementById('librenms-sync-cache-contract')?.textContent || '{}') || {};
    } catch (_) {
        serialized = {};
    }
    return {
        contract: serialized.tabs || {},
        validStates: new Set(Array.isArray(serialized.states) ? serialized.states : []),
    };
}

function syncCacheController() {
    const root = document.getElementById('librenms-sync-cache-state');
    if (!root) return null;
    if (root._controller) return root._controller;

    let initial = {};
    const initialElement = document.getElementById('librenms-sync-cache-initial');
    if (initialElement) {
        try {
            initial = JSON.parse(initialElement.textContent) || {};
        } catch (_) {
            initial = {};
        }
    }
    root._controller = {
        root,
        status: initial,
        ...renderedSyncCacheContract(),
        invalidatedLocally: new Set(),
        failClosedTabs: new Set(),
        ownRevisions: new Set(),
        pendingRestores: new Set(),
        requiredSourceFragments: new Set(),
        notifiedRevisions: new Set(),
        checking: null,
        recheckPending: false,
        statusChecksDisabled: false,
        statusGeneration: 0,
        lastCheckFailed: false,
        lostFocus: false,
    };
    Object.entries(initial).forEach(([tab, state]) => {
        const content = syncCacheContent(tab);
        if (content && !state.snapshot_available && !isColdSyncCacheState(state)) {
            root._controller.invalidatedLocally.add(tab);
            clearSyncTabContent(tab, syncCacheUnavailableReason(tab, state));
        }
        updateSyncCacheTabState(tab, state);
    });
    return root._controller;
}

function syncCacheTabSpec(tab) {
    return syncCacheController()?.contract?.[tab] || null;
}

function syncCacheContent(tab) {
    const contentId = syncCacheTabSpec(tab)?.content_id;
    return contentId ? document.getElementById(contentId) : null;
}

function syncCacheLabel(tab) {
    return syncCacheTabSpec(tab)?.label || 'Sync';
}

function isColdSyncCacheState(state) {
    return Boolean(
        state &&
        state.state === 'missing' &&
        !state.snapshot_available &&
        !state.revision &&
        !state.timestamp &&
        !state.reason &&
        !state.refresh_error
    );
}

function updateSyncCacheTabState(tab, state) {
    const tabLink = document.getElementById(`${tab}-tab`);
    if (!tabLink) return;
    const cold = isColdSyncCacheState(state);
    const cacheUnavailable = !cold && (
        !state ||
        !state.snapshot_available ||
        ['invalidated', 'refresh_failed', 'missing', 'expired'].includes(state.state)
    );
    const ready = !cold && !cacheUnavailable && Boolean(state?.snapshot_available);
    const unavailable = (
        cacheUnavailable &&
        !tabLink.classList.contains('active') &&
        state?.attention_required !== false
    );
    const label = tabLink.dataset.tabLabel || syncCacheLabel(tab);
    tabLink.classList.toggle('sync-cache-ready', ready);
    tabLink.classList.toggle('sync-cache-unavailable', unavailable);
    if (unavailable) {
        tabLink.setAttribute('aria-label', `${label}. Cached data is unavailable.`);
        tabLink.setAttribute('title', 'Cached data is unavailable. Refresh this tab.');
    } else if (ready) {
        tabLink.setAttribute('aria-label', `${label}. Cached data is available.`);
        tabLink.setAttribute('title', 'Cached data is available.');
    } else {
        tabLink.setAttribute('aria-label', label);
        tabLink.removeAttribute('title');
    }
}

function showSyncCacheNotice(message, revision, level = 'warning') {
    const controller = syncCacheController();
    if (!controller || (revision && controller.notifiedRevisions.has(revision))) return;

    let container = document.getElementById('librenms-sync-cache-notices');
    if (!container) {
        container = document.createElement('div');
        container.id = 'librenms-sync-cache-notices';
        controller.root.insertAdjacentElement('afterend', container);
    }
    if (level !== 'danger' && container.querySelector('.alert-danger')) return;
    if (revision) controller.notifiedRevisions.add(revision);
    const alertElement = document.createElement('div');
    alertElement.className = `alert alert-${level} alert-dismissible`;
    alertElement.setAttribute('role', 'alert');
    alertElement.appendChild(document.createTextNode(message));
    const dismiss = document.createElement('button');
    dismiss.type = 'button';
    dismiss.className = 'btn-close';
    dismiss.setAttribute('aria-label', 'Close');
    dismiss.addEventListener('click', () => alertElement.remove());
    alertElement.appendChild(dismiss);
    container.replaceChildren(alertElement);
}

function syncCacheReason(tab, state) {
    const source = syncCacheTabSpec(state.source_tab)?.label || 'another sync tab';
    const target = syncCacheLabel(tab);
    const relative = formatSyncCacheRelativeTime(state.timestamp);
    const suffix = relative ? ` ${relative}.` : '';
    if (state.same_user) {
        return `${target} data was cleared after you synchronized ${source} data from LibreNMS.${suffix}`;
    }
    return `${target} data was cleared because another user synchronized ${source} data from LibreNMS.${suffix}`;
}

function syncCacheUnavailableReason(tab, state) {
    if (state.state === 'refresh_failed') {
        const reason = state.reason || `${syncCacheLabel(tab)} refresh failed.`;
        return `${reason} Refresh this tab to try again.`;
    }
    if (state.state === 'missing' && !state.reason) {
        return `${syncCacheLabel(tab)} cache is unavailable. Refresh this tab to load current data.`;
    }
    return syncCacheReason(tab, state);
}

function syncCacheSummary(state) {
    if (state.same_user) {
        return 'Some sync data was cleared because you synchronized data from LibreNMS.';
    }
    return 'Some sync data was cleared because another user synchronized data from LibreNMS.';
}

function formatSyncCacheRelativeTime(timestamp) {
    const occurredAt = Date.parse(timestamp || '');
    if (!Number.isFinite(occurredAt)) return '';
    const seconds = Math.max(0, Math.floor((Date.now() - occurredAt) / 1000));
    if (seconds < 60) return 'Less than a minute ago';
    const minutes = Math.floor(seconds / 60);
    if (minutes < 60) return `${minutes} minute${minutes === 1 ? '' : 's'} ago`;
    const hours = Math.floor(minutes / 60);
    if (hours < 24) return `${hours} hour${hours === 1 ? '' : 's'} ago`;
    const days = Math.floor(hours / 24);
    return `${days} day${days === 1 ? '' : 's'} ago`;
}

function clearSyncTabContent(tab, message) {
    const content = syncCacheContent(tab);
    if (!content) return;
    const card = document.createElement('div');
    card.className = 'card';
    const body = document.createElement('div');
    body.className = 'card-body text-center text-muted py-4';
    const icon = document.createElement('i');
    icon.className = 'mdi mdi-sync-off mdi-48px';
    const text = document.createElement('p');
    text.className = 'mt-2 mb-0';
    text.textContent = message;
    body.append(icon, text);
    card.appendChild(body);
    // The query keeps an invalid filter, so its errors and the Clear link stay.
    const kept = Array.from(content.querySelectorAll('.sync-filter-errors'));
    const refresh = content.querySelector('.sync-tab-refresh-toolbar');
    if (refresh) {
        if (!refresh.querySelector('.sync-cache-bar.is-expired')) refresh.querySelector('.sync-cache-countdown')?.replaceChildren();
        const toolbar = document.createElement('div');
        toolbar.className = 'noprint sync-tab-primary-toolbar justify-content-end';
        toolbar.appendChild(refresh);
        content.replaceChildren(toolbar, ...kept, card);
    } else {
        content.replaceChildren(...kept, card);
    }
    content.dataset.cacheEmpty = 'true';
}

function failClosedSyncControls(message) {
    const controller = syncCacheController();
    if (!controller) return;
    Object.keys(controller.contract).forEach(tab => {
        controller.invalidatedLocally.add(tab);
        controller.failClosedTabs.add(tab);
        clearSyncTabContent(tab, message);
        updateSyncCacheTabState(tab, { state: 'invalidated', snapshot_available: false });
    });
    const sourceTab = activeSyncTab();
    document.querySelectorAll(
        '#librenms-sync-tabs button, #librenms-sync-tabs input, #librenms-sync-tabs select, #librenms-sync-tabs textarea, ' +
        '#htmx-modal-content button, #htmx-modal-content input, #htmx-modal-content select, #htmx-modal-content textarea'
    )
        .forEach(control => {
            if (control.disabled) return;
            control.disabled = true;
            control.dataset.cacheFailClosed = sourceTab;
        });
}

function restoreFailClosedSyncControls(status) {
    if (!status) return;
    document.querySelectorAll(
        '#librenms-sync-tabs [data-cache-fail-closed], #htmx-modal-content [data-cache-fail-closed]'
    )
        .forEach(control => {
            // A verified status restores pane chrome so users can create or reload a snapshot.
            // A modal acts on tab content, so it waits for that content to exist again.
            if (control.closest('#htmx-modal-content')) {
                const sourceTab = control.dataset.cacheFailClosed;
                const sourceState = status[sourceTab];
                const sourceContent = syncCacheContent(sourceTab);
                if (
                    !sourceState?.snapshot_available ||
                    !sourceContent ||
                    sourceContent.dataset.cacheEmpty === 'true'
                ) return;
            }
            delete control.dataset.cacheFailClosed;
            control.disabled = false;
        });
}

function expireSyncTabFromElement(element) {
    const pane = element.closest('.tab-pane[data-tab-id]');
    if (!pane) return;
    const tab = pane.dataset.tabId;
    const controller = syncCacheController();
    if (!controller) return;
    controller.invalidatedLocally.add(tab);
    clearSyncTabContent(tab, `${syncCacheLabel(tab)} cache expired. Refresh this tab to load current data.`);
    updateSyncCacheTabState(tab, { state: 'expired', snapshot_available: false });
}

function activeSyncTab() {
    const region = document.getElementById('librenms-sync-tabs');
    return region?.dataset.activeTab || new URLSearchParams(window.location.search).get('tab') || 'interfaces';
}

function renderedSyncCacheStatus() {
    const element = document.getElementById('librenms-sync-rendered-status');
    if (!element) return null;
    try {
        const status = JSON.parse(element.textContent) || null;
        return status && typeof status === 'object' && !Array.isArray(status) ? status : null;
    } catch (_) {
        return null;
    }
}

const SYNC_CACHE_GENERATION_HEADER = 'X-Sync-Cache-Generation';
const SYNC_CACHE_FRAGMENT_FAILED = 'Cache state could not be restored. Reload this tab before continuing.';

/**
 * Read the status generation a fragment load sent with its request.
 *
 * @param {CustomEvent} event - An htmx request lifecycle event.
 * @returns {?number} The generation the loader sent, or null for any other request.
 */
function syncCacheFragmentGeneration(event) {
    const header = event.detail?.requestConfig?.headers?.[SYNC_CACHE_GENERATION_HEADER];
    return header === undefined ? null : Number(header);
}

/**
 * Find the tab whose cached content an element holds.
 *
 * @param {?Element} element - Candidate cache content element.
 * @returns {string|undefined} The tab id, or undefined when the element holds no cached content.
 */
function syncCacheTabForContent(element) {
    const controller = syncCacheController();
    if (!element || !controller) return undefined;
    return Object.entries(controller.contract || {}).find(([, spec]) => spec.content_id === element.id)?.[0];
}

/**
 * Return the page query as htmx values: each key once, and a repeated key as an array of its values.
 *
 * @returns {Object<string, (string|string[])>} The query values by key.
 */
function pageQueryValues() {
    const values = Object.create(null);
    new URLSearchParams(window.location.search).forEach((value, key) => {
        values[key] = key in values ? [].concat(values[key], value) : value;
    });
    return values;
}

/**
 * Add the page query to a URL, for the keys that the URL does not state itself.
 *
 * @param {string} url - A same-origin URL that can carry its own query.
 * @returns {string} The absolute URL with the page query.
 */
function withPageQuery(url) {
    const target = new URL(url, window.location.href);
    const ownKeys = new Set(target.searchParams.keys());
    new URLSearchParams(window.location.search).forEach((value, key) => {
        if (!ownKeys.has(key)) target.searchParams.append(key, value);
    });
    return target.href;
}

// NetBox imports htmx as a module, so there is no htmx global and HTML written with innerHTML keeps
// no hx- bindings. The pane's hidden [data-fragment-loader] lets htmx request and swap the fragment,
// which binds the restored forms like every other swap.
/**
 * Reload a tab's cached content through the pane's htmx loader, so the fragment gets a full swap lifecycle.
 *
 * @param {string} tab - Tab id to reload.
 * @param {?number} statusGeneration - Status generation this load belongs to.
 * @param {?AbortSignal} signal - Signal that cancels the load.
 * @returns {Promise<void>} Rejects only when the signal aborts the load.
 */
function loadSyncCacheFragment(tab, statusGeneration = null, signal = null) {
    const pane = document.getElementById(tab);
    const content = syncCacheContent(tab);
    const controller = syncCacheController();
    const loader = pane?.querySelector('[data-fragment-loader]');
    if (!pane || !content || !controller || !loader) return Promise.resolve();
    if (signal?.aborted) return Promise.reject(new Error('Cache fragment request aborted'));
    const requestGeneration = statusGeneration ?? controller.statusGeneration;
    // The fragment renders for the page query, so it keeps the tab's filters, page and sort.
    loader.setAttribute('hx-vals', JSON.stringify({ ...pageQueryValues(), server_key: controller.root.dataset.serverKey }));
    // The fragment carries return_url links built from HX-Current-URL (tables/modules.py), which htmx sends itself.
    // The generation header tells the body's htmx:afterSwap handler this swap answers a status check.
    const fragmentHeaders = {
        'X-Requested-With': 'XMLHttpRequest',
        [SYNC_CACHE_GENERATION_HEADER]: String(requestGeneration),
    };
    const fragmentCsrf = getCsrfToken();
    if (fragmentCsrf) fragmentHeaders['X-CSRFToken'] = fragmentCsrf;
    loader.setAttribute('hx-headers', JSON.stringify(fragmentHeaders));
    return new Promise((resolve, reject) => {
        let requestXhr = null;
        let confirmFired = false;
        const captureConfirm = () => { confirmFired = true; };
        const captureRequest = event => { requestXhr = event.detail.xhr; };
        const holdStaleResponse = event => {
            if (event.detail.xhr === requestXhr && controller.statusGeneration !== requestGeneration) {
                event.detail.shouldSwap = false;
            }
        };
        const abortRequest = () => requestXhr?.abort();
        const release = () => {
            loader.removeEventListener('htmx:confirm', captureConfirm);
            loader.removeEventListener('htmx:beforeRequest', captureRequest);
            loader.removeEventListener('htmx:afterRequest', settleRequest);
            loader.removeEventListener('htmx:sendAbort', settleAbort);
            loader.removeEventListener('htmx:sendError', settleFailure);
            loader.removeEventListener('htmx:timeout', settleFailure);
            content.removeEventListener('htmx:beforeSwap', holdStaleResponse);
            signal?.removeEventListener('abort', abortRequest);
        };
        const failClosed = message => {
            console.error(message);
            // Leaving the tab owed a restore lets the next status check re-issue the same failing
            // request forever, so retire every claim on a retry. failClosedTabs is a separate
            // disjunct in the recovery condition, so clearing invalidatedLocally alone still loops.
            controller.pendingRestores.delete(tab);
            controller.failClosedTabs.delete(tab);
            controller.invalidatedLocally.add(tab);
            clearSyncTabContent(tab, SYNC_CACHE_FRAGMENT_FAILED);
        };
        function settleRequest(event) {
            if (event.detail.xhr !== requestXhr) return;
            if (event.detail.xhr.status === 0) return;
            release();
            if (signal?.aborted) {
                reject(new Error('Cache fragment request aborted'));
                return;
            }
            if (controller.statusGeneration === requestGeneration) {
                if (event.detail.successful) {
                    delete content.dataset.cacheEmpty;
                    controller.invalidatedLocally.delete(tab);
                    controller.failClosedTabs.delete(tab);
                    controller.pendingRestores.delete(tab);
                } else {
                    failClosed(`HTTP ${event.detail.xhr.status}`);
                }
            }
            resolve();
        }
        function settleAbort(event) {
            if (event.detail.xhr !== requestXhr) return;
            release();
            if (signal?.aborted) {
                reject(new Error('Cache fragment request aborted'));
                return;
            }
            controller.pendingRestores.add(tab);
            resolve();
        }
        function settleFailure(event) {
            if (event.detail.xhr !== requestXhr) return;
            release();
            if (controller.statusGeneration === requestGeneration) failClosed('Cache fragment failed');
            resolve();
        }
        loader.addEventListener('htmx:confirm', captureConfirm);
        loader.addEventListener('htmx:beforeRequest', captureRequest);
        loader.addEventListener('htmx:afterRequest', settleRequest);
        loader.addEventListener('htmx:sendAbort', settleAbort);
        loader.addEventListener('htmx:sendError', settleFailure);
        loader.addEventListener('htmx:timeout', settleFailure);
        content.addEventListener('htmx:beforeSwap', holdStaleResponse);
        signal?.addEventListener('abort', abortRequest);
        loader.dispatchEvent(new CustomEvent('librenms:load-fragment'));
        if (requestXhr) return;
        release();
        // htmx fires htmx:confirm after the target check and before hx-sync, so a confirm with no request is a drop.
        if (confirmFired) {
            controller.pendingRestores.add(tab);
            resolve();
            return;
        }
        // htmx never processed the loader, so the tab cannot be restored.
        if (controller.statusGeneration === requestGeneration) failClosed('Cache fragment loader is not bound');
        resolve();
    });
}

function reconcileSyncCacheStatus(nextStatus, statusGeneration = null, signal = null) {
    const controller = syncCacheController();
    if (!controller) return Promise.resolve();
    const requestGeneration = statusGeneration ?? controller.statusGeneration;
    if (controller.statusGeneration !== requestGeneration) return Promise.resolve();
    const previous = controller.status || {};
    const activeTab = activeSyncTab();
    let notice = null;
    const fragmentLoads = [];

    Object.entries(nextStatus || {}).forEach(([tab, state]) => {
        const prior = previous[tab] || {};
        const restoreOwed = controller.pendingRestores.has(tab);
        const revisionChanged = restoreOwed || Boolean(state.revision && state.revision !== prior.revision);
        const refreshChanged = Boolean(
            state.refresh_error_timestamp &&
            state.refresh_error_timestamp !== prior.refresh_error_timestamp
        );
        const unavailable = !state.snapshot_available || ['invalidated', 'refresh_failed', 'missing'].includes(state.state);
        const locallyUnavailable = (
            controller.invalidatedLocally.has(tab) &&
            syncCacheContent(tab)?.dataset.cacheEmpty === 'true'
        );
        updateSyncCacheTabState(
            tab,
            locallyUnavailable && state.snapshot_available && !revisionChanged
                ? { state: 'invalidated', snapshot_available: false }
                : state
        );

        if (unavailable && (revisionChanged || prior.snapshot_available || refreshChanged)) {
            controller.invalidatedLocally.add(tab);
            let reason = syncCacheUnavailableReason(tab, state);
            if (state.refresh_error && state.state !== 'refresh_failed') {
                reason = `${reason} ${state.refresh_error} Refresh this tab to try again.`;
            }
            clearSyncTabContent(tab, reason);
            const marker = refreshChanged ? `refresh:${state.refresh_error_timestamp}` : state.revision;
            if (!notice && marker) {
                const message = state.state === 'invalidated' && !state.refresh_error
                    ? syncCacheSummary(state)
                    : reason;
                notice = { message, revision: marker };
            }
        } else if (
            state.state === 'locally_changed' &&
            state.snapshot_available &&
            revisionChanged &&
            (
                restoreOwed ||
                !controller.ownRevisions.has(state.revision) ||
                controller.requiredSourceFragments.has(tab)
            )
        ) {
            if (tab === activeTab) {
                fragmentLoads.push(loadSyncCacheFragment(tab, requestGeneration, signal));
                controller.requiredSourceFragments.delete(tab);
            }
        } else if (
            state.state === 'ready' &&
            state.snapshot_available &&
            revisionChanged
        ) {
            if (tab === activeTab) {
                controller.invalidatedLocally.delete(tab);
                fragmentLoads.push(loadSyncCacheFragment(tab, requestGeneration, signal));
            } else {
                controller.invalidatedLocally.add(tab);
                updateSyncCacheTabState(tab, { state: 'invalidated', snapshot_available: false });
            }
        } else if (
            state.snapshot_available &&
            tab === activeTab &&
            syncCacheContent(tab)?.dataset.cacheEmpty === 'true' &&
            (
                controller.failClosedTabs.has(tab) ||
                !controller.invalidatedLocally.has(tab)
            )
        ) {
            fragmentLoads.push(loadSyncCacheFragment(tab, requestGeneration, signal));
        }
    });
    if (controller.statusGeneration !== requestGeneration) return Promise.resolve();
    controller.status = nextStatus || {};
    if (notice) showSyncCacheNotice(notice.message, notice.revision);
    return Promise.all(fragmentLoads);
}

function isValidSyncCacheStatusPayload(payload, expectedTabs, validStates) {
    const tabs = payload?.tabs;
    if (!tabs || typeof tabs !== 'object' || Array.isArray(tabs)) return false;
    return expectedTabs.every(tab => {
        const state = tabs[tab];
        return Boolean(
            state &&
            typeof state === 'object' &&
            !Array.isArray(state) &&
            typeof state.snapshot_available === 'boolean' &&
            validStates.has(state.state)
        );
    });
}

function isValidSyncCacheContract(contract, validStates) {
    if (!contract || typeof contract !== 'object' || Array.isArray(contract)) return false;
    if (
        !(validStates instanceof Set) ||
        !validStates.size ||
        !Array.from(validStates).every(state => typeof state === 'string' && state.trim())
    ) return false;
    const entries = Object.entries(contract);
    if (!entries.length) return false;
    const contentIds = new Set();
    return entries.every(([tab, spec]) => {
        if (
            !tab.trim() ||
            !spec ||
            typeof spec !== 'object' ||
            Array.isArray(spec) ||
            typeof spec.content_id !== 'string' ||
            !spec.content_id.trim() ||
            typeof spec.label !== 'string' ||
            !spec.label.trim() ||
            contentIds.has(spec.content_id)
        ) return false;
        const pane = document.getElementById(tab);
        const content = document.getElementById(spec.content_id);
        if (!pane || !content || !pane.contains(content)) return false;
        contentIds.add(spec.content_id);
        return true;
    });
}

function checkSyncCacheStatus() {
    const controller = syncCacheController();
    if (!controller) return Promise.resolve();
    if (controller.statusChecksDisabled) return Promise.resolve();
    const expectedTabs = Object.keys(controller.contract || {});
    if (!isValidSyncCacheContract(controller.contract, controller.validStates)) {
        controller.statusChecksDisabled = true;
        controller.lastCheckFailed = true;
        console.error('Invalid cache status contract');
        failClosedSyncControls('Cache status could not be verified. Reload this tab before continuing.');
        return Promise.resolve();
    }
    if (controller.checking) {
        controller.recheckPending = true;
        return controller.checking;
    }
    const requestGeneration = controller.statusGeneration;
    const url = new URL(controller.root.dataset.statusUrl, window.location.href);
    url.searchParams.set('server_key', controller.root.dataset.serverKey);
    const abortController = new AbortController();
    const timeoutId = setTimeout(() => abortController.abort(), SYNC_CACHE_STATUS_TIMEOUT_MS);
    let statusRequest;
    const statusHeaders = { 'Accept': 'application/json' };
    const statusCsrf = getCsrfToken();
    if (statusCsrf) statusHeaders['X-CSRFToken'] = statusCsrf;
    statusRequest = fetch(url, {
        credentials: 'same-origin',
        headers: statusHeaders,
        signal: abortController.signal,
    })
        .then(response => {
            if (controller.statusGeneration !== requestGeneration) return STALE_SYNC_CACHE_STATUS;
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            return response.json();
        })
        .then(payload => {
            if (
                payload === STALE_SYNC_CACHE_STATUS ||
                controller.statusGeneration !== requestGeneration
            ) return;
            if (
                !isValidSyncCacheStatusPayload(payload, expectedTabs, controller.validStates)
            ) {
                throw new Error('Invalid cache status response');
            }
            // The answer has every tab of the object, and a page can show fewer.
            const tabs = Object.fromEntries(expectedTabs.map(tab => [tab, payload.tabs[tab]]));
            return reconcileSyncCacheStatus(tabs, requestGeneration, abortController.signal).then(() => tabs);
        })
        .then(status => {
            if (controller.statusGeneration !== requestGeneration) return;
            controller.lastCheckFailed = false;
            restoreFailClosedSyncControls(status);
        })
        .catch(error => {
            if (controller.statusGeneration !== requestGeneration) return;
            console.error(error.message);
            controller.lastCheckFailed = true;
            failClosedSyncControls('Cache status could not be verified. Reload this tab before continuing.');
        })
        .finally(() => {
            clearTimeout(timeoutId);
            if (controller.checking !== statusRequest) return;
            controller.checking = null;
            if (controller.recheckPending) {
                controller.recheckPending = false;
                checkSyncCacheStatus();
            }
        });
    controller.checking = statusRequest;
    return controller.checking;
}

// The page listeners outlive a history restore, which replaces the cache-state root and its controller.
let syncCachePageListenersBound = false;

function initializeSyncCacheConsistency() {
    if (!syncCacheController() || syncCachePageListenersBound) return;
    syncCachePageListenersBound = true;

    window.addEventListener('blur', () => {
        const controller = syncCacheController();
        if (controller) controller.lostFocus = true;
    });
    window.addEventListener('focus', () => {
        const controller = syncCacheController();
        if (controller?.lostFocus) {
            controller.lostFocus = false;
            checkSyncCacheStatus();
        }
    });
    document.addEventListener('librenmsCacheChanged', event => {
        const controller = syncCacheController();
        if (!controller) return;
        const payload = event.detail?.value || event.detail || {};
        Object.values(payload.revisions || {}).forEach(revision => controller.ownRevisions.add(revision));
        if (payload.source_fragment_required) {
            const sourceTabs = payload.source_tabs || (payload.source_tab ? [payload.source_tab] : []);
            sourceTabs.forEach(tab => controller.requiredSourceFragments.add(tab));
        }
        if (payload.cleanup_failed) {
            (payload.cleanup_tabs || []).forEach(tab => {
                controller.invalidatedLocally.add(tab);
                clearSyncTabContent(
                    tab,
                    'Cache cleanup could not be verified. Refresh this tab before continuing.'
                );
                updateSyncCacheTabState(tab, { state: 'invalidated', snapshot_available: false });
            });
            showSyncCacheNotice(
                'Synchronization succeeded, but related cache cleanup failed. Reload this sync page before continuing.',
                payload.transition_id,
                'danger'
            );
        } else if (payload.removed) {
            showSyncCacheNotice(
                'Other sync tabs were cleared because you synchronized data from LibreNMS.',
                payload.transition_id,
                'info'
            );
        }
        checkSyncCacheStatus();
    });
}

/**
 * Initialize all cache countdown timers on the page.
 * Clears any existing intervals before starting new ones.
 */
function initializeCountdowns() {
    if (window.interfaceCountdownInterval) {
        clearInterval(window.interfaceCountdownInterval);
    }
    if (window.cableCountdownInterval) {
        clearInterval(window.cableCountdownInterval);
    }
    if (window.ipCountdownInterval) {
        clearInterval(window.ipCountdownInterval);
    }
    if (window.vlanCountdownInterval) {
        clearInterval(window.vlanCountdownInterval);
    }
    if (window.moduleCountdownInterval) {
        clearInterval(window.moduleCountdownInterval);
    }

    window.interfaceCountdownInterval = initializeCountdown("countdown-timer");
    window.cableCountdownInterval = initializeCountdown("cable-countdown-timer");
    window.ipCountdownInterval = initializeCountdown("ip-countdown-timer");
    window.vlanCountdownInterval = initializeCountdown("vlan-countdown-timer");
    window.moduleCountdownInterval = initializeCountdown("module-countdown-timer");
}

/**
 * Keep a compact sync-options summary in step with its form controls.
 *
 * @param {string} rootId - Options dropdown element ID
 * @param {string} optionSelector - Selector for controls inside the dropdown
 * @param {string} countId - Changed-options badge element ID
 * @param {string} resetId - Reset button element ID
 * @param {Object} [store] - Keeps the user's choice: save(root, options) runs once per user change
 *     and once per Reset; restore(root, options) runs before the first count
 */
function initializeSyncOptions(rootId, optionSelector, countId, resetId, store) {
    const root = document.getElementById(rootId);
    if (!root || root.dataset.initialized === 'true') return;

    const options = Array.from(root.querySelectorAll(optionSelector));
    const countBadge = document.getElementById(countId);
    const resetButton = document.getElementById(resetId);
    if (!countBadge) return;

    const updateCount = () => {
        const changedCount = options.filter((option) => {
            const defaultChecked = option.dataset.defaultChecked === 'true';
            return option.checked !== defaultChecked;
        }).length;
        countBadge.textContent = String(changedCount);
        countBadge.classList.toggle('bg-secondary-lt', changedCount === 0);
        countBadge.classList.toggle('bg-primary-lt', changedCount > 0);
    };

    let resetting = false;
    options.forEach((option) => option.addEventListener('change', () => {
        updateCount();
        if (store && !resetting) store.save(root, options);
    }));
    resetButton?.addEventListener('click', () => {
        // Reset saves the menu once below, not once per control it flips.
        resetting = true;
        options.forEach((option) => {
            const defaultChecked = option.dataset.defaultChecked === 'true';
            if (option.checked !== defaultChecked) {
                option.checked = defaultChecked;
                option.dispatchEvent(new Event('change', { bubbles: true }));
            }
        });
        resetting = false;
        updateCount();
        if (store) store.save(root, options);
    });
    store?.restore(root, options);
    root.dataset.initialized = 'true';
    updateCount();
}

// Each preference save waits for the one before it, so the server stores the last state the user chose.
let syncOptionSaving = Promise.resolve();
// The latest choice per key that no request carries yet; a later save of the key replaces it.
const pendingSyncOptionSaves = new Map();
// The server keeps this page's newest choice of a key, so a request that arrives late cannot undo a later one.
const syncOptionClientId = Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) => byte.toString(16).padStart(2, '0')).join('');
let syncOptionSequence = 0;

/**
 * Send one pending preference save now.
 *
 * @param {{url: string, csrfToken: string, key: string, value: *, sequence: number, sent: Promise<boolean>|null}} save
 * @returns {Promise<boolean>} Resolves to false when the POST failed
 */
function sendSyncOptionPreference(save) {
    if (pendingSyncOptionSaves.get(save.key) === save) pendingSyncOptionSaves.delete(save.key);
    save.sent = fetch(save.url, {
        method: 'POST',
        // A save that the user starts just before leaving the page must still reach the server.
        keepalive: true,
        headers: {'Content-Type': 'application/json', 'X-CSRFToken': save.csrfToken},
        body: JSON.stringify({
            key: save.key,
            value: save.value,
            client_id: syncOptionClientId,
            sequence: save.sequence
        })
    }).then(response => {
        if (!response.ok) {
            throw new Error(`HTTP ${response.status}`);
        }
        return true;
    }).catch(error => {
        console.debug(`Failed to save ${save.key} pref:`, error.message);
        return false;
    });
    return save.sent;
}

/**
 * Queue one user preference save.
 *
 * @param {HTMLElement} root - The menu root, which carries the save-pref URL
 * @param {string} key - The preference key
 * @param {*} value - The preference value
 * @returns {Promise<boolean>} Resolves to false only when the POST was sent and failed
 */
function saveSyncOptionPreference(root, key, value) {
    const savePrefUrl = root.dataset.savePrefUrl;
    if (!savePrefUrl) return Promise.resolve(true);
    const csrfToken = getCsrfToken();
    if (!csrfToken) {
        console.debug(`Failed to save ${key} pref: missing CSRF token`);
        return Promise.resolve(true);
    }
    let save = pendingSyncOptionSaves.get(key);
    if (!save) {
        save = {url: savePrefUrl, csrfToken: csrfToken, key: key, value: value, sequence: 0, sent: null};
        pendingSyncOptionSaves.set(key, save);
    }
    save.value = value;
    syncOptionSequence += 1;
    save.sequence = syncOptionSequence;
    syncOptionSaving = syncOptionSaving.then(() => save.sent || sendSyncOptionPreference(save));
    return syncOptionSaving;
}

// A queued save may not start before the page unloads, so the latest choice of each key goes now.
window.addEventListener('pagehide', () => {
    Array.from(pendingSyncOptionSaves.values()).forEach(sendSyncOptionPreference);
});

/**
 * Keep a sync options menu as user preferences.
 *
 * A tab swap can render the menu from a stored value that a queued save has not replaced yet,
 * so the swapped-in menu gets the last choice made on this page.
 * A key whose save failed is sent again, with its last choice, by the next save or restore.
 *
 * @param {Object<string, {read: Function, write: Function}>} preferences - Per preference key,
 *     read(options) returns its value and write(options, value) applies it
 * @returns {{restore: Function, save: Function}} The store for initializeSyncOptions
 */
function syncOptionStore(preferences) {
    const chosen = {};
    const failed = new Set();
    let current = {};
    const values = (options) => Object.fromEntries(
        Object.entries(preferences).map(([key, preference]) => [key, preference.read(options)])
    );
    const send = (root, key) => {
        // Saves finish in queue order, so the last save of a key decides whether it failed.
        failed.delete(key);
        saveSyncOptionPreference(root, key, chosen[key]).then((saved) => {
            if (saved) failed.delete(key);
            else failed.add(key);
        });
    };
    return {
        restore(root, options) {
            Object.entries(chosen).forEach(([key, value]) => preferences[key].write(options, value));
            current = values(options);
            Array.from(failed).forEach((key) => send(root, key));
        },
        save(root, options) {
            const next = values(options);
            Object.keys(next).forEach((key) => {
                if (JSON.stringify(next[key]) === JSON.stringify(current[key]) && !failed.has(key)) return;
                chosen[key] = next[key];
                send(root, key);
            });
            current = next;
        }
    };
}

/** A preference held by one checkbox, found by its ID. */
function checkboxPreference(id) {
    const find = (options) => options.find((option) => option.id === id);
    return {
        read: (options) => Boolean(find(options)?.checked),
        write: (options, value) => {
            const option = find(options);
            if (option) option.checked = value;
        }
    };
}

const interfaceSyncOptionStore = syncOptionStore({
    interface_sync_options: {
        read: (options) => ({
            auto_select_lag_members: Boolean(
                options.find((option) => option.name === 'auto_select_lag_members')?.checked
            ),
            exclude_columns: options
                .filter((option) => option.name === 'exclude_columns' && option.checked)
                .map((option) => option.value)
        }),
        write: (options, value) => options.forEach((option) => {
            option.checked = option.name === 'auto_select_lag_members'
                ? value.auto_select_lag_members
                : value.exclude_columns.includes(option.value);
        })
    }
});

const ipSyncOptionStore = syncOptionStore({
    set_primary_ip: checkboxPreference('set-primary-ip-toggle-cb'),
    create_missing_interfaces: checkboxPreference('create-missing-interfaces-toggle-cb')
});

function initializeSyncOptionMenus() {
    initializeSyncOptions(
        'interface-sync-options',
        '.interface-sync-option',
        'interface-sync-options-count',
        'reset-interface-sync-options',
        interfaceSyncOptionStore
    );
    initializeSyncOptions(
        'ip-sync-options',
        '.ip-sync-option',
        'ip-sync-options-count',
        'reset-ip-sync-options',
        ipSyncOptionStore
    );
}

/**
 * Keep the management-IP row selected while "Set Primary IP" is on.
 *
 * Runs after the menu is restored, so the row follows the user's latest choice.
 */
function initializePrimaryIpToggle() {
    const toggle = document.getElementById('set-primary-ip-toggle-cb');
    if (!toggle || toggle.dataset.mgmtRowBound === 'true') return;
    toggle.dataset.mgmtRowBound = 'true';
    // Each render runs this again, so a row is selected once per stored selection and the user can clear it.
    const selectManagementRows = (again) => {
        const table = document.getElementById('librenms-ipaddress-table');
        if (!table || !toggle.checked) return;
        const seeded = again ? new Set() : readSeededManagementRows(table);
        const visible = new Set(Array.from(table.querySelectorAll('td input[name="select"]'), (box) => box.value));
        // An IP mapping disables the row of an ignored address, and the writer refuses it.
        table.querySelectorAll('tr[data-mgmt-ip="true"] input[name="select"]:not(:disabled)').forEach((box) => {
            if (!seeded.has(box.value)) box.checked = true;
            seeded.add(box.value);
        });
        // A management row on another page has no checkbox, so it goes into the stored selection with the VRF it shows.
        const selection = readStoredSelection(table);
        const vrfs = JSON.parse(table.dataset.mgmtRowVrfs || '{}');
        JSON.parse(table.dataset.mgmtRows || '[]').forEach((key) => {
            if (visible.has(key)) return;
            const name = 'vrf_' + key;
            const entry = selection[key];
            // A VRF the user chose stays; any other follows the VRF that the page shows now, for example after Create VRF.
            if (entry && Object.hasOwn(vrfs, key) && !(entry.chosen || []).includes(name)) {
                entry.inputs = {...(entry.inputs || {}), [name]: vrfs[key]};
            }
            if (seeded.has(key)) return;
            seeded.add(key);
            if (!entry) selection[key] = {inputs: {[name]: vrfs[key] ?? ''}, auto: ''};
        });
        writeStoredSelection(table, selection);
        writeSeededManagementRows(table, seeded);
    };
    selectManagementRows(false);
    toggle.addEventListener('change', () => {
        const table = document.getElementById('librenms-ipaddress-table');
        if (table && !toggle.checked) {
            table.querySelectorAll('tr[data-mgmt-ip="true"] input[name="select"]').forEach((box) => {
                box.checked = false;
            });
            // The management row can be selected on another page, where no checkbox can clear it.
            const selection = readStoredSelection(table);
            JSON.parse(table.dataset.mgmtRows || '[]').forEach((key) => {
                delete selection[key];
            });
            writeStoredSelection(table, selection);
            writeSeededManagementRows(table, new Set());
        }
        selectManagementRows(true);
        // Store the change too, or the next swap restores the row from the old selection.
        commitSelectionChange(table);
    });
}

// ============================================
// TABLE CHECKBOX HANDLING
// ============================================

/**
 * Initialize checkbox selection for a table with shift-click support.
 * Enables "select all" toggle and shift-click range selection.
 *
 * @param {string} tableId - DOM element ID of the table
 */
function initializeTableCheckboxes(tableId) {
    const table = document.getElementById(tableId);
    if (!table) return;

    // Query the CURRENT checkboxes live inside every handler instead of closing over a snapshot.
    // The master initializer re-runs on each htmx:afterSwap, but the dataset guards below keep the
    // toggle/shift handlers from re-binding on a SURVIVING <thead> toggle; a NodeList captured once
    // would then go stale, so select-all / shift-range would iterate detached checkboxes and miss
    // the rows a later row-level swap injected.
    const liveCheckboxes = () => Array.from(table.querySelectorAll('td input[name="select"]:not(:disabled)'));
    const toggleAll = table.querySelector('th input.toggle');

    // Guard against stacked handlers: register each listener at most once per element (a dataset
    // flag marks it done) since the master initializer re-runs on every htmx:afterSwap.
    if (toggleAll && toggleAll.dataset.tableToggleInitialized !== 'true') {
        toggleAll.dataset.tableToggleInitialized = 'true';
        toggleAll.addEventListener('change', function () {
            // Index the member rows once for the batch: a per-row selector query would be quadratic.
            const membersByLag = _membersByLag();
            liveCheckboxes().forEach(checkbox => {
                const changed = checkbox.checked !== toggleAll.checked;
                checkbox.checked = toggleAll.checked;
                applyRowSelection(checkbox, membersByLag, changed);
            });
            // Recompute once for the whole page rather than per row: select-all still has to pull
            // in an off-page parent or aggregate, but the closure is the same for every seed.
            commitSelectionChange(table);
        });
    }

    // One delegated listener serves every row checkbox, also one that a verify enables or writes later.
    if (table.dataset.tableClickInitialized !== 'true') {
        table.dataset.tableClickInitialized = 'true';
        table.addEventListener('click', function (e) {
            const checkbox = e.target;
            if (!(checkbox instanceof HTMLInputElement) || !checkbox.matches('td input[name="select"]')) return;
            if (checkbox.closest('table') !== table) return;
            // The shift-range anchor lives on the table, so rows from different swaps share it.
            const anchor = table._lnmsLastChecked || null;
            if (e.shiftKey && anchor) {
                const current = liveCheckboxes();
                const start = current.indexOf(checkbox);
                const end = current.indexOf(anchor);
                // Skip the range when the prior anchor was swapped out (indexOf -1) rather than
                // slicing a bogus range off the live list.
                if (start !== -1 && end !== -1) {
                    // Index the member rows once for the batch: a per-row selector query would be quadratic.
                    const membersByLag = _membersByLag();
                    current.slice(Math.min(start, end), Math.max(start, end) + 1).forEach(cb => {
                        const changed = cb.checked !== anchor.checked;
                        cb.checked = anchor.checked;
                        applyRowSelection(cb, membersByLag, changed);
                    });
                    commitSelectionChange(table);
                }
            }
            table._lnmsLastChecked = checkbox;
        });
    }

    // Re-check whatever this table had selected on another page. Runs after the handlers are
    // bound so the requirement cascade sees the restored rows.
    restoreTableSelection(table);
}

/**
 * Initialize checkbox handling for all sync comparison tables.
 */
function initializeCheckboxes() {
    // Each tab renders its scope in every state, also with no table, so a scope change always starts empty.
    document.querySelectorAll('[data-sync-filter-tab][data-selection-scope]').forEach((tab) => {
        SELECTABLE_TABLE_IDS
            .filter((tableId) => SELECTABLE_TABLE_TABS[tableId] === tab.dataset.syncFilterTab)
            .forEach((tableId) => pruneOtherSelectionScopes(tableId, tab.dataset.selectionScope));
    });
    initializeTableCheckboxes('librenms-interface-table');
    initializeTableCheckboxes('librenms-interface-table-vm');
    initializeTableCheckboxes('librenms-cable-table');
    initializeTableCheckboxes('librenms-cable-table-vc');
    initializeTableCheckboxes('librenms-ipaddress-table');
    initializeTableCheckboxes('librenms-vlan-table');
    initializeTableCheckboxes('librenms-port-vlan-table');
    initializeTableCheckboxes('librenms-module-table');
}

/**
 * Selection dependency rules for the interface tables.
 *
 * A row cannot sync unless the rows it depends on are synced too. A sub-interface needs its
 * parent, a LAG member needs its aggregate, and a bridge member needs its bridge. Each dependency
 * is read from the row as a LibreNMS port id and can chain through another relationship.
 *
 * Requirements are recomputed from the rows the user checked rather than propagated hop by hop.
 * A recompute is idempotent and needs no unwind bookkeeping, so an aggregate that is only
 * required transitively is dropped as soon as the last row needing it is cleared.
 *
 * Checking an aggregate additionally pulls its MEMBERS in. That is a convenience, not a
 * requirement (an aggregate syncs perfectly well on its own), so it is applied once when the
 * aggregate is toggled and the user stays free to clear an individual member afterwards.
 *
 * Everything here is gated on the #autoSelectLagMembers toggle.
 */

/** Marks a row this code checked to satisfy another row's requirement. */
const REQUIRED_MARKER = 'autoRequired';
/** Marks a member row an aggregate pulled in as a convenience. */
const MEMBER_MARKER = 'autoMember';
/** Marks a row the user cleared by hand, so the cascade stops offering to re-add it. */
const CLEARED_MARKER = 'selectionCleared';

/**
 * Return the table rows that carry a LibreNMS port id, indexed by that id.
 *
 * @returns {Map<string, HTMLTableRowElement>} Row per port id present on this page.
 */
function _rowsByPortId() {
    const rows = new Map();
    document.querySelectorAll('tr[data-port-id]').forEach(function (row) {
        const portId = row.dataset.portId;
        if (portId) rows.set(portId, row);
    });
    return rows;
}

/**
 * Return the port ids no sync may write, across the whole snapshot and not only this page.
 *
 * The server renders every row its interface write check refuses (ignored, ambiguous, an
 * incomplete record, or no owner), and ``applyRowEligibility`` keeps the set current.
 *
 * @returns {Set<string>} The blocked port ids.
 */
function _blockedPortIds() {
    const holder = document.querySelector('[data-blocked-port-ids]');
    if (!holder || !holder.dataset.blockedPortIds) return new Set();
    return new Set(JSON.parse(holder.dataset.blockedPortIds));
}

/**
 * Repaint a row's sync eligibility after the verify repaint decided it for another member.
 *
 * It sets the row's rule state and the blocked-port set the related-row walk reads. Storage is
 * left to the persist step of ``commitSelectionChange``, which runs after the closure.
 *
 * @param {HTMLTableRowElement} row - The repainted row.
 * @param {string} ruleState - The row's blocked state, or an empty string.
 * @returns {void}
 */
function applyRowEligibility(row, ruleState) {
    row.dataset.ruleState = ruleState || '';
    const portId = row.dataset.portId;
    const holder = document.querySelector('[data-blocked-port-ids]');
    if (holder && portId) {
        const blocked = _blockedPortIds();
        if (ruleState) {
            blocked.add(portId);
        } else {
            blocked.delete(portId);
        }
        holder.dataset.blockedPortIds = JSON.stringify(Array.from(blocked));
    }
}

/**
 * Finish every change to a row's member, eligibility or checkbox, always in the same order.
 *
 * (a) Repaint the eligibility of the rows that changed, (b) recompute the dependency closure,
 * (c) store the selection from the final page state. Nothing is stored before (b), so a row the
 * closure releases is never kept in storage.
 *
 * @param {HTMLElement|null} table - The table whose selection changed.
 * @param {{row: HTMLTableRowElement, ruleState: string}[]} [eligibility] - Rows with a new rule state.
 * @returns {void}
 */
function commitSelectionChange(table, eligibility) {
    (eligibility || []).forEach(function (change) {
        applyRowEligibility(change.row, change.ruleState);
    });
    refreshRequiredSelections();
    if (table && SELECTABLE_TABLE_IDS.includes(table.id)) {
        persistTableSelection(table);
    }
    updateBulkActionButton();
}

/**
 * Return the port ids a row depends on.
 *
 * @param {HTMLTableRowElement} row - The row to read.
 * @returns {string[]} Port ids that must be selected alongside this row.
 */
function _requiredPortIds(row) {
    return [row.dataset.parentPortId, row.dataset.memberOfLag, row.dataset.bridgePortId].filter(Boolean);
}

/**
 * Return a row's selection checkbox when it can be toggled.
 *
 * @param {HTMLTableRowElement|null} row - The row to read.
 * @returns {HTMLInputElement|null} The enabled checkbox, or null.
 */
function _selectableCheckbox(row) {
    if (!row) return null;
    const checkbox = row.querySelector('input[name="select"]');
    return checkbox && !checkbox.disabled ? checkbox : null;
}

/**
 * Return the member rows on this page, grouped by the port id of their aggregate.
 *
 * @returns {Map<string, HTMLTableRowElement[]>} Member rows per aggregate port id.
 */
function _membersByLag() {
    const members = new Map();
    document.querySelectorAll('tr[data-member-of-lag]').forEach(function (row) {
        const lagPortId = row.dataset.memberOfLag;
        if (!members.has(lagPortId)) members.set(lagPortId, []);
        members.get(lagPortId).push(row);
    });
    return members;
}

/**
 * Recompute which rows are held selected to satisfy another row's requirements.
 *
 * Walks the requirement chain from every row the user selected in their own right, checks each
 * required row still on this page, and releases any row this code had checked that nothing
 * requires any more. Rows required from another page raise an inline notice instead.
 *
 * @returns {boolean} True when the selection changed.
 */
function refreshRequiredSelections() {
    const toggle = document.getElementById('autoSelectLagMembers');
    const enabled = Boolean(toggle && toggle.checked);
    const rows = _rowsByPortId();
    const required = new Set();
    const offPage = new Map();
    // A blocked port is never selected, and the walk never starts from or goes through one.
    const blocked = _blockedPortIds();

    if (enabled) {
        // Seeds are the rows selected on their own account: a user click, a select-all, or a
        // member an aggregate pulled in. A row held only by this function is never a seed, or
        // releasing the last real selection could not release the chain above it.
        const pending = [];
        rows.forEach(function (row) {
            const checkbox = _selectableCheckbox(row);
            if (checkbox && checkbox.checked && !checkbox.dataset[REQUIRED_MARKER] && !blocked.has(row.dataset.portId)) {
                pending.push(row);
            }
        });

        while (pending.length) {
            const row = pending.pop();
            _requiredPortIds(row).forEach(function (portId) {
                if (required.has(portId) || blocked.has(portId)) return;
                required.add(portId);
                const requiredRow = rows.get(portId);
                if (requiredRow) {
                    pending.push(requiredRow);
                } else if (!offPage.has(portId)) {
                    // Name the relationship so the notice can say which row is missing and why.
                    const isParent = row.dataset.parentPortId === portId;
                    const isBridge = row.dataset.bridgePortId === portId;
                    offPage.set(portId, {
                        kind: isParent ? 'Parent' : (isBridge ? 'Bridge' : 'LAG'),
                        name: (
                            isParent ? row.dataset.parentName : (isBridge ? row.dataset.bridgeName : row.dataset.lagName)
                        ) || portId,
                    });
                }
            });
        }
    }

    let changed = false;
    rows.forEach(function (row, portId) {
        const checkbox = _selectableCheckbox(row);
        if (!checkbox) return;
        if (required.has(portId)) {
            // A row the user cleared by hand stays cleared. A missing parent only leaves the
            // relationship unset rather than failing the sync, so re-checking the box under the
            // user's cursor would be fighting them over a hint.
            if (!checkbox.checked && !checkbox.dataset[CLEARED_MARKER]) {
                checkbox.checked = true;
                checkbox.dataset[REQUIRED_MARKER] = 'true';
                changed = true;
            }
        } else {
            if (checkbox.dataset[REQUIRED_MARKER]) {
                delete checkbox.dataset[REQUIRED_MARKER];
                if (checkbox.checked) {
                    checkbox.checked = false;
                    changed = true;
                }
            }
            // Nothing needs this row any more, so a later requirement starts from a clean slate.
            delete checkbox.dataset[CLEARED_MARKER];
        }
    });

    offPage.forEach(function (related) {
        _showRequiredRowCrossPageNotice(related.name, related.kind);
    });

    return changed;
}

/**
 * Check or release the member rows of an aggregate the user just toggled.
 *
 * @param {HTMLTableRowElement} row - The aggregate row that changed.
 * @param {boolean} checked - Whether the aggregate is now selected.
 * @param {Map<string, HTMLTableRowElement[]>} membersByLag - Member rows per aggregate port id, from _membersByLag().
 * @returns {boolean} True when the selection changed.
 */
function _propagateToLagMembers(row, checked, membersByLag) {
    const portId = row.dataset.portId;
    if (!portId) return false;
    let changed = false;
    // A blocked row (an unresolved owner keeps its checkbox) never starts a cascade and is never pulled in.
    const blocked = _blockedPortIds();
    if (checked && blocked.has(portId)) return false;
    (membersByLag.get(portId) || []).forEach(function (memberRow) {
        const checkbox = _selectableCheckbox(memberRow);
        if (!checkbox) return;
        if (checked) {
            if (blocked.has(memberRow.dataset.portId)) return;
            if (!checkbox.checked) {
                checkbox.checked = true;
                checkbox.dataset[MEMBER_MARKER] = 'true';
                changed = true;
            }
        } else if (checkbox.dataset[MEMBER_MARKER]) {
            delete checkbox.dataset[MEMBER_MARKER];
            if (checkbox.checked) {
                checkbox.checked = false;
                changed = true;
            }
        }
    });
    return changed;
}

/**
 * Apply the selection rules for a row the user set, and cascade to the aggregate's members.
 *
 * The change handler calls this for a click; the shift-range and select-all paths call it for
 * each row they assign, because a programmatic `checked` assignment raises no change event.
 * A range that crosses an already selected aggregate must not re-check a member the user cleared.
 *
 * @param {HTMLInputElement} checkbox - The row checkbox, already in its new state.
 * @param {Map<string, HTMLTableRowElement[]>} membersByLag - Member rows per aggregate port id, from _membersByLag().
 * @param {boolean} changed - Whether the checkbox state changed; only a transition cascades.
 * @returns {boolean} True when a member row changed.
 */
function applyRowSelection(checkbox, membersByLag, changed) {
    const row = checkbox.closest('tr');
    if (!row) return false;
    // The user acted on this row, so it is theirs now: drop the markers that said this code
    // had put it there, or a later recompute would release a row they chose to keep.
    delete checkbox.dataset[REQUIRED_MARKER];
    if (checkbox.checked) {
        delete checkbox.dataset[CLEARED_MARKER];
        delete checkbox.dataset[MEMBER_MARKER];
    } else {
        delete checkbox.dataset[MEMBER_MARKER];
        checkbox.dataset[CLEARED_MARKER] = 'true';
    }
    if (!changed) return false;
    const toggle = document.getElementById('autoSelectLagMembers');
    if (!toggle || !toggle.checked) return false;
    return _propagateToLagMembers(row, checkbox.checked, membersByLag);
}

document.addEventListener('change', function (e) {
    const checkbox = e.target;
    if (!checkbox.matches('input[name="select"]') || checkbox.disabled) return;

    applyRowSelection(checkbox, _membersByLag(), true);
    commitSelectionChange(checkbox.closest('table'));
});

// Keep the cascade in step with #autoSelectLagMembers: turning it off releases every row this
// code is holding, turning it back on re-derives them from what the user has selected.
document.addEventListener('change', function (e) {
    const toggle = e.target;
    if (!toggle.matches('#autoSelectLagMembers')) return;

    if (!toggle.checked) {
        // One rule in both directions: turning the cascade off gives back exactly the rows it
        // added, so the selection left behind is the one the user made themselves.
        document.querySelectorAll('input[name="select"][data-auto-member]').forEach(function (checkbox) {
            delete checkbox.dataset[MEMBER_MARKER];
            checkbox.checked = false;
        });
    }
    commitSelectionChange(
        document.getElementById('librenms-interface-table') || document.getElementById('librenms-interface-table-vm')
    );

    if (!toggle.checked) {
        const noticeContainer = document.getElementById('parent-cross-page-notices');
        if (noticeContainer) {
            noticeContainer.remove();
        }
    }
});

// ============================================
// CROSS-PAGE SELECTION
// ============================================

/**
 * Selection persistence for the paginated sync tables.
 *
 * The comparison tables paginate with ordinary links, so moving to page 2 reloads the document
 * and every checked box is gone. The rows a user wants rarely sit on one page, so the selection
 * is kept per table in sessionStorage: written on every change, restored when the table renders,
 * and submitted as hidden inputs for the rows that are not on the visible page.
 *
 * All the sync POST handlers resolve a row from its own key against the whole cached snapshot
 * rather than the rendered page, so a row selected on another page needs no server-side change.
 * Per-row companion inputs (a VC member dropdown, a module's target device) are stored with the
 * row and re-submitted alongside it.
 */

/**
 * The events that mean a request got no usable answer. The last one comes from the server's
 * `HX-Trigger` on its "try again" answer: a 200 that swaps nothing, so htmx raises no error event.
 */
const HTMX_FAILURE_EVENTS = ['htmx:responseError', 'htmx:sendError', 'htmx:timeout', 'librenmsRequestFailed'];

/** The off-page rows each form's last submit consumed, by table id, so a failed submit can give them back. */
const consumedOffPageSelections = new WeakMap();

/**
 * Return the stored records of a table's off-page rows.
 *
 * @param {HTMLElement} table - The table element.
 * @param {Object} selection - The table's stored selection.
 * @returns {Object} The off-page records by row key.
 */
function offPageRecords(table, selection) {
    const records = {};
    offPageSelectionKeys(table).forEach(function (rowKey) {
        records[rowKey] = selection[rowKey];
    });
    return records;
}

/** Tables whose selection survives pagination, and the tab each belongs to. */
const SELECTABLE_TABLE_TABS = {
    'librenms-interface-table': 'interfaces',
    'librenms-interface-table-vm': 'interfaces',
    'librenms-cable-table': 'cables',
    'librenms-cable-table-vc': 'cables',
    'librenms-ipaddress-table': 'ipaddresses',
    'librenms-vlan-table': 'vlans',
    'librenms-port-vlan-table': 'vlans',
    'librenms-module-table': 'modules',
};
const SELECTABLE_TABLE_IDS = Object.keys(SELECTABLE_TABLE_TABS);

/**
 * Build the sessionStorage key for one table.
 *
 * Scoped to the object being synced (the path), the table, the LibreNMS server, and the selection
 * scope the server renders on the tab (the name field and the ignored toggle), so two devices, two
 * tabs or two servers never share a selection. The page number, sort, page size and filters are left
 * out: the selection follows the user across pages and filters.
 *
 * @param {HTMLElement} table - The table element.
 * @returns {string} The storage key.
 */
function _selectionStorageKey(table) {
    const key = _selectionStoreBase(table.id);
    const scope = table.closest('[data-selection-scope]')?.dataset.selectionScope;
    return scope ? key + ':' + scope : key;
}

/**
 * Build the part of a table's storage key that every selection scope of the table shares.
 *
 * @param {string} tableId - The table element ID.
 * @returns {string} The key without the selection scope.
 */
function _selectionStoreBase(tableId) {
    return 'lnmsSelection:' + window.location.pathname + ':' + tableId + ':' + syncServerKey();
}

/**
 * Forget the stored selections of the table's other selection scopes on this server.
 *
 * A scope change starts with no rows selected, and a return to an earlier scope must not restore
 * its old selection. Each scope store has a ':mgmt' companion, which goes with it.
 *
 * @param {string} tableId - The table element ID.
 * @param {string|undefined} scope - The selection scope of the current render.
 * @returns {void}
 */
function pruneOtherSelectionScopes(tableId, scope) {
    if (!scope) return;
    const base = _selectionStoreBase(tableId);
    try {
        const stale = [];
        for (let i = 0; i < window.sessionStorage.length; i++) {
            const key = window.sessionStorage.key(i);
            const owner = key.endsWith(':mgmt') ? key.slice(0, -':mgmt'.length) : key;
            const rest = owner === base ? '' : owner.startsWith(base + ':') ? owner.slice(base.length + 1) : null;
            // The scope is URL-encoded and has no colon, so a colon in the rest names another server's key.
            if (rest !== null && rest !== scope && !rest.includes(':')) stale.push(key);
        }
        stale.forEach((key) => window.sessionStorage.removeItem(key));
    } catch (_) {
        // Without storage, no selection of another scope can come back.
    }
}

/**
 * Return the source snapshot that owns a table selection.
 *
 * Most sync rows keep stable identities across a refresh. Module ENTITY-MIB indices can be reused
 * for replacement hardware, so the module table supplies its inventory digest here.
 *
 * @param {HTMLElement} table - The table element.
 * @returns {string} The snapshot identity, or an empty string for an unscoped table.
 */
function _selectionSnapshot(table) {
    return table.dataset.selectionSnapshot || '';
}

/**
 * Read a table's stored selection.
 *
 * Each entry records the row's companion inputs and whether the cascade put the row there, so a
 * row restored after paging keeps the same standing it had before.
 *
 * @param {HTMLElement} table - The table element.
 * @returns {Object<string, {inputs: Object<string, string>, auto: string, chosen: string[]}>} Selected rows by key.
 */
function readStoredSelection(table) {
    try {
        const storageKey = _selectionStorageKey(table);
        const raw = window.sessionStorage.getItem(storageKey);
        const parsed = raw ? JSON.parse(raw) : null;
        // A hand-edited or half-written entry must not take the table down with it. The result
        // gets a null prototype so a row key like __proto__ becomes an ordinary entry instead of
        // hitting the prototype setter and disappearing.
        const store = Object.create(null);
        const snapshot = _selectionSnapshot(table);
        let rows = parsed;
        if (snapshot) {
            if (
                !parsed ||
                parsed.snapshot !== snapshot ||
                !parsed.rows ||
                typeof parsed.rows !== 'object' ||
                Array.isArray(parsed.rows)
            ) {
                // Lifecycle write, no closure: a selection from another snapshot names no current row.
                window.sessionStorage.removeItem(storageKey);
                return store;
            }
            rows = parsed.rows;
        }
        if (rows && typeof rows === 'object' && !Array.isArray(rows)) {
            Object.keys(rows).forEach(function (key) {
                store[key] = rows[key];
            });
        }
        return store;
    } catch (_) {
        // Private browsing and blocked site data both throw on access, not just on write.
        return Object.create(null);
    }
}

/**
 * Replace a table's stored selection.
 *
 * @param {HTMLElement} table - The table element.
 * @param {Object} selection - Companion input values per selected row key.
 * @returns {void}
 */
function writeStoredSelection(table, selection) {
    try {
        const key = _selectionStorageKey(table);
        if (Object.keys(selection).length) {
            const snapshot = _selectionSnapshot(table);
            const payload = snapshot ? {snapshot: snapshot, rows: selection} : selection;
            window.sessionStorage.setItem(key, JSON.stringify(payload));
        } else {
            window.sessionStorage.removeItem(key);
        }
    } catch (_) {
        // Storage is a convenience here; the visible page still submits its own checked rows.
    }
}

/**
 * Collect the companion inputs a row submits alongside its checkbox.
 *
 * A dropdown or hidden field inside the row (the VC member, a module's target device) is part of
 * that row's answer, so it has to travel with the row when the row is submitted from another page.
 *
 * @param {HTMLTableRowElement} row - The row to read.
 * @returns {Object<string, string>} Companion values by input name.
 */
function _rowCompanionInputs(row) {
    const values = {};
    row.querySelectorAll('select[name], input[type="hidden"][name]').forEach(function (input) {
        if (_isSelectionCompanionName(input.name)) {
            values[input.name] = input.value;
        }
    });
    return values;
}

/**
 * Return whether a field belongs to the bulk selection rather than a row action form.
 *
 * @param {string} name - The submitted field name.
 * @returns {boolean}
 */
function _isSelectionCompanionName(name) {
    return (
        Boolean(name) &&
        (name.startsWith('device_selection_') ||
            name.startsWith('selection_grant_') ||
            name.startsWith('vlan_group_') ||
            name.startsWith('vrf_') ||
            _isShownStateName(name))
    );
}

/**
 * Return whether a field tells the writer what the row showed, so the writer can refuse a changed row.
 *
 * @param {string} name - The submitted field name.
 * @returns {boolean}
 */
function _isShownStateName(name) {
    return [
        'expected_local_id_',
        'expected_local_device_id_',
        'expected_remote_id_',
        'expected_remote_device_id_',
        'expected_vlan_name_',
    ].some((prefix) => name.startsWith(prefix));
}

/**
 * Store the visible page's selection, keeping rows selected on other pages untouched.
 *
 * @param {HTMLElement} table - The table element.
 * @returns {void}
 */
function persistTableSelection(table) {
    if (!table || !table.id) return;
    const selection = readStoredSelection(table);
    table.querySelectorAll('td input[name="select"]').forEach(function (checkbox) {
        const row = checkbox.closest('tr');
        if (!row) return;
        // A restored row keeps its stored member and grant until its verify settles; a user's new member stores no grant.
        if (row.dataset.verifyPending === 'restore') return;
        if (checkbox.checked) {
            selection[checkbox.value] = {
                inputs: _rowCompanionInputs(row),
                auto: checkbox.dataset[REQUIRED_MARKER]
                    ? 'required'
                    : checkbox.dataset[MEMBER_MARKER]
                      ? 'member'
                      : '',
                chosen: _chosenVrfNames(row),
            };
        } else {
            // Only the visible page can retract a row: an absent checkbox means "another page",
            // not "cleared".
            delete selection[checkbox.value];
        }
    });
    // A rendered row the rules block has no checkbox and cannot be submitted.
    table.querySelectorAll('tr[data-rule-state][data-port-id]').forEach(function (row) {
        if (!row.querySelector('input[name="select"]')) {
            delete selection[row.dataset.portId];
        }
    });
    writeStoredSelection(table, selection);
    updateOffPageSelectionNotice(table);
}

/**
 * Re-check the visible rows a previous page of this table left selected.
 *
 * @param {HTMLElement} table - The table element.
 * @returns {void}
 */
function restoreTableSelection(table) {
    if (!table || !table.id) return;
    const selection = readStoredSelection(table);
    const blocked = _blockedPortIds();
    let cleared = 0;
    const restoredVrfs = [];
    const reverified = [];
    table.querySelectorAll('td input[name="select"]').forEach(function (checkbox) {
        const entry = selection[checkbox.value];
        const row = checkbox.closest('tr');
        if (!entry || !row) return;
        // A row whose member verify is in flight belongs to that request, which stores the row when it settles.
        if (row.dataset.verifyPending) return;
        const companionInputs = (entry && entry.inputs) || {};
        const chosen = (entry && entry.chosen) || [];
        // The rendered module row holds the controls of its rendered member, so another member is verified again.
        const reverify = _restoredModuleMemberSelect(table, row, checkbox.value, companionInputs);
        // A disabled row is decided in its rendered VRF or member, so only another one, verified again below, can enable it.
        if (checkbox.disabled && !reverify && !_restoresAnotherChosenVrf(row, companionInputs, chosen)) return;
        // The commit below drops a cleared row from storage, with its member value.
        if (_storedMemberDiffers(table, row, checkbox.value, companionInputs)) {
            cleared += 1;
            return;
        }
        // A row the cascade added is re-derived by the closure; it is never restored onto a blocked row.
        if (entry.auto && blocked.has(row.dataset.portId)) return;
        // A stored VRF or group that the row no longer offers would fall back to another one, so the row is cleared.
        if (_storedChoiceIsGone(row, companionInputs, chosen)) {
            // Set Primary IP can have checked the row already; the commit below drops it only when unchecked.
            checkbox.checked = false;
            cleared += 1;
            return;
        }
        if (reverify) _rememberRenderedModuleMember(reverify);
        row.querySelectorAll('select[name], input[type="hidden"][name]').forEach(function (input) {
            if (!_isSelectionCompanionName(input.name)) return;
            if (!Object.hasOwn(companionInputs, input.name)) return;
            // Only a VRF the user chose comes back; a stored default follows the page, for example a new suggestion.
            if (input.matches('select.vrf-select') && !chosen.includes(input.name)) return;
            // A grant names the render it was signed for: the row keeps its own, and a restored member gets one from its verify.
            if (input.name.startsWith('selection_grant_')) return;
            // A rendered row posts the state it shows now; only an off-page row posts its stored state.
            if (_isShownStateName(input.name)) return;
            const renderedValue = input.value;
            if (input.tomselect) {
                input.tomselect.setValue(companionInputs[input.name], true);
            } else {
                input.value = companionInputs[input.name];
            }
            if (input.matches('select.vlan-sync-group-select') && input.value !== renderedValue) {
                verifyVlanSyncGroup(input, input.dataset.vlanId, input.dataset.vlanName, input.value);
            }
            // The row status belongs to the rendered VRF, so a restored VRF is verified again.
            if (input.matches('select.vrf-select') && input.value !== renderedValue) restoredVrfs.push(input);
        });
        checkbox.checked = true;
        _applySelectionMarker(checkbox, entry.auto);
        if (reverify) reverified.push(reverify);
    });
    // The verify locks its row first, so the commit below keeps the stored member and grant of that row.
    reverified.forEach((select) => handleModuleChange(select, select.value, {restored: true}));
    commitSelectionChange(table);
    _showClearedSelectionNotice(table, cleared);
    restoredVrfs.forEach((select) => handleVRFChange(select, select.value));
}

/**
 * Return the member select of a restored module row when the stored member is not the rendered one.
 *
 * The row's action forms and its grants name the rendered member, so the restored member needs its
 * own verify before any control of the row may write.
 *
 * @param {HTMLElement} table - The table the restore pass reads.
 * @param {HTMLTableRowElement} row - The rendered row.
 * @param {string} rowKey - The row's selection key.
 * @param {Object<string, string>} companionInputs - The stored companion values of the row.
 * @returns {HTMLSelectElement|null}
 */
function _restoredModuleMemberSelect(table, row, rowKey, companionInputs) {
    if (table.id !== 'librenms-module-table') return null;
    const name = 'device_selection_' + rowKey;
    // Compare names instead of building a selector: no row key may reach a selector.
    const select = Array.from(row.querySelectorAll('select')).find((field) => field.name === name);
    if (!select || !Object.hasOwn(companionInputs, name) || companionInputs[name] === select.value) return null;
    return select;
}

/**
 * Return the VRF fields of a row whose value differs from the VRF that the page rendered.
 *
 * Only such a VRF is the user's choice. TomSelect sets the selected property, not the attribute,
 * so defaultSelected keeps the rendered VRF.
 *
 * @param {HTMLTableRowElement} row - The rendered row.
 * @returns {string[]} Field names.
 */
function _chosenVrfNames(row) {
    return Array.from(row.querySelectorAll('select.vrf-select[name]'))
        .filter((select) => {
            const rendered = Array.from(select.options).find((option) => option.defaultSelected) || select.options[0];
            return select.value !== (rendered ? rendered.value : '');
        })
        .map((select) => select.name);
}

/**
 * Return whether the row no longer offers a stored VRF or VLAN group.
 *
 * Setting a select to a value it does not offer selects its first option, so the row would post another
 * VRF or group than the user chose. Global, the empty value, is always offered.
 *
 * @param {HTMLTableRowElement} row - The rendered row.
 * @param {Object<string, string>} companionInputs - The stored companion values of the row.
 * @param {string[]} chosen - The VRF fields that the user chose.
 * @returns {boolean}
 */
function _storedChoiceIsGone(row, companionInputs, chosen) {
    return Array.from(row.querySelectorAll('select.vrf-select[name], select.vlan-sync-group-select[name]')).some(
        (select) => {
            if (!Object.hasOwn(companionInputs, select.name) || companionInputs[select.name] === '') return false;
            if (select.matches('.vrf-select') && !chosen.includes(select.name)) return false;
            const stored = companionInputs[select.name];
            return select.tomselect
                ? !Object.hasOwn(select.tomselect.options, stored)
                : !Array.from(select.options).some((option) => option.value === stored);
        }
    );
}

/**
 * Return whether a stored row restores a VRF the user chose that differs from the rendered VRF.
 *
 * @param {HTMLTableRowElement} row - The rendered row.
 * @param {Object<string, string>} companionInputs - The stored companion values of the row.
 * @param {string[]} chosen - The names of the selects the user changed.
 * @returns {boolean}
 */
function _restoresAnotherChosenVrf(row, companionInputs, chosen) {
    return Array.from(row.querySelectorAll('select.vrf-select[name]')).some(
        (select) =>
            chosen.includes(select.name) &&
            Object.hasOwn(companionInputs, select.name) &&
            companionInputs[select.name] !== select.value
    );
}

/**
 * Keep the member the page rendered as the verified one, which a failed verify rolls back to.
 *
 * Call it before any change of the select: with no option[selected], the browser shows its first option.
 *
 * @param {HTMLSelectElement} select - VC member dropdown for a module row
 */
function _rememberRenderedModuleMember(select) {
    if (typeof select._lastVerifiedMember !== 'undefined') return;
    const selectedOption = select.querySelector('option[selected]');
    select._lastVerifiedMember = selectedOption ? selectedOption.value : select.value;
}

/** Tables whose rows carry a Virtual Chassis member that the row's verify request decided. */
const MEMBER_VERIFIED_TABLE_IDS = new Set(['librenms-interface-table', 'librenms-cable-table-vc']);

/**
 * Return whether a stored row names another Virtual Chassis member than the page renders.
 *
 * The rendered row was decided for its rendered member. Restoring another member without its
 * verify request would show that member with this member's state, so the restore clears the row.
 *
 * @param {HTMLElement} table - The table the restore pass reads.
 * @param {HTMLTableRowElement} row - The rendered row.
 * @param {string} rowKey - The row's selection key.
 * @param {Object<string, string>} companionInputs - The stored companion values of the row.
 * @returns {boolean}
 */
function _storedMemberDiffers(table, row, rowKey, companionInputs) {
    if (!MEMBER_VERIFIED_TABLE_IDS.has(table.id)) return false;
    const name = 'device_selection_' + rowKey;
    // Compare names instead of building a selector: no row key may reach a selector.
    const member = Array.from(row.querySelectorAll('select, input[type="hidden"]')).find((field) => field.name === name);
    return Boolean(member) && Object.hasOwn(companionInputs, name) && companionInputs[name] !== member.value;
}

/**
 * Say how many saved selections a restore pass cleared because they named another member.
 *
 * @param {HTMLElement} table - The table the restore pass read.
 * @param {number} count - The cleared rows.
 * @returns {void}
 */
function _showClearedSelectionNotice(table, count) {
    const noticeId = table.id + '-cleared-selections';
    let notice = document.getElementById(noticeId);
    if (!count) {
        if (notice) notice.remove();
        return;
    }
    if (!notice) {
        notice = document.createElement('div');
        notice.id = noticeId;
        notice.className = 'alert alert-warning py-1 px-2 small mb-1';
        table.parentNode.insertBefore(notice, table);
    }
    notice.textContent =
        count + ' saved selection(s) on another Virtual Chassis member were cleared; select them again.';
}

/**
 * Return whether a row is still part of the live page, so a late verify answer may change it.
 *
 * A tab swap replaces the rows, and an answer for a replaced row must not touch the new page,
 * the blocked set or the stored selection.
 *
 * @param {HTMLTableRowElement|null} row - The row a verify request was sent for.
 * @returns {boolean}
 */
function _isLiveRow(row) {
    return Boolean(row && row.isConnected);
}

/**
 * Record how a restored row got selected, so the closure still releases a row it added.
 *
 * @param {HTMLInputElement} checkbox - The row checkbox.
 * @param {string} auto - The stored standing: 'required', 'member', or anything else for the user's.
 * @returns {void}
 */
function _applySelectionMarker(checkbox, auto) {
    if (auto === 'required') {
        checkbox.dataset[REQUIRED_MARKER] = 'true';
    } else if (auto === 'member') {
        checkbox.dataset[MEMBER_MARKER] = 'true';
    }
}

/**
 * Return the stored row keys that are not rendered on the visible page.
 *
 * @param {HTMLElement} table - The table element.
 * @returns {string[]} Row keys selected on other pages.
 */
function offPageSelectionKeys(table) {
    const selection = readStoredSelection(table);
    const visible = new Set();
    table.querySelectorAll('td input[name="select"]').forEach(function (checkbox) {
        visible.add(checkbox.value);
    });
    // An interface row the rules block has no checkbox, but it is on this page, not another one.
    table.querySelectorAll('tr[data-rule-state][data-port-id]').forEach(function (row) {
        visible.add(row.dataset.portId);
    });
    return Object.keys(selection).filter(function (key) {
        return !visible.has(key);
    });
}

/**
 * Show how many rows are selected on other pages, with a control to clear them.
 *
 * Selections the user cannot see would otherwise be submitted silently, so the count is stated
 * on the page that will submit them.
 *
 * @param {HTMLElement} table - The table element.
 * @returns {void}
 */
function updateOffPageSelectionNotice(table) {
    const count = offPageSelectionKeys(table).length;
    const noticeId = table.id + '-offpage-selection';
    let notice = document.getElementById(noticeId);

    if (!count) {
        if (notice) notice.remove();
        return;
    }

    if (!notice) {
        notice = document.createElement('div');
        notice.id = noticeId;
        notice.className = 'alert alert-info alert-sm py-1 px-2 small mb-1 d-flex align-items-center gap-2';
        const icon = document.createElement('i');
        icon.className = 'mdi mdi-checkbox-multiple-marked-outline';
        notice.appendChild(icon);
        notice.appendChild(document.createElement('span'));
        const clear = document.createElement('button');
        clear.type = 'button';
        clear.className = 'btn btn-link btn-sm p-0';
        clear.textContent = 'Clear';
        clear.addEventListener('click', function () {
            // The notice counts only the rows on other pages, so Clear drops only those. Wiping
            // the store and the visible checkboxes would discard a selection the user can see and
            // did not ask to lose.
            // Lifecycle write, no closure: it drops only rows on other pages, so no row here changes.
            const selection = readStoredSelection(table);
            offPageSelectionKeys(table).forEach(function (key) {
                delete selection[key];
            });
            writeStoredSelection(table, selection);
            updateOffPageSelectionNotice(table);
            updateBulkActionButton();
        });
        notice.appendChild(clear);
        table.parentNode.insertBefore(notice, table);
    }

    notice.querySelector('span').textContent = count === 1
        ? '1 more selected row is not shown on this page (another page, or excluded by the filter).'
        : count + ' more selected rows are not shown on this page (another page, or excluded by the filter).';
}

/**
 * Forget a table's stored selection.
 *
 * @param {HTMLElement} table - The table element.
 * @returns {void}
 */
function clearStoredSelection(table) {
    // Lifecycle write, no closure: a submit consumed the selection, and it changes no row on the page.
    writeStoredSelection(table, {});
    writeSeededManagementRows(table, new Set());
    updateOffPageSelectionNotice(table);
}

/**
 * Return the management rows that Set Primary IP already selected for the table's stored selection.
 *
 * @param {HTMLElement} table - The IP table.
 * @returns {Set<string>} Row keys.
 */
function readSeededManagementRows(table) {
    try {
        const stored = JSON.parse(window.sessionStorage.getItem(_selectionStorageKey(table) + ':mgmt') || 'null');
        if (stored && stored.snapshot === _selectionSnapshot(table) && Array.isArray(stored.rows)) {
            return new Set(stored.rows);
        }
    } catch (_) {
        // Without storage, each render selects the management rows again.
    }
    return new Set();
}

/**
 * Store the management rows that Set Primary IP selected for the table's stored selection.
 *
 * @param {HTMLElement} table - The IP table.
 * @param {Set<string>} rows - Row keys.
 * @returns {void}
 */
function writeSeededManagementRows(table, rows) {
    try {
        const key = _selectionStorageKey(table) + ':mgmt';
        if (rows.size) {
            window.sessionStorage.setItem(key, JSON.stringify({snapshot: _selectionSnapshot(table), rows: [...rows]}));
        } else {
            window.sessionStorage.removeItem(key);
        }
    } catch (_) {
        // Storage is a convenience here, as for the stored selection.
    }
}

/**
 * Add the off-page selection to a form as hidden inputs, then forget it.
 *
 * The rows on the visible page serialize themselves; only the ones the user selected elsewhere
 * need injecting. The store is cleared because submitting consumes the selection.
 *
 * @param {HTMLFormElement} form - The form being submitted.
 * @returns {void}
 */
function injectOffPageSelections(form) {
    form.querySelectorAll('input[data-offpage-select]').forEach(function (input) {
        input.remove();
    });

    SELECTABLE_TABLE_IDS.forEach(function (tableId) {
        const table = document.getElementById(tableId);
        // The module table sits OUTSIDE its form and is rebuilt at htmx:configRequest instead,
        // which would drop anything injected here.
        if (!table || !form.contains(table)) return;

        const selection = readStoredSelection(table);
        offPageSelectionKeys(table).forEach(function (rowKey) {
            const hidden = document.createElement('input');
            hidden.type = 'hidden';
            hidden.name = 'select';
            hidden.value = rowKey;
            hidden.dataset.offpageSelect = '1';
            form.appendChild(hidden);

            const companions = (selection[rowKey] && selection[rowKey].inputs) || {};
            Object.keys(companions).forEach(function (name) {
                if (!_isSelectionCompanionName(name)) return;
                const companion = document.createElement('input');
                companion.type = 'hidden';
                companion.name = name;
                companion.value = companions[name];
                companion.dataset.offpageSelect = '1';
                form.appendChild(companion);
            });
        });
        clearStoredSelection(table);
    });
}

// A single-row action submits one row, so it must not consume the stored bulk selection.
const SINGLE_ROW_SUBMITTERS = ['sync_one', 'rebind_one', 'create_vrf'];

/**
 * Give the off-page rows of a failed submit back to their tables' stores.
 *
 * The submit consumed the store, and a retry drops the rows injected by the failed one, so without
 * this a retry silently syncs fewer rows than the user selected.
 *
 * @param {HTMLFormElement} form - The form whose submit failed.
 * @returns {void}
 */
function restoreOffPageSelections(form) {
    const consumed = consumedOffPageSelections.get(form) || {};
    consumedOffPageSelections.delete(form);
    Object.keys(consumed).forEach(function (tableId) {
        const table = document.getElementById(tableId);
        if (!table) return;
        // Lifecycle write, no closure: it gives back off-page rows a failed submit consumed, as they were.
        writeStoredSelection(table, Object.assign(readStoredSelection(table), consumed[tableId].rows));
        writeSeededManagementRows(table, new Set([...readSeededManagementRows(table), ...consumed[tableId].seeded]));
        // The consume also cleared the rows of this page, which still shows them checked.
        persistTableSelection(table);
        updateOffPageSelectionNotice(table);
    });
}

// Only the error events mean failure: htmx leaves `successful` unset on an HX-Redirect success too.
HTMX_FAILURE_EVENTS.forEach(function (eventName) {
    document.addEventListener(eventName, function (e) {
        if (e.detail.elt instanceof HTMLFormElement) {
            restoreOffPageSelections(e.detail.elt);
        }
    });
});

/**
 * Move the off-page rows of some tables into an htmx request's parameters, and consume them.
 *
 * @param {HTMLElement[]} tables - The tables whose stored rows the request submits.
 * @param {FormData} params - The request parameters.
 * @returns {Object<string, {rows: Object, seeded: string[]}>} By table id: the consumed records by row key, and the seeded management rows.
 */
function consumeOffPageSelections(tables, params) {
    const consumed = {};
    tables.forEach(function (table) {
        const records = offPageRecords(table, readStoredSelection(table));
        Object.keys(records).forEach(function (rowKey) {
            params.append('select', rowKey);
            const companions = (records[rowKey] && records[rowKey].inputs) || {};
            Object.keys(companions)
                .filter(_isSelectionCompanionName)
                .forEach(function (name) { params.append(name, companions[name]); });
        });
        // A failed submit gives back the rows and the management rows that Set Primary IP already selected.
        consumed[table.id] = {rows: records, seeded: Array.from(readSeededManagementRows(table))};
        clearStoredSelection(table);
    });
    return consumed;
}

// An htmx form takes its off-page rows here: configRequest fires only for a request htmx sends, after it serialized the form.
document.addEventListener('htmx:configRequest', function (e) {
    const form = e.detail.elt;
    if (!(form instanceof HTMLFormElement)) return;
    // The module table sits OUTSIDE its form and has its own configRequest injector.
    const tables = SELECTABLE_TABLE_IDS
        .map(function (tableId) { return document.getElementById(tableId); })
        .filter(function (table) { return table && form.contains(table); });
    if (!tables.length) return;
    const consumed = SINGLE_ROW_SUBMITTERS.some(name => e.detail.parameters.has(name))
        ? {}
        : consumeOffPageSelections(tables, e.detail.parameters);
    consumedOffPageSelections.set(form, consumed);
});

document.addEventListener('submit', function (e) {
    // htmx cancels the native submit of a form it sends, and the configRequest listener above handles it.
    // A form keeps its hx-post when htmx is absent or disabled, so only the cancel tells the two apart.
    if (!(e.target instanceof HTMLFormElement) || e.defaultPrevented) return;
    if (e.target.id === 'install-selected-form') {
        injectModuleSelection(e.target);
    } else if (!SINGLE_ROW_SUBMITTERS.includes(e.submitter?.name)) {
        injectOffPageSelections(e.target);
    }
});

let pendingSyncConfirmAction = null;

function syncConfirmModal() {
    let modal = document.getElementById('librenms-confirm-modal');
    if (modal) return modal;
    modal = document.createElement('div');
    modal.id = 'librenms-confirm-modal';
    modal.className = 'modal fade';
    modal.tabIndex = -1;
    modal.setAttribute('role', 'dialog');
    modal.setAttribute('aria-hidden', 'true');
    modal.setAttribute('aria-labelledby', 'librenms-confirm-modal-title');
    modal.innerHTML = `
        <div class="modal-dialog modal-dialog-centered">
            <div class="modal-content">
                <div class="modal-header">
                    <h5 class="modal-title" id="librenms-confirm-modal-title">Confirm</h5>
                    <button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Close"></button>
                </div>
                <div class="modal-body" data-confirm-message></div>
                <div class="modal-footer">
                    <button type="button" class="btn btn-secondary" data-bs-dismiss="modal">Cancel</button>
                    <button type="button" class="btn btn-primary" data-confirm-accept>Confirm</button>
                </div>
            </div>
        </div>`;
    modal.querySelector('[data-confirm-accept]').addEventListener('click', () => {
        const action = pendingSyncConfirmAction;
        pendingSyncConfirmAction = null;
        hideModal(modal);
        action?.();
    });
    modal.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') hideModal(modal);
        e.stopPropagation();
    });
    // A click or key inside the confirmation must not reach a modal below, which would close on it.
    modal.addEventListener('click', (e) => e.stopPropagation());
    document.body.appendChild(modal);
    return modal;
}

/**
 * Ask in the plugin's confirm modal, and run *action* only when the user confirms.
 * The message comes from LibreNMS data, so it is set as text only.
 */
function confirmSyncAction(message, action) {
    const modal = syncConfirmModal();
    // Inside the top open modal, that modal's focus trap lets the confirmation take focus.
    const below = Array.from(document.querySelectorAll('.modal.show')).filter((open) => open !== modal).pop();
    (below || document.body).appendChild(modal);
    modal.querySelector('[data-confirm-message]').textContent = message;
    pendingSyncConfirmAction = action;
    showModal(modal);
    modal.querySelector('[data-confirm-accept]').focus();
}

// A row action that changes durable state asks first; only a confirmation submits it.
document.addEventListener('click', function (e) {
    const button = e.target instanceof Element ? e.target.closest('button[data-confirm]') : null;
    if (!button?.form) return;
    e.preventDefault();
    confirmSyncAction(button.dataset.confirm, () => {
        // htmx posts the submitter it last saw focused, so focus the button before the resubmit.
        button.focus();
        button.form.requestSubmit(button);
    });
});

// An hx-confirm question asks in the same modal instead of the browser dialog.
document.addEventListener('htmx:confirm', function (e) {
    if (!e.detail.question) return;
    e.preventDefault();
    confirmSyncAction(e.detail.question, () => e.detail.issueRequest(true));
});

/**
 * Show a brief inline notice when a row's parent or aggregate is not on the visible page.
 *
 * The relationship is applied when that interface already exists in NetBox, but an interface
 * NetBox does not have yet is only created by syncing its own row, so the notice says where to
 * find it rather than promising it is handled. The selection survives the trip.
 *
 * The notice auto-dismisses after 5 seconds.
 *
 * @param {string} relatedName - Name of the required interface.
 * @param {string} kind - Relationship label, 'Parent' or 'LAG'.
 */
function _showRequiredRowCrossPageNotice(relatedName, kind) {
    const containerId = 'parent-cross-page-notices';
    let container = document.getElementById(containerId);
    if (!container) {
        // Insert before the table (find a stable anchor inside the form)
        const table = document.getElementById('librenms-interface-table') ||
                      document.getElementById('librenms-interface-table-vm');
        if (!table) return;
        container = document.createElement('div');
        container.id = containerId;
        table.parentNode.insertBefore(container, table);
    }

    // Avoid duplicate notices for the same interface
    if (container.querySelector('[data-required="' + CSS.escape(relatedName) + '"]')) return;

    const notice = document.createElement('div');
    notice.className = 'alert alert-info alert-dismissible py-1 px-2 small mb-1';
    notice.dataset.required = relatedName;

    // Build the notice via DOM nodes rather than innerHTML: the name is interface
    // data and must never be interpreted as HTML (DOM-XSS). textContent escapes it.
    const icon = document.createElement('i');
    icon.className = 'mdi mdi-information-outline me-1';
    notice.appendChild(icon);
    notice.appendChild(document.createTextNode(kind + ' interface '));
    const strong = document.createElement('strong');
    strong.textContent = relatedName;
    notice.appendChild(strong);
    notice.appendChild(
        document.createTextNode(
            ' is not shown on this page (another page, or excluded by the filter). If it is not in NetBox yet,'
            + ' show it and select it too; this page keeps your selection.'
        )
    );
    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'btn-close btn-sm';
    closeBtn.setAttribute('data-bs-dismiss', 'alert');
    closeBtn.setAttribute('aria-label', 'Close');
    notice.appendChild(closeBtn);

    container.appendChild(notice);

    setTimeout(function () {
        if (notice.parentNode) notice.parentNode.removeChild(notice);
    }, 5000);
}

// ============================================
// VIRTUAL CHASSIS & VRF HANDLING
// ============================================

/**
 * Initialize TomSelect dropdowns for VC member selection.
 * Waits for TomSelect initialization before attaching change handlers.
 */
function initializeVCMemberSelect() {
    setTimeout(() => {
        const interfaceTable = document.getElementById('librenms-interface-table');
        const cableTable = document.getElementById('librenms-cable-table-vc');
        const moduleTable = document.getElementById('librenms-module-table');

        if (interfaceTable) {
            // Only target VC member selects, exclude VLAN group selects
            const interfaceSelects = interfaceTable.querySelectorAll('.form-select.tomselected:not(.vlan-group-select)');
            interfaceSelects.forEach(select => {
                if (select.tomselect && !select.dataset.interfaceSelectInitialized) {
                    select.dataset.interfaceSelectInitialized = 'true';
                    // Seed the rollback baseline HERE, before the change listener is attached:
                    // at init time select.value still reflects the originally rendered (verified)
                    // assignment. Seeding it lazily inside handleInterfaceChange instead would run
                    // after select.value already equals the newly-selected member, so a verify
                    // failure would "roll back" to the rejected member.
                    if (typeof select._lastVerifiedMember === 'undefined') {
                        const selectedOption = select.querySelector('option[selected]');
                        select._lastVerifiedMember = selectedOption ? selectedOption.value : select.value;
                    }
                    select.tomselect.on('change', function (value) {
                        handleInterfaceChange(select, value);
                    });
                }
            });
        }

        if (cableTable) {
            const cableSelects = cableTable.querySelectorAll('.form-select.tomselected');
            cableSelects.forEach(select => {
                if (select.tomselect && !select.dataset.cableSelectInitialized) {
                    select.dataset.cableSelectInitialized = 'true';
                    if (typeof select._lastVerifiedMember === 'undefined') {
                        const selectedOption = select.querySelector('option[selected]');
                        select._lastVerifiedMember = selectedOption ? selectedOption.value : select.value;
                    }
                    select.tomselect.on('change', function (value) {
                        handleCableChange(select, value);
                    });
                }
            });
        }

        if (moduleTable) {
            const moduleSelects = moduleTable.querySelectorAll('.vc-member-select');
            moduleSelects.forEach(select => {
                if (!select.dataset.moduleSelectInitialized) _rememberRenderedModuleMember(select);
                if (select.tomselect && !select.dataset.moduleSelectInitialized) {
                    select.dataset.moduleSelectInitialized = 'true';
                    select.tomselect.on('change', function (value) {
                        handleModuleChange(select, value);
                    });
                } else if (!select.tomselect && !select.dataset.moduleSelectInitialized) {
                    select.dataset.moduleSelectInitialized = 'true';
                    select.addEventListener('change', function () {
                        handleModuleChange(select, this.value);
                    });
                }
            });
        }
    }, TOMSELECT_INIT_DELAY_MS);
}

/**
 * Initialize VRF assignment dropdowns for IP addresses.
 * Handles both TomSelect-enhanced and standard select elements.
 */
function initializeVRFSelects() {
    setTimeout(() => {
        const ipAddressTable = document.getElementById('librenms-ipaddress-table');

        if (ipAddressTable) {
            // Find VRF dropdowns - look for both plain selects and TomSelect-enhanced ones
            const vrfSelects = ipAddressTable.querySelectorAll('.vrf-select');

            vrfSelects.forEach(select => {
                // Skip already initialized selects by checking the data attribute
                if (select.tomselect && !select.dataset.vrfSelectInitialized) {
                    select.dataset.vrfSelectInitialized = 'true';
                    // NetBox's TomSelect drops the empty Global option, so read the options again and keep it.
                    select.tomselect.settings.allowEmptyOption = true;
                    select.tomselect.sync();

                    // Add TomSelect listener
                    select.tomselect.on('change', function (value) {
                        handleVRFChange(select, value);
                    });
                }
                // For standard selects without TomSelect (fallback)
                else if (!select.tomselect && !select.dataset.vrfSelectInitialized) {
                    select.dataset.vrfSelectInitialized = 'true';

                    // Add direct event listener for regular selects
                    select.addEventListener('change', function (event) {
                        handleVRFChange(select, this.value);
                    });
                }
            });
        }
    }, TOMSELECT_INIT_DELAY_MS);
}

/**
 * Initialize VLAN edit buttons that open the VLAN detail modal.
 * Each button carries per-VLAN data and VLAN group options as data attributes.
 */
function initializeVlanGroupSelects() {
    document.querySelectorAll('.vlan-edit-btn').forEach(btn => {
        if (btn.dataset.vlanEditInitialized) return;
        btn.dataset.vlanEditInitialized = 'true';

        btn.addEventListener('click', function (e) {
            e.preventDefault();
            openVlanDetailModal(this);
        });
    });
}

// The warning icons carry their text only in the title, so the same text is their accessible name.
const VLAN_MISSING_ICON = ' <i class="mdi mdi-alert text-danger" role="img" title="VLAN not in NetBox" aria-label="VLAN not in NetBox"></i>';
const VLAN_MISSING_IN_GROUP_ICON = ' <i class="mdi mdi-alert text-danger" role="img"'
    + ' title="VLAN not in selected group—use VLAN Sync first to create it"'
    + ' aria-label="VLAN not in selected group—use VLAN Sync first to create it"></i>';

/**
 * Open the VLAN detail modal for a specific interface.
 * Populates the modal table with per-VLAN rows and group dropdowns.
 *
 * @param {HTMLElement} btn - The edit button element with data attributes
 */
function openVlanDetailModal(btn) {
    const interfaceName = btn.dataset.interface;
    const rowKey = btn.dataset.rowKey;
    const deviceId = btn.dataset.deviceId;
    const vlans = JSON.parse(btn.dataset.vlans);
    const vlanGroups = JSON.parse(btn.dataset.vlanGroups);

    // Set modal title
    document.getElementById('vlanModalInterfaceName').textContent = interfaceName;

    // Store current interface context on modal for save handler
    const modal = document.getElementById('vlanDetailModal');
    modal.dataset.currentInterface = interfaceName;
    modal.dataset.currentRowKey = rowKey;
    modal.dataset.currentDeviceId = deviceId;

    // Clear any stale error from a previous save attempt
    const staleAlert = modal.querySelector('.vlan-override-error');
    if (staleAlert) { staleAlert.remove(); }

    // Build table rows
    const tbody = document.getElementById('vlanDetailTableBody');
    tbody.innerHTML = '';

    vlans.forEach(vlan => {
        const tr = document.createElement('tr');

        // VID cell
        const tdVid = document.createElement('td');
        const vidSpan = document.createElement('span');
        vidSpan.className = vlan.css;
        vidSpan.textContent = vlan.vid;
        if (vlan.missing) {
            vidSpan.innerHTML += VLAN_MISSING_ICON;
        }
        tdVid.appendChild(vidSpan);
        tr.appendChild(tdVid);

        // Type cell
        const tdType = document.createElement('td');
        tdType.textContent = vlan.type === 'U' ? 'Untagged' : 'Tagged';
        tr.appendChild(tdType);

        // VLAN Group dropdown cell
        const tdGroup = document.createElement('td');

        {
            const select = document.createElement('select');
            select.className = 'form-select form-select-sm vlan-modal-group-select';
            select.dataset.vid = vlan.vid;
            select.dataset.interface = interfaceName;
            select.dataset.rowKey = rowKey;

            vlanGroups.forEach(group => {
                const option = document.createElement('option');
                option.value = group.id;
                option.textContent = group.scope ? `${group.name} (${group.scope})` : group.name;
                if (String(group.id) === String(vlan.group_id)) {
                    option.selected = true;
                }
                select.appendChild(option);
            });

            // On change, update the hidden input for this VLAN immediately
            select.addEventListener('change', function () {
                updateHiddenVlanGroupInput(rowKey, vlan.vid, this.value);

                // Re-verify VLAN colors after group change
                verifyVlanInGroup(this, deviceId, vlan.vid, vlan.type, this.value);
            });

            tdGroup.appendChild(select);
        }
        tr.appendChild(tdGroup);

        tbody.appendChild(tr);
    });

    // Reset "apply to all" checkbox
    const applyAllCheckbox = document.getElementById('applyVlanGroupToAll');
    if (applyAllCheckbox) {
        applyAllCheckbox.checked = false;
    }

    showModal(document.getElementById('vlanDetailModal'));
}

/**
 * Update the hidden input for a specific VLAN group assignment.
 *
 * @param {string} rowKey - Stable LibreNMS port ID
 * @param {number} vid - VLAN ID
 * @param {string} groupId - Selected group ID
 */
function updateHiddenVlanGroupInput(rowKey, vid, groupId) {
    const input = document.querySelector(
        `input.vlan-group-hidden[name="vlan_group_${rowKey}_${vid}"]`
    );
    if (input) {
        input.value = groupId;
    }
}

/**
 * Verify if a VLAN exists in the selected group and update the modal row status.
 * Also updates the css property in the edit button's data-vlans so that when
 * the modal is saved, the inline summary can be re-rendered with correct colors.
 *
 * @param {HTMLSelectElement} select - The group dropdown in the modal
 * @param {string} deviceId - Device ID for API call
 * @param {number} vid - VLAN ID to verify
 * @param {string} vlanType - "U" for untagged, "T" for tagged
 * @param {string} groupId - Selected group ID
 */
let pendingVlanVerifications = 0;

function _vlanVerifyStart(saveBtn) {
    pendingVlanVerifications++;
    if (saveBtn) saveBtn.disabled = true;
}

function _vlanVerifyEnd(saveBtn) {
    pendingVlanVerifications = Math.max(0, pendingVlanVerifications - 1);
    if (saveBtn && pendingVlanVerifications === 0) saveBtn.disabled = false;
}

function verifyVlanInGroup(select, deviceId, vid, vlanType, groupId) {

    const saveBtn = document.getElementById('saveVlanGroups');
    _vlanVerifyStart(saveBtn);

    // Capture rowKey before the async fetch to avoid stale closure if the modal
    // is opened for a different interface while this request is in flight.
    const modal = document.getElementById('vlanDetailModal');
    const capturedRowKey = modal?.dataset.currentRowKey;

    const csrfToken = getCsrfToken();
    if (!csrfToken) {
        _vlanVerifyEnd(saveBtn);  // don't leave the Save button stuck disabled
        return;
    }

    fetch('/plugins/librenms_plugin/verify-vlan-group/', {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': csrfToken
        },
        body: JSON.stringify({
            device_id: deviceId,
            interface_name: select.dataset.interface,
            vlan_group_id: groupId,
            vid: String(vid),
            vlan_type: vlanType
        })
    })
        .then(response => {
            if (!response.ok) {
                return rejectWithRefusal(response, 'HTTP');
            }
            return response.json();
        })
        .then(data => {
            if (select.value !== groupId) return;
            if (data.status === 'success') {
                const newCss = data.css_class || 'text-danger';
                const isMissing = data.is_missing;

                // Update the VID color and warning icon in the modal row
                const row = select.closest('tr');
                if (row) {
                    const vidSpan = row.querySelector('td:first-child span');
                    if (vidSpan) {
                        vidSpan.className = newCss;
                        // Update warning icon
                        const existingIcon = vidSpan.querySelector('.mdi-alert');
                        if (isMissing && !existingIcon) {
                            vidSpan.innerHTML = vid + VLAN_MISSING_IN_GROUP_ICON;
                        } else if (!isMissing && existingIcon) {
                            vidSpan.textContent = String(vid);
                        }
                    }
                }

                // Store the updated CSS on the modal row for the save handler to read
                if (row) {
                    row.dataset.resolvedCss = newCss;
                    row.dataset.resolvedMissing = isMissing ? 'true' : 'false';
                }

                // Update the css in the source edit button's data-vlans
                if (capturedRowKey) {
                    const btn = document.querySelector(`.vlan-edit-btn[data-row-key="${capturedRowKey}"]`);
                    if (btn) {
                        try {
                            const btnVlans = JSON.parse(btn.dataset.vlans);
                            const entry = btnVlans.find(v => String(v.vid) === String(vid));
                            if (entry) {
                                entry.css = newCss;
                                entry.missing = isMissing;
                            }
                            btn.dataset.vlans = JSON.stringify(btnVlans);
                        } catch (e) { /* skip */ }
                    }
                }
            }
        })
        .catch(err => {
            console.error('VLAN group verify failed:', err && err.message ? err.message : String(err));
            showErrorToast(withFullStop(`The VLAN group check failed: ${err?.refusal || err?.message || err}`));
        })
        .finally(() => {
            const saveBtn = document.getElementById('saveVlanGroups');
            _vlanVerifyEnd(saveBtn);
        });
}

/**
 * Initialize the VLAN modal save button.
 * Handles "Apply to all interfaces" when the checkbox is checked.
 */
function initializeVlanModalSave() {
    const saveBtn = document.getElementById('saveVlanGroups');
    if (!saveBtn || saveBtn.dataset.initialized) return;
    saveBtn.dataset.initialized = 'true';

    saveBtn.addEventListener('click', function () {
        const applyToAll = document.getElementById('applyVlanGroupToAll')?.checked;
        const modalEl = document.getElementById('vlanDetailModal');
        const currentRowKey = modalEl.dataset.currentRowKey;

        // Collect all group selections and resolved CSS from the modal
        const modalSelects = document.querySelectorAll('#vlanDetailTableBody .vlan-modal-group-select');
        const vidGroupMap = {};
        const vidCssMap = {};
        const vidMissingMap = {};
        modalSelects.forEach(select => {
            vidGroupMap[select.dataset.vid] = select.value;
            // Pick up resolved CSS from the verify endpoint (stored on the row)
            const row = select.closest('tr');
            if (row && row.dataset.resolvedCss) {
                vidCssMap[select.dataset.vid] = row.dataset.resolvedCss;
                vidMissingMap[select.dataset.vid] = row.dataset.resolvedMissing === 'true';
            }
        });

        // Determine which buttons to update
        const buttonsToUpdate = applyToAll
            ? document.querySelectorAll('.vlan-edit-btn')
            : document.querySelectorAll(`.vlan-edit-btn[data-row-key="${currentRowKey}"]`);

        // Apply DOM mutations (btn.dataset.vlans, hidden inputs, summary spans)
        // Called only after a successful server response when persisting, or immediately otherwise.
        function applyButtonUpdates() {
            buttonsToUpdate.forEach(btn => {
                try {
                    const btnVlans = JSON.parse(btn.dataset.vlans);
                    const groups = JSON.parse(btn.dataset.vlanGroups);
                    const btnRowKey = btn.dataset.rowKey;
                    let changed = false;

                    btnVlans.forEach(v => {
                        if (vidGroupMap.hasOwnProperty(String(v.vid))) {
                            const newGroupId = vidGroupMap[String(v.vid)];
                            const matchedGroup = groups.find(g => String(g.id) === String(newGroupId));
                            // A VC member can expose a different scoped group for the same VID.
                            // Do not copy a source row's scoped group into a row that cannot select it.
                            if (newGroupId && !matchedGroup) return;
                            v.group_id = newGroupId;

                            // Apply resolved missing/css state BEFORE computing group_name
                            // so group_name reflects the verified state from the server.
                            if (vidCssMap.hasOwnProperty(String(v.vid))) {
                                v.css = vidCssMap[String(v.vid)];
                                v.missing = vidMissingMap[String(v.vid)] || false;
                            }

                            if (v.missing) {
                                v.group_name = 'Not in NetBox';
                            } else {
                                v.group_name = matchedGroup ? matchedGroup.name : '-- No Group (Global) --';
                            }

                            changed = true;

                            // Update the hidden input for this VID on this interface
                            const input = document.querySelector(
                                `input.vlan-group-hidden[name="vlan_group_${btnRowKey}_${v.vid}"]`
                            );
                            if (input) {
                                input.value = newGroupId;
                            }
                        }
                    });

                    if (changed) {
                        btn.dataset.vlans = JSON.stringify(btnVlans);
                        markFilterStaleRow(btn.closest('tr'));
                        // Update the tooltip and re-render inline summary colors
                        const summarySpan = btn.previousElementSibling;
                        if (summarySpan && summarySpan.tagName === 'SPAN') {
                            const tooltipLines = btnVlans.map(v =>
                                v.missing
                                    ? `VLAN ${v.vid}(${v.type}) \u2192 \u26A0 Not in NetBox`
                                    : `VLAN ${v.vid}(${v.type}) \u2192 ${v.group_name}`
                            );
                            summarySpan.title = tooltipLines.join('\n');

                            // Re-render inline VLAN summary with correct colors
                            const MAX_INLINE = 3;
                            const inlineParts = btnVlans.slice(0, MAX_INLINE).map(v => {
                                const warning = v.missing
                                    ? VLAN_MISSING_IN_GROUP_ICON
                                    : '';
                                return `<span class="${v.css}">${v.vid}(${v.type})${warning}</span>`;
                            });
                            let html = inlineParts.join(', ');
                            if (btnVlans.length > MAX_INLINE) {
                                const extra = btnVlans.length - MAX_INLINE;
                                html += ` <span class="text-muted">+${extra} more</span>`;
                            }
                            summarySpan.innerHTML = html;
                        }
                    }
                } catch (e) {
                    // Skip buttons with invalid data
                }
            });
        }

        // Persist overrides in server cache so other table pages pick them up
        if (applyToAll && Object.keys(vidGroupMap).length > 0) {
            const deviceId = modalEl.dataset.currentDeviceId;
            const csrfToken = getCsrfToken();
            if (!csrfToken) {
                // Can't persist without a CSRF token; surface it via the same error UI the
                // fetch .catch uses rather than letting a `.value`-on-null TypeError abort silently.
                let alertEl = modalEl.querySelector('.vlan-override-error');
                if (!alertEl) {
                    alertEl = document.createElement('div');
                    alertEl.className = 'vlan-override-error alert alert-danger mt-2';
                    modalEl.querySelector('.modal-body')?.appendChild(alertEl);
                }
                alertEl.textContent = 'Failed to save VLAN group overrides: CSRF token not found.';
                return;
            }
            const endWrite = startSyncTabWork();
            fetch('/plugins/librenms_plugin/save-vlan-group-overrides/', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': csrfToken
                },
                body: JSON.stringify({
                    device_id: deviceId,
                    vid_group_map: vidGroupMap,
                    server_key: syncServerKey() || null
                })
            }).then(response => {
                if (!response.ok) {
                    return fetchErrorMessage(response).then(msg => { throw new Error(`HTTP ${response.status}: ${msg}`); });
                }
                // Apply DOM mutations only after the server has persisted the overrides
                applyButtonUpdates();
                // Close modal on success
                hideModal(modalEl);
            }).catch(error => {
                console.error('Failed to persist VLAN group overrides:', error.message);
                let alertEl = modalEl.querySelector('.vlan-override-error');
                if (!alertEl) {
                    alertEl = document.createElement('div');
                    alertEl.className = 'vlan-override-error alert alert-danger mt-2';
                    modalEl.querySelector('.modal-body')?.appendChild(alertEl);
                }
                alertEl.textContent = 'Failed to save VLAN group overrides: ' + error.message;
            }).finally(endWrite);
        } else {
            // No server persist needed — apply DOM mutations and close immediately
            applyButtonUpdates();
            hideModal(modalEl);
        }
    });
}

// ============================================
// VLAN SYNC TABLE GROUP VERIFICATION
// ============================================

/**
 * Initialize change listeners on the VLAN sync table's per-row group dropdowns.
 * When the user changes the VLAN group for a row, re-checks whether the VID
 * exists in the selected group and updates row colors accordingly.
 */
function initializeVlanSyncGroupSelects() {
    document.querySelectorAll('.vlan-sync-group-select').forEach(function (select) {
        if (select.dataset.vlanSyncInitialized) return;
        select.dataset.vlanSyncInitialized = 'true';

        select.addEventListener('change', function () {
            const vid = this.dataset.vlanId;
            const vlanName = this.dataset.vlanName;
            const groupId = this.value;

            verifyVlanSyncGroup(this, vid, vlanName, groupId);
        });
    });
}

/**
 * Verify if a VLAN exists in the selected group and update the row colors.
 *
 * @param {HTMLSelectElement} select - The group dropdown element
 * @param {string} vid - VLAN ID
 * @param {string} vlanName - VLAN name from LibreNMS
 * @param {string} groupId - Selected VLAN group ID (empty string = global)
 */
function verifyVlanSyncGroup(select, vid, vlanName, groupId) {
    const csrfToken = document.querySelector('[name=csrfmiddlewaretoken]');
    if (!csrfToken) return;
    const deviceInfo = getDeviceIdFromUrl();
    // Only the latest group choice may repaint or roll back the row, as in handleVRFChange.
    if (select._vlanGroupVerifyController) {
        select._vlanGroupVerifyController.abort();
    }
    const controller = new AbortController();
    select._vlanGroupVerifyController = controller;
    // The row's colours and status show the verdict of the last verified group; the rendered group comes first.
    if (typeof select._lastVerifiedGroup === 'undefined') {
        const rendered = Array.from(select.options).find((option) => option.defaultSelected);
        select._lastVerifiedGroup = rendered ? rendered.value : '';
    }
    const rollbackToLastVerified = () => {
        if (select.tomselect && typeof select.tomselect.setValue === 'function') {
            select.tomselect.setValue(select._lastVerifiedGroup, true);
        } else {
            select.value = select._lastVerifiedGroup;
        }
        const table = select.closest('table');
        if (table) commitSelectionChange(table);
    };
    // The device selects the VLANs without a group, so the check cannot run without it.
    if (!deviceInfo) {
        rollbackToLastVerified();
        showErrorToast('The VLAN group check failed: the page names no device.');
        return;
    }

    fetch('/plugins/librenms_plugin/verify-vlan-sync-group/', {
        method: 'POST',
        signal: controller.signal,
        headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': csrfToken.value
        },
        body: JSON.stringify({
            device_id: deviceInfo.id,
            vid: String(vid),
            name: vlanName,
            vlan_group_id: groupId || null,
            sync_actions: !!select.closest('form')
        })
    })
        .then(response => {
            if (!response.ok) {
                return rejectWithRefusal(response, 'HTTP');
            }
            return response.json();
        })
        .then(data => {
            // A tab swap replaced this row, and its table no longer owns the stored selection.
            if (controller.signal.aborted || !_isLiveRow(select.closest('tr'))) return;
            if (data.status !== 'success') {
                rollbackToLastVerified();
                return;
            }
            select._lastVerifiedGroup = groupId;

            const row = select.closest('tr');
            if (!row) return;

            const cssClass = data.css_class || 'text-danger';

            // Update the VLAN ID cell color
            const vidCell = row.querySelector('td[data-col="vlan_id"] span');
            if (vidCell) {
                vidCell.className = cssClass;
            }

            // Update the Name cell color and tooltip
            const nameCell = row.querySelector('td[data-col="name"] span');
            if (nameCell) {
                nameCell.className = cssClass;

                // Add/remove name mismatch tooltip
                if (data.exists_in_netbox && !data.name_matches && data.netbox_vlan_name) {
                    nameCell.title = 'NetBox: ' + data.netbox_vlan_name + ' | LibreNMS: ' + vlanName;
                } else {
                    nameCell.title = '';
                }
            }

            const statusCell = row.querySelector('td[data-col="status"]');
            if (statusCell && data.status_html) {
                statusCell.innerHTML = data.status_html;
            }
            markFilterStaleRow(row);
        })
        .catch(error => {
            if (error.name === 'AbortError' || controller.signal.aborted || !_isLiveRow(select.closest('tr'))) return;
            console.error('VLAN sync group verification error:', error);
            rollbackToLastVerified();
            showErrorToast(withFullStop(`The VLAN group check failed: ${error.refusal || error.message}`));
        });
}

/**
 * Handle VRF selection change and verify IP address assignment.
 * Sends verification request to backend and updates row status.
 *
 * @param {HTMLSelectElement} select - The VRF dropdown element
 * @param {string} value - Selected VRF ID
 */
function handleVRFChange(select, value) {
    // A selected row takes its new VRF into the stored selection, which an off-page submit posts.
    commitSelectionChange(select.closest('table'));
    const ipAddress = select.dataset.ip;
    const prefixLength = select.dataset.prefix || "";  // Get prefix length if present
    const fullIpAddress = prefixLength ? `${ipAddress}/${prefixLength}` : ipAddress;

    // Extract device ID from URL
    const deviceInfo = getDeviceIdFromUrl();
    if (!deviceInfo) {
        return;
    }
    const deviceId = deviceInfo.id;

    const csrfToken = getCsrfToken();
    if (!csrfToken) return;  // missing token → abort rather than throw on `.value`
    // Only the latest VRF choice may repaint the row, as in handleInterfaceChange.
    if (select._vrfVerifyController) {
        select._vrfVerifyController.abort();
    }
    const controller = new AbortController();
    select._vrfVerifyController = controller;
    // The row's status and checkbox show the verdict of the last verified VRF; the rendered VRF comes first.
    if (typeof select._lastVerifiedVrf === 'undefined') {
        const rendered = Array.from(select.options).find((option) => option.defaultSelected);
        select._lastVerifiedVrf = rendered ? rendered.value : '';
    }
    const rollbackToLastVerified = () => {
        if (select.tomselect && typeof select.tomselect.setValue === 'function') {
            select.tomselect.setValue(select._lastVerifiedVrf, true);
        } else {
            select.value = select._lastVerifiedVrf;
        }
        const row = select.closest('tr');
        const checkbox = row?.querySelector('input[name="select"]');
        // A restored selection can check a disabled row before its verify answers.
        if (checkbox?.disabled) checkbox.checked = false;
        if (row) commitSelectionChange(row.closest('table'));
    };

    fetch('/plugins/librenms_plugin/verify-ipaddress/', {
        method: 'POST',
        signal: controller.signal,
        headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': csrfToken
        },
        body: JSON.stringify({
            device_id: deviceId,
            ip_address: fullIpAddress,  // Use full IP address with prefix
            row_id: select.dataset.rowId,
            vrf_id: value,
            server_key: syncServerKey() || null
        })
    })
        .then(response => {
            if (!response.ok) {
                return rejectWithRefusal(response, 'HTTP');
            }
            return response.json();
        })
        .then(data => {
            const row = select.closest('tr');
            // A tab swap replaced this row, and its table no longer owns the stored selection.
            if (controller.signal.aborted || !_isLiveRow(row)) return;

            if (data.status === 'success' && row && data.formatted_row) {
                const statusCell = row.querySelector('td[data-col="status"]');
                if (statusCell) {
                    statusCell.innerHTML = data.formatted_row.status;
                }
                markFilterStaleRow(row);
                // An IP mapping can ignore the address in the chosen VRF, so the selection follows the verdict.
                const checkbox = row.querySelector('input[name="select"]');
                if (checkbox) {
                    checkbox.disabled = !data.formatted_row.selectable;
                    if (checkbox.disabled) checkbox.checked = false;
                    commitSelectionChange(row.closest('table'));
                }
                select._lastVerifiedVrf = value;
            } else {
                console.error('VRF verification rejected:', data.message || 'Unknown error');
                rollbackToLastVerified();
            }
        })
        .catch(error => {
            if (error.name === 'AbortError' || !_isLiveRow(select.closest('tr'))) return;
            console.error('VRF verification failed:', error.message);
            rollbackToLastVerified();
            showErrorToast(withFullStop(`The VRF check failed: ${error.refusal || error.message}`));
        });
}

/**
 * Handle VC member selection change and verify interface mapping.
 * Fetches interface data from selected device and updates table row.
 *
 * @param {HTMLSelectElement} select - The VC member dropdown element
 * @param {string} value - Selected device ID
 */
function handleInterfaceChange(select, value) {
    const csrfToken = getCsrfToken();
    if (!csrfToken) return;  // missing token → abort rather than throw on `.value`
    // Abort any still-in-flight verification for this select: on rapid VC-member changes an
    // older /verify-interface/ response can otherwise arrive after a newer one and repaint the
    // row with stale cells/relationship controls. Mirrors handleModuleChange's AbortController.
    if (select._interfaceVerifyController) {
        select._interfaceVerifyController.abort();
    }
    const controller = new AbortController();
    select._interfaceVerifyController = controller;

    // Resolve the row from the changed <select> itself, not by data-interface: the same
    // interface name can appear in both the main and OOB datasets, so a name lookup can
    // post the wrong row's port_id and repaint the wrong row. closest('tr') is unique.
    const row = select.closest('tr');

    // Defensive fallback: the baseline is normally seeded at init time (initializeVCMemberSelect),
    // before this change listener is attached, while select.value still holds the verified
    // assignment. If for some reason it wasn't, seed it ONLY from the rendered <option selected> —
    // NOT from select.value, which by the time this callback runs already equals the newly
    // selected (unverified) member, so a verify failure would otherwise "roll back" to it.
    if (typeof select._lastVerifiedMember === 'undefined') {
        const selectedOption = select.querySelector('option[selected]');
        select._lastVerifiedMember = selectedOption ? selectedOption.value : null;
    }

    // Disable this row's relationship buttons while the verify is in flight. A click landing
    // before the response repaints the row would otherwise POST the freshly-selected member's
    // objectId together with the previous member's stale relationship metadata carried by the
    // old button markup, syncing the wrong relationship.
    // Tag the buttons *this* flow disables with data-verify-locked so re-enabling can target
    // exactly them by re-querying the live row, rather than replaying a captured list. Two
    // reasons: (1) on rapid changes a second handler captures an empty set (the buttons are
    // already disabled) and the first is aborted without re-enabling — re-querying the marker
    // lets whichever request settles last restore them; (2) the relationship sync click handler
    // also disables its own button mid-POST (and keeps it disabled on success), so we must not
    // re-enable a button it owns — only ones we marked. We only lock currently-enabled buttons,
    // so a button already disabled by an in-flight sync is left untouched.
    if (row) {
        row.querySelectorAll(
            '.lag-sync-btn:not([disabled]), .parent-sync-btn:not([disabled]), .bridge-sync-btn:not([disabled])'
        ).forEach((b) => {
            b.disabled = true;
            b.dataset.verifyLocked = '1';
        });
    }
    const reenableRelationshipButtons = () => {
        if (!row) return;
        // Re-query so the request that settles last re-enables whatever is still verify-locked,
        // even buttons a superseded (aborted) request had locked. Buttons whose cell a successful
        // verify repainted are gone from the row (replaced by fresh enabled markup), so they're
        // simply not found here.
        row.querySelectorAll(
            '.lag-sync-btn[data-verify-locked], .parent-sync-btn[data-verify-locked], .bridge-sync-btn[data-verify-locked]'
        ).forEach((b) => {
            delete b.dataset.verifyLocked;
            b.disabled = false;
        });
    };

    // On a verify failure (non-success payload or a non-abort error), roll the dropdown back to
    // the last confirmed member so the visible selection matches the row's current HTML, then
    // re-enable the controls — the row is now consistent again and the user can retry. With no
    // confirmed baseline yet, keep the controls locked rather than re-enabling on an unverified
    // selection, which would let a retry post stale relationship data from the previous member.
    const rollbackToLastVerified = () => {
        if (select._lastVerifiedMember != null) {
            // The member control is TomSelect-enhanced, so assigning select.value alone
            // leaves the visible dropdown showing the rejected member while the backing
            // value rolls back — the next sync click would then post a different member
            // than the user sees. Sync through the widget (mirrors initializeVCMemberSelect
            // at the vcMemberSelect.tomselect.setValue call); pass silent=true so this
            // programmatic reset doesn't re-fire the change handler.
            if (select.tomselect && typeof select.tomselect.setValue === 'function') {
                select.tomselect.setValue(select._lastVerifiedMember, true);
            } else {
                select.value = select._lastVerifiedMember;
            }
            reenableRelationshipButtons();
        }
        if (row) commitSelectionChange(row.closest('table'));
    };

    // The page query rides along, so a repainted Rebind button posts back with the same filters and page.
    fetch('/plugins/librenms_plugin/verify-interface/' + window.location.search, {
        method: 'POST',
        signal: controller.signal,
        headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': csrfToken
        },
        body: JSON.stringify({
            device_id: value,
            // Keep page-level migrated mode stable when the selected VC member changes.
            origin_device_id: row?.closest('[data-interface-origin-device-id]')?.dataset.interfaceOriginDeviceId || null,
            interface_name: select.dataset.interface,
            // Stable port_id of this row so the server picks the correct cached row even when
            // display names collide (host vs OOB controller); interface_name is the fallback.
            port_id: row?.dataset.portId || null,
            interface_name_field: document.querySelector('input[name="interface_name_field"]:checked')?.value || null,
            server_key: syncServerKey() || null
        })
    })
        .then(response => {
            if (!response.ok) {
                return rejectWithRefusal(response, 'Server error');
            }
            return response.json();
        })
        .then(data => {
            // A tab swap replaced this row: the answer belongs to a page that no longer exists.
            if (!_isLiveRow(row)) return;
            // Reuse the row resolved above so the response patches the row the user changed,
            // not the first same-named row on the page.
            if (data.status === 'success' && row) {
                const formattedRow = data.formatted_row;
                // The member's platform decides the interface rules, so the checkbox follows it. A
                // checkbox that stays is kept as it is, with its checked state and selection markers.
                const selectionCell = row.querySelector('td[data-col="selection"]');
                if (selectionCell && typeof formattedRow.selection !== 'undefined') {
                    const hadCheckbox = Boolean(selectionCell.querySelector('input[name="select"]'));
                    const hasCheckbox = formattedRow.selection.includes('name="select"');
                    if (hadCheckbox !== hasCheckbox) selectionCell.innerHTML = formattedRow.selection;
                }
                row.querySelector('td[data-col="name"]').innerHTML = formattedRow.name;
                row.querySelector('td[data-col="type"]').innerHTML = formattedRow.type;
                row.querySelector('td[data-col="speed"]').innerHTML = formattedRow.speed;
                row.querySelector('td[data-col="mac_address"]').innerHTML = formattedRow.mac_address;
                row.querySelector('td[data-col="mtu"]').innerHTML = formattedRow.mtu;
                row.querySelector('td[data-col="enabled"]').innerHTML = formattedRow.enabled;
                row.querySelector('td[data-col="description"]').innerHTML = formattedRow.description;
                const vlanCell = row.querySelector('td[data-col="vlans"]');
                if (vlanCell && typeof formattedRow.vlans !== 'undefined') {
                    vlanCell.innerHTML = formattedRow.vlans;
                }
                // The LibreNMS ID badge's colour is member-specific (it compares this port_id
                // against the resolved member's stored librenms_id), so refresh it too —
                // otherwise it keeps the previously-selected member's match/mismatch state.
                const librenmsIdCell = row.querySelector('td[data-col="librenms_id"]');
                if (librenmsIdCell && typeof formattedRow.librenms_id !== 'undefined') {
                    librenmsIdCell.innerHTML = formattedRow.librenms_id;
                }
                // Parent/LAG relationship is device-specific, so refresh it too — otherwise
                // it keeps the previously-selected member's status and sync button.
                const parentCell = row.querySelector('td[data-col="parent"]');
                if (parentCell && typeof formattedRow.parent !== 'undefined') {
                    parentCell.innerHTML = formattedRow.parent;
                }
                // The row's own Sync button is shown only while the row differs from the
                // resolved member, so a member switch that brings it into sync must clear it.
                const actionsCell = row.querySelector('td[data-col="actions"]');
                if (actionsCell && typeof formattedRow.actions !== 'undefined') {
                    actionsCell.innerHTML = formattedRow.actions;
                }
                [
                    ['parentPortId', 'librenms_parent_port_id'],
                    ['parentName', 'librenms_parent_name'],
                    ['memberOfLag', 'librenms_lag_port_id'],
                    ['lagName', 'librenms_lag_name'],
                    ['bridgePortId', 'librenms_bridge_port_id'],
                    ['bridgeName', 'librenms_bridge_name'],
                ].forEach(([datasetKey, responseKey]) => {
                    row.dataset[datasetKey] = formattedRow[responseKey] ?? '';
                });
                initializeVlanGroupSelects();
                initializeCheckboxListeners();
                markFilterStaleRow(row);
                // This member is now server-confirmed: record it as the rollback target and
                // re-enable the relationship controls (the row HTML now matches this member).
                select._lastVerifiedMember = value;
                reenableRelationshipButtons();
                commitSelectionChange(row.closest('table'), [{row: row, ruleState: formattedRow.rule_state}]);
            } else {
                // 2xx with data.status !== 'success' (application-level failure/conflict): the
                // row was not repainted, so the verify-locked relationship buttons still carry
                // the previous member's related port ID. Roll the dropdown back to the last
                // confirmed member (restoring a consistent row) before re-enabling.
                console.error('Interface verification rejected:', data.error || data.message || 'Unknown error');
                rollbackToLastVerified();
            }
        })
        .catch(error => {
            // A superseded request was aborted on purpose — not an error to surface. Leave the
            // buttons disabled: the newer handleInterfaceChange call already re-disabled them and
            // owns re-enabling once its own verify settles.
            if (error.name === 'AbortError' || !_isLiveRow(row)) return;
            // A genuine verify failure (HTTP error / network) means the row was NOT repainted for
            // the newly-selected member. Roll the dropdown back to the last confirmed member so
            // the visible selection matches the unchanged row, then re-enable — rather than
            // stranding the user on an unverified selection with locked controls.
            console.error('Error verifying interface:', error.message);
            rollbackToLastVerified();
            showErrorToast(memberCheckFailure(error));
        });
}

/**
 * Return the toast text for a member check that failed: the server's reason, then what the row keeps.
 *
 * @param {Error} error - The failure; `refusal` holds the server's reason when it answered
 * @returns {string}
 */
function memberCheckFailure(error) {
    return withFullStop(error.refusal || `The member check failed: ${error.message}`) + ' The row keeps its previous member.';
}

/**
 * Handle VC member selection change for cable verification.
 * Fetches cable connection data and updates table row.
 *
 * @param {HTMLSelectElement} select - The VC member dropdown element
 * @param {string} value - Selected device ID
 */
function handleCableChange(select, value) {
    // Resolve the row from the changed <select> itself: other loaded tabs carry their own
    // tr[data-interface] rows, so a document-wide lookup can land on one of theirs.
    const row = select.closest('tr');
    const verifyContext = row?.closest('[data-cable-verify-url]');
    const verifyUrl = verifyContext?.dataset.cableVerifyUrl;
    const csrfToken = getCsrfToken();
    if (!csrfToken || !row || !verifyUrl) return;

    if (select._cableVerifyController) {
        select._cableVerifyController.abort();
    }
    const controller = new AbortController();
    select._cableVerifyController = controller;

    const selection = row.querySelector('td[data-col="selection"] input[name="select"]');
    if (selection && !selection.dataset.verifyLocked) {
        selection.dataset.verifyLocked = '1';
        selection.dataset.wasDisabled = selection.disabled ? '1' : '0';
        selection.disabled = true;
    }
    row.querySelectorAll('td[data-col="actions"] button:not([disabled])').forEach((button) => {
        button.disabled = true;
        button.dataset.verifyLocked = '1';
    });

    const restoreControls = () => {
        if (selection?.dataset.verifyLocked) {
            selection.disabled = selection.dataset.wasDisabled === '1';
            delete selection.dataset.verifyLocked;
            delete selection.dataset.wasDisabled;
        }
        row.querySelectorAll('td[data-col="actions"] button[data-verify-locked]').forEach((button) => {
            button.disabled = false;
            delete button.dataset.verifyLocked;
        });
        updateBulkActionButton();
    };
    const rollbackToLastVerified = () => {
        if (select._lastVerifiedMember != null) {
            if (select.tomselect && typeof select.tomselect.setValue === 'function') {
                select.tomselect.setValue(select._lastVerifiedMember, true);
            } else {
                select.value = select._lastVerifiedMember;
            }
        }
        restoreControls();
        commitSelectionChange(row.closest('table'));
    };

    fetch(verifyUrl, {
        method: 'POST',
        signal: controller.signal,
        headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': csrfToken
        },
        body: JSON.stringify({
            device_id: value,
            origin_device_id: verifyContext?.dataset.cableOriginDeviceId || null,
            row_id: select.dataset.interface,
            server_key: syncServerKey() || null
        })
    })
        .then(response => {
            if (!response.ok) {
                return rejectWithRefusal(response, 'Server error');
            }
            return response.json();
        })
        .then(data => {
            if (!_isLiveRow(row)) return;
            if (data.status === 'success' && row) {
                const formattedRow = data.formatted_row;
                // Replace each cell content if present. A missing cell must not throw here: the
                // success branch still has to restore the row controls below.
                const cellMap = {
                    local_port: formattedRow.local_port,
                    remote_port: formattedRow.remote_port,
                    remote_device: formattedRow.remote_device,
                    cable_status: formattedRow.cable_status,
                    actions: formattedRow.actions
                };
                for (const [col, html] of Object.entries(cellMap)) {
                    const cell = row.querySelector(`td[data-col="${col}"]`);
                    if (cell) {
                        cell.innerHTML = html;
                    } else {
                        console.warn(`Cable row missing data-col="${col}" cell — skipping update`);
                    }
                }
                if (selection) {
                    delete selection.dataset.verifyLocked;
                    delete selection.dataset.wasDisabled;
                    selection.disabled = !formattedRow.can_create_cable;
                    if (selection.disabled) selection.checked = false;
                    const expectedValues = {
                        expected_local_id: formattedRow.expected_local_id,
                        expected_local_device_id: formattedRow.expected_local_device_id,
                        expected_remote_id: formattedRow.expected_remote_id,
                        expected_remote_device_id: formattedRow.expected_remote_device_id
                    };
                    Object.entries(expectedValues).forEach(([prefix, expectedValue]) => {
                        const expectedName = `${prefix}_${select.dataset.interface}`;
                        let expectedInput = row.querySelector(`input[name="${expectedName}"]`);
                        if (!expectedInput) {
                            expectedInput = document.createElement('input');
                            expectedInput.type = 'hidden';
                            expectedInput.name = expectedName;
                            selection.closest('td').appendChild(expectedInput);
                        }
                        expectedInput.value = expectedValue || '';
                    });
                }
                select._lastVerifiedMember = value;
                markFilterStaleRow(row);
                restoreControls();
                commitSelectionChange(row.closest('table'));
            } else {
                console.error('Cable verification rejected:', data.error || data.message || 'Unknown error');
                rollbackToLastVerified();
            }
        })
        .catch(error => {
            if (error.name === 'AbortError' || !_isLiveRow(row)) return;
            console.error('Error verifying cable:', error.message);
            rollbackToLastVerified();
            showErrorToast(memberCheckFailure(error));
        });
}

// Picker controls can be replaced by the cable verification JSON response. Keep those controls
// passive and delegate their request to the persistent HTMX loader in the cable tab.
document.addEventListener('click', function (event) {
    const button = event.target.closest('[data-cable-picker-url]');
    if (!button || button.disabled) return;

    const pickerUrl = button.dataset.cablePickerUrl;
    const loader = button.closest('#cables')?.querySelector('[data-cable-picker-loader]');
    if (!pickerUrl || !loader) return;

    event.preventDefault();
    loader.dispatchEvent(new CustomEvent('librenms:open-cable-picker', {
        bubbles: true,
        detail: { url: pickerUrl }
    }));
});

/**
 * Send the modal requests of controls written with innerHTML through the module tab's [data-modal-loader].
 *
 * htmx never binds an hx-get written with innerHTML, so the click handler below sends its URL instead.
 *
 * @param {Element} cell - The cell the verify wrote.
 * @returns {void}
 */
function routeModalControlsToLoader(cell) {
    cell.querySelectorAll('[hx-get][hx-target="#htmx-modal-content"]').forEach((control) => {
        control.dataset.modalUrl = control.getAttribute('hx-get');
        control.removeAttribute('hx-get');
    });
}

document.addEventListener('click', function (event) {
    const control = event.target.closest('[data-modal-url]');
    const loader = document.querySelector('[data-modal-loader]');
    if (!control || control.disabled || !loader) return;
    event.preventDefault();
    loader.dispatchEvent(new CustomEvent('librenms:open-modal', { detail: { url: control.dataset.modalUrl } }));
});

/**
 * Send the hx-post forms of cells written with innerHTML through the module tab's [data-row-form-loader].
 *
 * htmx never binds an hx-post written with innerHTML, so the submit handler below posts the form's fields
 * through the loader. The form keeps its method and action for a page without the loader.
 *
 * @param {Element} cell - The cell the verify wrote.
 * @returns {void}
 */
function routeRowFormsToLoader(cell) {
    cell.querySelectorAll('form[hx-post][hx-target="#module-sync-content"]').forEach((form) => {
        form.dataset.rowFormUrl = form.getAttribute('hx-post');
        form.removeAttribute('hx-post');
    });
}

document.addEventListener('submit', function (event) {
    const form = event.target;
    const loader = document.querySelector('[data-row-form-loader]');
    if (!(form instanceof HTMLFormElement) || !form.dataset.rowFormUrl || !loader) return;
    // htmx answers the trigger with htmx:confirm before its hx-sync check; without it, the form posts natively.
    let handled = false;
    const onConfirm = () => { handled = true; };
    loader.addEventListener('htmx:confirm', onConfirm);
    loader.dispatchEvent(new CustomEvent('librenms:submit-row-form', { detail: { url: form.dataset.rowFormUrl, form } }));
    loader.removeEventListener('htmx:confirm', onConfirm);
    if (handled) event.preventDefault();
});

/**
 * Show a routed row form's request on its row and lock its buttons, as hx-indicator and hx-disabled-elt do.
 *
 * @param {HTMLFormElement} form - The submitted row form.
 * @param {boolean} sending - True while the loader's request is in flight.
 * @returns {void}
 */
function _setRowFormSending(form, sending) {
    const row = form.closest('tr');
    row?.classList.toggle('htmx-request', sending);
    if (sending) {
        form.querySelectorAll('button:not([disabled])').forEach((button) => {
            button.disabled = true;
            button.dataset.rowFormLocked = '1';
        });
        return;
    }
    form.querySelectorAll('button[data-row-form-locked]').forEach((button) => {
        delete button.dataset.rowFormLocked;
        // A member verify that started during the post keeps the button locked until it settles.
        if (row?.dataset.verifyPending) {
            button.dataset.verifyLocked = '1';
        } else {
            button.disabled = false;
        }
    });
}

['htmx:beforeRequest', 'htmx:afterRequest'].forEach((eventName) => {
    document.addEventListener(eventName, function (event) {
        const form = event.detail.elt?.matches?.('[data-row-form-loader]') && event.detail.requestConfig?.triggeringEvent?.detail?.form;
        if (form) _setRowFormSending(form, eventName === 'htmx:beforeRequest');
    });
});

/**
 * Lock or release a module row's writes while its member verify is in flight.
 *
 * The row's action forms and its install grant were signed for the previous member, so a click or
 * a selected install before the answer would act on the wrong member. Install Selected waits too.
 *
 * @param {HTMLTableRowElement} row - The module row.
 * @param {boolean} pending - True while the verify request is in flight.
 * @param {boolean} [restored=false] - True when the verify checks a member that the restore pass set.
 * @returns {void}
 */
function _setModuleRowPending(row, pending, restored = false) {
    if (pending) {
        row.dataset.verifyPending = restored ? 'restore' : 'change';
        row.querySelectorAll('td[data-col="actions"] button:not([disabled]), td[data-col="selection"] input[name="select"]:not([disabled])')
            .forEach((control) => {
                control.disabled = true;
                control.dataset.verifyLocked = '1';
            });
    } else {
        delete row.dataset.verifyPending;
        row.querySelectorAll('[data-verify-locked]').forEach((control) => {
            delete control.dataset.verifyLocked;
            control.disabled = false;
        });
    }
    _syncInstallSelectedLock();
}

/**
 * Disable Install Selected while any module row waits for its member verify.
 *
 * @returns {void}
 */
function _syncInstallSelectedLock() {
    const button = document.getElementById('install-selected-btn');
    const table = document.getElementById('librenms-module-table');
    if (!button) return;
    const pending = Boolean(table && table.querySelector('tr[data-verify-pending]'));
    if (pending && !button.disabled) {
        button.disabled = true;
        button.dataset.verifyLocked = '1';
    } else if (!pending && button.dataset.verifyLocked) {
        delete button.dataset.verifyLocked;
        button.disabled = false;
    }
}

/**
 * Handle VC member selection change for module verification.
 * Fetches the row the table pinned to the new member, with that member's grants, and updates cells inline.
 *
 * @param {HTMLSelectElement} select - VC member dropdown for a module row
 * @param {string} value - Selected NetBox device ID
 */
function handleModuleChange(select, value, options = {}) {
    const row = select.closest('tr') || document.querySelector(`tr[data-ent-index="${select.dataset.rowId}"]`);
    const rowDepth = row?.dataset?.depth || 0;
    const table = row?.closest('table');

    // Abort any in-flight verify for this select so a slower earlier response
    // can't clobber a faster later one when the user changes the dropdown rapidly.
    if (select._moduleVerifyController) {
        select._moduleVerifyController.abort();
    }
    const controller = new AbortController();
    select._moduleVerifyController = controller;

    // The install grant names the previous member, so it is withdrawn until the new member is verified.
    const grantField = row ? Array.from(row.querySelectorAll('input[type="hidden"]')).find(
        (field) => field.name === 'selection_grant_' + select.dataset.module
    ) : null;
    if (grantField && typeof select._lastVerifiedGrant === 'undefined') {
        select._lastVerifiedGrant = grantField.value;
    }
    if (grantField) grantField.value = '';
    if (row) _setModuleRowPending(row, true, Boolean(options.restored));
    // The stored selection takes the new member without a grant now, so a page change cannot keep the previous member.
    if (table && !options.restored) commitSelectionChange(table);

    // The operator sees why the member was refused, and that the row went back to its verified member.
    const rollbackToLastVerified = (reason) => {
        if (select._lastVerifiedMember != null) {
            if (select.tomselect && typeof select.tomselect.setValue === 'function') {
                select.tomselect.setValue(select._lastVerifiedMember, true);
            } else {
                select.value = select._lastVerifiedMember;
            }
            if (grantField) grantField.value = select._lastVerifiedGrant || '';
        }
        // Without a baseline the grant stays cleared, so the released row cannot write for the refused member.
        if (row) _setModuleRowPending(row, false);
        // A restored selection named the refused member, so it is not kept for the previous one.
        const checkbox = options.restored && row ? row.querySelector('td[data-col="selection"] input[name="select"]') : null;
        if (checkbox) checkbox.checked = false;
        if (table) commitSelectionChange(table);
        showErrorToast(
            withFullStop(reason) + (options.restored
                ? ' The saved selection of this row is cleared.'
                : ' The row keeps its previous member.')
        );
    };

    const csrfToken = getCsrfToken();
    if (!csrfToken) {
        // Without the token no verify can run, so no control of the row may name the new member.
        rollbackToLastVerified('The member check could not run because the page has no CSRF token.');
        return;
    }

    fetch('/plugins/librenms_plugin/verify-module/', {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': csrfToken,
            'HX-Current-URL': window.location.href
        },
        body: JSON.stringify({
            device_id: value,
            page_device_id: table?.dataset?.pageDevice || null,
            verify_binding: select.dataset.verifyBinding || null,
            ent_physical_index: select.dataset.module,
            depth: rowDepth,
            server_key: syncServerKey() || null
        }),
        signal: controller.signal
    })
        .then(response => {
            if (!response.ok) {
                return rejectWithRefusal(response, 'Server error');
            }
            return response.json();
        })
        .then(data => {
            if (!_isLiveRow(row)) return;
            if (data.status !== 'success' || !data.formatted_row) {
                rollbackToLastVerified(data.message || 'The member check refused this row.');
                return;
            }

            const formattedRow = data.formatted_row;
            // The member decides whether a selected install may take the row, so the checkbox follows it.
            const selectionCell = row.querySelector('td[data-col="selection"]');
            if (selectionCell && typeof formattedRow.selection !== 'undefined') {
                const wasChecked = Boolean(selectionCell.querySelector('input[name="select"]:checked'));
                selectionCell.innerHTML = formattedRow.selection;
                const checkbox = selectionCell.querySelector('input[name="select"]');
                if (checkbox) checkbox.checked = wasChecked && !checkbox.disabled;
            }
            const deviceSelCell = row.querySelector('td[data-col="device_selection"]');
            if (deviceSelCell) {
                deviceSelCell.innerHTML = formattedRow.device_selection || '';
            }
            row.querySelector('td[data-col="name"]').innerHTML = formattedRow.name;
            row.querySelector('td[data-col="model"]').innerHTML = formattedRow.model;
            row.querySelector('td[data-col="serial"]').innerHTML = formattedRow.serial;
            row.querySelector('td[data-col="description"]').innerHTML = formattedRow.description;
            row.querySelector('td[data-col="item_class"]').innerHTML = formattedRow.item_class;
            // Replace each cell content if present. Defensive null-checks keep this
            // resilient if the row markup ever drops one of these data-col cells.
            const cellMap = {
                module_bay: formattedRow.module_bay,
                module_type: formattedRow.module_type,
                status: formattedRow.status,
                actions: formattedRow.actions,
            };
            for (const [col, html] of Object.entries(cellMap)) {
                const cell = row.querySelector(`td[data-col="${col}"]`);
                if (cell) {
                    cell.innerHTML = html;
                    routeModalControlsToLoader(cell);
                    routeRowFormsToLoader(cell);
                } else {
                    console.warn(`Module row missing data-col="${col}" cell — skipping update`);
                }
            }

            // The replaced cells carry the new member's grants, so the row may write again.
            _setModuleRowPending(row, false);
            // Re-bind listeners because row controls (select/buttons/forms) were replaced.
            initializeVCMemberSelect();
            initializeVCReportButtons();
            // The member select was replaced, so the stored selection takes its value again.
            commitSelectionChange(table);
        })
        .catch(error => {
            // A superseded request was aborted on purpose: the newer request owns the row lock.
            if (error.name === 'AbortError' || !_isLiveRow(row)) return;
            console.error('Error verifying module:', error.message);
            rollbackToLastVerified(error.refusal || `The member check failed: ${error.message}.`);
        });
}

/**
 * Initialize bulk VC member assignment functionality.
 * Applies selected VC member to all checked interfaces.
 */
function initializeBulkEditApply() {
    const applyButton = document.getElementById('apply-bulk-vc-member');
    if (applyButton) {
        applyButton.addEventListener('click', function () {
            const vcMemberSelectElement = document.getElementById('bulk-vc-member-select');
            if (!vcMemberSelectElement) return;
            const selectedVcMemberId = vcMemberSelectElement.value;

            // Get all selected checkboxes within the interface table
            const interfaceTable = document.getElementById('librenms-interface-table');
            if (!interfaceTable) return;
            const selectedCheckboxes = interfaceTable.querySelectorAll(
                'input[name="select"]:checked:not(:disabled)'
            );

            selectedCheckboxes.forEach(checkbox => {
                const row = checkbox.closest('tr');
                const vcMemberSelect = row.querySelector('.vc-member-select');
                if (!vcMemberSelect || vcMemberSelect.value === selectedVcMemberId) return;
                // Set the member silently and run the one verify handler, which ends in the commit.
                if (vcMemberSelect.tomselect) {
                    vcMemberSelect.tomselect.setValue(selectedVcMemberId, true);
                } else {
                    vcMemberSelect.value = selectedVcMemberId;
                }
                handleInterfaceChange(vcMemberSelect, selectedVcMemberId);
            });

            // Close the modal on 'Apply'
            hideModal(document.getElementById('bulkVCMemberModal'));

        });
    }
}

/**
 * Initialize checkbox change listeners for bulk actions.
 * Enables/disables bulk action button based on selection.
 */
function initializeCheckboxListeners() {
    const interfaceTable = document.getElementById('librenms-interface-table');
    if (!interfaceTable) return;
    // Query live so a later row-level swap receives its own bulk-button listener.
    const liveCheckboxes = () => interfaceTable.querySelectorAll('input[name="select"]:not(:disabled)');
    // Idempotent across htmx:afterSwap re-runs — register the change handler once per checkbox.
    liveCheckboxes().forEach(checkbox => {
        if (checkbox.dataset.bulkChangeInitialized === 'true') return;
        checkbox.dataset.bulkChangeInitialized = 'true';
        checkbox.addEventListener('change', updateBulkActionButton);
    });
}

/**
 * Update bulk action button enabled state based on checkbox selection.
 */
function updateBulkActionButton() {
    const interfaceTable = document.getElementById('librenms-interface-table');
    if (!interfaceTable) return;
    const anyChecked = interfaceTable.querySelectorAll('input[name="select"]:checked:not(:disabled)').length > 0;
    const bulkButton = document.getElementById('bulk-vc-member-button');
    if (bulkButton) {
        bulkButton.disabled = !anyChecked;
    }
}

// ============================================
// FILTER STALE MARKS
// ============================================

/**
 * Mark a repainted row of a filtered table as one that can now be outside its filter.
 *
 * The server chose the rows at the last load. A client-side repaint can change the text or the
 * state that the filter matched, and the cells alone cannot prove a match, so the row is marked
 * and never hidden or moved. A filter load renders the table again and clears every mark.
 *
 * @param {?HTMLTableRowElement} row - The repainted row.
 * @returns {void}
 */
function markFilterStaleRow(row) {
    const table = row?.closest('table');
    if (!table || table.dataset.filterActive !== 'true') return;
    row.dataset.filterStale = 'true';
    // The badge goes in the cell that names the row: the interface or VLAN name, the IP address, or the local port.
    const cell = row.querySelector('td[data-col="name"], td[data-col="address"], td[data-col="local_port"]');
    if (cell && !cell.querySelector('.filter-stale-badge')) {
        const badge = document.createElement('span');
        badge.className = 'badge bg-warning-lt filter-stale-badge ms-1';
        badge.textContent = 'Changed since filtering';
        cell.appendChild(badge);
    }
    showFilterStaleNotice(table);
}

/**
 * Show, once per table, the polite notice that the filtered rows reflect the last load.
 *
 * @param {HTMLElement} table - The filtered table.
 * @returns {void}
 */
function showFilterStaleNotice(table) {
    const noticeId = table.id + '-filter-stale-notice';
    if (document.getElementById(noticeId)) return;
    const notice = document.createElement('div');
    notice.id = noticeId;
    notice.className = 'alert alert-warning py-1 px-2 small mb-1';
    notice.setAttribute('role', 'status');
    table.parentNode.insertBefore(notice, table);
    // The live region is in the page before its text changes, so a screen reader announces it.
    notice.textContent = 'Results reflect the last load. Filter again or reload the page to update.';
}

// ============================================
// FILTER PANELS
// ============================================

const FILTER_DISCLOSURE_STORAGE_PREFIX = 'netbox-librenms:sync-filter';
const filterDisclosureState = new Map();
const initializedFilterDisclosures = new WeakSet();

function filterDisclosureStorageKey(sectionId) {
    return `${FILTER_DISCLOSURE_STORAGE_PREFIX}:${window.location.pathname}:${sectionId}`;
}

function readFilterDisclosureState(sectionId) {
    const key = filterDisclosureStorageKey(sectionId);
    if (filterDisclosureState.has(key)) return filterDisclosureState.get(key);
    try {
        const stored = window.sessionStorage.getItem(key);
        if (stored !== null) {
            const expanded = stored === 'expanded';
            filterDisclosureState.set(key, expanded);
            return expanded;
        }
    } catch (_) {
        // The in-memory state still preserves the choice across HTMX fragment replacements.
    }
    return null;
}

function writeFilterDisclosureState(sectionId, expanded) {
    const key = filterDisclosureStorageKey(sectionId);
    filterDisclosureState.set(key, expanded);
    try {
        window.sessionStorage.setItem(key, expanded ? 'expanded' : 'collapsed');
    } catch (_) {
        // The in-memory state is sufficient when browser storage is unavailable.
    }
}

function applyFilterDisclosureState(section, button, expanded) {
    section.classList.toggle('show', expanded);
    button.classList.toggle('active', expanded);
    button.classList.toggle('btn-primary', expanded);
    button.classList.toggle('btn-secondary', !expanded);
    button.setAttribute('aria-expanded', String(expanded));
    button.setAttribute('aria-pressed', String(expanded));
    const icon = button.querySelector('.mdi');
    if (icon) {
        icon.classList.toggle('mdi-filter-check', expanded);
        icon.classList.toggle('mdi-filter-outline', !expanded);
    }
}

const pendingFilterApplies = new WeakSet();
const initializedFilterTargets = new WeakSet();
// An IME composition is no search text until it ends, and its compositionend trigger searches then.
const composingSearches = new WeakSet();
document.addEventListener('compositionstart', event => composingSearches.add(event.target));
document.addEventListener('compositionend', event => composingSearches.delete(event.target));

// Keep an explicit Apply when queue-last replaces its submit with a later change.
document.addEventListener('submit', function (event) {
    if (event.target.matches('.sync-filter-form')) pendingFilterApplies.add(event.target);
}, true);

// Restored HTML has initial control values; the restored URL names the displayed filters.
// A cached snapshot keeps the binding markers of its controls but not their listeners; the swap binds them again.
document.addEventListener('htmx:historyCacheHit', function (event) {
    const snapshot = document.createElement('template');
    snapshot.innerHTML = event.detail.item.content;
    snapshot.content.querySelectorAll('*').forEach(element => {
        Object.keys(element.dataset).filter(key => /(^initialized|Initialized|Bound)$/.test(key)).forEach(key => {
            delete element.dataset[key];
        });
    });
    // TomSelect markup stays without its instance, and NetBox enhances only a plain select: undo it as destroy() does.
    snapshot.content.querySelectorAll('.ts-wrapper').forEach(wrapper => wrapper.remove());
    snapshot.content.querySelectorAll('select.tomselected').forEach(select => {
        select.classList.remove('tomselected', 'ts-hidden-accessible');
        select.removeAttribute('tabindex');
    });
    event.detail.item.content = snapshot.innerHTML;
});

document.addEventListener('htmx:historyRestore', function () {
    // A verification request can only update its original controls. Fetch fresh rows for the restored URL.
    if (document.querySelector('[data-verify-locked], [data-verify-pending]')) {
        window.location.reload();
        return;
    }
    const parameters = new URLSearchParams(window.location.search);
    document.querySelectorAll('.sync-filter-form').forEach(form => {
        [...form.elements].filter(control => control.id && control.name).forEach(control => {
            control.value = parameters.get(control.name) ?? '';
        });
    });
});

// The tabs are busy while a request or a fetch write of the tabs or of the shared dialog runs, and while a dialog is open.
// The start of busy stops the running filter, so no filter answer replaces the results that are in use.
let runningSyncTabWork = 0;
let lastSyncTabWorkAt = -Infinity;
let runningFilter = null;
const filterActedAt = new WeakMap();

function stopFilters() {
    lastSyncTabWorkAt = performance.now();
    runningFilter?.xhr.abort();
}

/**
 * Keep the results in place for a request or a fetch write of the tabs.
 *
 * @returns {function(): void} Call it when the page shows the answer.
 */
function startSyncTabWork() {
    runningSyncTabWork += 1;
    stopFilters();
    return () => {
        runningSyncTabWork -= 1;
        lastSyncTabWorkAt = performance.now();
    };
}

document.addEventListener('htmx:beforeSend', function (event) {
    const { elt, target, xhr } = event.detail;
    const tabs = document.getElementById('librenms-sync-tabs');
    if (elt.matches('.sync-filter-form')) {
        runningFilter = { xhr, sentAt: performance.now() };
    } else if (tabs?.contains(elt) || tabs?.contains(target) || target?.id === 'htmx-modal-content') {
        // The request itself reports its end, also when its element left the page.
        xhr.addEventListener('loadend', startSyncTabWork(), { once: true });
    }
});
document.addEventListener('show.bs.modal', stopFilters);

['input', 'change', 'submit'].forEach(type => document.addEventListener(type, function (event) {
    const form = type === 'submit' ? event.target : event.target.form;
    if (!form?.matches?.('.sync-filter-form')) return;
    const filters = type === 'submit' || event.target.matches(type === 'input' ? '.sync-filter-search' : 'select');
    if (filters) filterActedAt.set(form, event.timeStamp);
}, true));

// The last search, choice or Apply of the user decides, because its request sends every field.
function filterMayStart(form) {
    return runningSyncTabWork === 0 && !document.querySelector('.modal.show')
        && (filterActedAt.get(form) ?? Infinity) >= lastSyncTabWorkAt;
}

// For a filter that did not change the table: the search text stays, and the select shows the state of the rows.
function endFilter(form, target) {
    // A newer search or choice still sends the select as it is.
    if (filterMayStart(form) && filterActedAt.get(form) > runningFilter?.sentAt) return;
    pendingFilterApplies.delete(form);
    const results = target.querySelector('[data-filter-search]');
    const state = [...form.elements].find(control => control.tagName === 'SELECT');
    if (results && state) state.value = results.dataset.filterState;
}

document.addEventListener('htmx:afterRequest', function (event) {
    const { elt, target, successful } = event.detail;
    if (!successful && elt.matches('.sync-filter-form')) endFilter(elt, target);
});

// An empty field means no filter, so it stays out of the page URL that the response pushes.
document.addEventListener('htmx:configRequest', function (event) {
    if (event.detail.elt instanceof HTMLFormElement && event.detail.elt.matches('.sync-filter-form')) {
        const form = event.detail.elt;
        const target = event.detail.target;
        if (!initializedFilterTargets.has(target)) {
            // Cache expiry or Back can replace this target before the response arrives, so reject its stale swap and URL.
            target.addEventListener('htmx:beforeSwap', function (swap) {
                if (!target.isConnected) swap.preventDefault();
            });
            initializedFilterTargets.add(target);
        }
        const results = target.querySelector('[data-filter-search]');
        const search = [...form.elements].find(control => control.matches('.sync-filter-search'));
        if (composingSearches.has(search)) {
            event.preventDefault();
            return;
        }
        if (!filterMayStart(form)) {
            event.preventDefault();
            endFilter(form, target);
            return;
        }
        // A cancelled automatic choice must not apply column edits made after that choice.
        if (event.detail.triggeringEvent?.type === 'change' && !pendingFilterApplies.has(form)) {
            const state = [...form.elements].find(control => control.tagName === 'SELECT');
            if (search?.value === results.dataset.filterSearch && state?.value === results.dataset.filterState) {
                event.preventDefault();
                return;
            }
        }
        pendingFilterApplies.delete(form);
        const parameters = event.detail.parameters;
        [...parameters.keys()].filter(key => parameters.getAll(key).every(value => value === '')).forEach(key => parameters.delete(key));
    }
});

// Validation belongs to the response, while the user's controls stay connected.
document.addEventListener('htmx:afterSwap', function () {
    document.querySelectorAll('.sync-filter-form').forEach(form => {
        const errors = document.getElementById(form.id.replace('filter-form', 'filter-errors'));
        const invalidIds = new Set([...errors?.querySelectorAll('[data-filter-error-for]') || []]
            .map(error => error.dataset.filterErrorFor));
        [...form.elements].filter(control => control.id && control.name).forEach(control => {
            const invalid = invalidIds.has(control.id);
            control.classList.toggle('is-invalid', invalid);
            if (invalid) {
                control.setAttribute('aria-invalid', 'true');
                control.setAttribute('aria-describedby', errors.id);
            } else {
                control.removeAttribute('aria-invalid');
                control.removeAttribute('aria-describedby');
            }
        });
    });
});

// HTMX must bind the new Refresh control before cache expiry moves it. Only a filter response reports expiry.
document.addEventListener('htmx:afterSettle', function (event) {
    if (!event.detail?.requestConfig?.elt?.matches?.('.sync-filter-form')) return;
    const settled = event.detail?.elt || event.target;
    if (!(settled instanceof Element)) return;
    const pane = settled.closest('.tab-pane[data-tab-id]');
    if (!pane) return;
    pane.querySelectorAll('[data-filter-snapshot="false"]').forEach(expireSyncTabFromElement);
});

function initializeFilterDisclosures() {
    document.querySelectorAll('.sync-filter-toggle[aria-controls]').forEach((button) => {
        const section = document.getElementById(button.getAttribute('aria-controls'));
        if (!section) return;

        // A new filter panel with a value or an error opens whatever state the user saved, and the state follows it.
        const isNew = !initializedFilterDisclosures.has(section);
        if (isNew && section.dataset.filterOpen === 'true') writeFilterDisclosureState(section.id, true);
        const storedState = readFilterDisclosureState(section.id);
        applyFilterDisclosureState(section, button, storedState ?? section.classList.contains('show'));
        if (!isNew) return;

        section.addEventListener('shown.bs.collapse', () => {
            applyFilterDisclosureState(section, button, true);
            writeFilterDisclosureState(section.id, true);
        });
        section.addEventListener('hidden.bs.collapse', () => {
            applyFilterDisclosureState(section, button, false);
            writeFilterDisclosureState(section.id, false);
        });
        initializedFilterDisclosures.add(section);
    });
}

// ============================================
// TABLE FIT
// ============================================

// Columns a sync table hides, lowest value first, when its wrapped cells are still wider than the card.
const SYNC_TABLE_FIT_HIDE_ORDER = {
    'librenms-interface-table': ['librenms_id', 'description', 'mtu', 'speed', 'enabled', 'vlans', 'mac_address', 'type'],
    'librenms-interface-table-vm': ['librenms_id', 'description', 'mtu', 'enabled', 'vlans', 'mac_address'],
    'librenms-module-table': ['description', 'item_class', 'model', 'serial', 'module_type', 'module_bay'],
};
const syncTableFitWidths = new WeakMap();
const pendingSyncTableFits = new Set();
const syncTableFitObserver = typeof ResizeObserver === 'undefined'
    ? null
    : new ResizeObserver((entries) => {
        entries.forEach((entry) => {
            const target = entry.target;
            const table = target.matches('table') ? target : target.querySelector(':scope > table');
            if (table) pendingSyncTableFits.add(table);
        });
        // Refit in the next frame: a refit inside the callback would resize the observed card again.
        requestAnimationFrame(() => {
            pendingSyncTableFits.forEach((table) => table.isConnected && fitSyncTable(table));
            pendingSyncTableFits.clear();
        });
    });

function _syncTableOverflows(table) {
    return table.scrollWidth > table.parentElement.clientWidth + 1;
}

function _syncTableHeader(table, col) {
    return Array.from(table.tHead?.rows[0]?.cells || []).find((th) => th.dataset.col === col);
}

function _hideSyncTableColumn(table, col) {
    const header = _syncTableHeader(table, col);
    if (!header) return false;
    const width = header.parentElement.cells.length;
    Array.from(table.rows).forEach((row) => {
        // A full-width row (the empty-table message) has no cell per column.
        if (row.cells.length !== width) return;
        row.cells[header.cellIndex].classList.add('d-none');
        row.cells[header.cellIndex].dataset.fitHidden = '';
    });
    return true;
}

function _showSyncTableFitNote(table, hiddenCols) {
    // Other notices are also inserted before the table, so find the note by its owner, not by position.
    let note = Array.from(table.parentElement.querySelectorAll(':scope > [data-table-fit-note]'))
        .find((el) => el.dataset.tableFitNote === table.id);
    if (!note) {
        if (!hiddenCols.length) return;
        note = document.createElement('div');
        note.className = 'small text-muted px-2 pb-2';
        note.setAttribute('data-table-fit-note', table.id);
        table.before(note);
    }
    const labels = hiddenCols.map((col) => _syncTableHeader(table, col).textContent.trim());
    note.textContent = `Hidden to fit the window: ${labels.join(', ')}. Widen the window to show them.`;
    note.hidden = !hiddenCols.length;
}

/**
 * Fit a sync table into its card: cells wrap first, then low-value columns hide, then words break.
 * The table gets no horizontal scroll wrapper, because a wrapper clips the in-table dropdown menus.
 */
function fitSyncTable(table) {
    const width = table.parentElement?.clientWidth || 0;
    if (!width) return;
    if (syncTableFitWidths.get(table) === width && !_syncTableOverflows(table)) return;
    table.querySelectorAll('[data-fit-hidden]').forEach((cell) => {
        cell.classList.remove('d-none');
        delete cell.dataset.fitHidden;
    });
    table.classList.remove('text-break');
    const hiddenCols = [];
    for (const col of SYNC_TABLE_FIT_HIDE_ORDER[table.id] || []) {
        if (!_syncTableOverflows(table)) break;
        if (_hideSyncTableColumn(table, col)) hiddenCols.push(col);
    }
    if (_syncTableOverflows(table)) table.classList.add('text-break');
    _showSyncTableFitNote(table, hiddenCols);
    syncTableFitWidths.set(table, width);
}

function initializeSyncTableFit() {
    Object.keys(SYNC_TABLE_FIT_HIDE_ORDER).forEach((tableId) => {
        const table = document.getElementById(tableId);
        if (!table?.parentElement) return;
        fitSyncTable(table);
        // The card resizes with the window and on a tab switch; the table resizes when a cell grows.
        syncTableFitObserver?.observe(table.parentElement);
        syncTableFitObserver?.observe(table);
    });
}

// ============================================
// SNMP CONFIGURATION MODAL
// ============================================

/**
 * Toggle SNMP form visibility based on selected version.
 * Shows either SNMPv1/v2c or SNMPv3 configuration form.
 */
function toggleSNMPForms() {
    const snmpSelect = document.getElementById('snmp-version-select');
    if (!snmpSelect) return;
    const version = snmpSelect.value;

    const v1v2Form = document.getElementById('snmpv1v2-form');
    const v3Form = document.getElementById('snmpv3-form');

    if (!v1v2Form || !v3Form) return;

    if (version === 'v1v2c') {
        v1v2Form.style.display = 'block';
        v3Form.style.display = 'none';
    } else if (version === 'v3') {
        v1v2Form.style.display = 'none';
        v3Form.style.display = 'block';
    }
}

/**
 * Initialize SNMP modal form behavior.
 * Sets up version toggle and displays correct form.
 */
function initializeSNMPModalScripts() {
    const snmpSelect = document.getElementById('snmp-version-select');
    if (snmpSelect) {
        snmpSelect.addEventListener('change', toggleSNMPForms);
        // Initial call to set the correct form visibility
        toggleSNMPForms();
    }
}

// Listen for the modal 'add-device-modal' 'shown.bs.modal' event to initialize scripts
document.addEventListener('DOMContentLoaded', function () {
    const addDeviceModal = document.getElementById('add-device-modal');
    if (addDeviceModal) {
        addDeviceModal.addEventListener('shown.bs.modal', function () {
            initializeSNMPModalScripts();
        });
    }
});

// Function to open the bulk VC modal
function openBulkVCModal() {
    showModal(document.getElementById('bulkVCMemberModal'));
}

// The longest wait for the preference save before the page loads with the other name field.
const NAME_FIELD_SAVE_TIMEOUT_MS = 3000;

// True from a name field choice until the page loads with it.
let interfaceNameFieldSaving = false;

/**
 * Bind the interface name field radios: a change saves the preference, then loads the page again.
 *
 * Every row has another name under the other field, so the whole page renders again with a full
 * GET. The URL keeps the filters and drops every page number. Unsubmitted edits on the page are
 * lost, the same as when the user goes to another page of a table.
 *
 * @returns {void}
 */
function updateInterfaceNameField() {
    // A tab swap during the save renders the radios again, enabled, and this initializer runs on them.
    if (interfaceNameFieldSaving) setInterfaceNameFieldsDisabled(true);
    document.querySelectorAll('.interface-name-field').forEach(radio => {
        // The initializer runs again after every htmx swap, so each radio binds once.
        if (radio.dataset.nameFieldBound) return;
        radio.dataset.nameFieldBound = 'true';
        radio.addEventListener('change', function () {
            // One choice loads the page, so an earlier save cannot navigate after a later choice.
            // The page URL can change during the save, so the new URL is built after it.
            interfaceNameFieldSaving = true;
            setInterfaceNameFieldsDisabled(true);
            saveInterfaceNameFieldPreference(this.closest('[data-save-pref-url]'), this.value)
                .then(() => window.location.assign(interfaceNameFieldUrl(this.value)));
        });
    });
}

/**
 * Enable or disable every interface name field radio.
 *
 * @param {boolean} disabled - Whether the radios refuse a change.
 * @returns {void}
 */
function setInterfaceNameFieldsDisabled(disabled) {
    document.querySelectorAll('.interface-name-field').forEach(radio => {
        radio.disabled = disabled;
    });
}

// A page that the back button restores from the back-forward cache still has the radios disabled.
window.addEventListener('pageshow', event => {
    if (!event.persisted) return;
    interfaceNameFieldSaving = false;
    // The restored rows are those of the rendered name field, not of the radio checked before the navigation.
    document.querySelectorAll('.interface-name-field').forEach(radio => {
        radio.checked = radio.defaultChecked;
    });
    setInterfaceNameFieldFromURL();
    setInterfaceNameFieldsDisabled(false);
});

/**
 * Return the page URL for another interface name field: the filters stay, and every page resets.
 *
 * @param {string} value - The selected name field.
 * @returns {string} The URL to load.
 */
function interfaceNameFieldUrl(value) {
    const url = new URL(window.location.href);
    url.searchParams.set('interface_name_field', value);
    Array.from(url.searchParams.keys()).forEach(key => {
        if (/(^|_)page$/.test(key) && !/(^|_)per_page$/.test(key)) url.searchParams.delete(key);
    });
    return url.toString();
}

/**
 * Save the interface name field preference, and wait at most NAME_FIELD_SAVE_TIMEOUT_MS for it.
 *
 * @param {?HTMLElement} preferenceSelector - The selector element that names the save URL and platform.
 * @param {string} value - The selected name field.
 * @returns {Promise<void>} Resolves when the save ends, fails or times out.
 */
function saveInterfaceNameFieldPreference(preferenceSelector, value) {
    const savePrefUrl = preferenceSelector?.dataset.savePrefUrl;
    if (!savePrefUrl) return Promise.resolve();
    const csrfToken = getCsrfToken();
    if (!csrfToken) {
        console.debug('Failed to save interface_name_field pref: missing CSRF token');
        return Promise.resolve();
    }
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), NAME_FIELD_SAVE_TIMEOUT_MS);
    return fetch(savePrefUrl, {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrfToken},
        body: JSON.stringify({
            key: 'interface_name_field',
            value: value,
            platform_id: preferenceSelector.dataset.platformId || null
        }),
        signal: controller.signal
    }).then(response => {
        if (!response.ok) {
            throw new Error(`HTTP ${response.status}`);
        }
    }).catch(error => console.debug('Failed to save interface_name_field pref:', error.message))
        .finally(() => clearTimeout(timer));
}

// Function to set the interface_name_field from the URL
function setInterfaceNameFieldFromURL() {
    const urlParams = new URLSearchParams(window.location.search);
    const interfaceNameField = urlParams.get('interface_name_field');
    if (interfaceNameField) {
        if (!['ifDescr', 'ifName'].includes(interfaceNameField)) return;
        const radio = document.querySelector(`input[name="interface_name_field"][value="${interfaceNameField}"]`);
        if (radio) {
            radio.checked = true;
        }
    }
}

// The dialog loads its rows once, and htmx swaps no error answer, so a failed load replaces the spinner here.
HTMX_FAILURE_EVENTS.forEach(name => {
    document.body.addEventListener(name, function (event) {
        const rows = event.target;
        if (rows?.id !== 'netbox-only-interfaces-rows') return;
        const alert = document.createElement('div');
        alert.className = 'alert alert-warning mb-0';
        alert.setAttribute('role', 'alert');
        alert.textContent = 'The NetBox-only interfaces could not load. Refresh the Interfaces tab, then open this dialog again.';
        rows.replaceChildren(alert);
    });
});


// NetBox-only interfaces functionality
function initializeNetBoxOnlyInterfaces() {
    // Select all checkbox functionality
    const selectAllCheckbox = document.getElementById('select-all-netbox-interfaces');
    const interfaceCheckboxes = document.querySelectorAll('.netbox-interface-checkbox');

    if (selectAllCheckbox) {
        selectAllCheckbox.onchange = function () {
            interfaceCheckboxes.forEach(checkbox => {
                checkbox.checked = this.checked;
            });
        };
    }

    // Update select all checkbox when individual checkboxes change
    interfaceCheckboxes.forEach(checkbox => {
        checkbox.onchange = function () {
            const checkedCount = document.querySelectorAll('.netbox-interface-checkbox:checked').length;
            const totalCount = interfaceCheckboxes.length;

            if (selectAllCheckbox) {
                selectAllCheckbox.checked = checkedCount === totalCount;
                selectAllCheckbox.indeterminate = checkedCount > 0 && checkedCount < totalCount;
            }
        };
    });

    // Delete interfaces functionality
    const deleteButton = document.getElementById('confirm-delete-interfaces');

    if (deleteButton) {
        deleteButton.onclick = function () {
            const selectedCheckboxes = document.querySelectorAll('.netbox-interface-checkbox:checked');

            if (selectedCheckboxes.length === 0) {
                return;
            }

            deleteSelectedInterfaces(selectedCheckboxes);
        };
    }
}

/**
 * Delete selected NetBox-only interfaces.
 * Sends bulk delete request and handles modal display.
 *
 * @param {NodeList} selectedCheckboxes - Checked interface checkboxes to delete
 */
function deleteSelectedInterfaces(selectedCheckboxes) {
    const interfaceIds = Array.from(selectedCheckboxes).map(cb => cb.value);

    const formData = new FormData();

    // Add CSRF token
    const csrfToken = document.querySelector('[name=csrfmiddlewaretoken]')?.value;

    if (!csrfToken) {
        alert('CSRF token not found. Please refresh the page and try again.');
        return;
    }

    formData.append('csrfmiddlewaretoken', csrfToken);
    const serverKey = syncServerKey();
    if (serverKey) formData.append('server_key', serverKey);

    // Add interface IDs
    interfaceIds.forEach(id => {
        formData.append('interface_ids', id);
    });

    // Extract object type and ID from URL
    const deviceInfo = getDeviceIdFromUrl();
    if (!deviceInfo) {
        alert('Unable to determine object type. Please refresh and try again.');
        return;
    }
    const objectType = deviceInfo.type;
    const objectId = deviceInfo.id;

    const deleteUrl = `/plugins/librenms_plugin/${objectType}/${objectId}/delete-netbox-interfaces/`;

    // Show loading state
    const deleteButton = document.getElementById('confirm-delete-interfaces');
    const originalText = deleteButton.innerHTML;
    deleteButton.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>Deleting...';
    deleteButton.disabled = true;

    const endWrite = startSyncTabWork();
    fetch(deleteUrl, {
        method: 'POST',
        body: formData,
        headers: {
            'X-CSRFToken': csrfToken
        }
    })
        .then(response => {
            if (!response.ok) {
                return fetchErrorMessage(response).then(msg => {
                    throw new Error(`HTTP ${response.status} ${response.statusText}: ${msg}`);
                });
            }
            const transition = response.headers.get('X-LibreNMS-Cache-Transition');
            if (transition) {
                try {
                    document.dispatchEvent(new CustomEvent('librenmsCacheChanged', { detail: JSON.parse(transition) }));
                } catch (_) {
                    document.dispatchEvent(new CustomEvent('librenmsCacheChanged'));
                }
            }
            return response.json();
        })
        .then(data => {
            if (data.status === 'success') {
                hideModal(document.getElementById('netboxOnlyInterfacesModal'));
            } else {
                const message = data.error || 'Unknown error occurred';
                console.error('Error deleting interfaces:', message);
                showErrorToast(message);
            }
        })
        .catch(error => {
            console.error('Error deleting interfaces:', error);
            showErrorToast('Error deleting interfaces: ' + error.message);
        })
        .finally(() => {
            // Restore button state
            deleteButton.innerHTML = originalText;
            deleteButton.disabled = false;
            endWrite();
        });
}

// ============================================
// SYNC BUTTON SPINNERS
// ============================================

/**
 * Initialize spinners on sync form submit buttons.
 * Shows the spinner and disables the button when a sync form is submitted.
 * Also adds loading indicators to HTMX refresh buttons.
 */
function initializeSyncFormSpinners() {
    // Handle regular form submit buttons with sync-spinner inside
    document.querySelectorAll('.spinner.spinner-border.d-none').forEach(function (spinner) {
        const form = spinner.closest('button')?.form;
        const button = spinner.closest('button');
        if (!form || !button || form.dataset.spinnerInitialized) return;

        form.dataset.spinnerInitialized = 'true';
        form.addEventListener('submit', function () {
            spinner.classList.remove('d-none');
            spinner.style.width = '1rem';
            spinner.style.height = '1rem';
            button.disabled = true;
        });
        // A failed htmx submit swaps nothing, so the form stays and its button must work again.
        HTMX_FAILURE_EVENTS.forEach(function (eventName) {
            form.addEventListener(eventName, function () {
                spinner.classList.add('d-none');
                button.disabled = false;
            });
        });
    });

    // Handle HTMX refresh buttons (btn-outline-primary with hx-post)
    document.querySelectorAll('button[hx-post].btn-outline-primary').forEach(function (button) {
        if (button.dataset.spinnerInitialized) return;
        button.dataset.spinnerInitialized = 'true';

        button.addEventListener('htmx:beforeRequest', function () {
            button.dataset.originalHtml = button.innerHTML;
            button.disabled = true;
            const label = button.textContent.trim();
            const spinner = document.createElement('span');
            spinner.className = 'spinner-border spinner-border-sm me-2';
            button.textContent = label;
            button.insertBefore(spinner, button.firstChild);
        });

        button.addEventListener('htmx:afterRequest', function () {
            button.disabled = false;
            button.innerHTML = button.dataset.originalHtml;
        });
    });
}


/**
 * Add the module selection to a native Install Selected submit, then forget the stored rows.
 *
 * The module table sits outside its form, so its checked rows and the rows selected on other pages
 * are injected as hidden inputs. A submit that htmx takes never reaches this: the htmx:configRequest
 * listener (see the DOMContentLoaded handler) adds the same rows to the request.
 *
 * @param {HTMLFormElement} form - The Install Selected form being submitted natively.
 * @returns {void}
 */
function injectModuleSelection(form) {
    form.querySelectorAll('input[data-injected-select]').forEach(el => { el.remove(); });
    const table = document.getElementById('librenms-module-table');
    if (!table) return;

    const rows = _checkedModuleRows(table);
    const records = offPageRecords(table, readStoredSelection(table));
    Object.keys(records).forEach((rowKey) => {
        const companions = (records[rowKey] && records[rowKey].inputs) || {};
        rows.push({
            value: rowKey,
            companions: Object.fromEntries(Object.entries(companions).filter(([name]) => _isSelectionCompanionName(name))),
        });
    });
    rows.forEach(({value, companions}) => {
        [['select', value], ...Object.entries(companions)].forEach(([name, fieldValue]) => {
            const hidden = document.createElement('input');
            hidden.type = 'hidden';
            hidden.name = name;
            hidden.value = fieldValue;
            hidden.dataset.injectedSelect = '1';
            form.appendChild(hidden);
        });
    });
    clearStoredSelection(table);
}

/**
 * Return the checked module rows with the companion fields each submits: its member and its install grant.
 *
 * @param {HTMLElement} table - The module table.
 * @returns {Array<{value: string, companions: Object<string, string>}>}
 */
function _checkedModuleRows(table) {
    return Array.from(table.querySelectorAll('input[name="select"]:checked')).map((checkbox) => {
        const row = checkbox.closest('tr');
        return {value: checkbox.value, companions: row ? _rowCompanionInputs(row) : {}};
    });
}

/**
 * Tracks the in-flight AbortController for the VC report fetch.
 * Cancelled when a new VC report button is clicked before the previous fetch completes,
 * so spam-clicks don't race.
 */
let _activeVCReportController = null;

/**
 * Wire a copy-to-clipboard button reading from a target element (textarea or any
 * text-bearing node). Uses navigator.clipboard.writeText when available; falls back to a
 * temporary textarea + execCommand for older browsers / insecure (plain-HTTP) contexts.
 * Clipboard API rejections use the same fallback. Failures flash "Copy failed" instead of
 * silently doing nothing. Shared by the VC report modal and the capture-data-shape modal
 * (which calls it from its inline script).
 */
function wireCopyButton(btn, targetId, labels) {
    if (!btn || btn.dataset.copyInitialized) return;
    btn.dataset.copyInitialized = 'true';

    const idleHtml = labels.idle;
    const doneHtml = labels.done;
    const errHtml = labels.err;

    const flash = (html, ms = 1500) => {
        btn.innerHTML = html;
        setTimeout(() => { btn.innerHTML = idleHtml; }, ms);
    };

    btn.addEventListener('click', () => {
        const target = document.getElementById(targetId);
        if (!target) return;
        const text = target.value !== undefined ? target.value : target.textContent;
        function copyThroughExecCommand() {
            // Fallback for older browsers or insecure contexts: execCommand needs a selectable
            // form control, so copy through a throwaway textarea when the target isn't one.
            let temp = null;
            try {
                let ta = target;
                if (typeof ta.select !== 'function') {
                    temp = document.createElement('textarea');
                    temp.value = text;
                    temp.setAttribute('readonly', '');
                    temp.style.position = 'fixed';
                    temp.style.left = '-9999px';
                    document.body.appendChild(temp);
                    ta = temp;
                }
                ta.select();
                const ok = document.execCommand('copy');
                flash(ok ? doneHtml : errHtml);
            } catch (e) {
                flash(errHtml);
            } finally {
                if (temp) document.body.removeChild(temp);
            }
        }

        if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
            navigator.clipboard.writeText(text)
                .then(() => flash(doneHtml))
                .catch(error => {
                    console.debug(error.message);
                    copyThroughExecCommand();
                });
            return;
        }
        copyThroughExecCommand();
    });
}

/**
 * Wire the copy-to-clipboard button inside the VC report modal body.
 * Called once after the fragment is injected into the modal.
 */
function initializeVCReportCopyButton() {
    const btn = document.getElementById('vc-report-copy-btn');
    if (!btn) return;
    wireCopyButton(btn, btn.dataset.target || 'vc-report-textarea', {
        idle: '<i class="mdi mdi-content-copy me-1"></i>Copy to clipboard',
        done: '<i class="mdi mdi-check me-1"></i>Copied',
        err: '<i class="mdi mdi-alert me-1"></i>Copy failed',
    });
}

/**
 * Initialize "Report VC issue" buttons on the module sync table.
 * Each button carries module/server/device data; click fetches a diagnostic
 * fragment that's swapped into the shared htmx-modal for copy-paste filing.
 */
function initializeVCReportButtons() {
    document.querySelectorAll('.vc-report-btn').forEach(btn => {
        if (btn.dataset.vcReportInitialized) return;
        btn.dataset.vcReportInitialized = 'true';

        btn.addEventListener('click', function () {
            // Cancel any in-flight VC report fetch before starting a new one
            if (_activeVCReportController) {
                _activeVCReportController.abort();
            }
            _activeVCReportController = new AbortController();
            const signal = _activeVCReportController.signal;

            const reportUrl = this.dataset.reportUrl;
            const moduleId = this.dataset.moduleId;
            const selectedDeviceId = this.dataset.selectedDeviceId;

            const params = new URLSearchParams({
                module_id: moduleId,
                selected_device_id: selectedDeviceId,
            });

            const modalContent = document.getElementById('htmx-modal-content');
            if (modalContent) {
                modalContent.innerHTML =
                    '<div class="modal-header">' +
                    '<h5 id="htmx-modal-label" class="modal-title"><i class="mdi mdi-bug-outline me-1"></i>Report VC normalization issue</h5>' +
                    '<button type="button" class="btn-close" onclick="closeHtmxModal()" aria-label="Close"></button>' +
                    '</div>' +
                    '<div class="modal-body text-center py-3" id="htmx-modal-body">' +
                    '<i class="mdi mdi-loading mdi-spin mdi-36px"></i>' +
                    '<p class="mt-2">Loading…</p>' +
                    '</div>';
            }

            showModal(document.getElementById('htmx-modal'));

            const csrfToken = document.querySelector('[name=csrfmiddlewaretoken]')?.value;
            const fetchHeaders = {};
            if (csrfToken) {
                fetchHeaders['X-CSRFToken'] = csrfToken;
            }
            fetch(`${reportUrl}?${params.toString()}`, { signal, headers: fetchHeaders })
                .then(response => {
                    if (!response.ok) return fetchErrorMessage(response).then(msg => { throw new Error(msg); });
                    return response.text();
                })
                .then(html => {
                    if (modalContent) {
                        modalContent.innerHTML = html;
                        updateHtmxModalLabel();
                        initializeVCReportCopyButton();
                    }
                })
                .catch(err => {
                    if (err.name === 'AbortError') return; // Superseded by a newer click — ignore
                    const modalBody = document.getElementById('htmx-modal-body');
                    if (modalBody) {
                        const alert = document.createElement('div');
                        alert.className = 'alert alert-danger';
                        const icon = document.createElement('i');
                        icon.className = 'mdi mdi-alert me-1';
                        alert.appendChild(icon);
                        alert.appendChild(document.createTextNode(err.message || 'Failed to load report.'));
                        modalBody.textContent = '';
                        modalBody.appendChild(alert);
                    }
                });
        });
    });
}

/**
 * Show the shared #htmx-modal. Global companion to closeHtmxModal() for inline scripts
 * shipped inside OOB-swapped modal content: htmx 2.x fires no afterSettle targeting an
 * innerHTML OOB swap's target, so the page's afterSettle auto-show handler never sees
 * OOB-delivered modal content — the OOB block calls this directly instead.
 */
function openHtmxModal() {
    updateHtmxModalLabel();
    showModal(document.getElementById('htmx-modal'));
}

function closeHtmxModal() {
    // Abort any in-flight VC report fetch
    if (typeof _activeVCReportController !== 'undefined' && _activeVCReportController) {
        _activeVCReportController.abort();
        _activeVCReportController = null;
    }
    hideModal(document.getElementById('htmx-modal'));
}

// A module action posted from the mismatch modal answers HX-Trigger: closeModal, because the
// module tab fragment is swapped outside the modal and leaves it open.
document.body.addEventListener('closeModal', closeHtmxModal);

// ============================================
// INITIALIZATION
// ============================================

/**
 * Initialize all sync page functionality.
 * Called on DOMContentLoaded and after HTMX content swaps.
 */

function initializeScripts() {
    // The row selection restore reads the menu switches, so the menu is restored first.
    initializeSyncOptionMenus();
    initializePrimaryIpToggle();
    initializeCheckboxes();
    initializeVCMemberSelect();
    initializeVRFSelects();
    initializeVlanGroupSelects();
    initializeVlanModalSave();
    initializeFilterDisclosures();
    initializeCountdowns();
    initializeCheckboxListeners();
    initializeBulkEditApply();
    updateInterfaceNameField();
    setInterfaceNameFieldFromURL();
    initializeNetBoxOnlyInterfaces();
    initializeSyncFormSpinners();
    initializeVlanSyncGroupSelects();
    initializeVCReportButtons();
    initializeSyncCacheConsistency();
    initializeSyncTableFit();
}


// Initialize scripts on initial DOM load
document.addEventListener('DOMContentLoaded', function () {
    initializeScripts();

    // Configure HTMX to include CSRF token in all requests
    document.body.addEventListener('htmx:configRequest', function (event) {
        const csrfToken = getCsrfToken();
        if (event.detail.elt?.matches('[data-cable-picker-loader], [data-modal-loader], [data-row-form-loader]')) {
            const loaderUrl = event.detail.triggeringEvent?.detail?.url;
            if (!loaderUrl || !csrfToken) {
                event.preventDefault();
                return;
            }
            // The picker answers for the filtered page; a modal loader keeps the URL of its control.
            event.detail.path = event.detail.elt.matches('[data-cable-picker-loader]') ? withPageQuery(loaderUrl) : loaderUrl;
            // A routed row form posts its own fields.
            const rowForm = event.detail.triggeringEvent.detail.form;
            if (rowForm) new FormData(rowForm).forEach((value, name) => event.detail.parameters.append(name, value));
        }
        if (csrfToken) {
            event.detail.headers['X-CSRFToken'] = csrfToken;
        }
        // Install Selected: the checked rows live in the table OUTSIDE the form, so htmx
        // serializes none of them. configRequest fires after that serialization, exactly to
        // let listeners amend the outgoing parameters, so the rows are added here; a native
        // submit takes them in injectModuleSelection instead. Replace (not append to) any
        // select/companion values already in the request so rows are never posted twice.
        if (event.detail.elt && event.detail.elt.id === 'install-selected-form') {
            const params = event.detail.parameters;
            Array.from(params.keys())
                .filter((k) => k === 'select' || _isSelectionCompanionName(k))
                .forEach((k) => params.delete(k));
            const table = document.getElementById('librenms-module-table');
            if (table) {
                _checkedModuleRows(table).forEach(({value, companions}) => {
                    params.append('select', value);
                    Object.entries(companions).forEach(([name, fieldValue]) => params.append(name, fieldValue));
                });
                // Modules the user selected on another page of this table: the rows are gone
                // from the DOM, so their target device travels with them out of the store.
                consumedOffPageSelections.set(event.detail.elt, consumeOffPageSelections([table], params));
            }
        }
    });
});

// Initialize scripts after HTMX swaps content
document.body.addEventListener('htmx:afterSwap', function (event) {
    const controller = syncCacheController();
    if (controller && event.target.id === 'librenms-sync-tabs') {
        controller.statusGeneration += 1;
        const renderedStatus = renderedSyncCacheStatus();
        if (renderedStatus) {
            Object.assign(controller, renderedSyncCacheContract());
            controller.status = renderedStatus;
            controller.invalidatedLocally.clear();
            controller.requiredSourceFragments.clear();
            controller.pendingRestores.clear();
        }
    }
    const swappedTab = syncCacheTabForContent(event.target);
    if (swappedTab) {
        controller.invalidatedLocally.delete(swappedTab);
        controller.failClosedTabs.delete(swappedTab);
        controller.pendingRestores.delete(swappedTab);
        delete event.target.dataset.cacheEmpty;
        // A fragment load is the outcome of a status check, so its swap must not start another one.
        if (syncCacheFragmentGeneration(event) === null) checkSyncCacheStatus();
    }
    initializeScripts();
});

// HTMX settles the server-rendered class list after afterSwap. Restore the saved disclosure state
// once more so that class settlement cannot collapse a panel that the user left open.
document.body.addEventListener('htmx:afterSettle', initializeFilterDisclosures);

document.body.addEventListener('htmx:afterRequest', function (event) {
    const controller = syncCacheController();
    const requestedTab = syncCacheTabForContent(event.detail?.target);
    if (
        controller &&
        requestedTab &&
        syncCacheFragmentGeneration(event) === null &&
        controller.pendingRestores.has(requestedTab)
    ) checkSyncCacheStatus();
});

// Update HTMX modal accessible label after content loads so screen readers
// announce the actual dialog title rather than the static "Loading" placeholder.
function updateHtmxModalLabel() {
    const htmxModal = document.getElementById('htmx-modal');
    if (!htmxModal) return;
    const modalBody = htmxModal.querySelector('#htmx-modal-body') || htmxModal;
    const header = modalBody.querySelector('.modal-title, .modal-header h5, .modal-header h4');
    const labelId = htmxModal.getAttribute('aria-labelledby');
    const label = (labelId && document.getElementById(labelId)) || document.getElementById('htmx-modal-label');
    if (header && label && header !== label) {
        label.textContent = header.textContent.trim();
    }
}

// Listen at document level so the handler fires regardless of which element
// HTMX dispatches afterSettle on (swap target or ancestor).
document.addEventListener('htmx:afterSettle', function (event) {
    const htmxModal = document.getElementById('htmx-modal');
    if (htmxModal && (htmxModal === event.target || htmxModal.contains(event.target))) {
        updateHtmxModalLabel();
        // Auto-show the shared HTMX modal whenever new content is swapped into
        // it (e.g. the Add Bay Template flow). Buttons that target
        // #htmx-modal-content via hx-get no longer need to wire their own
        // bootstrap.Modal.show() call.
        if (!htmxModal.classList.contains('show')) {
            showModal(htmxModal);
        }
    }
});

/**
 * Extract a human-readable error message from a failed HTMX request, like fetchErrorMessage does.
 * @param {XMLHttpRequest} xhr
 * @returns {string}
 */
function xhrErrorMessage(xhr) {
    const ct = (xhr.getResponseHeader('Content-Type') || '').toLowerCase();
    let msg = xhr.responseText || `HTTP ${xhr.status}`;
    if (ct.includes('application/json')) {
        try { const d = JSON.parse(xhr.responseText); msg = d.error || d.message || d.detail || msg; } catch (_) {}
    }
    if (msg.length > 300) msg = msg.slice(0, 300) + '...';
    return msg;
}

// HTMX never swaps a 4xx/5xx answer, so a failed modal fetch would leave the modal closed and silent.
function showHtmxModalError(message) {
    const modalContent = document.getElementById('htmx-modal-content');

    const header = document.createElement('div');
    header.className = 'modal-header';
    const title = document.createElement('h5');
    title.className = 'modal-title';
    title.textContent = 'Request failed';
    const close = document.createElement('button');
    close.type = 'button';
    close.className = 'btn-close';
    close.setAttribute('aria-label', 'Close');
    close.addEventListener('click', closeHtmxModal);
    header.appendChild(title);
    header.appendChild(close);

    const body = document.createElement('div');
    body.className = 'modal-body';
    const alert = document.createElement('div');
    alert.className = 'alert alert-danger';
    // Announce the failure: the modal opens without focus moving into it, so assistive
    // technology would otherwise report nothing at all.
    alert.setAttribute('role', 'alert');
    const icon = document.createElement('i');
    icon.className = 'mdi mdi-alert me-1';
    alert.appendChild(icon);
    alert.appendChild(document.createTextNode(message));
    body.appendChild(alert);

    modalContent.textContent = '';
    modalContent.appendChild(header);
    modalContent.appendChild(body);
    // #htmx-modal is labelled by #htmx-modal-label, which lives outside the replaced content.
    // Copy this header into it or the dialog loses its accessible name after an error swap.
    updateHtmxModalLabel();
    showModal(document.getElementById('htmx-modal'));
}

function htmxModalErrorTarget(event) {
    const modalContent = document.getElementById('htmx-modal-content');
    return modalContent && event.detail.target === modalContent ? modalContent : null;
}

document.body.addEventListener('htmx:responseError', function (event) {
    if (!htmxModalErrorTarget(event)) return;
    showHtmxModalError(xhrErrorMessage(event.detail.xhr));
});

// A request that never reaches the server (DNS, TLS, a redirect loop, a dropped connection) raises
// sendError or timeout instead of responseError. Without these the click leaves no modal and no
// message, so the button reads as dead.
document.body.addEventListener('htmx:sendError', function (event) {
    if (!htmxModalErrorTarget(event)) return;
    showHtmxModalError('Could not reach the server. The request failed before any response arrived.');
});

document.body.addEventListener('htmx:timeout', function (event) {
    if (!htmxModalErrorTarget(event)) return;
    showHtmxModalError('The request timed out before the server answered.');
});

// Event delegation for interface relationship sync buttons.
// Buttons are rendered inline in the interface table's data-col="parent" cell
// (render_parent in tables/interfaces.py renders every relationship button there)
// and carry the source and related LibreNMS port ids plus the NetBox owner.
document.addEventListener('click', function (e) {
    const btn = e.target.closest('.lag-sync-btn, .parent-sync-btn, .bridge-sync-btn');
    if (!btn) return;
    e.preventDefault();

    const relation = btn.classList.contains('lag-sync-btn')
        ? 'lag'
        : (btn.classList.contains('bridge-sync-btn') ? 'bridge' : 'parent');
    const portId = btn.dataset.portId || '';
    const relatedPortId = relation === 'lag'
        ? (btn.dataset.lagPortId || '')
        : (relation === 'bridge' ? (btn.dataset.bridgePortId || '') : (btn.dataset.parentPortId || ''));
    const url = btn.dataset.syncUrl || '';
    // On a Virtual Chassis page the row carries a member-select dropdown; prefer the user's
    // live selection over the server-rendered data-object-id (a name-based heuristic), so the
    // sync POST lands on the member the user actually chose instead of the default member.
    const row = btn.closest('tr');
    const vcMemberSelect = row ? row.querySelector('.vc-member-select') : null;
    // When the row has a member-select, its value is authoritative even when blank: an empty
    // selection is a deliberate "no member chosen" state, so it must NOT fall back to the
    // server-rendered default member (data-object-id) — that would post the sync to the previous
    // member. Only fall back to data-object-id when there is no select at all (non-VC page).
    const objectId =
        vcMemberSelect ? vcMemberSelect.value : (btn.dataset.objectId || '');
    const relatedKey = `${relation}_port_id`;

    if (!portId || !relatedPortId || !objectId || !url) {
        btn.innerHTML = '<i class="mdi mdi-alert text-danger"></i>';
        // A blank objectId on a VC page means no member is selected. Give that case a specific
        // instruction, and surface malformed relationship metadata with a general explanation.
        btn.title = vcMemberSelect && !objectId
            ? 'Select a VC member first.'
            : 'Required relationship data is unavailable.';
        return;
    }

    // Fail fast: a missing input OR an empty value both POST X-CSRFToken: "" → a guaranteed
    // 403. Surface the cause instead of firing a state-changing request that can't succeed.
    const csrf = getCsrfToken();
    if (!csrf) {
        btn.title = 'CSRF token not found. Please refresh the page and try again.';
        return;
    }

    const serverKey = syncServerKey();

    const body = new URLSearchParams({
        csrfmiddlewaretoken: csrf,
        port_id: portId,
        [relatedKey]: relatedPortId,
        interface_name_field: document.querySelector('input[name="interface_name_field"]:checked')?.value || '',
        server_key: serverKey,
    });

    btn.disabled = true;
    btn.innerHTML = '<i class="mdi mdi-loading mdi-spin"></i>';

    const endWrite = startSyncTabWork();
    fetch(url, {
        method: 'POST',
        headers: { 'X-CSRFToken': csrf, 'Content-Type': 'application/x-www-form-urlencoded' },
        body: body.toString(),
    })
        .then(function (r) {
            if (!r.ok) {
                // Surface the backend error text (403/500/HTML page) instead of a
                // generic JSON parse failure.
                return fetchErrorMessage(r).then(function (msg) {
                    throw new Error(msg);
                });
            }
            const transition = r.headers.get('X-LibreNMS-Cache-Transition');
            if (transition) {
                try {
                    document.dispatchEvent(new CustomEvent('librenmsCacheChanged', { detail: JSON.parse(transition) }));
                } catch (_) {
                    document.dispatchEvent(new CustomEvent('librenmsCacheChanged'));
                }
            }
            return r.json();
        })
        .then(function (data) {
            if (data.status === 'success') {
                btn.innerHTML = '<i class="mdi mdi-check text-success"></i>';
                btn.title = data.message || 'Synced';
            } else {
                btn.disabled = false;
                btn.innerHTML = '<i class="mdi mdi-alert text-danger"></i>';
                btn.title = data.error || 'Sync failed';
            }
        })
        .catch(function (e) {
            btn.disabled = false;
            btn.innerHTML = '<i class="mdi mdi-alert text-danger"></i>';
            btn.title = e.message || 'Request failed';
        })
        .finally(endWrite);
});
