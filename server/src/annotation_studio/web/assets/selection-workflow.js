/**
 * Two independent selections. Wire refresh() into the candidate selection's
 * onChange and after viewer/document initialization. No history is kept here.
 * Required: getViewer, getSummary, getSelection, replaceSelection.
 * Optional: setScope, onSelectionChange, onModeChange, onError.
 * getViewer returns the mt facade (its .adapter owns Mol* selection state).
 */
export function installSelectionWorkflow(options) {
  let mode = 'explore', disposed = false, adapter = null, subscription = null;
  let controls = null;
  const getAdapter = () => options.getViewer()?.adapter ?? null;
  const selection = () => new Set(options.getSelection() ?? []);
  const reportError = error => {
    if (options.onError) options.onError(error);
    else console.error('Selection workflow:', error);
  };
  const listen = (type, handler) => document.addEventListener(type, handler, true);
  const chainAtoms = label => [...new Set(
    [...label.closest('.sequence-chain').querySelectorAll('.sequence-token[data-atoms]')]
      .flatMap(token => token.dataset.atoms.split(',').filter(value => value.trim() !== '').map(Number))
      .filter(index => Number.isInteger(index) && index >= 0)
  )];
  function setMode(next) {
    if (next !== 'explore' && next !== 'condition') throw new Error(`Unknown selection mode: ${next}`);
    const changed = mode !== next;
    mode = next;
    getAdapter()?.setSelectionMode?.(mode);
    // Reapply W only in Condition mode; changing mode never changes W members.
    if (mode === 'condition') getAdapter()?.setSelection?.([...selection()]);
    refresh();
    if (changed) options.onModeChange?.(mode);
  }
  function replace(indices, source) {
    options.replaceSelection(indices);
    options.onSelectionChange?.({source, atomIndices: [...indices]});
    refresh();
  }
  function viewerIndices() {
    const viewer = options.getViewer(), summary = options.getSummary();
    if (!summary || viewer?.structures?.length > 1) return [];
    return [...new Set(getAdapter()?.getViewerSelectionAtomIndices?.() ?? [])]
      .filter(index => Number.isInteger(index) && index >= 0 &&
        (!Number.isInteger(summary.atom_count) || index < summary.atom_count));
  }
  function useViewerSelection() {
    const indices = viewerIndices();
    if (!indices.length) return false;
    setMode('condition');
    replace(indices, 'viewer-transfer');
    return true;
  }
  function mount() {
    const toolbar = document.querySelector('#viewer-toolbar .picking-toolbar') ??
      document.querySelector('#viewer-toolbar.picking-toolbar');
    if (!toolbar || controls?.root.parentElement === toolbar) return;
    controls?.root.remove();
    const root = document.createElement('div');
    root.className = 'selection-workflow';
    root.setAttribute('role', 'group');
    root.setAttribute('aria-label', 'Viewer and RFD4 candidate selection modes');
    const explore = document.createElement('button'), condition = document.createElement('button');
    const transfer = document.createElement('button'), status = document.createElement('span');
    for (const button of [explore, condition, transfer]) button.type = 'button';
    explore.textContent = 'Mol* explore';
    explore.title = 'View and select in Mol*. Does not change the RFD4 candidate selection.';
    condition.textContent = 'RFD4 select';
    condition.title = 'Pick atoms for the independent RFD4 candidate selection.';
    transfer.textContent = 'Use viewer selection';
    transfer.title = 'Replace the RFD4 candidate selection with the actual Mol* selection, then enter Condition select.';
    transfer.className = 'selection-workflow-transfer';
    status.className = 'selection-workflow-status';
    explore.addEventListener('click', () => setMode('explore'));
    condition.addEventListener('click', () => setMode('condition'));
    transfer.addEventListener('click', () => {
      try { useViewerSelection(); } catch (error) { reportError(error); }
    });
    root.append(explore, condition, transfer, status);
    toolbar.prepend(root);
    controls = {root, explore, condition, transfer, status};
  }
  function refresh() {
    if (disposed) return;
    mount();
    const next = getAdapter();
    if (next !== adapter) {
      subscription?.unsubscribe();
      subscription = null;
      adapter = next;
      adapter?.setSelectionMode?.(mode);
      if (mode === 'condition') adapter?.setSelection?.([...selection()]);
      subscription = adapter?.viewer?.plugin?.managers?.structure?.selection?.events?.changed?.subscribe(refresh) ?? null;
    }
    const atoms = selection();
    if (controls) {
      controls.root.dataset.mode = mode;
      controls.explore.setAttribute('aria-pressed', String(mode === 'explore'));
      controls.condition.setAttribute('aria-pressed', String(mode === 'condition'));
      const viewerCount = viewerIndices().length;
      controls.transfer.disabled = viewerCount === 0;
      controls.transfer.title = viewerCount === 0
        ? 'Select atoms in Mol* explore first. This replaces the independent RFD4 selection only when used.'
        : `Replace the RFD4 candidate selection with ${viewerCount} Mol* atoms, then enter RFD4 select.`;
      controls.status.textContent = `Mol* selection: ${viewerCount} atoms`;
    }
    const sequence = document.getElementById('sequence-view');
    if (sequence) sequence.dataset.selectionMode = mode;
    for (const label of sequence?.querySelectorAll('.sequence-chain-label') ?? []) {
      const members = chainAtoms(label), count = members.filter(index => atoms.has(index)).length;
      label.setAttribute('role', 'button');
      label.tabIndex = members.length ? 0 : -1;
      label.setAttribute('aria-disabled', String(!members.length));
      label.setAttribute('aria-pressed', count === 0 ? 'false' : count === members.length ? 'true' : 'mixed');
      label.setAttribute('aria-label', `Chain ${label.textContent.trim()}: toggle all ${members.length} atoms in RFD4 candidate selection`);
      label.title = 'Click to select the whole chain; click again to remove it. Other chains stay selected.';
    }
  }
  function sequenceTarget(event) {
    const target = event.target instanceof Element ? event.target : null;
    if (!target?.closest('#sequence-view')) return null;
    return target.closest('.sequence-chain-label, .sequence-token[data-atoms]');
  }
  function toggleChain(label) {
    const members = chainAtoms(label);
    if (!members.length) return;
    setMode('condition');
    const atoms = selection(), remove = members.every(index => atoms.has(index));
    for (const index of members) remove ? atoms.delete(index) : atoms.add(index);
    replace([...atoms], 'sequence-chain');
  }
  function pointerdown(event) {
    if (event.button !== 0 || event.isPrimary === false) return;
    if (sequenceTarget(event)) setMode('condition');
  }
  function click(event) {
    const target = sequenceTarget(event);
    if (!target || event.button !== 0) return;
    if (target.classList.contains('sequence-chain-label')) {
      event.preventDefault();
      toggleChain(target);
    } else setMode('condition');
  }
  function keydown(event) {
    if (event.key !== 'Enter' && event.key !== ' ') return;
    const target = sequenceTarget(event);
    if (!target) return;
    if (target.classList.contains('sequence-chain-label')) {
      event.preventDefault();
      if (!event.repeat) toggleChain(target);
    } else setMode('condition');
  }
  function change(event) {
    if (event.target?.id === 'pick-scope') {
      setMode('condition');
      // The host already handles this select's own change. Expose setScope via
      // the returned API for other controls without invoking it twice here.
    }
  }
  listen('pointerdown', pointerdown);
  listen('click', click);
  listen('keydown', keydown);
  listen('change', change);
  refresh();
  return {
    refresh, setMode, useViewerSelection,
    get mode() { return mode; },
    isConditionSelectionMode: () => mode === 'condition',
    setScope(scope) { setMode('condition'); options.setScope?.(scope); refresh(); },
    destroy() {
      disposed = true;
      subscription?.unsubscribe();
      controls?.root.remove();
      for (const [type, handler] of [['pointerdown', pointerdown], ['click', click], ['keydown', keydown], ['change', change]]) {
        document.removeEventListener(type, handler, true);
      }
    }
  };
}
