const help = {
  'editor-tab-main': 'Open examples or CIF inputs, combine structures, edit atoms and expandable segments, and adjust charges, protonation and bonds.',
  'editor-tab-annotations': 'Use quick condition presets, edit a condition draft, and inspect applied conditions. Only explicit actions change the document.',
  'editor-tab-view': 'Choose a renderer, change representations and colors, measure atoms, inspect contacts, and read the activity log. These tools do not run the model.',
  'file-input': 'Open a CIF as a new editable document. This replaces the current view, not the original file.',
  'empty-open': 'Choose a CIF file to open as a new editable document.',
  'combine-input': 'Merge another CIF into this document. Conflicting chain IDs are reassigned.',
  'parse-preset': 'Choose whether to preserve saved annotations or prepare an unannotated structure. Custom exposes individual import settings.',
  'parse-load_standard_annotations': 'Preserve saved design annotations. Turning this off discards the saved conditions during import.',
  'parse-add_missing_atoms': 'Add records for missing heavy atoms during import. Added atoms do not have coordinates.',
  'parse-remove_waters': 'Remove water molecules from the imported structure.',
  'parse-fix_ligands_at_symmetry_centers': 'Apply the parser’s correction for ligands at crystallographic symmetry centers.',
  'parse-fix_arginines': 'Apply the parser’s arginine correction during import.',
  'parse-add_id_and_entity_annotations': 'Add atom identity and entity annotations while importing.',
  'parse-convert_mse_to_met': 'Convert selenomethionine residues to methionine during import.',
  'parse-long_bond_policy': 'Choose whether unusually long bonds are retained, filtered, warned about, or rejected.',
  'parse-struct_conn_distance_policy': 'Choose how to handle CIF connection records with invalid bond distances.',
  'parse-hydrogen_policy': 'Keep or remove hydrogen atoms during import.',
  'parse-altloc': 'Choose how to resolve alternate atom locations during import.',
  'parse-altloc_seed': 'Control random alternate-location selection. Leave blank for a random seed.',
  'parse-model': 'Import one model number, or leave blank to import all models.',
  'parse-remove_ccds': 'Exclude residues with these comma-separated CCD codes during import.',
  'parse-assembly': 'Choose a biological assembly, first, all, or asym for the asymmetric unit.',
  download: 'Validate and save the current structure with its annotations. The original file is unchanged.',
  'retry-error': 'Retry the failed operation without discarding the current document.',
  'dismiss-error': 'Hide this error message. This does not change the document.',
  'viewer-action-target': 'Apply the next display or color action to all atoms or only the selected atoms.',
  'hbond-model': 'Choose the hydrogen-bond detection model used for contact analysis.',
  'interaction-scope': 'Limit contact analysis to the whole structure, selected atoms, or contacts with the rest.',
  'inter-chain-only': 'Exclude contacts whose endpoints belong to the same chain.',
  'visualize-interactions': 'Draw detected contacts as dashed lines without changing the document.',
  'interaction-visual-limit': 'Limit the number of contact lines drawn. This does not limit the analysis results.',
  'run-analysis': 'Find contacts using the selected interaction types, scope, and detection model.',
  'clear-analysis-visuals': 'Remove contact overlays without changing atoms or annotations.',
  'measurement-kind': 'Choose distance, angle, or dihedral. Select two, three, or four atoms respectively.',
  'add-measurement': 'Measure the selected atoms. Measurements change only the view.',
  'viewer-mode': 'Switch the renderer while keeping this document and its Undo history.',
  'command-search': 'Filter renderer commands by name or description.',
  'pick-scope': 'Choose whether clicking the viewer selects atoms, residues, or entire chains. The count always shows selected atoms.',
  'selection-count': 'Actual selected atoms and residues. The selection level controls future viewer clicks; it does not change the current selection.',
  'clear-selection': 'Deselect all atoms without changing the structure or its annotations.',
  'sequence-toggle': 'Show or hide the sequence strip. Selection is preserved.',
  'trajectory-toggle': 'Show a backbone trajectory for inspection only. This does not edit the document.',
  'trajectory-play': 'Play or pause the saved backbone trajectory.',
  'trajectory-frame': 'Inspect a saved trajectory frame without changing the editable structure.',
  'selection-syntax': 'Choose the syntax used to interpret the selection or command below.',
  'viewer-command': "Select atoms using an AtomWorks expression, for example sel('A/*/[10-20]/CA'). Renderer-specific commands are available with Patinae.",
  'run-viewer-command': 'Run the entered selection or renderer command. Document edits can be undone.',
  'selection-hold': 'Enable coordinate and sequence conditions on the selected residues using the current structure. Other conditions remain unchanged. This does not run the model.',
  'selection-hotspot': 'Mark the selected residues as interface targets for binder design.',
  'selection-redesign': 'Disable only coordinate and sequence conditions on the selected residues. Other conditions remain unchanged. This does not generate a design.',
  validate: 'Check the current document for annotation and structure issues before generating or saving.',
  undo: 'Restore the previous document edit, including its annotations.',
  'reset-conditions': 'Replace conditions with the provider defaults. Undo restores the previous conditions.',
  'close-structure': 'Close and remove this saved session. Save CIF first to retain edits. The original file is unchanged.',
  condition: 'Choose the condition for a new draft. Inspecting applied conditions does not load their values into this draft. Some types use a group or target editor.',
  enabled: 'Enable the selected condition, or disable it when applying to the selection.',
  'apply-condition': 'Apply the chosen condition and value to the current selection.',
  'workspace-continue': 'Ask the workspace panel to continue from this immutable output or snapshot. The parent workspace owns branch creation; this does not run the model.',
  'condition-residue-type': 'Choose the residue type constraint to apply to the selected residues.',
  'condition-value-input': 'Set a draft condition value. It is not saved until you explicitly apply it.',
  'condition-value-x': 'Set the target x coordinate in ångströms.',
  'condition-value-y': 'Set the target y coordinate in ångströms.',
  'condition-value-z': 'Set the target z coordinate in ångströms.',
  'condition-group': 'Choose a saved annotation group for the next group action.',
  'group-new': 'Create a new annotation group containing the selected atoms.',
  'group-add': 'Add the selected atoms to the chosen group.',
  'group-remove': 'Remove the selected atoms from their annotation groups.',
  'group-delete': 'Delete the chosen annotation group. Undo restores it.',
  'unindex-selection': 'Mark the selected residues as unindexed for design.',
  'restore-indexing': 'Restore normal indexing for the selected residues.',
  'centroid-chain': 'Choose the chain whose centroid target you want to edit.',
  'centroid-fill': 'Fill the target fields with the chain’s current centroid. Click Set to save the target.',
  'centroid-markers': 'Show or hide centroid target markers without editing their saved values.',
  'centroid-set': 'Save the entered centroid target for the chosen chain.',
  'centroid-clear': 'Remove the centroid target for the chosen chain.',
  'pair-reload': 'Discard the local restraint draft and reload the saved restraints.',
  'pair-pick-0': 'Choose the first restraint endpoint by clicking an atom in the viewer.',
  'pair-pick-1': 'Choose the second restraint endpoint by clicking an atom in the viewer.',
  'pair-use-selection': 'Use exactly two selected atoms as the restraint endpoints.',
  'pair-distance': 'Set the target distance in ångströms. Apply restraints saves the draft.',
  'pair-actual': 'Fill the draft target distance from the current coordinates of the two endpoints.',
  'pair-add': 'Add the chosen endpoints and target distance to the local restraint draft.',
  'pair-clear': 'Remove all restraints from the local draft. Apply restraints saves the change.',
  'pair-apply': 'Save this restraint draft to the document. The draft must match the current document revision.',
  'pair-delete': 'Remove the selected restraint from the local draft. Apply restraints saves the change.',
  'charge-action': 'Set an absolute formal charge, or add the entered delta to the current charge.',
  charge: 'Enter the formal charge or charge change to apply to selected atoms.',
  'apply-charge': 'Apply the entered formal charge action to the selected atoms.',
  'show-charges': 'Show or hide formal charge labels. This does not edit the charges.',
  'protonation-ph': 'Set the pH used to assign hydrogens and formal charges for the whole structure.',
  protonate: 'Update hydrogens and formal charges for the whole structure at the selected pH. Undo restores the previous state.',
  'bond-type': 'Choose the bond order for a bond between exactly two selected atoms.',
  'add-bond': 'Add a bond between exactly two selected atoms. Undo restores the previous state.',
  'remove-bond': 'Remove the bond between exactly two selected atoms. Undo restores the previous state.',
  'inspect-bonds': 'List bonds touching selected atoms without changing them.',
  'delete-atoms': 'Delete the selected atoms and their affected annotations. Undo restores the previous state.',
  'reset-residues': 'Renumber residue IDs in the current document.',
  'close-residue-gaps': 'Renumber residues to close ID gaps after deleting atoms.',
  'segment-min': 'Set the minimum number of residues in the expandable segment.',
  'segment-max': 'Set the maximum number of residues in the expandable segment.',
  'segment-before': 'Insert before the first selected residue, or after the last when unchecked.',
  'segment-new-chain': 'Create a separate chain for this segment. No selection is required.',
  'segment-chain-id': 'Set the new chain ID, or leave blank to use the next available ID.',
  'segment-chain-type': 'Choose the polymer type of the new chain.',
  'insert-segment': 'Insert an unpositioned, variable-length segment with the chosen bounds and placement.',
  'guide-link': 'Open the Studio guide in another tab without changing this document.',
  'generate-design': 'Submit the current editable workspace version and applied conditions with the shown generation options. Follow the run in the workspace panel.',
  'result-view': 'View a workspace structure or immutable output. Use Continue in the workspace panel to create an editable branch.',
  'download-design': 'Download the selected generated design as a CIF file.',
  'download-all': 'Download all designs from this generation as a ZIP archive.',
  'generation-thinking': 'Choose the model’s low, medium, or high generation effort.',
  'generation-backend': 'Choose f101, f102, ty, or ty3 for the next generation. Each submitted request keeps its chosen backend. Your input and edits stay in this page.',
  'generation-samples': 'Choose how many designs to generate in this request, from one to eight.',
  'generation-seed': 'Set the random seed used for generation. The same seed controls random sampling.',
  'generation-backbone-k': 'Control backbone sampling. Lower K means higher temperature and more variation.',
  'generation-latent-k': 'Control latent sequence sampling. Lower K means higher temperature and more variation.',
  'generation-partial': 'Start from defined input residues for partial diffusion. Expandable segments must first be generated.',
  'partial-diffusion-percent': 'Choose how much of the diffusion trajectory to use. About 70% is a starting point. Higher values change the input more. Defined residues are required.',
};

const menus = {
  'Import options': 'Choose how CIF atoms, assemblies, and saved annotations are imported.',
  Style: 'Change representations and colors without editing the structure.',
  Analyze: 'Find contacts or measure selected atoms without editing the structure.',
  Renderer: 'Choose the molecular renderer, not the computation backend, or inspect its supported commands.',
  Examples: 'Open an annotated example as a new document. This replaces the current view.',
  Charges: 'Inspect or edit formal charges on the selected atoms.',
  Protonation: 'Assign hydrogens and charges for the whole structure at a chosen pH.',
  Bonds: 'Inspect bonds or edit a bond between two selected atoms.',
  'Structure editing': 'Delete selected atoms or renumber residues. Edits can be undone.',
  'Expandable segments': 'Insert a variable-length polymer segment for the model to generate.',
  Objects: 'Show or hide viewer objects without changing the document.',
  Selections: 'Restore a named selection without changing the document.',
  Measurements: 'Inspect saved viewer measurements.',
  Interactions: 'Inspect detected contacts and their endpoints.',
  'Activity log': 'Read recent operations, status messages, and errors.',
  Sampling: 'Adjust sampling temperature and partial diffusion settings.',
};

const helpSelector = Object.keys(help).map((id) => `#${id}`).join(',');

const dialogHelp = {
  cancel: 'Dismiss this dialog without applying its action. The current document stays open.',
  confirm: 'Confirm the action named on this button using the values shown in this dialog.',
};

function describe(control) {
  if (control.matches('label')) {
    const field = control.querySelector('input, select, textarea');
    if (field) return describe(field);
  }
  const keyed = control.closest('[id]');
  if (control.dataset.help) return control.dataset.help;
  if (control.id === 'pick-scope') {
    const picking = control.ownerDocument.getElementById('picking-help')?.textContent.trim();
    return [help['pick-scope'], picking].filter(Boolean).join(' ');
  }
  if (control.id === 'selection-count') return [control.title, help['selection-count']].filter(Boolean).join(' ');
  if (help[control.id]) return help[control.id];
  const wrapper = control.closest(helpSelector);
  if (wrapper) return help[wrapper.id];
  if (control.matches('dialog button') && dialogHelp[control.value]) return dialogHelp[control.value];
  if (control.matches('summary')) return menus[control.textContent.trim()];
  if (control.matches('[data-representation]')) return `Apply the chosen show or hide action using the ${control.dataset.representation} representation. This changes only the view.`;
  if (control.matches('[data-color]')) return `Color the current target by ${control.dataset.color}. This changes only the view.`;
  if (control.matches('[name="representation-action"]')) return 'Choose whether the next representation action adds, hides, or replaces the visible representation.';
  if (control.matches('[name="interaction-type"]')) return 'Include this contact type in the next interaction analysis.';
  if (control.matches('[data-renderer]')) return 'Start this renderer without changing the current document or its editable/read-only state.';
  if (control.matches('.example-load, .example-card')) return `Open this annotated example as a new document. ${control.querySelector('span')?.textContent || ''}`;
  if (control.matches('.chain-role')) return 'Set this chain’s design role. This changes its coordinate and sequence conditions.';
  if (control.matches('.sequence-token')) return control.title || 'Click to toggle residue selection. Drag or Shift-click to select a range.';
  if (control.closest('#annotation-list')) return 'Highlight this applied condition and inspect its saved values. Selection and the draft stay unchanged. Select highlighted members explicitly to use them as the apply scope.';
  if (control.closest('#selection-list')) return 'Replace the active selection with this named selection.';
  if (control.closest('#object-list')) return control.title || 'Show or hide this viewer object without changing the document.';
  if (control.closest('#pair-table')) return 'Select this restraint and highlight both endpoint atoms.';
  if (control.closest('#command-catalog')) return control.querySelector('small')?.textContent;
  if (keyed?.id.startsWith('parse-')) return 'Configure this CIF import setting. These settings affect the next file you open, not the current document.';
  return control.title || null;
}

const selector = `button, input, select, textarea, label, summary, a, [role="tab"], .sequence-token, .condition-list-scope, [data-help], ${helpSelector}`;

export function installHelp(root = document) {
  if (root.documentElement.dataset.studioHelp) return;
  root.documentElement.dataset.studioHelp = 'true';
  const style = root.createElement('style');
  style.textContent = `
    .studio-tooltip {position:fixed;z-index:100000;max-width:min(360px,calc(100vw - 24px));padding:8px 10px;
      border:1px solid #526078;border-radius:6px;background:#182230;color:#fff;
      font:13px/1.45 system-ui,sans-serif;box-shadow:0 3px 12px #0004;pointer-events:none;}
    .studio-tooltip[hidden] {display:none;}
  `;
  root.head.append(style);
  const tooltip = root.createElement('div');
  tooltip.id = 'studio-control-help';
  tooltip.className = 'studio-tooltip';
  tooltip.role = 'tooltip';
  tooltip.hidden = true;
  root.body.append(tooltip);
  let active;
  function hide() {
    if (active) {
      const ids = (active.getAttribute('aria-describedby') || '').split(/\s+/).filter((id) => id && id !== tooltip.id);
      if (ids.length) active.setAttribute('aria-describedby', ids.join(' '));
      else active.removeAttribute('aria-describedby');
    }
    tooltip.hidden = true;
    active = null;
  }
  function show(target) {
    const control = target instanceof Element ? target.closest(selector) : null;
    const text = control && describe(control);
    if (!text) { hide(); return; }
    hide();
    active = control;
    const layer = control.closest('dialog[open], [popover]:popover-open') || root.body;
    layer.append(tooltip);
    tooltip.textContent = text;
    tooltip.hidden = false;
    const ids = (control.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean);
    control.setAttribute('aria-describedby', [...new Set([...ids, tooltip.id])].join(' '));
    const rect = control.getBoundingClientRect();
    tooltip.style.left = `${Math.max(12, Math.min(rect.left, innerWidth - tooltip.offsetWidth - 12))}px`;
    tooltip.style.top = `${Math.max(8, rect.bottom + tooltip.offsetHeight + 12 < innerHeight ? rect.bottom + 6 : rect.top - tooltip.offsetHeight - 6)}px`;
  }
  root.addEventListener('pointerover', (event) => show(event.target));
  root.addEventListener('pointerout', (event) => {
    if (!active?.contains(event.relatedTarget)) hide();
  });
  root.addEventListener('focusin', (event) => show(event.target));
  root.addEventListener('focusout', hide);
  root.addEventListener('keydown', (event) => { if (event.key === 'Escape') hide(); });
  root.addEventListener('scroll', hide, true);
}
