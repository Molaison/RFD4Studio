/* Node-local user selection history. No model calls or document mutations.
 * getSelection(): iterable atom indices, or {atom_indices|indices, scope}.
 * restoreSelection(payload): apply resolved atom_indices synchronously (or return
 * a Promise); payload always carries the CURRENT session/revision.
 * Call refresh() on document/context acceptance, capture() only for user changes.
 * Wrap automatic selection restoration in mute(), including async restoration.
 */
export function installSelectionHistory({
  getContext, getSelection, restoreSelection, getSummary, getSessionId, container,
  getScope = () => 'atom', apiRoot = new URL('api/workspaces/', document.baseURI),
  debounceMs = 350,
}) {
  if (!container) throw new Error('Selection history requires a container.');
  const root = String(apiRoot).replace(/\/$/, '');
  const panel = document.createElement('details');
  panel.className = 'selection-history';
  const heading = document.createElement('summary');
  heading.textContent = 'RFD4 history (0)';
  const status = document.createElement('p');
  status.setAttribute('role', 'status');
  status.style.margin = '0.25em 0';
  const list = document.createElement('ol');
  list.style.cssText = 'margin:0.25em 0;padding-left:1.5em;max-height:14em;overflow:auto';
  const body = document.createElement('div'); body.className = 'selection-history-body';
  body.append(status, list); panel.append(heading, body);
  container.append(panel);
  function dismiss(event) {
    if (event.type === 'keydown') {
      if (event.key === 'Escape' && panel.open) {
        panel.open = false; heading.focus(); event.preventDefault();
      }
    } else if (!panel.contains(event.target)) panel.open = false;
  }
  document.addEventListener('pointerdown', dismiss);
  document.addEventListener('keydown', dismiss);
  let entries = [], shown = '', loaded = false, timer = null, pending = null;
  let muted = 0, destroyed = false, operation = false, userChange = 0;
  let lastSelection = null;
  let queue = Promise.resolve();
  const pointers = new Set();
  const inflight = new Map();

  function context() {
    const {workspace, node} = getContext() || {};
    const workspaceId = typeof workspace === 'string' ? workspace : workspace?.id;
    const nodeId = typeof node === 'string' ? node : node?.id;
    const summary = getSummary(), session = getSessionId();
    if (!workspaceId || !nodeId || !summary || !session ||
        (node?.session_id && node.session_id !== session) ||
        !Number.isSafeInteger(summary.revision) || !Number.isSafeInteger(summary.atom_count)) return null;
    return {workspaceId, nodeId, summary, session,
      key: JSON.stringify([workspaceId, nodeId, session, summary.revision, summary.selection_topology ?? null])};
  }
  const path = (ctx) => `${root}/${encodeURIComponent(ctx.workspaceId)}/nodes/${encodeURIComponent(ctx.nodeId)}/selection-history`;
  const identity = (ctx) => ({session_id: ctx.session, revision: ctx.summary.revision,
    selection_topology: ctx.summary.selection_topology ?? null});
  function report(error) {
    if (!destroyed) status.textContent = error?.message || String(error);
  }
  async function request(url, method = 'GET', body) {
    const response = await fetch(url, {method, credentials: 'same-origin', cache: 'no-store',
      ...(body === undefined ? {} : {headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)})});
    const result = await response.json();
    if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : 'Could not update selection history.');
    return result;
  }
  function enqueue(fn) {
    const next = queue.then(() => destroyed ? null : fn());
    queue = next.catch(() => {});
    return next;
  }
  function compatible(entry, ctx) {
    return !!ctx && entry.session_id === ctx.session &&
      (entry.selection_topology != null
        ? entry.selection_topology === ctx.summary.selection_topology
        : entry.revision === ctx.summary.revision) &&
      ['atom', 'residue', 'chain'].includes(entry.scope) && Array.isArray(entry.indices) &&
      entry.indices.every(index => Number.isSafeInteger(index) && index >= 0 && index < ctx.summary.atom_count);
  }
  function render() {
    if (destroyed) return;
    const ctx = context();
    heading.textContent = `RFD4 history (${entries.length})`;
    list.replaceChildren();
    if (!ctx) status.textContent = 'Open a workspace structure to view selection history.';
    else if (!entries.length) status.textContent = 'No saved selections. Clearing a selection does not remove history.';
    for (const entry of [...entries].reverse()) {
      const row = document.createElement('li');
      row.dataset.historyId = entry.id;
      row.style.margin = '0.25em 0';
      const description = document.createElement('span');
      const targets = entry.target_labels?.length ? entry.target_labels
        : entry.indices.slice(0, 8).map(index => `Atom ${index + 1}`);
      const remaining = entry.indices.length - targets.length;
      description.textContent = `${targets.join(', ')}${remaining > 0 ? ` … +${remaining} atoms` : ''}`;
      description.title = `${entry.label || 'Selection'} · ${entry.indices.length} atoms · ${entry.scope} · atom indices (1-based): ${entry.indices.map(index => index + 1).join(', ')}`;
      row.setAttribute('aria-label', description.textContent);
      const restoreButton = document.createElement('button');
      restoreButton.type = 'button'; restoreButton.textContent = 'Restore';
      restoreButton.disabled = operation || shown !== ctx?.key || !compatible(entry, ctx);
      restoreButton.title = compatible(entry, ctx) ? 'Restore this selection; do not change the structure.'
        : 'This entry belongs to a different session or topology (legacy entries require the same revision).';
      restoreButton.addEventListener('click', () => restore(entry.id).catch(report));
      const removeButton = document.createElement('button');
      removeButton.type = 'button'; removeButton.textContent = 'Remove';
      removeButton.disabled = operation || shown !== ctx?.key;
      removeButton.title = 'Remove only this history entry, not atoms or molecules.';
      removeButton.addEventListener('click', () => remove(entry.id).catch(report));
      row.append(description, restoreButton, ' ', removeButton); list.append(row);
    }
  }
  function accept(ctx, data) {
    if (destroyed || context()?.key !== ctx.key) return;
    shown = ctx.key; loaded = true; entries = (data.entries || []).slice(-40);
    status.textContent = ''; render();
  }
  function refresh({force = false} = {}) {
    const ctx = context();
    if (!ctx) {entries = []; shown = ''; loaded = false; render(); return Promise.resolve([]);}
    if (inflight.has(ctx.key)) return inflight.get(ctx.key);
    if (!force && shown === ctx.key && loaded) {render(); return Promise.resolve([...entries]);}
    if (shown !== ctx.key) {entries = []; shown = ctx.key; loaded = false; render();}
    status.textContent = 'Loading selections…';
    const loading = enqueue(async () => {
      const data = await request(`${path(ctx)}?session_id=${encodeURIComponent(ctx.session)}`);
      accept(ctx, data); return data.entries;
    }).finally(() => {
      if (inflight.get(ctx.key) === loading) inflight.delete(ctx.key);
    });
    inflight.set(ctx.key, loading);
    return loading;
  }
  function selectionSnapshot(ctx) {
    if (!ctx) return null;
    const value = getSelection();
    const indices = [...new Set(value?.atom_indices ?? value?.indices ?? value ?? [])].sort((a, b) => a - b);
    const scope = value?.scope ?? getScope();
    if (!['atom', 'residue', 'chain'].includes(scope) || indices.some(index =>
      !Number.isSafeInteger(index) || index < 0 || index >= ctx.summary.atom_count)) return null;
    return {indices, scope, key: JSON.stringify([ctx.key, scope, indices])};
  }
  function capture({userInitiated = true, stable = false, label} = {}) {
    if (destroyed || muted || !userInitiated) return false;
    const ctx = context();
    if (!ctx) return false;
    const snapshot = selectionSnapshot(ctx);
    if (!snapshot) {
      report(new Error('Selection indices or scope do not match the current document.')); return false;
    }
    // q()/context refreshes can report the same selection repeatedly. They are
    // not user edits and must neither postpone persistence nor cancel restore.
    if (snapshot.key === lastSelection) {
      if (stable && pending && !pointers.size) {
        clearTimeout(timer); timer = setTimeout(() => flush().catch(report), 0);
      }
      return !!pending;
    }
    lastSelection = snapshot.key;
    const {indices, scope} = snapshot;
    userChange++;
    clearTimeout(timer); timer = null;
    // Capture an immutable user snapshot now, never read an automatic restore later.
    // Clear checkpoints the latest non-empty user snapshot, even inside the
    // debounce window. While dragging, keep coalescing until pointer release.
    if (indices.length) pending = {ctx, body: {...identity(ctx), scope, indices,
      label: String(label ?? `${scope[0].toUpperCase() + scope.slice(1)} selection`).slice(0, 160)}};
    if (pending && !pointers.size) {
      if (!indices.length) flush().catch(report);
      else timer = setTimeout(() => flush().catch(report), stable ? 0 : debounceMs);
    }
    return !!pending;
  }
  function flush() {
    clearTimeout(timer); timer = null;
    if (destroyed || pointers.size || !pending) return Promise.resolve(null);
    const snapshot = pending; pending = null;
    return enqueue(async () => {
      const data = await request(path(snapshot.ctx), 'POST', snapshot.body);
      accept(snapshot.ctx, data); return data;
    });
  }
  async function mute(callback) {
    muted++;
    try {return await callback();} finally {
      muted--;
      // Later non-selection renders must not mistake the automatic restore for
      // a new user choice once its muted callback has completed.
      if (!muted) lastSelection = selectionSnapshot(context())?.key ?? null;
    }
  }
  async function restore(historyId) {
    const ctx = context();
    const entry = entries.find(item => item.id === historyId);
    if (!ctx || shown !== ctx.key || !compatible(entry || {}, ctx)) throw new Error('This saved selection cannot be restored to the current document.');
    const expectedUserChange = userChange;
    // Preserve a pending real user choice before replacing it with a historical one.
    await flush();
    return enqueue(async () => {
      operation = true; render();
      try {
        const payload = await request(`${path(ctx)}/${encodeURIComponent(historyId)}/restore`, 'POST', identity(ctx));
        if (destroyed || context()?.key !== ctx.key || userChange !== expectedUserChange)
          throw new Error('Document or user selection changed while restoring selection.');
        const result = await mute(() => restoreSelection(payload));
        status.textContent = 'Selection restored. Structure unchanged.';
        return result;
      } finally {operation = false; render();}
    });
  }
  function remove(historyId) {
    const ctx = context();
    if (!ctx || shown !== ctx.key) return Promise.reject(new Error('Open the matching workspace node first.'));
    return enqueue(async () => {
      operation = true; render();
      try {
        const data = await request(`${path(ctx)}/${encodeURIComponent(historyId)}?session_id=${encodeURIComponent(ctx.session)}`, 'DELETE');
        accept(ctx, data); status.textContent = 'History entry removed. Structure and current selection unchanged.';
        return data;
      } finally {operation = false; render();}
    });
  }
  function pointerDown(event) {pointers.add(event.pointerId); clearTimeout(timer); timer = null;}
  function pointerUp(event) {
    pointers.delete(event.pointerId);
    if (!pointers.size && pending && !destroyed) timer = setTimeout(() => flush().catch(report), debounceMs);
  }
  function blur() {pointers.clear(); if (pending) timer = setTimeout(() => flush().catch(report), debounceMs);}
  window.addEventListener('pointerdown', pointerDown, true);
  window.addEventListener('pointerup', pointerUp, true);
  window.addEventListener('pointercancel', pointerUp, true);
  window.addEventListener('blur', blur);
  const ready = refresh().catch(report);
  return {
    element: panel, ready, capture, refresh, flush, restore, remove, mute,
    getEntries: () => entries.map(entry => ({...entry, indices: [...entry.indices]})),
    destroy() {
      destroyed = true; pending = null; clearTimeout(timer);
      window.removeEventListener('pointerdown', pointerDown, true);
      window.removeEventListener('pointerup', pointerUp, true);
      window.removeEventListener('pointercancel', pointerUp, true);
      window.removeEventListener('blur', blur);
      document.removeEventListener('pointerdown', dismiss);
      document.removeEventListener('keydown', dismiss); panel.remove();
    },
  };
}
