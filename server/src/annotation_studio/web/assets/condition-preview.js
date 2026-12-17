// Candidate selection, resolved targets and committed conditions are separate states.
let options, panel, content, supplement, apply, cancel, pending = null, generation = 0;
const stamp = () => JSON.stringify([options.getDocument(), [...options.getSelection()].sort((a,b)=>a-b)]);

export function requiresConditionPreview(endpoint, payload) {
  if (endpoint === '/conditions') return payload.enabled !== false;
  if (endpoint === '/conditions/batch') return !!payload.edits?.length;
  if (endpoint === '/groups') return ['new','add'].includes(payload.action);
  if (endpoint === '/centroids') return payload.value != null;
  return endpoint === '/internal-coords' && payload.enabled !== false;
}

function text(tag, value, parent = content) {
  const element = document.createElement(tag);
  element.textContent = value; parent.append(element);
  return element;
}

function finish({clear = true} = {}) {
  ++generation;
  const previous = pending; pending = null;
  previous?.resolve(null);
  if (panel) panel.hidden = true;
  if (clear) options.clearPreview().catch(error => options.feedback(String(error), true));
}

export function refreshConditionPreview() {
  if (pending && (pending.stamp !== stamp() || !options.isReady())) finish();
}

export function installConditionPreview(config) {
  options = config;
  panel = document.createElement('section');
  panel.id = 'condition-target-preview'; panel.className = 'condition-target-preview'; panel.hidden = true;
  panel.setAttribute('aria-label', 'Review actual condition targets');
  panel.setAttribute('aria-live', 'polite');
  content = document.createElement('div'); panel.append(content);
  const actions = document.createElement('div'); actions.className = 'button-row'; panel.append(actions);
  supplement = document.createElement('div'); supplement.className = 'target-supplement'; panel.append(supplement);
  apply = document.createElement('button'); apply.id = 'confirm-condition-targets'; apply.type = 'button';
  cancel = document.createElement('button'); cancel.id = 'cancel-condition-targets'; cancel.type = 'button';
  cancel.className = 'secondary'; cancel.textContent = 'Cancel';
  actions.append(apply, cancel);
  const form = document.querySelector('.workflow-condition-form');
  (form || document.querySelector('.editor-document')).after(panel);
  cancel.onclick = () => finish();
  apply.onclick = async () => {
    const current = pending;
    if (!current?.preview?.can_apply || current.stamp !== stamp() || !options.isReady()) {
      finish(); return;
    }
    // Detach this review before the existing mutation bridge changes the revision.
    pending = null; ++generation; panel.hidden = true; apply.disabled = true;
    try {
      await options.clearPreview();
      if (current.stamp !== stamp() || !options.isReady()) {
        current.resolve(null); return;
      }
      current.resolve(await current.commit(current.preview.payload));
    } catch(error) {
      options.feedback(String(error), true); current.resolve(null);
    }
  };
  for (const event of ['input','change']) form?.addEventListener(event, () => {
    if (pending) finish();
  });
  // The reviewed colors are part of the confirmation contract. Leaving the
  // condition review for another display/inspection owner closes that review.
  document.addEventListener('click', event => {
    if (pending && event.target instanceof Element && event.target.closest(
      '#editor-tab-main, #editor-tab-view, .annotation-row, .selection-workflow button:not([aria-pressed="true"])'
    )) {
      finish();
      options.feedback('Target review closed. Preview again before applying.');
    }
  }, true);
  document.getElementById('annotation-detail')?.addEventListener('change', () => {
    if (pending) finish();
  }, true);
  const editor = document.getElementById('atomworks-studio-popover');
  if (editor) new MutationObserver(() => {
    if (pending && editor.querySelector('.editor-tabs [aria-selected="true"]')?.id !== 'editor-tab-annotations')
      finish();
  }).observe(editor, {subtree: true, attributes: true, attributeFilter: ['aria-selected']});
  new MutationObserver(refreshConditionPreview).observe(document.getElementById('workspace'), {
    attributes: true, attributeFilter: ['inert'],
  });
}

export function requestConditionPreview(endpoint, payload, commit) {
  finish();
  // Presets can originate in Structure. Their required review must be visible
  // in the same Conditions panel as every other pending condition transaction.
  document.getElementById('editor-tab-annotations')?.click();
  const documentState = options.getDocument();
  let resolve;
  const completion = new Promise(done => { resolve = done; });
  const current = {stamp: stamp(), resolve, commit, preview: null};
  pending = current;
  payload = {...payload, expected_revision: documentState.revision};
  function load(targetMode = 'current-chemistry', choices = {}) {
  const serial = ++generation;
  current.preview = null;
  panel.hidden = false; content.replaceChildren(); supplement.replaceChildren(); apply.disabled = true;
  apply.textContent = 'Resolve targets…';
  text('strong', 'Review condition targets');
  text('p', 'Resolving the actual atoms and complete fragments for this condition…');
  const valid = () => pending === current && serial === generation && current.stamp === stamp() && options.isReady();
  options.requestPreview(endpoint, payload, documentState.revision, targetMode, choices).then(async preview => {
    if (!valid()) return;
    current.preview = preview;
    content.replaceChildren();
    supplement.replaceChildren();
    panel.dataset.state = preview.can_apply ? 'ready' : preview.records.some(record => record.needs_choice) ? 'choose' : 'empty';
    text('strong', preview.can_apply ? `Apply to ${preview.targets.length} target atoms`
      : preview.records.some(record => record.needs_choice) ? 'Choose the actual target sites' : 'No applicable change');
    const probabilityRecords = preview.records.filter(record => record.condition.startsWith('sequence_probability_'));
    for (const record of preview.records) {
      if (record.condition.startsWith('sequence_probability_') && probabilityRecords.length > 1) continue;
      text('p', `${record.label} · ${record.level} level · ${record.atom_indices.length} atoms${record.enabled ? '' : ' · remove'}${record.value != null ? ` · value ${JSON.stringify(record.value)}` : ''}`);
    }
    if (probabilityRecords.length > 1) text('p', `${probabilityRecords.length} sequence identity probability channels · residue level · ${probabilityRecords.every(record => !record.enabled) ? 'remove' : 'edit'}`);
    if (preview.records.some(record => record.needs_choice)) {
      const instruction = text('p', 'Choose one or more sites, then update highlights to review the targets.');
      instruction.className = 'target-instruction';
    }
    const legend = text('p', 'Magenta: actual targets · Cyan: available sites · Amber: excluded · Gray: unknown · Violet: related changes', supplement);
    legend.className = 'target-legend';
    const chemical = preview.records.some(record =>
      ['hbond','pistack','pication','saltbridge','hydrophobic','metal_coord'].includes(record.condition));
    let modeControl = null;
    if (chemical) {
      const label = text('label', 'Target interpretation ');
      modeControl = document.createElement('select'); modeControl.id = 'condition-target-mode';
      modeControl.add(new Option('Current structure chemistry', 'current-chemistry'));
      modeControl.add(new Option('Custom model atom hints', 'custom-hint'));
      modeControl.value = targetMode; label.append(modeControl);
      if (targetMode === 'custom-hint')
        text('p', 'Custom atom hints are not verified against current chemistry. They do not create missing atoms or choose a future residue identity.');
    }
    const choiceInputs = [];
    for (const record of preview.records) {
      if (!record.choices?.length || targetMode === 'custom-hint') continue;
      const group = text('fieldset', '');
      text('legend', `${record.label}: choose atoms or complete fragments`, group);
      for (const choice of record.choices) {
        const label = text('label', '', group); label.className = 'condition-target-choice';
        const input = document.createElement('input'); input.type = 'checkbox';
        input.dataset.choiceKey = record.key; input.value = choice.id;
        input.checked = choices[record.key]?.includes(choice.id) ??
          (!record.needs_choice && record.choices.length === 1);
        label.append(input, document.createTextNode(`${choice.label} · ${choice.atom_indices.length} atoms`));
        choiceInputs.push(input);
      }
      if (record.choices.length > 1) {
        const all = text('button', 'Select all listed sites', group); all.type = 'button';
        all.className = 'secondary compact';
        all.onclick = () => {
          for (const input of choiceInputs.filter(input => input.dataset.choiceKey === record.key)) input.checked = true;
          dirty();
        };
      }
    }
    let update = null;
    function dirty() {
      ++generation;
      current.preview = null; apply.disabled = true;
      apply.textContent = 'Update highlights first';
      panel.dataset.state = 'changed';
      if (update) update.disabled = false;
      options.clearPreview().catch(error => options.feedback(String(error), true));
    }
    if (modeControl || choiceInputs.length) {
      update = text('button', 'Update target highlights'); update.type = 'button';
      update.id = 'update-condition-targets'; update.className = 'secondary compact'; update.disabled = true;
      modeControl?.addEventListener('change', dirty);
      for (const input of choiceInputs) input.addEventListener('change', dirty);
      update.onclick = () => {
        const selected = {};
        for (const input of choiceInputs) {
          selected[input.dataset.choiceKey] ??= [];
          if (input.checked) selected[input.dataset.choiceKey].push(input.value);
        }
        const nextMode = modeControl?.value ?? targetMode;
        load(nextMode, nextMode === targetMode ? selected : {});
      };
    }
    if (preview.expanded_indices.length)
      text('p', `${preview.expanded_indices.length} atoms added to complete the condition’s required scope or fragment.`);
    const notes = [...new Set([...preview.notes, ...preview.records.flatMap(record => record.notes || [])])];
    if (notes.length) {
      const interpretation = text('details', '', supplement);
      text('summary', 'Interpretation & limits', interpretation);
      for (const note of notes) text('p', note, interpretation);
    }
    const names = new Map(preview.atoms.map(atom => [atom.index, atom.label]));
    const details = text('details', '', supplement);
    text('summary', `Exact targets (${preview.targets.length})`, details);
    const list = text('ol', '', details); list.className = 'condition-target-list';
    for (const index of preview.targets) text('li', names.get(index) || `Atom ${index}`, list);
    if (preview.excluded_indices.length) {
      const excluded = text('details', '', supplement);
      text('summary', `Excluded candidates (${preview.excluded_indices.length})`, excluded);
      const list = text('ul', '', excluded);
      const reasons = new Map(preview.records.flatMap(record => record.excluded || []).map(item => [item.atom_index, item.reason]));
      for (const index of preview.excluded_indices)
        text('li', `${names.get(index)}${reasons.has(index) ? ': '+reasons.get(index) : ''}`, list);
    }
    if (preview.unknown_indices?.length) {
      const unknown = text('details', '', supplement);
      text('summary', `Unverified current chemistry (${preview.unknown_indices.length})`, unknown);
      const list = text('ul', '', unknown);
      const reasons = new Map(preview.records.flatMap(record => record.unknown || []).map(item => [item.atom_index, item.reason]));
      for (const index of preview.unknown_indices) text('li', `${names.get(index)}: ${reasons.get(index) || 'Chemical context is incomplete.'}`, list);
    }
    const extra = preview.changes.filter(change =>
      !preview.records.some(record => record.condition === change.condition) ||
      change.affected_indices?.some(index => !preview.targets.includes(index)));
    if (extra.length) {
      const effects = text('details', '', supplement);
      text('summary', `${extra.length} related condition fields also change`, effects);
      const list = text('ul', '', effects);
      for (const change of extra) {
        const row = text('li', `${change.label}: ${change.before_count} → ${change.after_count} ${change.unit}`, list);
        if (change.affected_indices?.length) {
          const members = text('details', '', row);
          text('summary', `${change.affected_indices.length} affected atoms`, members);
          const atoms = text('ul', '', members);
          for (const index of change.affected_indices) text('li', names.get(index) || `Atom ${index}`, atoms);
        }
      }
    }
    await options.showPreview([
      {label: 'RFD4 actual condition targets', atomIndices: preview.targets, color: 0xe749bb},
      {label: 'Available verified sites', atomIndices: preview.available_indices || [], color: 0x26d9df},
      {label: 'Excluded candidates', atomIndices: preview.excluded_indices, color: 0xe5a126},
      {label: 'Unknown current chemistry', atomIndices: preview.unknown_indices || [], color: 0x9099a5},
      {label: 'Related condition changes', atomIndices: (preview.affected_indices || []).filter(index => !preview.targets.includes(index)), color: 0x8b62e5},
    ], valid);
    if (!valid()) return;
    apply.textContent = preview.can_apply ? targetMode === 'custom-hint' ? 'Apply custom atom hints' : 'Apply these targets'
      : preview.records.some(record => record.needs_choice) ? 'Choose sites first' : 'Nothing to apply';
    apply.disabled = !preview.can_apply;
    panel.scrollIntoView({block:'nearest'});
  }).catch(error => {
    if (!valid()) return;
    content.replaceChildren(); text('strong', 'Could not resolve condition targets');
    supplement.replaceChildren(); panel.dataset.state = 'error';
    text('p', String(error)); apply.textContent = 'Nothing applied'; apply.disabled = true;
  });
  }
  load();
  return completion;
}
