"""User-facing RFD4 condition semantics, without an inference-runtime dependency."""

from .condition_contract import CONDITION_DEFINITIONS_BY_NAME


# Entries describe the existing contract, not new model restrictions or defaults.
_GUIDANCE = {
    "sequence": (
        "Fix the selected residues to their current identities; coordinates remain independent.",
        "The masked identity <M> leaves sequence unspecified.",
        "Expand to complete residues and capture their current residue names.",
        "Model preprocessing expands fixed identities into sequence-probability channels. Removing C_SEQ alone does not remove existing probability constraints.",
    ),
    "coordinate": (
        "Provide absolute atom-coordinate targets in angstroms.",
        "NaN means no absolute target, not a target at the origin.",
        "Use selected atoms with three finite coordinate components.",
        "Sets coordinate group 0 and can discard saved internal targets. Fixed non-backbone atoms can also force sequence identity during preprocessing.",
    ),
    "index": (
        "Control whether residues retain a global sequence index.",
        "The scientific default is True (indexed). Studio's enabled action is inverted: it writes False (unindexed).",
        "Expand to complete residues; explain the actual indexed/unindexed action.",
        "Index-group synchronization can split or renumber groups beyond the directly selected atoms.",
    ),
    "n_terminus": (
        "Mark a polymer residue as an N terminus.",
        "The scientific default is derived from polymer chain starts, not uniformly False.",
        "Use complete polymer residues; this editor is normally hidden.",
        "A terminus flag does not itself establish protonation or alter the bond graph.",
    ),
    "c_terminus": (
        "Mark a polymer residue as a C terminus.",
        "The scientific default is derived from polymer chain ends, not uniformly False.",
        "Use complete polymer residues; this editor is normally hidden.",
        "A terminus flag does not itself add terminal atoms or establish protonation.",
    ),
    "hotspot": (
        "Request contact involvement at selected atoms, not a specified atom-pair restraint.",
        "False supplies no hotspot condition; it does not prohibit contact.",
        "Keep the explicitly selected atom domain; no donor or aromatic typing is required.",
        "Selecting a residue is a batch selection, not evidence that every atom is a contact center.",
    ),
    "rasa": (
        "Request an atom-level relative solvent-accessibility category.",
        "0/UNSPECIFIED supplies no accessibility condition.",
        "Keep the selected atoms; the desired category need not match their current exposure.",
        "This is atom-level, including ligand atoms, not a residue-level SASA target or a hydrophobic-contact condition.",
    ),
    "hbond": (
        "Request a hydrogen-bond donor or acceptor role at a heavy atom.",
        "0/NONE supplies no condition; it does not prohibit hydrogen bonding.",
        "Current-chemistry candidates use RDKit Lipinski SMARTS on a qualified represented graph; choose explicitly when multiple sites qualify.",
        "Typing is a disclosed authoring aid, not a replacement for RFD4 training rules. No existing partner or geometry is required. BOTH exists in the enum but current Studio validation rejects it. Unresolved microstates remain unknown.",
    ),
    "pistack": (
        "Request pi-stacking involvement for atoms of a complete certified aromatic ring.",
        "False supplies no pi-stacking condition; it does not prohibit stacking.",
        "Locate complete simple aromatic rings from residue, ligand or partial-atom input; multiple candidates require an explicit choice.",
        "The model stores atom flags, not ring IDs, partner IDs or parallel/T-shaped geometry. Unsupported fused systems remain unknown; a current non-aromatic residue does not prohibit future aromatic design.",
    ),
    "pication": (
        "Request an aromatic or cation role in a pi-cation interaction.",
        "0/NONE supplies no condition.",
        "Use certified complete simple aromatic rings or explicitly positively charged atoms. BOTH must qualify for both roles.",
        "The referenced modern model has separate aromatic/cation channels. No partner is specified. Ionizable does not mean currently charged; unsupported fused systems or microstates remain unknown.",
    ),
    "saltbridge": (
        "Request salt-bridge involvement with a positive or negative atom role.",
        "0/NONE supplies no condition, rather than forbidding a salt bridge.",
        "The conservative current-chemistry rule uses explicit nonzero formal atom charges, not a charge inferred from residue names.",
        "In the reviewed external model version, nonzero roles collapse to one binary input channel; the enum does not independently enforce a signed partner-pair restraint.",
    ),
    "hydrophobic": (
        "Request hydrophobic-contact involvement at selected atoms.",
        "False supplies no contact condition.",
        "The conservative current-chemistry rule accepts neutral carbon with a nonempty, exclusively carbon/hydrogen neighborhood.",
        "This disclosed subset is not all possible hydrophobic chemistry and is not a RASA condition. Custom atom hints remain available without claiming chemical verification.",
    ),
    "metal_coord": (
        "Request metal-coordination involvement as metal or coordinating atom.",
        "0/NONE supplies no condition.",
        "Identify metal elements, or conservatively neutral/anionic N/O/S Lipinski acceptors without existing metal bonds.",
        "This does not determine oxidation state, coordination number, partner or geometry. Organometallic chemistry remains unknown. In the reviewed external model version, nonzero roles share a binary channel.",
    ),
    "secondary_structure": (
        "Request a protein residue secondary-structure state.",
        "0/NONE leaves the secondary structure unspecified.",
        "Expand to complete protein residues; the target need not match current DSSP assignments.",
        "Helix/sheet/loop are protein states, not ligand or nucleic-acid classifications. Unknown residue types are not silently classified.",
    ),
    "index_group": (
        "Group tokens with known relative sequence-index offsets, not relative coordinates.",
        "Scientific defaults derive from molecules and indexed/unindexed runs. Studio uses -1 for an explicitly unassigned group.",
        "Preserve the true token domain: polymer residues and atomized ligand atoms need not have the same granularity.",
        "Index updates can split/renumber groups; model batches use int16 IDs. Group deletion affects the whole group, not just picked atoms.",
    ),
    "cath_label": (
        "Provide a protein CATH C/A/T fold label at residue level, often applied across a chain.",
        "x.x.x.x is null conditioning.",
        "Use protein residues and labels from the existing model vocabulary; store C.A.T.x.",
        "Do not infer the desired fold from current structure. This is not an unrestricted fourth-level H code or a global one-value-per-design field.",
    ),
    "internal_coordinate": (
        "Preserve a coordinate group's internal shape without fixing its placement or orientation relative to other groups.",
        "NaN is an unset payload. Positive coordinate-group membership, not payload presence, determines internal conditioning.",
        "Use atoms with finite current coordinates; the operation creates a group and clears their absolute targets.",
        "Featurization may materialize the payload later. Membership changes can discard saved whole-group targets; fixed non-backbone atoms can force sequence identity.",
    ),
    "chain_centroid": (
        "Set a per-chain centroid target in angstroms, broadcast to every atom in the chain.",
        "NaN/None means no target; zero xyz is an explicit origin target.",
        "Expand to complete chains; supply three finite coordinates, not a target inferred without consent.",
        "The reviewed external RFD4 version requires all design chains to have centroids or none. This version-dependent invariant is not fully checked by Studio's local mutation; chains need not share the same xyz.",
    ),
    "coordinate_group": (
        "Group atoms with known relative coordinates.",
        "-1 is unknown, 0 is absolute conditioning, positive IDs are internal groups (maximum 32767).",
        "Keep the chosen atom sets; group 0 is managed through absolute-coordinate conditioning.",
        "Membership changes can clear saved targets across the affected group. Do not split intentionally disconnected fragments merely because their chemical graph is disconnected.",
    ),
    "na_ss_state": (
        "Request a nucleic-acid residue to be paired or explicitly unpaired.",
        "0/UNSPECIFIED is unset; LOOP means explicitly unpaired.",
        "Expand to complete nucleic-acid residues; PAIR does not select a partner.",
        "Partners belong to the separate two-body C_BP condition. The reviewed external featurizer can reset this state if C_BP is absent; a successful local edit does not prove the state reaches that backend unchanged.",
    ),
}


def condition_guidance(name, definition=None):
    """Return JSON-safe help for every registered editable condition and alias."""
    definition = definition or CONDITION_DEFINITIONS_BY_NAME.get(name)
    if definition is None:
        raise ValueError(f"Unsupported condition: {name}")
    key = definition.key
    if key.startswith("sequence_probability_"):
        identity = definition.option_label or key.removeprefix("sequence_probability_").upper()
        summary = f"Supply an input sequence probability for {identity}; this is not generated-sequence confidence."
        default = "NaN/unset is unspecified; explicit 0 excludes this identity and remains an active condition."
        selection = "Expand to whole residues; positive mass must match their polymer type and specified total mass must not exceed one."
        caveats = (
            "Unspecified identities retain the remaining mass, without automatic uniform redistribution. "
            "C_SEQ expands fixed canonical identities into 28 explicit one-hot channels (noncanonical fixed identities into 28 zeros). "
            "Those input conditions survive generated CIF export. Removing C_SEQ alone preserves old probability constraints."
        )
        values = {"minimum": 0.0, "maximum": 1.0, "unset": None, "identity": identity}
    else:
        summary, default, selection, caveats = _GUIDANCE[key]
        values = {member.name: member.value for member in definition.enum_values}
        if not values:
            values = {"kind": definition.kind}
    return {
        "summary": summary,
        "scope": definition.level.value,
        "values": values,
        "default_meaning": default,
        "selection_rule": selection,
        "caveats": [caveats],
    }
