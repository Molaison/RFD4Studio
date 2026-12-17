// Exact, provider-visible condition membership from the accepted document summary.
// No fetching here: loading, edits, undo and navigation share the summary boundary.
let currentSnapshot = null;
let currentSummary = null;
const subscribers = new Set();
// A literal newline switches Molstar's label renderer to Markdown; keep this HTML row.
const escapeHtml = (value) => String(value ?? '').replace(/[\r\n]+/g, ' ').replace(/[&<>"']/g, (char) => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
}[char]));

function describeValue(condition, item) {
  const label = String(item.label ?? '');
  if (Array.isArray(item.value)) return `${label} (${item.value.join(', ')})`;
  if (condition.unit === 'pairs' && item.value !== undefined) return `${label}: ${item.value}`;
  if (label === 'Active') return '';
  return label || (item.value === undefined ? '' : String(item.value));
}

export function setConditionHoverSnapshot(payload) {
  const summary = payload?.structure;
  if (!summary || typeof payload.session_id !== 'string' ||
      !Number.isSafeInteger(summary.revision) || !Number.isSafeInteger(summary.atom_count)) {
    currentSummary = null;
    currentSnapshot = null;
  } else if (currentSummary !== summary || currentSnapshot?.sessionId !== payload.session_id) {
    const byAtom = new Map();
    // `annotations` intentionally lacks membership. Never infer it from residue flags.
    const complete = Array.isArray(summary.condition_details) &&
      summary.condition_details.every((condition) => Array.isArray(condition.values) &&
        condition.values.every((item) => Array.isArray(item.atom_indices)));
    if (complete) {
      for (const condition of summary.condition_details) {
        for (const item of condition.values) {
          const value = describeValue(condition, item);
          const row = {name: condition.name, rawValue: item.value,
            label: condition.name?.startsWith('sequence_probability_')
              ? `Sequence probability ${condition.name.slice('sequence_probability_'.length).toUpperCase()} (input)`
              : String(condition.label ?? condition.name), value, level: condition.level};
          for (const index of new Set(item.atom_indices)) {
            if (!Number.isSafeInteger(index) || index < 0 || index >= summary.atom_count) continue;
            let rows = byAtom.get(index);
            if (!rows) byAtom.set(index, rows = []);
            rows.push(row);
          }
        }
      }
      const probabilityRows = new Map();
      for (const [index, rows] of byAtom) {
        const probabilities = rows.filter(row => row.name?.startsWith('sequence_probability_'));
        if (probabilities.length < 3) continue;
        const signature = probabilities.map(row => [row.name, row.rawValue]).sort((a,b)=>a[0].localeCompare(b[0]));
        const key = JSON.stringify(signature);
        let compact = probabilityRows.get(key);
        if (!compact) {
          const specified = signature.filter(([, value]) => value !== 0)
            .map(([name, value]) => `${name.slice('sequence_probability_'.length).toUpperCase()}=${value}`);
          const zeroCount = signature.filter(([, value]) => value === 0).length;
          compact = {label: 'Sequence identity probabilities', level: 'residue',
            value: [...specified, zeroCount ? `${zeroCount} identities explicitly 0` : '',
              'input constraint, not confidence'].filter(Boolean).join('; ')};
          probabilityRows.set(key, compact);
        }
        byAtom.set(index, [...rows.filter(row => !row.name?.startsWith('sequence_probability_')), compact]);
      }
    }
    currentSummary = summary;
    currentSnapshot = {
      sessionId: payload.session_id, revision: summary.revision,
      name: summary.name, atomCount: summary.atom_count, complete, byAtom,
    };
  }
  // Also notify for a repeated summary: a renderer replacement must rebind it.
  for (const subscriber of subscribers) subscriber(currentSnapshot);
}

function labelFor(snapshot, target, selected) {
  if (!snapshot || !target?.atomIndices.length ||
      target.atomIndices.some((index) => index < 0 || index >= snapshot.atomCount)) return '';
  const indices = new Set(target.atomIndices);
  let selectedCount = 0;
  const matches = new Map();
  for (const index of indices) {
    if (selected.has(index)) selectedCount++;
    for (const row of snapshot.byAtom.get(index) ?? []) {
      matches.set(row, (matches.get(row) ?? 0) + 1);
    }
  }
  const size = indices.size;
  const scope = size === 1 ? 'Atom' : target.wholeResidue
    ? `Residue · ${size} atoms` : `${size} atoms · ${target.residueCount} residues`;
  const selectionLabel = size === 1 ? (selectedCount ? 'RFD4 selected' : 'Not in RFD4 selection')
    : `RFD4 selection: ${selectedCount}/${size} atoms`;
  const lines = [
    `${escapeHtml(snapshot.name)} · revision ${snapshot.revision}`,
    `${scope} · ${selectionLabel}`,
    '<b>Applied conditions</b>',
  ];
  if (!snapshot.complete) {
    lines.push('Condition details unavailable for this revision.');
  } else if (!matches.size) {
    lines.push(size === 1 ? 'No active visible conditions on this atom.'
      : 'No active visible conditions on these atoms.');
  } else {
    for (const [row, count] of matches) {
      const coverage = size > 1 ? ` · ${count}/${size} atoms${count < size ? ' (partial)' : ''}` : '';
      lines.push(`${escapeHtml(row.label)}${row.value ? `: ${escapeHtml(row.value)}` : ''}${row.level ? ` · ${escapeHtml(row.level)} level` : ''}${coverage}`);
    }
  }
  return lines.join('<br/>');
}

export function createConditionHover(adapter, targetFromLoci) {
  const manager = adapter.viewer.plugin.managers.lociLabels;
  let snapshot = null;
  let disposed = false;
  let selectionReference = null;
  let selected = new Set();
  const provider = {
    priority: 90,
    label: (loci) => {
      if (!snapshot) return '';
      if (selectionReference !== adapter.selectedAtomIndices) {
        selectionReference = adapter.selectedAtomIndices;
        selected = new Set(selectionReference);
      }
      return labelFor(snapshot, targetFromLoci(loci), selected);
    },
  };
  function refresh() {
    if (disposed) return;
    // The label manager caches text even when the pointer stays over the same loci.
    // Its provider API invalidates that cache without changing highlights or selection.
    manager.removeProvider(provider);
    manager.addProvider(provider);
  }
  const accept = (next) => { snapshot = next; refresh(); };
  subscribers.add(accept);
  manager.addProvider(provider);
  return {
    suspend() { snapshot = null; refresh(); },
    refresh,
    dispose() {
      disposed = true;
      subscribers.delete(accept);
      manager.removeProvider(provider);
      snapshot = null;
    },
  };
}
