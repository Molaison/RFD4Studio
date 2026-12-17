"""Resolve a proposed edit on a clone; the current document is never mutated."""
from __future__ import annotations

import copy
from typing import Any

import numpy as np

from atomworks_studio_editing.contracts import DocumentRevisionConflictError


def _condition_state(document):
    """Snapshot values and effective masks, including normally hidden payloads.

    Call only on a private clone: generating scientific defaults may lazily add
    derived annotations. Summaries supply display counts, never change detection.
    """
    details = {entry["name"]: entry for entry in document.annotation_details()}
    states = {}
    for definition in document.condition_provider.definitions:
        if not definition.visible:
            details.update({entry["name"]: entry for entry in document.annotation_details(definition.key)})
        condition = definition.condition
        values = np.asarray(condition.annotation(document.array, default="generate")).copy()
        mask = np.asarray(
            definition.active_mask(document.array) if definition.active_mask is not None
            else condition.mask(document.array, default="generate"), dtype=bool,
        ).copy()
        if definition.invert_mask:
            mask = ~mask
        states[definition.key] = {
            "values": values, "mask": mask,
            "count": details.get(definition.key, {}).get("count", 0),
            "label": details.get(definition.key, {}).get("label", definition.label),
            "unit": definition.count_unit,
        }
    return states


def _changed_indices(before, after):
    """Compare exactly per atom; repeated NaNs are unset, not changed targets."""
    previous, current = before["values"], after["values"]
    equal = previous == current
    if np.issubdtype(previous.dtype, np.inexact) and np.issubdtype(current.dtype, np.inexact):
        equal |= np.isnan(previous) & np.isnan(current)
    if equal.ndim > 1:
        equal = np.all(equal, axis=tuple(range(1, equal.ndim)))
    return np.flatnonzero(~equal | (before["mask"] != after["mask"])).astype(int).tolist()


def preview_condition_edit(document, endpoint: str, payload: dict, revision: int,
                           operations: dict, resolve_targets, *, mode="current-chemistry",
                           choices=None) -> dict[str, Any]:
    if document.revision != revision:
        raise DocumentRevisionConflictError(revision, document.revision)
    effective = copy.deepcopy(payload)
    effective["expected_revision"] = revision
    records = []
    notes = []
    candidates: set[int] = set()
    targets: set[int] = set()
    baseline = document.clone()
    before = _condition_state(baseline)
    clone = document.clone()

    def resolve(edit):
        name = edit["condition"]
        definition = clone.condition_provider.definitions_by_name[name]
        picked = clone.resolve_indices(edit.get("atom_indices", []), edit.get("scope", "atom")).tolist()
        selected = clone._condition_indices(name, edit.get("atom_indices", []), edit.get("scope", "atom"))
        candidate = selected.tolist()
        key = f"{len(records)}:{name}"
        result = resolve_targets(clone, name, candidate, edit.get("value"),
                                 enabled=edit.get("enabled", True), mode=mode,
                                 selected_ids=(choices or {}).get(key))
        actual = result["atom_indices"]
        # The explicit target indices are exactly what the existing mutation API
        # will receive, bound to this revision. No later UI selection is consulted.
        edit["atom_indices"] = actual
        edit["scope"] = "atom"
        candidates.update(picked)
        targets.update(actual)
        notes.extend(result.get("notes", []))
        records.append({
            "key": key, "condition": name, "label": definition.label,
            "level": definition.level.value,
            "enabled": edit.get("enabled", True), "value": edit.get("value"),
            "picked_indices": picked, "candidate_indices": candidate, **result,
        })

    # Resolve a batch against each preceding edit in the same clone transaction.
    # The real commit retains its existing target-discard and revision checks.
    def set_one(edit):
        clone.set_condition(edit["condition"], edit["atom_indices"], enabled=edit.get("enabled", True),
                            value=edit.get("value"), allow_target_discard=True)

    with clone.edit():
        if endpoint in {"/conditions", "/conditions/batch"}:
            for edit in effective["edits"] if endpoint.endswith("/batch") else [effective]:
                resolve(edit)
                if records[-1]["atom_indices"] and not records[-1].get("needs_choice"):
                    set_one(edit)
        elif endpoint == "/groups":
            resolve(effective)
            if records[-1]["atom_indices"]:
                clone.edit_condition_group(effective["condition"], effective["action"], effective["atom_indices"],
                                           group_id=effective.get("group_id"), allow_target_discard=True)
        elif endpoint == "/centroids":
            effective_indices = np.flatnonzero(clone.array.chain_iid == effective["chain"]).tolist()
            resolve({"condition": effective["condition"], "atom_indices": effective_indices,
                     "scope": "chain", "value": effective.get("value"),
                     "enabled": effective.get("value") is not None})
            clone.edit_chain_centroid(effective["condition"], effective["chain"], effective.get("value"))
            missing = [entry["chain"] for entry in clone.chain_centroids(effective["condition"])
                       if entry["target"] is None]
            if missing:
                notes.append("Only some chains have centroid targets. Model versions requiring all-or-none "
                             "centroids cannot generate until targets are supplied for these chains: " + ", ".join(missing))
        elif endpoint == "/internal-coords":
            resolved = {"condition": "internal_coordinate", **effective}
            resolve(resolved)
            effective["atom_indices"] = resolved["atom_indices"]
            effective["scope"] = "atom"
            transform = operations.get("internal_coordinate")
            if transform is None:
                raise ValueError("Internal-coordinate conditioning is not available")
            if resolved["atom_indices"]:
                clone.apply_selection_transform(resolved["atom_indices"], "atom", transform, effective["enabled"],
                                                allow_target_discard=True)
        else:
            raise ValueError("This operation does not have a condition preview")

    can_apply = bool(records) and all(record["atom_indices"] and not record.get("needs_choice") for record in records)
    changes = []
    affected: set[int] = set()
    if can_apply:
        after = _condition_state(clone)
        for name in sorted(before):
            indices = _changed_indices(before[name], after[name])
            if indices:
                entry = after[name]
                affected.update(indices)
                changes.append({"condition": name, "label": entry["label"],
                                "before_count": before[name]["count"],
                                "after_count": entry["count"], "unit": entry["unit"],
                                "affected_indices": indices})
        if not changes:
            can_apply = False
            notes.append("These targets already have the requested values; nothing would change.")
    available = {index for record in records for choice in record.get("choices", []) for index in choice["atom_indices"]}
    unknown = {item["atom_index"] for record in records for item in record.get("unknown", [])}
    rejected = {item["atom_index"] for record in records for item in record.get("excluded", [])} - targets
    added = sorted(targets - candidates)
    return {
        "revision": revision, "selection_topology": document.selection_topology(),
        "endpoint": endpoint, "payload": effective, "can_apply": can_apply,
        "target_mode": mode, "choices": choices or {},
        "targets": sorted(targets), "affected_indices": sorted(affected),
        "excluded_indices": sorted(rejected), "expanded_indices": added,
        "available_indices": sorted(available - targets), "unknown_indices": sorted(unknown - targets),
        "records": records, "changes": changes, "notes": list(dict.fromkeys(notes)),
        "atoms": [{"index": index, "label": document.atom_label(index)}
                  for index in sorted(candidates | targets | available | unknown | rejected | affected)],
    }
