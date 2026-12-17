"""Describe saved RFD4 inputs without running or changing model preprocessing."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

import numpy as np
from atomworks.constants import (
    DNA_BACKBONE_ATOM_NAMES,
    PROTEIN_BACKBONE_ATOM_NAMES,
    RNA_BACKBONE_ATOM_NAMES,
    STANDARD_AA,
    STANDARD_RNA,
)
from atomworks.enums import ChainType
from atomworks.ml.conditions import C_CRD, C_IDX, C_SEQ
from biotite.structure import get_residue_starts

from .condition_contract import CONDITION_DEFINITIONS_BY_NAME
from .condition_guidance import _GUIDANCE, condition_guidance
from .model import C_CRDGRP, C_IDXGRP
from .sequence_probability import SEQUENCE_PROBABILITY_CONDITIONS


_FACT_CONDITIONS = {
    "sequence", "coordinate", "internal_coordinate", "coordinate_group", "index", "index_group",
}
_INCOMPATIBLE = object()


def _json_value(value):
    if isinstance(value, np.ndarray):
        return [_json_value(item) for item in value]
    if isinstance(value, np.generic):
        return _json_value(value.item())
    if isinstance(value, float) and not np.isfinite(value):
        return None
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return value


def _backbone(array, categories):
    backbone = np.zeros(len(array), dtype=bool)
    classified = []
    for kind, chain_types, names in (
        ("protein", ChainType.get_proteins(), PROTEIN_BACKBONE_ATOM_NAMES),
        ("rna", (ChainType.RNA,), RNA_BACKBONE_ATOM_NAMES),
        ("dna", (ChainType.DNA,), DNA_BACKBONE_ATOM_NAMES),
    ):
        if f"is_{kind}_backbone" in categories:
            backbone |= array.get_annotation(f"is_{kind}_backbone")
            classified.append(True)
        elif f"is_{kind}" in categories:
            backbone |= array.get_annotation(f"is_{kind}") & np.isin(array.atom_name, names)
            classified.append(True)
        elif "chain_type" in categories:
            backbone |= np.isin(array.chain_type, chain_types) & np.isin(array.atom_name, names)
            classified.append(True)
        else:
            classified.append(False)
    return backbone, np.ones(len(array), dtype=bool) if all(classified) else backbone.copy()


def _coverage_key(mask, atom_names, backbone, backbone_known):
    """Return every coverage meaning supported by the represented atoms."""
    meanings = set()
    if mask.all():
        meanings.add(("all",))
    if not mask.any():
        meanings.add(("none",))
    if backbone_known.all():
        if np.array_equal(mask, backbone):
            meanings.add(("backbone_only",))
        if np.array_equal(mask, ~backbone):
            meanings.add(("nonbackbone_only",))
    if not meanings:
        meanings.add(("subset", tuple(sorted(str(name) for name in atom_names[mask]))))
    return frozenset(meanings)


def _coverage_kind(key):
    for kind in ("all", "none", "backbone_only", "nonbackbone_only", "subset"):
        if any(meaning[0] == kind for meaning in key):
            return kind


def _group_coverage_key(groups, atom_names, backbone, backbone_known, reserved=(), ignored=()):
    return tuple(
        (int(group), _coverage_key(groups == group, atom_names, backbone, backbone_known))
        for group in sorted(({int(group) for group in np.unique(groups)} | set(reserved)) - set(ignored))
    )


def _intersect_keys(first, second):
    """Keep only meanings shared by the complete row, including ambiguous residues."""
    if isinstance(first, frozenset) and isinstance(second, frozenset):
        common = first & second
        return common if common else _INCOMPATIBLE
    if isinstance(first, tuple) and isinstance(second, tuple):
        if len(first) != len(second):
            return _INCOMPATIBLE
        common = tuple(_intersect_keys(old, new) for old, new in zip(first, second, strict=True))
        return _INCOMPATIBLE if any(item is _INCOMPATIBLE for item in common) else common
    return first if first == second else _INCOMPATIBLE


def _condition_membership(
    details, atom_residues, residue_labels, atom_labels, chain_labels, bounds, atom_names, backbone, backbone_known,
):
    per_residue = [dict() for _ in residue_labels]
    for entry in details:
        name = entry["name"]
        if name in _FACT_CONDITIONS or name.startswith("sequence_probability_"):
            continue
        definition = CONDITION_DEFINITIONS_BY_NAME.get(name)
        scope = entry.get("level", definition.level.value if definition is not None else "unknown")
        for value in entry["values"]:
            stored_value = value.get("value", True if definition and definition.kind == "mask" else value["label"])
            members = defaultdict(list)
            indices = value.get("atom_indices", [])
            for atom in indices:
                members[int(atom_residues[atom])].append(atom)
            pair_labels = [" -- ".join(atom_labels[atom] for atom in indices)] if entry["unit"] == "pairs" else []
            for residue, atoms in members.items():
                start, stop = bounds[residue:residue + 2]
                section = slice(start, stop)
                covered = np.zeros(stop - start, dtype=bool)
                covered[np.asarray(atoms) - start] = True
                condition = per_residue[residue].setdefault(
                    name,
                    {"name": name, "label": entry["label"], "scope": scope, "unit": entry["unit"],
                     "values": [], "target_labels": []},
                )
                if pair_labels:
                    labels = pair_labels
                elif scope == "chain":
                    labels = list(dict.fromkeys(str(chain_labels[atom]) for atom in atoms))
                elif scope == "residue":
                    labels = [residue_labels[residue]]
                else:
                    labels = [atom_labels[atom] for atom in atoms]
                condition["values"].append({
                    "label": value["label"], "value": _json_value(stored_value),
                    "count": len(labels), "target_labels": labels,
                    "_coverage_key": _coverage_key(
                        covered, atom_names[section], backbone[section], backbone_known[section],
                    ),
                })
                condition["target_labels"].extend(labels)
    for conditions in per_residue:
        for condition in conditions.values():
            condition["target_labels"] = list(dict.fromkeys(condition["target_labels"]))
            condition["count"] = len(condition["target_labels"])
    return per_residue


def _merge_records(destination, incoming, keys):
    lookup = {tuple(str(record[key]) for key in keys): record for record in destination}
    for record in incoming:
        key = tuple(str(record[field]) for field in keys)
        if key not in lookup:
            destination.append(record)
            lookup[key] = record
            continue
        existing = lookup[key]
        existing["count"] += record["count"]
        existing["target_labels"].extend(record["target_labels"])


def _merge_row(previous, current):
    previous["atom_indices"].extend(current["atom_indices"])
    previous["residue_count"] += current["residue_count"]
    if previous["kind"] == "residues":
        for key in ("minimum", "maximum", "realized"):
            previous["length"][key] += current["length"][key]
    elif previous["length"]["realized"] is not None:
        previous["length"]["realized"] += current["length"]["realized"]
    for key in ("absolute_atoms", "internal_atoms", "unconditioned_atoms", "total_atoms", "source_finite_atoms"):
        previous["coordinates"][key] += current["coordinates"][key]
    previous["coordinates"]["target_atom_names"].extend(current["coordinates"]["target_atom_names"])
    for key in ("specified_residues", "probability_residues", "dependent_residues"):
        previous["sequence"][key] += current["sequence"][key]
    previous["sequence"]["targets"].extend(current["sequence"]["targets"])
    _merge_records(previous["sequence"]["probabilities"], current["sequence"]["probabilities"], ("identity", "value"))
    for old, new in zip(previous["conditions"], current["conditions"], strict=True):
        old["target_labels"].extend(new["target_labels"])
        _merge_records(old["values"], new["values"], ("label", "value"))
        old["count"] += new["count"]


def build_design_semantics(array, sequence, condition_details) -> dict[str, Any]:
    """Return ordered rows of coordinate, identity, indexing and condition facts.

    Membership is indexed once by residue. Only residue-local slices are read
    while building rows; the input array and supplied summary objects stay read-only.
    """
    notes = [
        "These are saved input conditions, not a simulation of all model preprocessing.",
        "Coordinate targets and contact conditions do not guarantee unchanged output atoms or satisfied contacts.",
        "A displayed input identity or finite source coordinate alone is not a sequence or coordinate condition.",
        "Sequence design eligibility uses the reviewed default amino-acid/RNA vocabulary. The actual model token "
        "configuration and tokenization can impose additional requirements and are not known from this array.",
        "Specified, probability and dependent residue counts overlap. Do not add them to infer a generated or designable range.",
        "Coordinate atom counts partition only the atoms represented in this array, not a complete chemical structure. "
        "Coordinate mode partial means partial atom coverage, independently of the global partial-diffusion option.",
    ]
    result = {"schema": "rfd4.design-semantics.v1", "rows": [],
              "totals": {"rows": 0, "residues": 0, "segment_minimum": 0, "segment_maximum": 0}, "notes": notes}
    if not len(array):
        return result
    categories = set(array.get_annotation_categories())
    bounds = get_residue_starts(array, add_exclusive_stop=True)
    starts = bounds[:-1]
    atom_residues = np.repeat(np.arange(len(starts)), np.diff(bounds))
    chains = array.get_annotation("chain_iid" if "chain_iid" in categories else "chain_id")
    insertions = array.ins_code if "ins_code" in categories else np.full(len(array), "")
    residue_labels = [f"{chains[start]}:{int(array.res_id[start])}{str(insertions[start]).strip()}" for start in starts]
    atom_labels = [
        f"{residue_labels[int(residue)]} {array.res_name[atom]} {array.atom_name[atom]}"
        for atom, residue in enumerate(atom_residues)
    ]
    backbone, backbone_known = _backbone(array, categories)
    membership = _condition_membership(
        condition_details, atom_residues, residue_labels, atom_labels, chains,
        bounds, array.atom_name, backbone, backbone_known,
    )
    segment_items = {}
    for chain in sequence:
        for item in chain["items"]:
            if item["kind"] == "segment":
                residues = dict.fromkeys(int(atom_residues[atom]) for atom in item["atom_indices"])
                for residue in residues:
                    segment_items[residue] = item

    absolute_values = C_CRD.annotation(array, default="generate")
    absolute = np.isfinite(absolute_values).all(axis=1)
    incomplete_absolute = ~absolute & ~np.isnan(absolute_values).all(axis=1)
    groups = C_CRDGRP.annotation(array, default="generate")
    internal = groups > 0
    overlap = absolute & internal
    internal = internal & ~absolute
    coordinate_conditioned = absolute | internal
    indexed = np.asarray(C_IDX.annotation(array, default="generate"), dtype=bool)
    if C_IDXGRP.has_annotation(array) or "molecule_iid" in categories:
        index_groups = C_IDXGRP.annotation(array, default="generate")
    else:
        index_groups = None
        notes.append("Index-group defaults require molecule information that is absent; groups are not inferred.")
    identities = C_SEQ.annotation(array, default="generate")
    specified = C_SEQ.mask_from_annotation(identities)
    finite_source = np.isfinite(array.coord).all(axis=1)
    dependent = coordinate_conditioned & ~backbone & backbone_known
    atomized = array.atomize.astype(bool) if "atomize" in categories else np.zeros(len(array), dtype=bool)
    context = (array.is_in_context_conditioning.astype(bool)
               if "is_in_context_conditioning" in categories else np.zeros(len(array), dtype=bool))
    if "is_in_context_conditioning" not in categories:
        notes.append("No explicit context-conditioning mask is stored; context or generated-output membership is not inferred.")

    probability_channels = []
    for condition in SEQUENCE_PROBABILITY_CONDITIONS:
        if condition.has_annotation(array):
            values = condition.annotation(array, default="raise")
            probability_channels.append((condition.token_name, values, condition.mask_from_annotation(values)))
    if probability_channels:
        notes.append("Sequence probabilities are input constraints: explicit 0 differs from unset. Matching channels are "
                     "subsumed by an exact identity; their original stored values are retained in the document.")
    guidance = {}
    rows = result["rows"]
    previous_key = None
    previous_residue = None
    row_start_label = None
    seen_segments = set()
    for residue, (start, stop) in enumerate(zip(starts, bounds[1:], strict=True)):
        start, stop = int(start), int(stop)
        section = slice(start, stop)
        local_names = array.atom_name[section]
        local_backbone = backbone[section]
        local_backbone_known = backbone_known[section]

        def coverage(mask):
            return _coverage_key(mask, local_names, local_backbone, local_backbone_known)

        total_atoms = stop - start
        row_notes = []
        segment = segment_items.get(residue)
        is_segment = segment is not None
        realized = not is_segment or bool(segment["realized"])
        residue_count = int(realized)
        if is_segment:
            segment_id = segment["atom_indices"][0] if realized else start
            if segment_id not in seen_segments:
                result["totals"]["segment_minimum"] += int(segment["minimum"])
                result["totals"]["segment_maximum"] += int(segment["maximum"])
                seen_segments.add(segment_id)
            length = {"minimum": int(segment["minimum"]), "maximum": int(segment["maximum"]),
                      "realized": 1 if realized else None}
        else:
            segment_id = None
            length = {"minimum": 1, "maximum": 1, "realized": 1}
        n_absolute, n_internal = int(absolute[section].sum()), int(internal[section].sum())
        n_unconditioned = total_atoms - n_absolute - n_internal
        coordinate_mode = (
            "absolute" if n_absolute == total_atoms else "internal" if n_internal == total_atoms
            else "none" if n_unconditioned == total_atoms else "partial"
        )
        local_groups = [int(group) for group in np.unique(groups[section]) if group > 0]
        if overlap[section].any():
            row_notes.append("Some atoms have both absolute targets and internal-group membership. They are counted "
                             "once as absolute; this conflict needs validation.")
        if incomplete_absolute[section].any():
            row_notes.append("Incomplete or nonfinite absolute targets are not counted as valid coordinate targets.")
        if ((groups[section] == 0) != absolute[section]).any():
            row_notes.append("Stored coordinate group 0 and valid absolute targets disagree.")
        if (coordinate_conditioned[section] & ~backbone_known[section]).any():
            row_notes.append("Backbone classification is unavailable, so coordinate-related identity dependence is unknown.")
        if n_internal:
            row_notes.append("Positive coordinate-group membership supplies internal conditioning even without a saved "
                             "payload. Each group has its own relative shape; relative placement and orientation between "
                             "different groups are not fixed by these conditions.")
        indexing_state = "indexed" if indexed[section].all() else "unindexed" if not indexed[section].any() else "mixed"
        local_index_groups = [int(group) for group in np.unique(index_groups[section])] if index_groups is not None else []
        local_specified = specified[section]
        target_names = list(dict.fromkeys(str(value) for value in identities[section][local_specified]))
        exact = bool(local_specified.all() and len(target_names) == 1)
        mixed = bool(local_specified.any() and not exact)
        if mixed:
            row_notes.append("Exact sequence target values or membership vary within this residue.")
        dependencies = []
        if (coordinate_conditioned[section] & ~backbone_known[section]).any():
            dependencies.append("Coordinate-related identity eligibility is unresolved because backbone classification is unavailable.")
            mixed = True
        if dependent[section].any():
            dependencies.append("Non-backbone coordinate targets require a token identity. Existing sequence targets "
                                "take precedence for allowed types; otherwise newly required identities use the input residue.")
        if atomized[section].any():
            dependencies.append("Explicitly atomized tokens require their represented identities.")
        if not is_segment and str(array.res_name[start]) not in (*STANDARD_AA, *STANDARD_RNA):
            dependencies.append("This residue is outside the reviewed default amino-acid/RNA design vocabulary. "
                                "The default requires its input identity; eligibility under other token configurations is unknown.")
            if exact and target_names[0] != str(array.res_name[start]):
                mixed = True
                row_notes.append("The explicit sequence target differs from the input identity of a type outside the default "
                                 "design vocabulary. Its treatment depends on model token configuration.")
        if context[section].any():
            dependencies.append("Explicit context tokens are excluded from generated output by the model emit masks.")
            row_notes.append(
                ("All" if context[section].all() else "Some") + " represented atoms are explicitly marked as context. "
                "Coordinate conditioning alone does not establish this status."
            )
        probability_records = []
        probability_signature = []
        has_probability = False
        for identity, values, masks in probability_channels:
            active = masks[section]
            if not active.any():
                continue
            has_probability = True
            active_values = values[section][active]
            channel_values = list(dict.fromkeys(_json_value(value) for value in active_values))
            conflict = exact and not np.isclose(active_values, float(target_names[0] == identity)).all()
            redundant = exact and active.all() and not conflict
            if redundant:
                continue
            probability_signature.append((
                identity, coverage(active), tuple(sorted(
                    (str(value), coverage(active & (
                        ~np.isfinite(values[section]) if value is None else values[section] == value
                    ))) for value in channel_values
                )),
            ))
            if not active.all() or len(channel_values) != 1:
                mixed = True
                if "Probability values or membership vary within this residue." not in row_notes:
                    row_notes.append("Probability values or membership vary within this residue.")
            if conflict:
                mixed = True
                if "Stored probabilities conflict with the exact sequence target." not in row_notes:
                    row_notes.append("Stored probabilities conflict with the exact sequence target.")
            elif local_specified.any():
                expected = (identities[section] == identity).astype(float)
                if (local_specified & active & ~np.isclose(values[section], expected)).any():
                    mixed = True
                    if "Stored probabilities conflict with the exact sequence target." not in row_notes:
                        row_notes.append("Stored probabilities conflict with the exact sequence target.")
            for value in channel_values:
                probability_records.append({"identity": str(identity), "value": value, "count": residue_count,
                                            "target_labels": [residue_labels[residue]]})
                if value is None or value < 0 or value > 1:
                    row_notes.append(f"Invalid stored probability for {identity}; no corrected value is inferred.")
        if has_probability and dependencies and not exact:
            mixed = True
            row_notes.append("Probability constraints coexist with identity dependencies; preprocessing must resolve compatibility.")
        has_dependencies = bool(dependencies)
        if has_dependencies and (context[section].any() and not context[section].all()):
            mixed = True
        sequence_mode = (
            "mixed" if mixed else "specified" if exact else "dependent" if has_dependencies
            else "probability" if probability_records else "design"
        )
        conditions = sorted(membership[residue].values(), key=lambda condition: condition["name"])
        for condition in conditions:
            name = condition["name"]
            if name not in guidance:
                definition = CONDITION_DEFINITIONS_BY_NAME.get(name)
                guidance[name] = (
                    condition_guidance(name, definition)
                    if definition is not None and definition.key in _GUIDANCE else None
                )
            help_text = guidance[name]
            if help_text:
                row_notes.extend(help_text["caveats"])
            else:
                row_notes.append(f"The stored {name} condition is shown without inferring unsupported model behavior.")
        row = {
            "id": f"rfd4-{start}", "chain_id": str(chains[start]), "label": residue_labels[residue],
            "kind": "segment" if is_segment else "residues", "atom_indices": list(range(start, stop)),
            "residue_count": residue_count, "length": length,
            "indexing": {"state": indexing_state, "groups": local_index_groups},
            "coordinates": {
                "mode": coordinate_mode, "absolute_atoms": n_absolute, "internal_atoms": n_internal,
                "coverage_kind": _coverage_kind(coverage(coordinate_conditioned[section])),
                "unconditioned_atoms": n_unconditioned, "total_atoms": total_atoms,
                "internal_groups": local_groups, "source_finite_atoms": int(finite_source[section].sum()),
                "target_atom_names": list(dict.fromkeys(
                    str(name) for name in array.atom_name[section][absolute[section] | internal[section]]
                )),
            },
            "sequence": {
                "mode": sequence_mode, "specified_residues": int(local_specified.any()) * residue_count,
                "probability_residues": int(has_probability) * residue_count,
                "dependent_residues": int(has_dependencies) * residue_count,
                "targets": [f"{residue_labels[residue]} {name}" for name in target_names] + (
                    [f"{residue_labels[residue]} {array.res_name[start]} (represented identity dependency)"]
                    if has_dependencies and not exact else []
                ),
                "dependencies": dependencies, "probabilities": probability_records,
            },
            "conditions": conditions, "notes": list(dict.fromkeys(row_notes)),
        }
        condition_key = tuple(
            (condition["name"], condition["scope"], condition["unit"], tuple(sorted(
                (
                    (value["label"], str(value["value"]), value["_coverage_key"],
                     tuple(value["target_labels"]) if condition["unit"] == "pairs" else ())
                    for value in condition["values"]
                ),
                key=lambda value: (value[0], value[1], tuple(sorted(value[2])), value[3]),
            ))) for condition in conditions
        )
        coordinate_key = (
            coverage(absolute[section]), coverage(internal[section]),
            _group_coverage_key(
                groups[section], local_names, local_backbone, local_backbone_known, reserved=(0,), ignored=(-1,),
            ),
        )
        index_group_key = (
            _group_coverage_key(index_groups[section], local_names, local_backbone, local_backbone_known)
            if index_groups is not None else ()
        )
        mixed_identity_key = tuple(
            (name, coverage(local_specified & (identities[section] == name))) for name in sorted(target_names)
        ) if mixed else ()
        key = (
            str(chains[start]), str(array.chain_id[start]), is_segment, segment_id, indexing_state,
            index_group_key, coverage(indexed[section]),
            coordinate_key, sequence_mode, mixed_identity_key, tuple(dependencies), tuple(probability_signature),
            condition_key, tuple(row["notes"]), coverage(context[section]), coverage(atomized[section]),
        )
        contiguous = (
            previous_residue is not None
            and int(array.res_id[start]) == int(array.res_id[previous_residue]) + 1
            and not str(insertions[start]).strip()
            and not str(insertions[previous_residue]).strip()
        )
        common_key = _intersect_keys(previous_key, key) if rows and contiguous and realized else _INCOMPATIBLE
        if common_key is not _INCOMPATIBLE:
            _merge_row(rows[-1], row)
            rows[-1]["label"] = f"{row_start_label} - {residue_labels[residue]}"
            key = common_key
        else:
            rows.append(row)
            row_start_label = residue_labels[residue]
        previous_key, previous_residue = key, start
        result["totals"]["residues"] += residue_count
    for row in rows:
        coordinates = row["coordinates"]
        total_atoms = coordinates["total_atoms"]
        coordinates["mode"] = (
            "absolute" if coordinates["absolute_atoms"] == total_atoms
            else "internal" if coordinates["internal_atoms"] == total_atoms
            else "none" if coordinates["unconditioned_atoms"] == total_atoms else "partial"
        )
        atoms = row["atom_indices"]
        coordinates["coverage_kind"] = _coverage_kind(_coverage_key(
            coordinate_conditioned[atoms], array.atom_name[atoms], backbone[atoms], backbone_known[atoms],
        ))
        coordinates["target_atom_names"] = list(dict.fromkeys(coordinates["target_atom_names"]))
        absolute_targets = []
        unconditioned_targets = []
        group_targets = defaultdict(list)
        for atom in row["atom_indices"]:
            if absolute[atom]:
                absolute_targets.append(atom_labels[atom])
            elif internal[atom]:
                group_targets[int(groups[atom])].append(atom_labels[atom])
            else:
                unconditioned_targets.append(atom_labels[atom])
        coordinates["absolute_target_labels"] = absolute_targets
        coordinates["internal_target_groups"] = [
            {"group": group, "target_labels": group_targets[group]} for group in sorted(group_targets)
        ]
        coordinates["unconditioned_target_labels"] = unconditioned_targets
        for condition in row["conditions"]:
            condition["target_labels"] = list(dict.fromkeys(condition["target_labels"]))
            condition["count"] = len(condition["target_labels"])
            for value in condition["values"]:
                value.pop("_coverage_key", None)
                value["target_labels"] = list(dict.fromkeys(value["target_labels"]))
                value["count"] = len(value["target_labels"])
            if condition["unit"] == "groups":
                condition["count"] = len(condition["values"])
    result["totals"]["rows"] = len(rows)
    return result
