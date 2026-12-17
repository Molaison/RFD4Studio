"""Index-mask round trips and the model's indexed-backbone group invariant."""

import numpy as np
from atomworks.io.utils.ccd import custom_ccd_residues, get_polymerization_atoms
from atomworks.io.utils.standard_annotations import S_SEGMIN
from atomworks.ml.conditions import C_IDX

from .model import C_IDXGRP


def _residue_ids(array):
    categories = array.get_annotation_categories()
    chains = array.chain_iid if "chain_iid" in categories else array.chain_id
    insertions = array.ins_code if "ins_code" in categories else [""] * len(array)
    ids, lookup = [], {}
    for key in zip(chains, array.res_id, insertions, strict=True):
        ids.append(lookup.setdefault(key, len(lookup)))
    return np.asarray(ids, dtype=int), np.asarray(chains)


def indexed_backbone_bonds(array):
    """Actual polymerization bonds with indexed, non-atomized endpoints.

    CCD supplies atom *roles*, not missing bonds. No adjacency is inferred from
    residue numbering, coordinates, chain labels, or a cached molecule ID.
    """
    if array.bonds is None:
        return np.empty((0, 2), dtype=int)
    pairs = array.bonds.as_array()[:, :2].astype(int)
    if not len(pairs):
        return pairs
    with custom_ccd_residues(getattr(array, "_custom_ccd_registry", {})):
        roles = {str(name): get_polymerization_atoms(str(name)) for name in np.unique(array.res_name)}
    leaves = np.array([str(name) == (roles[str(residue)][0] or "")
                       for residue, name in zip(array.res_name, array.atom_name, strict=True)])
    enters = np.array([str(name) == (roles[str(residue)][1] or "")
                       for residue, name in zip(array.res_name, array.atom_name, strict=True)])
    placeholder = S_SEGMIN.mask(array, default="generate")
    leaves |= placeholder
    enters |= placeholder
    indexed = C_IDX.mask(array, default="generate").copy()
    if "atomize" in array.get_annotation_categories():
        indexed &= ~array.atomize
    a, b = pairs.T
    residues, _ = _residue_ids(array)
    backbone = (leaves[a] & enters[b]) | (enters[a] & leaves[b])
    return pairs[backbone & indexed[a] & indexed[b] & (residues[a] != residues[b])]


def _restore_connected_groups(array, groups, defaults, previous_indexed):
    indexed = C_IDX.mask(array, default="generate")
    if "atomize" in array.get_annotation_categories():
        indexed = indexed & ~array.atomize
    restored = indexed & ~previous_indexed
    if not restored.any():
        return
    residues, chains = _residue_ids(array)
    parent = np.arange(int(residues.max(initial=-1)) + 1)

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for a, b in indexed_backbone_bonds(array):
        # Never repair across independent chain/molecule boundaries. The local
        # validator will explain conflicting explicitly bonded input instead.
        if chains[a] == chains[b] and defaults[a] == defaults[b]:
            parent[root(residues[b])] = root(residues[a])
    components = np.array([root(i) for i in residues])
    for component in np.unique(components[restored]):
        members = (components == component) & indexed
        existing = np.unique(groups[members & previous_indexed])
        if not len(existing):
            existing = np.unique(groups[members])
        if len(existing) != 1:
            raise ValueError(
                "Restoring indexed residues would connect independent index groups "
                f"{existing.tolist()} across backbone bonds. Choose one scaffold index group "
                "explicitly, or retain the unindexed boundary."
            )
        # Only restored atoms are reassigned. A shared old group ID elsewhere
        # does not authorize changing a disconnected or still-unindexed region.
        groups[members & restored] = existing[0]


def sync_index_groups(array, preserve_manual_edits=True, *, previous_indexed=None):
    """Split mandatory boundaries; heal only newly restored scaffold membership.

    Keep existing IDs wherever possible, including independent groups. No
    whole-design reset or global union of group labels is used to fix a bridge.
    """
    defaults = C_IDXGRP.default_annotation(array)
    if not preserve_manual_edits or not C_IDXGRP.has_annotation(array):
        groups = defaults.copy()
    else:
        current = C_IDXGRP.annotation(array, default="raise")
        groups = current.copy()
        indexed = C_IDX.mask(array, default="generate")
        used = set(map(int, np.unique(current)))
        next_id = 0
        for group in np.unique(current):
            members = current == group
            partitions = np.unique(defaults[members])
            preferred = np.unique(defaults[members & indexed])
            keep = preferred[0] if len(preferred) else partitions[0]
            for partition in partitions:
                if partition == keep:
                    continue
                while next_id in used:
                    next_id += 1
                if next_id > np.iinfo(np.int16).max:
                    raise ValueError("No available int16 index-group ID for this split.")
                groups[members & (defaults == partition)] = next_id
                used.add(next_id)
    if previous_indexed is not None:
        _restore_connected_groups(array, groups, defaults, previous_indexed)
    C_IDXGRP.set_annotation(array, groups)


def edit_index_conditioning(array, indices, enabled, _value):
    """Capture the old index state inside the existing undoable mutation."""
    previous = C_IDX.mask(array, default="generate").copy()
    if not C_IDXGRP.has_annotation(array):
        C_IDXGRP.set_annotation(array, C_IDXGRP.default_annotation(array))
    indexed = previous.copy()
    indexed[indices] = not enabled  # Studio's index action means *unindexed*.
    C_IDX.set_annotation(array, indexed)
    sync_index_groups(array, previous_indexed=previous)


def validate_backbone_index_groups(array):
    """Read-only, pre-model counterpart of backbone_bond_index_group."""
    # Scientific default generation can materialize derived identity metadata.
    candidate = array.copy()
    pairs = indexed_backbone_bonds(candidate)
    groups = C_IDXGRP.annotation(candidate, default="generate")
    bad = pairs[groups[pairs[:, 0]] != groups[pairs[:, 1]]]
    if not len(bad):
        return []
    a, b = bad[0]
    return [{
        "severity": "error", "check": "backbone_bond_index_group",
        "message": f"Backbone-bonded {candidate.chain_id[a]}{candidate.res_id[a]}-"
        f"{candidate.chain_id[b]}{candidate.res_id[b]} have different index groups "
        f"({groups[a]}, {groups[b]}): {len(bad)} conflicting backbone bond(s). "
        "Use one index group for the continuous indexed scaffold; independent groups "
        "must not hide an actual indexed backbone bond.",
    }]
