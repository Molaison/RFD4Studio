// Maintained workflow layer around the vendor bundle. No history or model jobs live here.
export const editorTabs = [
  {id: 'main', label: 'Structure'},
  {id: 'annotations', label: 'Conditions'},
  {id: 'view', label: 'View'},
];

let context = {node: null, workspace: null};
let selectionExpression = null;
let workflow;
let documentKey;
let conditionDefinitions = null;
let explanationSource = null;
let explanationDefinitions = null;
let explanationSnapshot = null;
export const getEditorWorkspaceContext = () => context;
const byId = (id) => document.getElementById(id);
const escape = (value) => String(value ?? '').replace(/[&<>"']/g, (c) => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const range = (a, b) => a === b ? String(a) : `${a}–${b}`;

export function isWorkspaceReadOnly() {
  return ['output', 'snapshot', 'input_snapshot'].includes(context.node?.kind);
}

function text(id, value) {
  const element = byId(id);
  if (element && element.textContent !== value) element.textContent = value;
}

export function selectionContext(summary, indices) {
  const selected = new Set(indices);
  const residues = [], chains = [];
  for (const chain of summary?.sequence ?? []) {
    let count = 0;
    for (const item of chain.items) {
      if (item.kind === 'residue' && item.atom_indices.some((i) => selected.has(i))) {
        residues.push(`${chain.chain_id}/${item.residue_name}${item.residue_id}`);
        count++;
      }
    }
    if (count) chains.push(chain.chain_id);
  }
  const members = residues.length <= 3 ? residues.join(', ') : `chains ${chains.join(', ')}`;
  return `${selected.size} selected atom${selected.size === 1 ? '' : 's'} · ${residues.length} residue${residues.length === 1 ? '' : 's'}${members ? ` · ${members}` : ''}`;
}

export function structureSummary(summary, design) {
  const chains = design.chains.filter((c) => c.role !== 'ligand');
  const sum = (key) => chains.reduce((total, c) => total + c[key], 0);
  const coordinate = summary.annotations.find((a) => a.name === 'coordinate');
  const rows = design.chains.map((chain) => {
    const presets = [
      ['fixed', 'Hold coordinates + sequence'],
      ['backbone', 'Hold coordinates'],
      ['folded', 'Hold sequence only'],
      ['designed', 'Allow redesign'],
    ];
    // Residue-level coverage cannot tell whether every atom is fixed. This is an
    // action selector, not a report of the chain's current atom-level conditions.
    const options = ['<option value="" selected>Set chain preset…</option>', ...presets.map(([value, label]) => `<option value="${value}">${label}</option>`)];
    const role = chain.residues ? `<select class="chain-role" data-chain="${escape(chain.id)}" aria-label="Coordinate and sequence preset for chain ${escape(chain.id)}" title="Preview this chain preset. Releasing sequence also clears probability constraints. Fixed sidechain coordinates may still require their sequence identity during generation.">${options.join('')}</select>` : '';
    return `<li><span class="chain-tag">${escape(chain.id)}</span>${role}<span>${chain.residues} polymer residues${chain.unindexed ? ` · ${chain.unindexed} unindexed` : ''}${chain.ligands.length ? ` · ${escape(chain.ligands.join(', '))}` : ''}</span></li>`;
  }).join('');
  return `<details class="context-details"><summary>Chains & coverage</summary>
      <dl class="summary-grid">
        <dt>Atoms</dt><dd>${summary.atom_count.toLocaleString()}</dd>
        <dt>Source polymer</dt><dd>${sum('residues')} residues</dd>
        <dt>Coordinate coverage</dt><dd title="A residue is counted if at least one of its atoms has a saved coordinate target. This does not mean every atom is fixed.">${sum('fixed')} source polymer residues (≥1 target atom)${coordinate ? ` · ${coordinate.count} ${escape(coordinate.unit)} with saved targets` : ''}</dd>
        <dt>Sequence coverage</dt><dd>${sum('sequenceKept')} source polymer residues</dd>
        <dt>Unindexed source</dt><dd title="These source polymer residues are excluded from indexed + segment length.">${sum('unindexed')} polymer residues · excluded from length</dd>
        <dt>Indexed + segment length</dt><dd title="Indexed source polymer residues plus expandable segment minimum and maximum lengths. Excludes unindexed residues and ligands; this is not a model token count.">${range(design.totalMin, design.totalMax)} residues</dd>
        ${design.contig ? `<dt>Contig</dt><dd><code>${escape(design.contig)}</code></dd>` : ''}
      </dl>
      <fieldset data-document-edit><ul class="design-chains">${rows}</ul></fieldset>
    </details>`;
}

export function rememberSelectionExpression(expression, syntax, indices) {
  selectionExpression = {expression, syntax, session_id: workflow?.getSessionId(), atom_indices: [...indices].sort((a, b) => a - b)};
}

export function editorFeedback(message, {error = false, operation = ''} = {}) {
  const value = `${operation ? `${operation}: ` : ''}${message}`;
  if (value) {
    const block = document.querySelector('.editor-document');
    if (block) block.hidden = false;
  }
  let shown = false;
  for (const id of ['editor-operation-feedback', 'condition-operation-feedback', 'structure-operation-feedback']) {
    const element = byId(id);
    if (!element) continue;
    text(id, shown ? '' : value);
    element.classList.toggle('error-text', !shown && error);
    shown = true;
  }
}

export function guardWorkspaceMutation() {
  if (!isWorkspaceReadOnly()) return true;
  editorFeedback('This structure is preserved. Choose Use as design input to edit a child and generate.', {error: true});
  refreshEditorContext();
  return false;
}

export function refreshEditorContext() {
  if (!workflow) return;
  const summary = workflow.getSummary();
  const node = context.node;
  const workspace = context.workspace;
  const key = `${workflow.getSessionId() ?? ''}:${node?.id ?? ''}`;
  if (documentKey !== key) {
    documentKey = key;
    editorFeedback('');
  }
  const identity = [workspace?.name || workspace?.label, node?.label || node?.name || summary?.name, node?.kind, summary ? `revision ${summary.revision}` : null].filter(Boolean).join(' · ');
  text('workspace-context-identity', [node?.label || node?.name || summary?.name, summary ? `revision ${summary.revision}` : null].filter(Boolean).join(' · ') || 'No structure open');
  byId('workspace-context-identity')?.setAttribute('title', [identity, node?.id ? `node ${node.id}` : '', workspace?.id ? `workspace ${workspace.id}` : ''].filter(Boolean).join(' · '));
  const scope = selectionContext(summary, workflow.getSelection());
  const selectionCount = byId('selection-count');
  if (selectionCount) {
    text('selection-count', 'RFD4 · ' + scope.split(' · ').slice(0, 2).join(' · '));
    selectionCount.title = scope;
  }
  // Keep compatibility with existing markup without repeating the toolbar.
  text('workspace-selection-context', selectionCount ? '' : scope);
  if (byId('workspace-selection-context')) byId('workspace-selection-context').hidden = !!selectionCount;
  const inspecting = workflow.getInspection?.();
  text('workspace-inspection-context', inspecting ? `Highlight: ${inspecting} · selection unchanged` : '');
  if (byId('workspace-inspection-context')) byId('workspace-inspection-context').hidden = !inspecting;
  // The condition controller reports the actual scope, including chain, pair
  // and group editors, which need not use the current atom selection.
  text('condition-apply-scope', '');
  if (byId('condition-apply-scope')) byId('condition-apply-scope').hidden = true;
  const readOnly = isWorkspaceReadOnly();
  document.body.classList.toggle('workspace-readonly', readOnly);
  for (const fieldset of document.querySelectorAll('fieldset[data-document-edit]')) fieldset.disabled = readOnly;
  const removeSelection = byId('remove-applied-selection');
  if (removeSelection) {
    const members = new Set(JSON.parse(removeSelection.dataset.conditionMembers || '[]'));
    removeSelection.disabled = !workflow.getSelection().some(index => members.has(index));
  }
  const notice = byId('workspace-readonly');
  if (notice) notice.hidden = !readOnly;
  text('workspace-readonly-message', readOnly ? 'Preserved structure · create a child input to edit and generate.' : '');
  byId('workspace-readonly-message')?.setAttribute('title', 'Viewing and Save CIF remain available. Use as design input creates an editable child in the workspace.');
  text('condition-draft-state', readOnly ? 'Read-only · inspect conditions' : 'Unapplied draft');
  byId('condition-draft-state')?.setAttribute('title', 'Changing these controls does not edit the document. Use the corresponding action to apply changes. Inspecting saved conditions does not load their values into this draft.');
  if (readOnly) text('condition-feedback', 'Use as design input to edit these conditions.');
  const validation = summary?.validation ?? [];
  text('editor-validation', validation.length ? `Revision ${summary.revision} checks: ${validation.map((v) => `${v.check}: ${v.message}`).join('\n')}` : summary ? `Revision ${summary.revision} · no editor findings` : '');
  byId('editor-validation')?.setAttribute('title', 'These are editor validation findings for the current revision. Generation performs its own checks.');
  if (workflow.viewerCapabilities) {
    const capability = workflow.viewerCapabilities();
    // Mol* has no object-list visibility API; an empty list is not an empty workspace.
    const objects = byId('objects-drawer');
    if (objects) objects.hidden = !capability?.objects;
    const selections = byId('selections-drawer');
    if (selections) selections.hidden = !capability?.selectionList;
  }
  const contextBlock = document.querySelector('.editor-document');
  if (contextBlock && document.body.classList.contains('host-integrated')) {
    contextBlock.hidden = !readOnly && !inspecting && !byId('editor-operation-feedback')?.textContent;
  }
}

export function installEditorWorkflow(options) {
  workflow = options;
  function freeze(value) {
    if (value && typeof value === 'object') {
      for (const item of Object.values(value)) freeze(item);
      Object.freeze(value);
    }
    return value;
  }
  Object.defineProperty(window, 'studioGenerationExplanationData', {
    configurable: true,
    value: Object.freeze({
      get() {
        const summary = workflow.getSummary(), session = workflow.getSessionId();
        if (!summary || !session) return null;
        if (summary !== explanationSource || conditionDefinitions !== explanationDefinitions ||
            explanationSnapshot?.session_id !== session) {
          explanationSource = summary;
          explanationDefinitions = conditionDefinitions;
          explanationSnapshot = freeze(structuredClone({
            session_id: session,
            revision: summary.revision,
            name: summary.name,
            semantics: summary.design_semantics ?? null,
            condition_counts: summary.condition_counts ?? null,
            has_expandable_segments: summary.has_expandable_segments ??
              summary.sequence?.some(chain => chain.items.some(item => item.kind === 'segment')) ?? null,
            contig: summary.contig ?? null,
            condition_definitions: conditionDefinitions,
          }));
        }
        return explanationSnapshot;
      },
    }),
  });
  const imports = byId('input-import-actions');
  if (imports) {
    // Export is global; imports are input sources, and combining changes this document.
    const save = byId('download');
    imports.after(save);
    const combine = byId('combine-input')?.closest('label');
    if (combine) {
      const fieldset = document.createElement('fieldset');
      fieldset.dataset.documentEdit = '';
      combine.before(fieldset);
      fieldset.append(combine);
    }
    byId('input-import-card')?.append(imports);
    // In the design workbench the host already owns the current-node header.
    // Keep the validated export action beside document checks in this frame.
    try {
      if (window.parent !== window && window.parent.document.getElementById('design-context')) {
        document.body.classList.add('host-integrated');
        byId('validate')?.before(save);
      }
    } catch {}
  }
  window.addEventListener('studio-workspace-context', (event) => {
    context = {node: event.detail?.node ?? null, workspace: event.detail?.workspace ?? null};
    if (options.onContextChanged) options.onContextChanged();
    else refreshEditorContext();
  });
  byId('workspace-continue')?.addEventListener('click', () => {
    // The parent owns branching. This event is only a request, never a mutation.
    const target = window.parent;
    target.dispatchEvent(new CustomEvent('studio-workspace-continue', {detail: context}));
  });
  window.studioWorkspaceSelection = {
    get() {
      const atom_indices = [...options.getSelection()].sort((a, b) => a - b);
      const same = selectionExpression && selectionExpression.session_id === options.getSessionId() && atom_indices.length === selectionExpression.atom_indices.length && atom_indices.every((v, i) => v === selectionExpression.atom_indices[i]);
      return {
        atom_indices,
        expression: same ? selectionExpression.expression : null,
        syntax: same ? selectionExpression.syntax : 'expression',
        scope: options.getScope(),
        session_id: options.getSessionId(),
        revision: options.getSummary()?.revision ?? null,
      };
    },
    async set(payload) {
      return (options.withSelectionRestore || (fn => fn()))(() => {
      if (!payload || !options.getSummary()) throw new Error('Wait for the editor document to be ready before restoring selection.');
      if (payload.session_id !== options.getSessionId() || payload.revision !== options.getSummary().revision) return this.get();
      const scope = payload.scope ?? 'atom';
      if (!['atom', 'residue', 'chain'].includes(scope)) throw new Error('Unsupported selection scope.');
      const syntax = payload.syntax ?? 'expression';
      if (!['expression', 'path'].includes(syntax)) throw new Error('Only AtomWorks expressions or paths can be restored.');
      const expression = typeof payload.expression === 'string' ? payload.expression.trim() : '';
      // A saved selection belongs to this exact session and revision. Restore
      // its resolved members synchronously; re-running an expression over HTTP
      // could overwrite a newer user selection after the document becomes ready.
      const indices = payload.atom_indices;
      if (!Array.isArray(indices) || indices.some((v) => !Number.isSafeInteger(v) || v < 0 || v >= options.getSummary().atom_count)) throw new Error('Selection indices do not match the current document.');
      options.replaceSelection(indices);
      selectionExpression = expression ? {
        expression, syntax, session_id: payload.session_id,
        atom_indices: [...indices].sort((a, b) => a - b),
      } : null;
      options.setScope(scope);
      refreshEditorContext();
      return this.get();
      });
    },
  };
  refreshEditorContext();
}

export function updateConditionActions(controller) {
  conditionDefinitions = controller.schema?.conditions ?? null;
  const definition = controller.currentDefinition();
  updateConditionGuide(controller);
  const special = definition?.invert_mask || definition?.group_editor ||
    definition?.kind === 'vector3' || definition?.kind === 'pair';
  // Applying and removing are separate actions, never a sticky checkbox mode.
  controller.enabledInput.checked = true;
  controller.enabledInput.closest('label').hidden = true;
  controller.applyButton.textContent = 'Preview targets';
  const valueInput = byId('condition-value-input');
  if (!special && valueInput) {
    const validate = () => {
      controller.applyButton.disabled = !controller.hasSession || !controller.options.selection.size ||
        valueInput.value === '' || (typeof valueInput.checkValidity === 'function' && !valueInput.checkValidity());
    };
    if (!valueInput.dataset.actionValidation) {
      valueInput.dataset.actionValidation = 'true';
      valueInput.addEventListener('input', validate);
      valueInput.addEventListener('change', validate);
    }
    validate();
  }
  let remove = byId('remove-condition-selection');
  if (!remove) {
    remove = document.createElement('button');
    remove.id = 'remove-condition-selection';
    remove.type = 'button';
    remove.className = 'secondary';
    remove.textContent = 'Remove from RFD4 selection';
    controller.applyButton.after(remove);
    remove.addEventListener('click', () => {
      if (!guardWorkspaceMutation()) return;
      const name = controller.conditionValue.querySelector('#condition-residue-type')?.value ??
        controller.conditionSelect.value;
      const endpoint = controller.currentDefinition()?.kind === 'operation' ? '/internal-coords' : '/conditions';
      controller.options.mutate(endpoint, {
        ...(endpoint === '/conditions' ? {condition: name} : {}),
        atom_indices: [...controller.options.selection.values], enabled: false,
        expected_revision: controller.options.getRevision(),
      });
    });
  }
  remove.hidden = !!special;
  remove.disabled = !controller.hasSession || !definition || !controller.options.selection.size;
  remove.title = `Remove ${definition?.label ?? 'this condition'} from the RFD4 selection, using its ${definition?.level ?? 'atom'} scope. Other conditions remain. Undo is available.`;
}

function updateConditionGuide(controller) {
  let guide = byId('condition-guidance');
  if (!guide) {
    guide = document.createElement('div'); guide.id = 'condition-guidance';
    controller.conditionSelect.closest('label').after(guide);
  }
  const subtype = byId('condition-residue-type');
  if (subtype && !subtype.dataset.guidance) {
    subtype.dataset.guidance = 'true';
    subtype.addEventListener('change', () => updateConditionActions(controller));
  }
  const name = subtype?.value ?? controller.conditionSelect.value;
  const definition = controller.currentDefinition(), guidance = definition?.guidance;
  if (guide.dataset.condition === name) return;
  guide.dataset.condition = name; guide.replaceChildren();
  const line = document.createElement('p');
  line.textContent = `${guidance?.scope ?? definition?.level ?? 'Unknown'} level · ${guidance?.summary ?? definition?.label ?? ''}`;
  guide.append(line);
  if (guidance) {
    const more = document.createElement('details'), summary = document.createElement('summary');
    summary.textContent = 'Meaning & limits'; more.append(summary);
    for (const [label, value] of [['Values', guidance.values], ['Default / removal', guidance.default_meaning],
      ['Selection rule', guidance.selection_rule], ['Limits', guidance.caveats]]) {
      if (!value || Array.isArray(value) && !value.length) continue;
      const row = document.createElement('p');
      row.textContent = `${label}: ${Array.isArray(value) ? value.join(' ') : typeof value === 'object' ? JSON.stringify(value) : value}`;
      more.append(row);
    }
    guide.append(more);
  }
  const draft = byId('condition-draft-state');
  if (draft) draft.hidden = true;
}

export function groupConditionRows(controller, annotations) {
  const probabilities = annotations.filter(entry => entry.name.startsWith('sequence_probability_'));
  if (!probabilities.length) return;
  const group = document.createElement('details'); group.id = 'sequence-probability-conditions';
  const heading = document.createElement('summary');
  heading.textContent = `Sequence identity probabilities · ${probabilities.length} channels`;
  group.append(heading);
  const explanation = document.createElement('p');
  explanation.textContent = 'Input sequence constraints, not confidence. Generation can expand fixed identity into 0/1 channels and retain them in the result. Zero excludes an identity; unspecified leaves it free.';
  group.append(explanation);
  const note = document.createElement('p');
  note.textContent = 'Removing Sequence alone leaves these probabilities. Imported values do not record whether they were authored directly or expanded from fixed identity.';
  group.append(note);
  const actions = document.createElement('fieldset'); actions.dataset.documentEdit = ''; group.append(actions);
  const clear = document.createElement('button'); clear.type = 'button'; clear.className = 'secondary compact';
  clear.textContent = 'Clear probabilities in selection';
  clear.title = 'Preview removal of all identity-probability channels in selected residues. Fixed Sequence or sidechain coordinates may recreate exact identity during generation.';
  clear.onclick = () => {
    if (!guardWorkspaceMutation()) return;
    const indices = [...controller.options.selection.values];
    if (!indices.length) return editorFeedback('Choose residues whose probability constraints should be removed.');
    controller.options.mutate('/conditions/batch', {
      expected_revision: workflow.getSummary().revision,
      edits: probabilities.map(entry => ({condition: entry.name, atom_indices: indices, enabled: false})),
    });
  };
  actions.append(clear);
  controller.list.append(group);
  for (const entry of probabilities) {
    const row = controller.list.querySelector(`[data-view-key="annotations/${entry.name}"]`);
    if (row) group.append(row);
  }
  // Keep the inspected row visible when the list re-renders after an edit.
  group.open = controller.activeView?.startsWith('sequence_probability_') ?? false;
}

export function appendConditionMemberAction(controller, annotation) {
  if (!annotation) return;
  const session = workflow.getSessionId(), revision = workflow.getSummary()?.revision;
  const current = () => session === workflow.getSessionId() && revision === workflow.getSummary()?.revision;
  const definition = controller.options.conditionEditor().schema.conditions[annotation.name];
  const members = [...new Set(annotation.values.flatMap(value => value.atom_indices ?? []))];
  const fieldset = document.createElement('fieldset');
  fieldset.className = 'button-row applied-condition-actions';
  fieldset.dataset.documentEdit = '';
  fieldset.dataset.conditionName = annotation.name;
  const action = (id, label, title, fn) => {
    const button = document.createElement('button');
    button.type = 'button'; button.id = id; button.className = 'secondary compact';
    button.textContent = label; button.title = title;
    button.addEventListener('click', () => {
      if (current() && guardWorkspaceMutation()) fn();
    });
    fieldset.append(button);
    return button;
  };
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'secondary compact';
  button.textContent = 'Use highlight as RFD4 selection';
  button.dataset.help = 'Explicitly replace the apply selection with the highlighted condition members. Highlighting alone never changes the selection.';
  button.title = button.dataset.help;
  button.addEventListener('click', () => {
    if (!current()) return;
    workflow.activateConditionSelection?.();
    const indices = [...new Set(controller.overlay.active.flatMap((g) => g.atomIndices))];
    controller.options.selection.replace(indices, true);
    editorFeedback(`Selected ${indices.length} highlighted member atoms as the apply scope.`);
  });
  controller.detail.append(button);
  const scope = document.createElement('p');
  scope.textContent = `${annotation.level ?? definition?.level ?? 'Unknown'} level`;
  if (annotation.name === 'sequence' && workflow.getSummary()?.condition_details?.some(entry => entry.name.startsWith('sequence_probability_')))
    scope.textContent += ' · Removing Sequence leaves saved identity probabilities. Use Allow redesign to release coordinate and sequence constraints together.';
  if (annotation.name.startsWith('sequence_probability_'))
    scope.textContent += ' · Input identity constraint, not confidence. Fixed Sequence may restore this value during generation.';
  controller.detail.append(scope);
  if (definition) {
    action('edit-applied-condition', 'Edit condition', `Open the ${annotation.label} editor and select its highlighted members. No edit is applied yet.`, () => {
      const editor = controller.options.conditionEditor();
      // Some saved conditions (e.g. sequence probabilities) are intentionally
      // absent from the initial picker; inspected values still need an editor.
      const family = definition.editor_group;
      const familyOption = family && [...editor.conditionSelect.options].find(option =>
        editor.schema.conditions[option.value]?.editor_group === family);
      if (!familyOption && ![...editor.conditionSelect.options].some(option => option.value === annotation.name))
        editor.conditionSelect.add(new Option(annotation.label, annotation.name));
      editor.conditionSelect.value = familyOption?.value ?? annotation.name;
      editor.enabledInput.checked = true;
      editor.conditionChanged();
      const subtype = byId('condition-residue-type');
      if (subtype) {subtype.value = annotation.name; subtype.dispatchEvent(new Event('change', {bubbles: true}));}
      const highlighted = [...new Set(controller.overlay.active.flatMap(group => group.atomIndices))];
      workflow.activateConditionSelection?.();
      controller.options.selection.replace(highlighted, true);
      const value = annotation.values.length === 1 ? annotation.values[0].value : undefined;
      const input = byId('condition-value-input');
      if (input) {
        // A mixed saved value is not a ready-to-apply new value.
        input.value = value === undefined ? '' : String(value);
        input.dispatchEvent(new Event('input', {bubbles: true}));
      }
      editorFeedback(value === undefined && input
        ? `Editing ${annotation.label}: multiple saved values. Choose the new value before applying.`
        : `Editing ${annotation.label}. Review the value and selection, then Apply.`);
      editor.conditionSelect.focus();
    });
    const removable = annotation.name === 'coordinate_group'
      ? [...new Set(annotation.values.filter(value => value.value > 0).flatMap(value => value.atom_indices))]
      : members;
    const remove = (selectionOnly) => {
      const selected = new Set(controller.options.selection.values);
      const indices = selectionOnly ? removable.filter(index => selected.has(index)) : removable;
      if (!indices.length) {
        editorFeedback('The selection contains no removable members of this condition.');
        return;
      }
      const endpoint = definition.kind === 'operation' ? '/internal-coords' : '/conditions';
      if (definition.kind === 'pair') {
        const pairs = annotation.values.filter(value => value.atom_indices.every(index => indices.includes(index)));
        if (!pairs.length) return editorFeedback('Select both endpoints of a stored pair to remove it.');
        controller.options.mutate('/conditions/batch', {expected_revision: revision,
          edits: pairs.map(value => ({condition: annotation.name, atom_indices: value.atom_indices, enabled: false}))});
      } else {
        controller.options.mutate(endpoint, {
          ...(endpoint === '/conditions' ? {condition: annotation.name} : {}),
          atom_indices: indices, enabled: false, expected_revision: revision,
        });
      }
    };
    const part = action('remove-applied-selection', 'Remove from RFD4 selection',
      `Remove only ${annotation.label} where it overlaps your RFD4 selection. ${definition.level} scope; other conditions remain.`,
      () => remove(true));
    part.dataset.conditionMembers = JSON.stringify(removable);
    const all = action('remove-applied-condition',
      annotation.name === 'coordinate_group' ? 'Remove internal groups' : 'Remove condition',
      `Remove ${annotation.label} from all its stored members in this document. Other conditions remain; Undo restores it.`,
      () => remove(false));
    all.disabled = !removable.length;
    if (annotation.name === 'coordinate_group') {
      all.title = 'Remove positive internal groups. Absolute group 0 follows Coordinate conditioning and is not an independent target.';
      if (annotation.values.some(value => value.value === 0)) {
        const note = document.createElement('p');
        note.textContent = 'Absolute group 0 follows coordinate targets. Remove Coordinate conditioning to clear those targets.';
        controller.detail.append(note);
      }
    }
    controller.detail.append(fieldset);
  }
  refreshEditorContext();
}

export function mutationContext(endpoint, payload, summary, selection) {
  let label = 'Document edit';
  if (endpoint === '/conditions/batch') {
    const edits = payload?.edits ?? [];
    label = edits.every(e => e.enabled === false) && edits.some((e) => e.condition === 'coordinate') && edits.some((e) => e.condition === 'sequence')
      ? 'Allow redesign · coordinate and sequence constraints · no model run'
      : 'Condition preset · no model run';
  } else if (/^\/(conditions|groups|centroids|internal-coords|distance-restraints)/.test(endpoint)) label = 'Condition edit · no model run';
  const indices = payload?.edits ? [...new Set(payload.edits.flatMap((e) => e.atom_indices ?? []))] : payload?.atom_indices ?? selection;
  return `${label} · ${selectionContext(summary, indices)}`;
}
