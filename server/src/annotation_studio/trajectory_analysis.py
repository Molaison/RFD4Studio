"""Saved x1 frames or a final candidate, with input-anchored interaction checks.

Frame indices are zero based; CIF model numbers need not be consecutive.  Neither
display coordinates nor a final candidate are substituted for x1 evidence.
"""

from __future__ import annotations

import copy
import json
from collections import Counter, OrderedDict, defaultdict
from io import StringIO
from threading import RLock
from typing import Any
from uuid import uuid4

import biotite.structure as struc
import numpy as np
from biotite.structure.io.pdbx import CIFFile
from atomworks.experimental.protonation import add_hydrogens
from atomworks.io.utils.ccd import get_ccd_component_from_biotite
from atomworks.io.utils.io_utils import CIFWriteConfig, to_cif_string
from atomworks.io.utils.standard_annotations import S_SEGMAX, S_SEGMIN
from atomworks.io.utils.standard_annotations.base import STANDARD_ANNOTATIONS
from atomworks.ml.conditions import C_IDX
from atomworks_studio_editing.document import RESIDUE_CODES, StudioDocument, parse_annotated_cif
from atomworks_studio_pymol.display import prepare_for_display
from atomworks_studio_rfd4 import CONDITION_PROVIDER
from atomworks_studio_rfd4.model import standard_annotations as rfd4_annotations


# These names and roles come from the RFD4 condition enums and Studio's
# INTERACTION_ROLES, not from a new geometric or chemical classifier.
_LOCAL = {
    "hbond": ("hbond", {"DONOR": "donor", "ACCEPTOR": "acceptor"}),
    "hydrophobic": ("hydrophobic", {"Active": "hydrophobic"}),
    "pistack": ("pistacking", {"Active": "aromatic"}),
    "pication": ("pication", {"AROMATIC": "aromatic", "CATION": "cation"}),
    "saltbridge": ("saltbridge", {"POSITIVE": "positive", "NEGATIVE": "negative"}),
    "metal-coord": ("metal", {"METAL": "metal", "COORDINATING": "coordinating"}),
}
_TYPES = tuple(value[0] for value in _LOCAL.values())
_STATUSES = ("satisfied", "unsatisfied", "unknown", "unsupported")
SA_SRC = rfd4_annotations.SA_SRC


def _identity(array, index: int) -> dict[str, Any]:
    result = {
        "atom_index": int(index), "chain_iid": str(array.chain_iid[index]),
        "chain_id": str(array.chain_id[index]), "res_id": int(array.res_id[index]),
        "ins_code": str(array.ins_code[index]), "atom_name": str(array.atom_name[index]),
        "res_name": str(array.res_name[index]), "element": str(array.element[index]),
    }
    if "atom_id" in array.get_annotation_categories():
        value = array.atom_id[index]
        result["atom_id"] = value.item() if isinstance(value, np.generic) else value
    return result


def _key(atom: dict) -> tuple:
    return tuple(atom[name] for name in ("chain_iid", "res_id", "ins_code", "atom_name"))


def _strip_annotations(array):
    """Match StudioDocument.analyze_interactions' disposable chemistry copy."""
    array = copy.deepcopy(array)
    categories = set(array.get_annotation_categories())
    for annotation in STANDARD_ANNOTATIONS:
        if annotation.n_body != 1:
            continue
        names = {annotation.full_name, *annotation.aliases}
        if hasattr(annotation, "mask_name"):
            names.add(annotation.mask_name)
        for name in names & categories:
            array.del_annotation(name)
            categories.remove(name)
    return array


class TrajectoryAnalysis:
    """One x1 trajectory or final candidate, a frozen directory, and a bounded LRU."""

    def __init__(self, input_cif: str, candidate_cif: str, trajectory: dict):
        self._input_cif = input_cif
        # Accepted for the caller's common result interface, deliberately not a
        # source of per-frame atom correspondence or coordinates.
        del candidate_cif
        self._trajectory = dict(trajectory)
        self._is_candidate = trajectory.get("kind") == "final_candidate"
        self._axis = "candidate" if self._is_candidate else "saved_frame"
        self._models: list[int] | None = None
        self._insertion_models: set[int] = set()
        self._conditions: list[dict] | None = None
        self._rules: dict[str, tuple[str, str] | None] = {}
        self._mapping_reasons: dict[str, str] = {}
        self._source_info: dict[str, tuple[str, str | None]] = {}
        self._risky_chains: set[str] = set()
        self._unindexed: set[str] = set()
        self._frames: OrderedDict[int, dict] = OrderedDict()
        self._session_id = "trajectory-" + uuid4().hex
        self._lock = RLock()
        self._warnings = ([
            "The candidate axis contains one actual final structure, not a saved x1 frame or physical time.",
            "Only the supplied final candidate CIF is analyzed; no x1 coordinates are borrowed.",
        ] if self._is_candidate else [
            "The axis is saved_frame, not physical time or a known inference step.",
            "x1 is a saved clean prediction, not molecular dynamics or the final candidate.",
        ]) + [
            "Indexed mapping uses unambiguous native SA_SRC residue provenance plus atom name "
            "when present, otherwise exact identity only on chains without renumbering risk. "
            "No per-step unindexed correspondence or insertion logits are available.",
            "Positive hbond evidence requires locally complete heavy atoms, bonds and finite placed hydrogens. "
            "Negative evidence additionally requires "
            "complete standard protein chemistry and successful hydrogen placement. "
            "Nonstandard interaction typing may be heuristic.",
        ]

    @staticmethod
    def _document(cif: str, name: str, model: int | None = None) -> StudioDocument:
        # Preserve actual atoms and NaNs; never complete a frame or mutate it to
        # match the input/candidate topology.  ParseConfig selects the actual
        # model position.  AtomWorks' loader passes the corresponding actual
        # model number to StandardAnnotation deserialization.
        array = parse_annotated_cif(
            cif, assembly="asym", model=model,
            advanced_options={
                "load_standard_annotations": True, "add_missing_atoms": False,
                "fix_ligands_at_symmetry_centers": False,
                "struct_conn_distance_policy": "keep",
            },
        )
        return StudioDocument(array, name, condition_provider=CONDITION_PROVIDER)

    def _ensure_models(self) -> None:
        if self._models is not None:
            return
        if self._trajectory.get("status") != "available":
            self._models = []
            return
        if self._trajectory.get("kind") not in ("x1", "final_candidate"):
            raise ValueError("Only native x1 trajectories or a final_candidate are supported")
        if self._trajectory.get("frame_axis", self._axis) != self._axis:
            raise ValueError(f"Structure axis must be {self._axis}")
        stride = self._trajectory.get("stride")
        if not self._is_candidate and (type(stride) is not int or stride < 1):
            raise ValueError("Trajectory stride must be a positive integer")
        cif = self._trajectory.get("cif")
        if not isinstance(cif, str) or not cif.strip():
            raise ValueError("Available final candidate requires its own CIF" if self._is_candidate else "Available trajectory requires a real multi-model CIF")
        # Read the model column only; do not retain a second full parsed CIF or
        # parse every AtomArray when metadata is requested.
        block = CIFFile.read(StringIO(cif)).block
        site = block["atom_site"]
        if "pdbx_PDB_model_num" in site:
            models = site["pdbx_PDB_model_num"].as_array(int)
            self._models = list(dict.fromkeys(int(number) for number in models))
            if "pdbx_PDB_ins_code" in site:
                insertion = site["pdbx_PDB_ins_code"].as_array(str)
                has_code = ~np.isin(insertion, ["", ".", "?"])
                self._insertion_models = set(int(n) for n in models[has_code])
        else:
            raise ValueError("Native trajectory CIF must include pdbx_PDB_model_num")
        if not self._models:
            raise ValueError("Trajectory contains no atoms/models")
        if self._is_candidate and len(self._models) != 1:
            self._models = None
            raise ValueError("final_candidate must contain exactly one structure/model")

    def _ensure_conditions(self) -> None:
        if self._conditions is not None:
            return
        document = self._document(self._input_cif, "trajectory input")
        array = document.array
        # AtomWorks clears ins_code during CIF loading.  Retain the fact that
        # the raw source had codes rather than silently evaluating a lossy
        # identity.  No hand-made restoration or atom correspondence is used.
        site = CIFFile.read(StringIO(self._input_cif)).block["atom_site"]
        input_has_insertion = "pdbx_PDB_ins_code" in site and bool(
            (~np.isin(site["pdbx_PDB_ins_code"].as_array(str), ["", ".", "?"])).any()
        )
        del site
        if input_has_insertion:
            self._warnings.append("Input contains insertion codes that the parser discards; input atom mapping is unqualified.")
        original_keys = Counter(_key(_identity(array, i)) for i in range(len(array)))
        indexed = np.asarray(C_IDX.mask(array, default="generate"), dtype=bool)
        expandable = np.asarray(S_SEGMIN.mask(array, default="generate"), dtype=bool)
        self._risky_chains = set(array.chain_iid[~indexed | expandable].astype(str))
        # Native AddSrcComponentAnnotation runs before expansion and writes
        # chain_id + res_id into SA_SRC's fixed-width Unicode dtype.  Count
        # residues, not atoms, to reject insertion-code/assembly collisions and
        # collisions introduced by truncation.  Segment labels share this
        # namespace, so include them as well.
        width = np.dtype(SA_SRC.dtype).itemsize // np.dtype("U1").itemsize
        segmin = S_SEGMIN.annotation(array, default="generate")
        segmax = S_SEGMAX.annotation(array, default="generate")
        labels = []
        source_residues = defaultdict(set)
        for i in range(len(array)):
            label = f"{int(segmin[i])}-{int(segmax[i])}" if expandable[i] else f"{array.chain_id[i]}{int(array.res_id[i])}"
            labels.append(label)
            atom = _identity(array, i)
            source_residues[label[:width]].add(_key(atom)[:3])
        conditions = []
        for detail in document.annotation_details():
            spec = CONDITION_PROVIDER.definitions_by_name[detail["name"]]
            for group in detail["values"]:
                value = group.get("value", not spec.invert_mask)
                value_key = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
                local = _LOCAL.get(spec.condition.name)
                role = local[1].get(group["label"]) if local else None
                for index in group["atom_indices"]:
                    atom = _identity(array, index)
                    condition_id = f"{spec.key}:{index}:{value_key}"
                    entry = {
                        "condition_id": condition_id, "condition": spec.key,
                        "requested": copy.deepcopy(value), "requested_role": group["label"],
                        "original_atom": atom,
                    }
                    conditions.append(entry)
                    self._rules[condition_id] = (local[0], role) if local and role else None
                    if not indexed[index]:
                        self._unindexed.add(condition_id)
                    label = labels[index]
                    source_reason = None
                    if expandable[index]:
                        source_reason = "expandable_sentinel_is_not_an_original_atomic_target"
                    elif len(label) > width:
                        source_reason = "original_source_label_exceeds_SA_SRC_storage_width"
                    elif len(source_residues[label]) != 1:
                        source_reason = "original_source_label_ambiguous_across_residues_or_assembly_instances"
                    self._source_info[condition_id] = (label, source_reason)
                    reason = None
                    if input_has_insertion:
                        reason = "input_insertion_codes_not_preserved_by_parser"
                    elif original_keys[_key(atom)] != 1:
                        reason = "original_atom_identity_not_unique"
                    elif not np.isfinite(array.coord[index]).all():
                        reason = "original_atom_has_nonfinite_coordinates"
                    if reason:
                        self._mapping_reasons[condition_id] = reason
        self._conditions = conditions

    def metadata(self) -> dict:
        with self._lock:
            self._ensure_models()
            self._ensure_conditions()
            return copy.deepcopy({
                "status": self._trajectory.get("status", "unavailable"),
                "kind": self._trajectory.get("kind"), "frame_count": len(self._models),
                "frame_axis": self._axis,
                "sampling_stride": None if self._is_candidate else self._trajectory.get("stride"),
                "model_numbers": self._models, "conditions": self._conditions,
                "warnings": self._warnings,
            })

    def _get_frame(self, index: int) -> dict:
        self._ensure_models()
        if type(index) is not int or not 0 <= index < len(self._models):
            raise IndexError(f"{'Candidate' if self._is_candidate else 'Saved frame'} index out of range: {index}")
        if index in self._frames:
            self._frames.move_to_end(index)
            return self._frames[index]
        model = self._models[index]
        # ParseConfig.model is 1-based position, NOT pdbx_PDB_model_num.
        # _models is the exact order of native model numbers in atom_site.
        name = f"final candidate (model {model})" if self._is_candidate else f"x1 saved frame {index} (model {model})"
        document = self._document(self._trajectory["cif"], name, index + 1)
        identities = [_identity(document.array, i) for i in range(len(document.array))]
        mapping = defaultdict(list)
        for i, atom in enumerate(identities):
            mapping[_key(atom)].append(i)
        source_mapping = defaultdict(list)
        has_source = SA_SRC.has_annotation(document.array)
        if has_source:
            source = SA_SRC.annotation(document.array, default="raise")
            for i, label in enumerate(source):
                source_mapping[(str(label), identities[i]["atom_name"])].append(i)
        entry = {
            "document": document, "identities": identities, "mapping": mapping, "analysis": {},
            "has_source": has_source, "source_mapping": source_mapping,
        }
        self._frames[index] = entry
        while len(self._frames) > 4:
            self._frames.popitem(last=False)
        return entry

    def frame(self, index: int) -> dict:
        with self._lock:
            document = self._get_frame(index)["document"]
            ids = np.arange(1, len(document.array) + 1)
            placeholders = ids[~np.isfinite(document.array.coord).all(axis=1)].tolist()
            # Infinity is also invalid evidence; normalize it only in the
            # disposable display copy so prepare_for_display can hide it.
            display_input = document.array.copy()
            display_input.coord[~np.isfinite(display_input.coord)] = np.nan
            display = prepare_for_display(display_input, nan_coord_policy="centroid")
            display.set_annotation("atom_id", ids)
            cif = to_cif_string(display, config=CIFWriteConfig(
                save_standard_annotations=False, include_entity_categories=False,
                include_nan_coords=False,
            ))
            return {
                "session_id": f"{self._session_id}-{index}", "revision": 0,
                "name": document.name, "cif": cif, "atom_ids": ids.tolist(),
                "placeholder_ids": placeholders, "annotations": document.annotation_details(),
                "structure": document.summary(), "frame_index": index,
                "model_number": self._models[index],
                "kind": self._trajectory.get("kind"), "frame_axis": self._axis,
            }

    @staticmethod
    def _analysis(entry: dict, hbond_model: str, inter_chain_only: bool) -> dict:
        key = (hbond_model, inter_chain_only)
        if key in entry["analysis"]:
            return entry["analysis"][key]
        array = entry["document"].array.copy()
        # The detector's transfer key omits ins_code.  Never accept a pair
        # that may have been scattered from a different insertion-code atom.
        transfer_keys = [(a["chain_iid"], a["res_id"], a["atom_name"]) for a in entry["identities"]]
        result: dict[str, Any] = {"interactions": [], "error": None}
        if len(set(transfer_keys)) != len(transfer_keys):
            result["error"] = "detector_transfer_identity_not_unique (insertion codes are not in its key)"
        else:
            # Use the same unambiguous chain identity as interaction scope.
            # This is an analysis-only annotation change, not a frame mapping.
            array.chain_id = array.chain_iid.astype(str)
            document = StudioDocument(array, "trajectory chemistry", condition_provider=CONDITION_PROVIDER)
            try:
                result.update(document.analyze_interactions(
                    interaction_types=_TYPES, hbond_model=hbond_model,
                    inter_chain_only=inter_chain_only,
                ))
            except Exception as error:
                result["error"] = f"interaction_analysis_failed: {type(error).__name__}: {error}"
        entry["analysis"][key] = result
        return result

    @staticmethod
    def _hbond_residue_integrity(entry: dict, index: int) -> str | None:
        """Qualify existing chemistry, without adding heavy atoms or a classifier.

        Protonation can fill a missing heavy-atom bond's valence with hydrogen.
        A detected pair alone therefore cannot establish the local chemistry.
        Check both endpoint residues against their native CCD heavy-atom graphs.
        """
        array = entry["document"].array
        atom = entry["identities"][index]
        residue_key = _key(atom)[:3]
        cache = entry.setdefault("hbond_residue_integrity", {})
        if residue_key in cache:
            return cache[residue_key]
        reason = None
        try:
            mask = (array.chain_iid == atom["chain_iid"]) & (array.res_id == atom["res_id"]) & (array.ins_code == atom["ins_code"])
            indices = np.flatnonzero(mask)
            names = {str(array.atom_name[i]): int(i) for i in indices}
            registry = getattr(array, "_custom_ccd_registry", {})
            template = registry.get(atom["res_name"].upper())
            if template is None:
                template = get_ccd_component_from_biotite(atom["res_name"])
            if "is_leaving_atom" not in template.get_annotation_categories() or template.bonds is None:
                raise ValueError("CCD does not establish required heavy atoms and bonds")
            required = ~np.isin(template.element, ["H", "D"]) & ~template.is_leaving_atom
            expected = set(template.atom_name[required].astype(str))
            if array.bonds is None:
                raise ValueError("frame has no bond graph")
            carbon = names.get("C")
            if atom["res_name"] in RESIDUE_CODES and carbon is not None:
                neighbors, _ = array.bonds.get_bonds(carbon)
                if all(mask[int(n)] for n in neighbors):
                    expected.add("OXT")
            if len(names) != len(indices):
                reason = "local_residue_atom_identity_not_unique"
            elif not expected <= names.keys():
                reason = "local_required_heavy_atoms_missing: " + ",".join(sorted(expected - names.keys()))
            elif not np.isfinite(array.coord[indices]).all():
                reason = "local_residue_coordinates_nonfinite"
            else:
                elements = dict(zip(template.atom_name.astype(str), template.element.astype(str), strict=True))
                if any(elements.get(name) != str(array.element[i]) for name, i in names.items() if array.element[i] not in ("H", "D")):
                    reason = "local_heavy_atom_identity_not_established_by_CCD"
                bonds = entry.setdefault("heavy_bond_pairs", {
                    tuple(sorted((int(a), int(b)))) for a, b, _ in array.bonds.as_array()
                })
                for a, b, _ in template.bonds.as_array():
                    na, nb = str(template.atom_name[a]), str(template.atom_name[b])
                    if na in expected and nb in expected and tuple(sorted((names[na], names[nb]))) not in bonds:
                        reason = "local_required_heavy_atom_bond_missing"
                        break
                for i in indices:
                    neighbors, orders = array.bonds.get_bonds(int(i))
                    if not np.isfinite(array.coord[neighbors]).all() or np.any(orders == int(struc.BondType.ANY)):
                        reason = "local_neighbor_coordinates_or_bond_orders_unqualified"
                        break
        except Exception as error:
            reason = f"local_hbond_chemistry_not_established: {type(error).__name__}: {error}"
        cache[residue_key] = reason
        return reason

    @staticmethod
    def _hbond_pair_integrity(entry: dict, pair: dict) -> str | None:
        for index in (pair["atom1"], pair["atom2"]):
            reason = TrajectoryAnalysis._hbond_residue_integrity(entry, index)
            if reason:
                return reason
        if "positive_protonation" not in entry:
            try:
                chemistry = _strip_annotations(entry["document"].array)
                chemistry.chain_id = chemistry.chain_iid.astype(str)
                protonated = add_hydrogens(chemistry)
                mapping = defaultdict(list)
                for i in range(len(protonated)):
                    mapping[_key(_identity(protonated, i))].append(i)
                entry["positive_protonation"] = (protonated, mapping, None)
            except Exception as error:
                entry["positive_protonation"] = (None, None, f"local_hydrogen_placement_failed: {type(error).__name__}: {error}")
        protonated, mapping, error = entry["positive_protonation"]
        if error:
            return error
        for end in (1, 2):
            matches = mapping.get(_key(entry["identities"][pair[f"atom{end}"]]), [])
            if len(matches) != 1 or protonated.bonds is None:
                return "local_protonation_identity_or_bonds_unqualified"
            index = matches[0]
            if "nhyd" not in protonated.get_annotation_categories() or protonated.nhyd[index] != 0:
                return "local_hydrogen_placement_incomplete"
            neighbors, _ = protonated.bonds.get_bonds(index)
            if not len(neighbors) or not np.isfinite(protonated.coord[np.r_[index, neighbors]]).all():
                return "local_placed_hydrogen_or_neighbor_coordinates_nonfinite"
            if pair[f"atom{end}_role"] == "donor" and not np.isin(protonated.element[neighbors], ["H", "D"]).any():
                return "local_donor_hydrogen_not_established"
        return None

    @staticmethod
    def _negative_integrity(entry: dict) -> str | None:
        """Sufficient (intentionally strict) proof, not a claim of full chemistry.

        A missing/nonfinite potential partner can invalidate a negative result,
        so the complete searched frame is checked, not just the target atom.
        Only canonical amino acids with CCD-complete heavy-atom bond graphs
        are qualified here.  Other chemistry can still yield positive evidence.
        """
        if "negative_integrity" in entry:
            return entry["negative_integrity"]
        array = entry["document"].array
        reason = None
        try:
            if not np.isfinite(array.coord).all():
                reason = "nonfinite_coordinates_in_search_scope"
            elif array.bonds is None or not len(array.bonds.as_array()):
                reason = "bond_environment_not_established"
            else:
                starts = struc.get_residue_starts(array, add_exclusive_stop=True)
                previous = {}
                templates = {}
                bonds = {tuple(sorted((int(a), int(b)))) for a, b, _ in array.bonds.as_array()}
                if np.any(array.bonds.as_array()[:, 2] == int(struc.BondType.ANY)):
                    reason = "unknown_bond_orders_in_search_scope"
                for start, stop in zip(starts[:-1], starts[1:]):
                    if reason:
                        break
                    start, stop = int(start), int(stop)
                    residue = array[start:stop]
                    rn = str(residue.res_name[0])
                    if rn not in RESIDUE_CODES:
                        reason = "nonstandard_chemistry_in_search_scope; negative evidence is not qualified"
                        break
                    chain = str(residue.chain_iid[0])
                    rid = int(residue.res_id[0])
                    if str(residue.ins_code[0]) or (chain in previous and rid != previous[chain][0] + 1):
                        reason = "residue_continuity_not_established_in_search_scope"
                        break
                    if rn not in templates:
                        templates[rn] = get_ccd_component_from_biotite(rn)
                    template = templates[rn]
                    heavy = ~np.isin(template.element, ["H", "D"])
                    required = heavy & ~template.is_leaving_atom
                    names = {str(name): start + i for i, name in enumerate(residue.atom_name)}
                    expected = set(template.atom_name[required].astype(str))
                    template_elements = dict(zip(template.atom_name.astype(str), template.element.astype(str), strict=True))
                    actual_heavy = residue[~np.isin(residue.element, ["H", "D"])]
                    if any(template_elements.get(str(n)) != str(e) for n, e in zip(actual_heavy.atom_name, actual_heavy.element, strict=True)):
                        reason = "unexpected_heavy_atom_name_or_element_in_standard_residue"
                        break
                    # A free carboxyl terminus needs OXT, unlike a peptide-linked C.
                    carbon = names.get("C")
                    if carbon is not None:
                        neighbors, _ = array.bonds.get_bonds(carbon)
                        linked = any(not start <= int(n) < stop for n in neighbors)
                        if not linked:
                            expected.add("OXT")
                    if not expected <= names.keys():
                        reason = f"missing_required_heavy_atoms: {chain}:{rid}:{rn}: " + ",".join(sorted(expected - names.keys()))
                        break
                    if len(names) != len(residue):
                        reason = "residue_atom_names_not_unique"
                        break
                    if chain in previous:
                        previous_c = previous[chain][1]
                        if previous_c is None or "N" not in names or tuple(sorted((previous_c, names["N"]))) not in bonds:
                            reason = "peptide_bond_continuity_not_established"
                            break
                    previous[chain] = (rid, carbon)
                    for a, b, _ in template.bonds.as_array():
                        na, nb = str(template.atom_name[a]), str(template.atom_name[b])
                        if na in expected and nb in expected and tuple(sorted((names[na], names[nb]))) not in bonds:
                            reason = "required_heavy_atom_bond_missing"
                            break
                    if reason:
                        break
                if reason is None:
                    chemistry = _strip_annotations(array)
                    chemistry.chain_id = chemistry.chain_iid.astype(str)
                    protonated = add_hydrogens(chemistry)
                    if not np.isfinite(protonated.coord).all():
                        reason = "hydrogen_or_neighbor_coordinates_nonfinite"
                    elif "nhyd" not in protonated.get_annotation_categories() or np.any(protonated.nhyd != 0):
                        reason = "hydrogen_placement_incomplete_or_skipped"
                    elif protonated.bonds is None:
                        reason = "protonated_bond_environment_not_established"
                    else:
                        by_key = defaultdict(list)
                        for i in range(len(protonated)):
                            by_key[_key(_identity(protonated, i))].append(i)
                        donor_h = set()
                        for i, atom in enumerate(entry["identities"]):
                            matches = by_key[_key(atom)]
                            if len(matches) != 1:
                                reason = "protonation_atom_identity_changed_or_ambiguous"
                                break
                            neighbors, _ = protonated.bonds.get_bonds(matches[0])
                            if np.isin(protonated.element[neighbors], ["H", "D"]).any():
                                donor_h.add(i)
                        entry["donor_h"] = donor_h
        except Exception as error:
            reason = f"chemical_integrity_check_failed: {type(error).__name__}: {error}"
        entry["negative_integrity"] = reason
        return reason

    def evaluate(
        self, index: int, condition_ids: list[str] | None = None,
        hbond_model: str = "rosetta", inter_chain_only: bool = True,
    ) -> dict:
        if hbond_model not in ("rosetta", "plip"):
            raise ValueError("hbond_model must be rosetta or plip")
        if type(inter_chain_only) is not bool:
            raise ValueError("inter_chain_only must be a boolean")
        with self._lock:
            self._ensure_conditions()
            entry = self._get_frame(index)
            selected = None if condition_ids is None else set(condition_ids)
            known = {condition["condition_id"] for condition in self._conditions}
            if selected is not None and selected - known:
                raise ValueError("Unknown original condition IDs: " + ", ".join(sorted(selected - known)))
            conditions = copy.deepcopy([
                condition for condition in self._conditions
                if selected is None or condition["condition_id"] in selected
            ])
            analysis = None
            for condition in conditions:
                cid = condition["condition_id"]
                condition.update(status="unknown", reason="", evidence=[])
                rule = self._rules[cid]
                if rule is None:
                    condition["status"] = "unsupported"
                    condition["reason"] = (
                        "hbond_BOTH_is_not_supported_by_the_current_model"
                        if condition["condition"] == "hbond" and condition["requested_role"] == "BOTH"
                        else "condition_or_requested_role_has_no_implemented_local_evaluator"
                    )
                    continue
                if cid in self._unindexed:
                    condition.update(status="unsupported", reason="unindexed_target_has_no_native_per_step_correspondence")
                    continue
                if cid in self._mapping_reasons:
                    condition["reason"] = self._mapping_reasons[cid]
                    continue
                if self._models[index] in self._insertion_models:
                    condition["reason"] = "frame_insertion_codes_not_preserved_by_parser"
                    continue
                original = condition["original_atom"]
                label, source_reason = self._source_info[cid]
                if entry["has_source"]:
                    if source_reason:
                        condition["reason"] = source_reason
                        continue
                    matches = entry["source_mapping"].get((label, original["atom_name"]), [])
                    condition["mapping"] = {"mode": "native_SA_SRC_and_atom_name", "source_label": label}
                else:
                    if original["chain_iid"] in self._risky_chains:
                        condition["reason"] = "input_chain_may_renumber_without_native_SA_SRC: expandable or unindexed residues"
                        continue
                    matches = entry["mapping"].get(_key(original), [])
                    condition["mapping"] = {"mode": "unique_exact_indexed_identity"}
                if len(matches) != 1:
                    condition["reason"] = "frame_atom_missing" if not matches else "frame_atom_identity_not_unique"
                    continue
                atom_index = matches[0]
                current = entry["identities"][atom_index]
                condition.update(frame_atom_index=atom_index, frame_atom=copy.deepcopy(current))
                if any(current[name] != original[name] for name in ("res_name", "element")):
                    condition["reason"] = "residue_or_element_changed; a replacement is not the original target"
                    continue
                if not np.isfinite(entry["document"].array.coord[atom_index]).all():
                    condition["reason"] = "frame_target_coordinates_nonfinite"
                    continue
                if analysis is None:
                    analysis = self._analysis(entry, hbond_model, inter_chain_only)
                if analysis["error"]:
                    condition["reason"] = analysis["error"]
                    continue
                family, role = rule
                for pair in analysis["interactions"]:
                    if pair["interaction_type"] != family:
                        continue
                    end = next((n for n in (1, 2) if pair[f"atom{n}"] == atom_index and pair[f"atom{n}_role"] == role), None)
                    if end is None or not np.isfinite(pair["distance"]):
                        continue
                    partner = int(pair[f"atom{3 - end}"])
                    if not np.isfinite(entry["document"].array.coord[partner]).all():
                        continue
                    evidence = copy.deepcopy(pair)
                    evidence.update(
                        target_atom_index=atom_index, target_role=role,
                        partner_atom_index=partner, partner_role=pair[f"atom{3 - end}_role"],
                        partner_atom=copy.deepcopy(entry["identities"][partner]), distance_unit="angstrom",
                    )
                    nonstandard = current["res_name"] not in RESIDUE_CODES or entry["identities"][partner]["res_name"] not in RESIDUE_CODES
                    if nonstandard:
                        evidence["limitation"] = "Nonstandard chemical typing may use element-based heuristics."
                    if family == "hbond":
                        reason = self._hbond_pair_integrity(entry, pair)
                        if reason:
                            evidence.update(qualified=False, reason=reason)
                            condition.setdefault("rejected_evidence", []).append(evidence)
                            continue
                        evidence["chemical_integrity"] = "CCD_complete_endpoint_heavy_atoms_and_bonds; finite_local_placed_hydrogens"
                    condition["evidence"].append(evidence)
                if condition["evidence"]:
                    condition.update(status="satisfied", reason="correct_role_pair_detected")
                elif condition.get("rejected_evidence"):
                    condition["reason"] = condition["rejected_evidence"][0]["reason"]
                else:
                    reason = self._negative_integrity(entry)
                    if reason is None and family == "hbond" and role == "donor" and atom_index not in entry.get("donor_h", set()):
                        reason = "donor_hydrogen_not_established_at_target"
                    if reason:
                        condition["reason"] = reason
                    else:
                        condition.update(status="unsatisfied", reason="no_correct_role_pair_in_complete_qualified_search_scope")
            return {
                "frame_index": index, "model_number": self._models[index],
                "method": {
                    "mode": "local_atom_role_pair", "detector": "StudioDocument.analyze_interactions/AtomWorks AnnotateInteractions",
                    "hbond_model": hbond_model, "inter_chain_only": inter_chain_only,
                    "scope": "inter_chain" if inter_chain_only else "all_chains_including_intra_chain",
                    "mapping": "native_SA_SRC_plus_atom_name_or_safe_unique_exact_indexed_identity; unchanged_res_name_and_element",
                    "kind": self._trajectory.get("kind"), "frame_axis": self._axis,
                    "sampling_stride": None if self._is_candidate else self._trajectory.get("stride"),
                    "coordinate_source": "provided_final_candidate_cif" if self._is_candidate else "native_x1_cif",
                    "model_selection": "native_model_number_order_via_AtomWorks_1_based_position",
                    "positive_hbond_evidence": "CCD_complete_endpoint_heavy_atoms_and_bonds_and_finite_local_placed_hydrogens; otherwise unknown",
                    "negative_evidence": "CCD heavy-atom/bond completeness and explicit hydrogen placement; otherwise unknown",
                    "limitation": "Local detector evidence only, not a model-conditioning score" + (" or an assessment of other candidates." if self._is_candidate else " or final-candidate assessment."),
                },
                "total_conditions": len(conditions),
                "counts": {status: sum(c["status"] == status for c in conditions) for status in _STATUSES},
                "conditions": conditions,
            }
