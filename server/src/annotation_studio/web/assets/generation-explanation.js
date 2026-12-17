const coordinateModes = {
  absolute: 'absolute position targets',
  internal: 'internal shapes; groups can move/rotate',
  none: 'no targets',
};
const sequenceModes = {
  specified: 'specified',
  probability: 'input probabilities',
  dependent: 'identity depends on conditions',
  design: 'design',
  mixed: 'mixed conditions',
};
const coverageKinds = {
  all: 'all represented atoms',
  none: 'no atoms targeted',
  backbone_only: 'backbone only',
  nonbackbone_only: 'non-backbone only',
  subset: 'atom subset',
};
const indexStates = {
  indexed: 'Indexed',
  unindexed: 'Unindexed',
  mixed: 'Mixed indexing',
};
const summarizedConditions = new Set([
  'coordinate', 'internal_coordinate', 'coordinate_group', 'sequence', 'index', 'index_group',
]);
const textValue = value => typeof value === 'string' ? value : JSON.stringify(value);
const list = value => Array.isArray(value) ? value : [];
const number = value => typeof value === 'number' && Number.isFinite(value);
const display = value => value == null ? 'unknown' : textValue(value);

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}
function setText(node, text) {
  if (node.textContent !== text) node.textContent = text;
}
function counts(entries, total, unit) {
  return entries.filter(([, count]) => number(count))
    .map(([label, count]) => `${count}${number(total) ? `/${total}` : ''} ${unit} ${label}`).join(' · ');
}
function fact(label, message) {
  const node = element('div', 'generation-fact');
  node.append(element('dt', '', label), element('dd', '', message));
  return node;
}
function exactValue(value) {
  if (value == null || typeof value !== 'object') return element('span', '', display(value));
  if (Array.isArray(value)) {
    const members = element('ul', 'generation-targets');
    for (const member of value) {
      const item = element('li');
      item.append(exactValue(member));
      members.append(item);
    }
    return members;
  }
  const fields = element('dl', 'generation-fields');
  for (const [key, member] of Object.entries(value)) {
    const field = element('div', 'generation-field');
    const label = key.replaceAll('_', ' ');
    const content = element('dd');
    if (Array.isArray(member) && member.length)
      addExact(content, 'Members', member);
    else
      content.append(Array.isArray(member) ? element('span', '', 'None') : exactValue(member));
    field.append(element('dt', '', label.charAt(0).toUpperCase() + label.slice(1)), content);
    fields.append(field);
  }
  return fields;
}
function addExact(parent, label, values) {
  if (values == null || Array.isArray(values) && !values.length) return;
  const entries = Array.isArray(values) ? values : [values];
  const section = element('details', 'generation-exact');
  section.append(element('summary', '', `${label} (${entries.length})`));
  section.addEventListener('toggle', () => {
    if (!section.open || section.childElementCount > 1) return;
    const members = element('ul', 'generation-targets');
    for (const value of entries) {
      const item = element('li');
      item.append(exactValue(value));
      members.append(item);
    }
    section.append(members);
  });
  parent.append(section);
}
function conditionSummary(condition) {
  return `${condition.label || condition.name} · ${display(condition.count)} ${condition.unit || 'members'}` +
    `${condition.scope ? ` · ${condition.scope}` : ''}`;
}
function rowDetails(row, definitions) {
  const body = element('div', 'generation-row-details');
  const coord = row.coordinates ?? {}, sequence = row.sequence ?? {}, length = row.length ?? {};
  const facts = element('dl', 'generation-facts');
  facts.append(fact('Coordinate coverage', counts([
    ['absolute targets', coord.absolute_atoms], ['internal targets', coord.internal_atoms],
    ['without coordinate targets', coord.unconditioned_atoms],
  ], coord.total_atoms, 'atoms')),
  fact('Source coordinates', `${display(coord.source_finite_atoms)} represented atoms with finite source coordinates`),
  fact('Sequence coverage', counts([
    ['specified', sequence.specified_residues], ['probability-conditioned', sequence.probability_residues],
    ['identity-dependent', sequence.dependent_residues],
  ], row.residue_count, 'residues')),
  fact('Length', `Requested ${display(length.minimum)} to ${display(length.maximum)} residues; realized ${display(length.realized)}`),
  fact('Index', indexStates[row.indexing?.state] || 'Unknown'));
  if (coord.coverage_kind != null)
    facts.append(fact('Coordinate coverage type', coverageKinds[coord.coverage_kind] || display(coord.coverage_kind)));
  body.append(facts,
    element('p', '', 'Atom denominators count only atoms represented in the input array. Sequence counts may overlap.'),
    element('p', '', 'Partial diffusion is a trajectory fraction, not an atom fraction or displacement. Coordinate coverage is separate; source coordinates alone do not establish a coordinate condition.'),
    element('p', '', 'Sequence probabilities are input constraints, not output confidence. Unindexed members have no fixed global sequence position requested.'));
  addExact(body, 'Absolute coordinate target atoms', coord.absolute_target_labels);
  for (const group of list(coord.internal_target_groups))
    addExact(body, `Internal group ${display(group.group)} target atoms`, group.target_labels);
  addExact(body, 'Atoms without coordinate targets', coord.unconditioned_target_labels);
  addExact(body, 'Coordinate target atom names', coord.target_atom_names);
  addExact(body, 'Internal coordinate groups', coord.internal_groups);
  addExact(body, 'Sequence targets', row.sequence?.targets);
  addExact(body, 'Identity dependencies', row.sequence?.dependencies);
  addExact(body, 'Input probabilities', row.sequence?.probabilities);
  addExact(body, 'Index groups', row.indexing?.groups);
  for (const condition of list(row.conditions)) {
    const section = element('div', 'generation-condition');
    section.append(element('strong', '', conditionSummary(condition)));
    section.append(element('code', '', condition.name));
    const guidance = condition.guidance ?? definitions?.[condition.name]?.guidance;
    if (guidance) {
      for (const [label, value] of [
        ['Meaning', guidance.summary], ['Values', guidance.values],
        ['Unset / removal', guidance.default_meaning], ['Scope', guidance.selection_rule],
        ['Limits', guidance.caveats],
      ]) {
        if (value == null || Array.isArray(value) && !value.length) continue;
        section.append(element('p', '', `${label}: ${Array.isArray(value) ? value.map(display).join(' ') : display(value)}`));
      }
    } else {
      section.append(element('p', '', 'Condition meaning is not available in this input schema.'));
    }
    addExact(section, 'Saved values', condition.values);
    addExact(section, 'Exact target labels', condition.target_labels);
    body.append(section);
  }
  for (const note of list(row.notes)) body.append(element('p', 'generation-note', display(note)));
  addExact(body, 'Atom indices for verification', row.atom_indices);
  return body;
}
function coordinateSummary(coord) {
  if (coord.mode === 'partial') {
    const coverage = [
      ['absolute', coord.absolute_atoms], ['internal', coord.internal_atoms],
      ['no target', coord.unconditioned_atoms],
    ].filter(([, count]) => number(count) && count > 0)
      .map(([label, count]) => `${label} ${count}/${display(coord.total_atoms)}`).join(', ');
    return `${coverage ? `${coverage} atoms` : 'coverage unknown'}` +
      `${coord.coverage_kind != null ? ` · ${coverageKinds[coord.coverage_kind] || display(coord.coverage_kind)}` : ''}` +
      `${coord.internal_atoms > 0 ? '; shape per group, groups can move/rotate' : ''}`;
  }
  const label = coordinateModes[coord.mode] || 'state unknown';
  return label + (['absolute', 'internal'].includes(coord.mode)
    ? ` (${display(coord.mode === 'absolute' ? coord.absolute_atoms : coord.internal_atoms)}/${display(coord.total_atoms)} atoms)` : '');
}
function sequenceSummary(sequence, residueCount) {
  const coverage = [
    ['specified', sequence.specified_residues],
    ['input probabilities', sequence.probability_residues],
    ['identity-dependent', sequence.dependent_residues],
  ].filter(([, count]) => number(count) && count > 0)
    .map(([label, count]) => `${count}/${display(residueCount)} ${label}`);
  if (list(sequence.targets).length && !(sequence.specified_residues > 0) && sequence.mode === 'specified')
    coverage.push('specified targets');
  if (list(sequence.probabilities).length && !(sequence.probability_residues > 0))
    coverage.push('input probabilities');
  if (list(sequence.dependencies).length && !(sequence.dependent_residues > 0))
    coverage.push('identity dependencies');
  return coverage.length
    ? `${sequence.mode === 'mixed' ? 'mixed · ' : ''}${coverage.join(', ')}`
    : sequenceModes[sequence.mode] || 'state unknown';
}
function renderRow(row, definitions) {
  const article = element('article', 'generation-row');
  article.dataset.semanticRow = row.id;
  article.dataset.kind = row.kind;
  article.dataset.coordinateMode = row.coordinates?.mode ?? 'unknown';
  article.dataset.sequenceMode = row.sequence?.mode ?? 'unknown';
  article.dataset.indexState = row.indexing?.state ?? 'unknown';
  const coord = row.coordinates ?? {}, sequence = row.sequence ?? {}, length = row.length ?? {};
  for (const [key, value] of Object.entries({
    chainId: row.chain_id, residueCount: row.residue_count,
    absoluteAtoms: coord.absolute_atoms, internalAtoms: coord.internal_atoms,
    unconditionedAtoms: coord.unconditioned_atoms, totalAtoms: coord.total_atoms,
    sourceFiniteAtoms: coord.source_finite_atoms,
    specifiedResidues: sequence.specified_residues, probabilityResidues: sequence.probability_residues,
    dependentResidues: sequence.dependent_residues,
    lengthMin: length.minimum, lengthMax: length.maximum, realizedLength: length.realized,
  })) article.dataset[key] = display(value);
  if (coord.coverage_kind != null) article.dataset.coverageKind = display(coord.coverage_kind);
  const range = length.minimum === length.maximum
    ? display(length.minimum) : `${display(length.minimum)}–${display(length.maximum)}`;
  const lengthText = row.kind === 'segment'
    ? length.realized == null ? `Generate ${range} residues · length not realized`
      : `${display(length.realized)} realized residues · requested ${range}`
    : `${display(row.residue_count)} residues`;
  const heading = element('h4');
  const extent = element('span', 'generation-row-length', lengthText);
  extent.dataset.fact = 'length';
  heading.append(element('span', '', row.label || row.chain_id || row.id), ' · ', extent);
  article.append(heading);
  const summary = element('p', 'generation-row-summary');
  for (const [key, value] of [
    ['coordinates', `Coordinates: ${coordinateSummary(coord)}`],
    ['sequence', `Sequence: ${sequenceSummary(sequence, row.residue_count)}`],
    ['index', indexStates[row.indexing?.state] || 'Index state unknown'],
  ]) {
    const phrase = element('span', '', value);
    phrase.dataset.fact = key;
    if (summary.childNodes.length) summary.append(' · ');
    summary.append(phrase);
  }
  if (row.kind === 'segment' && length.realized == null) summary.append(' · No partial diffusion');
  article.append(summary);
  const conditions = list(row.conditions);
  const contacts = conditions.filter(condition =>
    !summarizedConditions.has(condition.name) && !condition.name.startsWith('sequence_probability_'));
  if (contacts.length) {
    const descriptions = contacts.map(condition => {
      if (condition.name !== 'hotspot') return `${condition.label || condition.name} (${display(condition.count)} ${condition.unit || 'targets'})`;
      const labels = list(condition.target_labels);
      return `Hotspot${labels.length ? ` · ${labels.slice(0, 3).map(display).join(', ')}${labels.length > 3 ? ', …' : ''}` : ''} ` +
        `(${display(condition.count)} ${condition.unit || 'targets'} total)`;
    });
    article.append(element('p', 'generation-row-conditions', descriptions.join(' · ')));
  }
  const details = element('details', 'generation-row-disclosure');
  const disclosure = element('summary', '', 'Exact');
  disclosure.setAttribute('aria-label', `Exact targets, coverage and condition meanings for ${row.label || row.id}`);
  details.append(disclosure);
  details.addEventListener('toggle', () => {
    if (details.open && details.childElementCount === 1) details.append(rowDetails(row, definitions));
  });
  article.append(details);
  return article;
}

export function generationModeText(options = {}) {
  options ??= {};
  if (typeof options.partial_diffusion !== 'boolean') return 'Loading generation mode…';
  if (!options.partial_diffusion) return 'Design from applied conditions.';
  const percent = options.partial_diffusion_percent;
  return `Partial diffusion · ${number(percent) ? `${percent}% of the trajectory` : 'loading trajectory percentage…'}.`;
}

export function installGenerationExplanation() {
  const root = element('section', 'generation-explanation');
  root.id = 'generation-explanation';
  root.setAttribute('aria-labelledby', 'generation-explanation-title');
  const header = element('div', 'generation-explanation-header');
  const title = element('h3', '', 'Generation input');
  title.id = 'generation-explanation-title';
  const identity = element('p', 'generation-explanation-identity');
  const mode = element('p', 'generation-explanation-mode');
  const state = element('p', 'generation-explanation-state');
  state.setAttribute('role', 'status');
  const bindingSite = element('p', 'generation-explanation-binding-site');
  const limits = element('p', 'generation-explanation-limits',
    'Coordinates and sequence are separate. Coordinate targets are requests, not hard freezes.');
  const context = element('div', 'generation-explanation-context');
  context.append(bindingSite, limits);
  const warning = element('p', 'generation-explanation-warning');
  const content = element('div', 'generation-explanation-content');
  const rows = element('div', 'generation-explanation-rows');
  rows.id = 'generation-explanation-rows';
  rows.tabIndex = 0;
  rows.setAttribute('role', 'region');
  rows.setAttribute('aria-label', 'All input segments in structure order');
  const count = element('p', 'generation-explanation-count');
  const expand = element('button', '', 'Expand all segments');
  expand.type = 'button';
  expand.setAttribute('aria-controls', rows.id);
  expand.setAttribute('aria-expanded', 'false');
  expand.addEventListener('click', () => {
    const expanded = expand.getAttribute('aria-expanded') !== 'true';
    expand.setAttribute('aria-expanded', String(expanded));
    rows.classList.toggle('is-expanded', expanded);
    expand.textContent = expanded ? 'Limit height' : 'Expand all segments';
  });
  header.append(title, identity, count, expand);
  content.append(rows);
  root.append(header, mode, state, warning, context, content);
  let documentSignature = '', optionsSignature = '';
  function mount() {
    if (!root.isConnected) document.getElementById('generation-dock')?.after(root);
  }
  mount();
  return {
    update({data, document: accepted, options, kind, node, run}) {
      mount();
      const ready = data?.semantics?.schema === 'rfd4.design-semantics.v1' &&
        Array.isArray(data.semantics.rows) && data.session_id === accepted?.session_id &&
        data.revision === accepted?.revision && kind !== 'opening';
      root.dataset.state = ready ? 'ready' : 'loading';
      root.setAttribute('aria-busy', String(!ready));
      if (!ready) {
        setText(identity, accepted?.session_id ? `Input revision ${accepted.revision}` : 'Opening input');
        setText(state, 'Loading explanation for the accepted input…');
        state.hidden = false;
        mode.hidden = warning.hidden = context.hidden = content.hidden = expand.hidden = count.hidden = true;
        rows.replaceChildren();
        delete root.dataset.sessionId;
        delete root.dataset.revision;
        delete root.dataset.mode;
        delete root.dataset.optionsSource;
        delete root.dataset.hasExpandableSegments;
        delete root.dataset.partialDiffusionPercent;
        documentSignature = optionsSignature = '';
        return;
      }
      mode.hidden = context.hidden = content.hidden = expand.hidden = count.hidden = false;
      state.hidden = kind === 'editable';
      setText(identity, `${node?.name || data.name || 'Current input'} · revision ${data.revision}`);
      setText(state, kind === 'preserved'
        ? 'Preserved structure · read-only. Use as design input creates an editable child, keeps these conditions and uses the current workspace generation settings.'
        : kind === 'settings' ? 'Copying Run settings. Generation is paused until all settings are acknowledged.'
        : kind === 'pending' ? 'This input has an active Run. The Run retains its submitted input and settings.'
        : kind === 'tracking' ? 'Saving this accepted input to the workspace. Generation is not ready yet.'
          : 'Current workspace settings apply to the next generation.');
      const signature = JSON.stringify([data.session_id, data.revision, !!data.condition_definitions]);
      if (signature !== documentSignature) {
        documentSignature = signature;
        root.dataset.sessionId = data.session_id;
        root.dataset.revision = String(data.revision);
        const hasHotspot = data.condition_counts
          ? (data.condition_counts.hotspot ?? 0) > 0
          : data.semantics.rows.some(row => list(row.conditions).some(condition => condition.name === 'hotspot' && condition.count > 0));
        setText(bindingSite, hasHotspot
          ? 'Hotspot targets are listed by segment.'
          : 'Binding site unspecified · no hotspot targets.');
        rows.replaceChildren(...data.semantics.rows.map(row => renderRow(row, data.condition_definitions)));
        addExact(rows, 'Input notes & limits', data.semantics.notes);
        if (data.contig) {
          const contig = element('details', 'generation-contig');
          contig.append(element('summary', '', 'Contig for verification'), element('code', '', data.contig));
          rows.append(contig);
        }
        setText(count, `${data.semantics.rows.length} segments · all listed`);
        count.title = 'All segments are included in structure order. Scroll or expand the full list.';
        rows.scrollTop = 0;
      }
      const settings = run ? run.options ?? {} : options;
      const settingsSignature = JSON.stringify([signature, kind, run?.id, settings, data.has_expandable_segments]);
      if (settingsSignature !== optionsSignature) {
        optionsSignature = settingsSignature;
        root.dataset.mode = typeof settings?.partial_diffusion !== 'boolean' ? 'loading' :
          settings.partial_diffusion ? 'partial-diffusion' : 'design-from-conditions';
        root.dataset.optionsSource = run ? 'submitted-run' : 'workspace';
        root.dataset.hasExpandableSegments = display(data.has_expandable_segments);
        root.dataset.partialDiffusionPercent = display(settings?.partial_diffusion_percent);
        setText(mode, `${run ? 'Submitted Run · ' : 'Workspace · '}${generationModeText(settings)}`);
        const blocked = settings?.partial_diffusion === true && data.has_expandable_segments === true;
        warning.hidden = !blocked;
        setText(warning, blocked
          ? 'Partial diffusion is unavailable for this input because it contains undefined segments. Use design from conditions or a fully defined input.'
          : '');
      }
      if (kind === 'settings') {
        mode.hidden = warning.hidden = true;
        root.dataset.mode = 'restoring';
      }
    },
  };
}
