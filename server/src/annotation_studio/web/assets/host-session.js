// Payload budgets count UTF-16 strings (keys plus serialized values), not JS heap overhead.
function memoryLRU(maxEntries, maxBytes) {
  const entries = new Map();
  let bytes = 0;
  return {
    get(key) {
      const entry = entries.get(key);
      if (!entry) return null;
      entries.delete(key);
      entries.set(key, entry);
      // UI marking mutates summaries; never expose a retained cache object.
      return JSON.parse(entry.json);
    },
    set(key, value, minimumBytes = 0) {
      if (key.length * 2 + minimumBytes > maxBytes) return;
      const json = JSON.stringify(value);
      const size = (key.length + json.length) * 2;
      if (size > maxBytes) return;
      if (entries.has(key)) {
        bytes -= entries.get(key).size;
        entries.delete(key);
      }
      while (entries.size >= maxEntries || bytes + size > maxBytes) {
        const oldest = entries.keys().next().value;
        bytes -= entries.get(oldest).size;
        entries.delete(oldest);
      }
      entries.set(key, {json, size});
      bytes += size;
    },
    clear() { entries.clear(); bytes = 0; },
  };
}

const sessionViews = memoryLRU(8, 32 * 1024 * 1024);
const cifInspections = memoryLRU(8, 16 * 1024 * 1024);
let confirmedStore = null;

export function switchTrace(event, details) {
  if (typeof window.__studioSwitchTrace === 'function') {
    // A diagnostic observer must not change navigation or render behavior.
    try { window.__studioSwitchTrace({event, ...details}); } catch {}
  }
}

export function clearSessionReuse() {
  sessionViews.clear();
  cifInspections.clear();
  confirmedStore = null;
}

function versionKey(id, version) {
  if (!version || version.session_id !== id ||
      typeof version.store_id !== 'string' || !version.store_id ||
      typeof version.document_id !== 'string' || !version.document_id ||
      !Number.isSafeInteger(version.revision) || version.revision < 0) return null;
  return JSON.stringify([id, version.store_id, version.document_id, version.revision]);
}

function confirmStore(version) {
  if (confirmedStore !== null && confirmedStore !== version.store_id) clearSessionReuse();
  confirmedStore = version.store_id;
}

export async function getSessionView(id, targetVersion, fetchSnapshot, current = () => true) {
  if (!current()) return null;
  const targetKey = versionKey(id, targetVersion);
  switchTrace('load_session', {session_id: id, version: targetVersion ?? null});
  // Only an inspect-confirmed identity may authorize a cache hit. Direct opens fetch.
  if (targetKey) {
    confirmStore(targetVersion);
    const cached = sessionViews.get(targetKey);
    if (cached) {
      switchTrace('cache_hit', {cache: 'snapshot', session_id: id, version: cached.version});
      return cached;
    }
  }
  switchTrace('cache_miss', {cache: 'snapshot', session_id: id, version: targetVersion ?? null});
  switchTrace('snapshot_fetch_start', {session_id: id, version: targetVersion ?? null});
  let view;
  try {
    view = await fetchSnapshot();
    switchTrace('snapshot_fetch_end', {session_id: id, version: view?.version ?? null, ok: true});
  } catch (error) {
    switchTrace('snapshot_fetch_end', {session_id: id, ok: false});
    throw error;
  }
  if (!current()) return null;
  const key = versionKey(id, view?.version);
  if (!key || view.session_id !== id || typeof view.cif !== 'string' ||
      view.structure?.revision !== view.version.revision) throw new Error('Invalid session view snapshot');
  confirmStore(view.version);
  sessionViews.set(key, view, view.cif.length * 2);
  return view;
}

export function inspectCifCached(cif, inspect, parse, context) {
  const cached = cifInspections.get(cif);
  if (cached) {
    switchTrace('cache_hit', {cache: 'cif', ...context});
    return cached;
  }
  switchTrace('cache_miss', {cache: 'cif', ...context});
  let inspection, unpositioned;
  switchTrace('cif_inspect_start', context);
  try {
    inspection = inspect(cif);
    switchTrace('cif_inspect_end', {...context, ok: true});
  } catch (error) {
    switchTrace('cif_inspect_end', {...context, ok: false});
    throw error;
  }
  switchTrace('cif_parse_start', context);
  try {
    unpositioned = parse(cif).length;
    switchTrace('cif_parse_end', {...context, ok: true});
  } catch (error) {
    switchTrace('cif_parse_end', {...context, ok: false});
    throw error;
  }
  const result = {inspection, unpositioned};
  cifInspections.set(cif, result);
  return result;
}

export function connectHost({getDocument, loadSession}) {
  const configured = new URLSearchParams(location.search).get('parent_origin');
  let parentOrigin;
  try { parentOrigin = configured && new URL(configured).origin; } catch { parentOrigin = null; }
  let epoch = 0;
  let pending = 0;
  let navigating = false;
  let latestNavigation = 0;
  let latestIntent = 0;

  function notify(type, task) {
    const document = getDocument();
    if (parentOrigin === location.origin && window.parent !== window) {
      window.parent.postMessage({source: 'atomworks-annotation-studio', type,
        ...document, epoch, busy: pending > 0, navigation: navigating,
        ...(task ? {task} : {})}, parentOrigin);
    }
  }

  function invalidate() {
    clearSessionReuse();
    epoch += 1;
    pending += 1;
    notify('changing');
    return () => {
      pending -= 1;
      if (pending === 0) notify('changed');
    };
  }

  window.addEventListener('message', async (event) => {
    const data = event.data;
    if (parentOrigin !== location.origin || event.origin !== parentOrigin ||
        event.source !== window.parent || data?.source !== 'atomworks-studio-host' ||
        !['load-session', 'navigation-intent'].includes(data.type) || typeof data.session_id !== 'string' ||
        !/^[\w-]{1,128}$/.test(data.session_id)) return;
    const expected = data.document;
    const current = getDocument();
    if (!expected || pending || expected.epoch !== epoch) return;
    if (data.type === 'navigation-intent') {
      if (!Number.isSafeInteger(data.intent) || data.intent <= latestIntent) return;
      latestIntent = data.intent;
      latestNavigation += 1;
      navigating = true;
      notify('navigation');
      return;
    }
    if (data.result && data.intent !== undefined &&
        (!Number.isSafeInteger(data.intent) || data.intent !== latestIntent)) return;
    if (!data.result && (expected.session_id !== current.session_id ||
                        expected.revision !== current.revision)) return;
    const navigation = ++latestNavigation;
    navigating = true;
    notify('navigation');
    try {
      await loadSession(data.session_id, () => !pending && expected.epoch === epoch &&
        navigation === latestNavigation, data.target_version);
    } finally {
      if (navigation === latestNavigation) {
        navigating = false;
        notify('navigation');
      }
    }
  });
  return {notify, invalidate};
}
