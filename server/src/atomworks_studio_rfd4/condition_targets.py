"""Read-only authoring candidates; chemical qualification is not model legality.

Current-chemistry uses the represented bond/charge/implicit-H state. It never
repairs, infers bonds, protonates, or requires a currently interacting partner.
Custom hints preserve the existing explicit atom-level input capability.
"""

from functools import lru_cache

import numpy as np
from atomworks.constants import METAL_ELEMENTS, STANDARD_AA, STANDARD_DNA, STANDARD_RNA
from atomworks.io.tools.rdkit import atom_array_to_rdkit
from atomworks.io.utils.ccd import get_ccd_component_from_biotite
from biotite.structure import BondType
from rdkit import Chem, __version__ as rdkit_version
from rdkit.Chem import Lipinski

from .condition_contract import CONDITION_DEFINITIONS_BY_NAME


_AROMATIC_BONDS = {
    int(BondType.AROMATIC), int(BondType.AROMATIC_SINGLE),
    int(BondType.AROMATIC_DOUBLE), int(BondType.AROMATIC_TRIPLE),
}
_BACKBONE = {"N", "CA", "C", "O", "OXT"}
_CHEMICAL = {"hbond", "pistack", "pication", "saltbridge", "hydrophobic", "metal_coord"}
_AMINO_ACIDS = frozenset(STANDARD_AA)
_NUCLEIC_ACIDS = frozenset(STANDARD_DNA) | frozenset(STANDARD_RNA)
_POLYMER_TYPES = _AMINO_ACIDS | _NUCLEIC_ACIDS


@lru_cache(maxsize=256)
def _ccd(name):
    """Read a reference only; never normalize the user's graph to this template."""
    return get_ccd_component_from_biotite(name)


def _residue_groups(array):
    categories = set(array.get_annotation_categories())
    chains = array.chain_iid if "chain_iid" in categories else array.chain_id
    insertions = array.ins_code if "ins_code" in categories else [""] * len(array)
    groups, keys = {}, []
    for i, key in enumerate(zip(chains, array.res_id, insertions, strict=True)):
        keys.append(key)
        groups.setdefault(key, []).append(i)
    return groups, keys


def _residue_issue(array, members, bonds, registry):
    """Certify the observed heavy inventory and template bonds, without adding any."""
    names = [str(array.atom_name[i]) for i in members]
    if len(set(names)) != len(names) or len(set(array.res_name[members])) != 1:
        return "Residue atom identities are ambiguous."
    name = str(array.res_name[members[0]])
    template = registry.get(name.upper())
    if template is None:
        try:
            template = _ccd(name)
        except (KeyError, ValueError, FileNotFoundError):
            return "No CCD/custom reference establishes the complete heavy-atom graph."
    if template.bonds is None or "is_leaving_atom" not in template.get_annotation_categories():
        return "Reference does not establish required heavy atoms and bonds."
    observed = dict(zip(names, members, strict=True))
    heavy = ~np.isin(template.element, ["H", "D"])
    required = set(template.atom_name[heavy & ~template.is_leaving_atom].astype(str))
    if not required.issubset(observed):
        return "Incomplete reference heavy-atom inventory: " + ", ".join(sorted(required - observed.keys()))
    elements = dict(zip(template.atom_name.astype(str), template.element.astype(str), strict=True))
    if any(elements.get(str(array.atom_name[i])) != str(array.element[i]) for i in members if array.element[i] not in ("H", "D")):
        return "Observed heavy-atom identities are not established by the reference."
    for a, b, order in template.bonds.as_array():
        na, nb = str(template.atom_name[a]), str(template.atom_name[b])
        if na not in observed or nb not in observed or not (heavy[a] and heavy[b]):
            continue
        actual = bonds.get(tuple(sorted((observed[na], observed[nb]))))
        if actual is None:
            return "A reference heavy-atom bond is missing."
        if actual != int(order) and not (actual in _AROMATIC_BONDS and int(order) in _AROMATIC_BONDS):
            return "A heavy-atom bond order differs from the reference; chemical state is not certified."
    return None


def _qualified_components(array, selected):
    """Yield whole covalent components and exact document-index mappings.

    Completeness is checked against CCD/custom inventories before sanitizing.
    Sanitization alone can accept a truncated molecule with inferred hydrogens.
    """
    if array.bonds is None:
        yield None, selected, "No explicit bond graph is available."
        return
    bond_rows = array.bonds.as_array()
    adjacency = [[] for _ in range(len(array))]
    bonds = {}
    for a, b, order in bond_rows:
        a, b, order = int(a), int(b), int(order)
        adjacency[a].append(b)
        adjacency[b].append(a)
        bonds[tuple(sorted((a, b)))] = order
    groups, keys = _residue_groups(array)
    registry = getattr(array, "_custom_ccd_registry", {}) or {}
    visited = set()
    for start in selected:
        if start in visited:
            continue
        component, pending = set(), [start]
        while pending:
            i = pending.pop()
            if i in component:
                continue
            component.add(i)
            pending.extend(j for j in adjacency[i] if j not in component)
        visited.update(component)
        original = sorted(component)
        reason = None
        if "charge" not in array.get_annotation_categories():
            reason = "Formal atom charges are absent; neutral charges will not be invented."
        elif not np.isfinite(array.charge[original]).all() or np.any(array.charge[original] != np.rint(array.charge[original])):
            reason = "Formal atom charges are not finite integers."
        elif any(order == int(BondType.ANY) for (a, b), order in bonds.items() if a in component):
            reason = "ANY bond order prevents chemical certification."
        elif any(str(array.element[i]).upper() in METAL_ELEMENTS and adjacency[i] for i in original):
            reason = "Bonded metal/organometallic components require explicit chemical interpretation."
        else:
            for key in dict.fromkeys(keys[i] for i in original):
                if not set(groups[key]).issubset(component):
                    reason = "A residue is split across disconnected components; its graph is incomplete."
                else:
                    reason = _residue_issue(array, groups[key], bonds, registry)
                if reason:
                    break
        if reason:
            yield None, original, reason
            continue
        try:
            mol = atom_array_to_rdkit(
                array[original].copy(), set_coord=False, hydrogen_policy="keep",
                sanitize=False, attempt_fixing_corrupted_molecules=False,
                infer_bonds=False, assume_metal_bonds_are_dative=False,
            )
            status = Chem.SanitizeMol(mol, catchErrors=True)
            if status != Chem.SanitizeFlags.SANITIZE_NONE:
                yield None, original, f"Explicit RDKit sanitization failed: {status}."
                continue
            mapping = [original[atom.GetIntProp("rdkit_atom_id")] for atom in mol.GetAtoms()]
            if len(mapping) != len(original) or set(mapping) != component:
                raise ValueError("RDKit/document atom mapping is not one-to-one")
        except (ValueError, RuntimeError, KeyError, IndexError) as error:
            yield None, original, f"Chemical conversion is unqualified ({type(error).__name__})."
            continue
        yield mol, mapping, None


def _microstate_issue(array, index):
    """A residue name alone cannot select a histidine side-chain microstate."""
    if array.res_name[index] != "HIS" or array.atom_name[index] in _BACKBONE:
        return None
    groups, keys = _residue_groups(array)
    ring_n = [i for i in groups[keys[index]] if array.atom_name[i] in ("ND1", "NE2")]
    for i in ring_n:
        neighbors, _ = array.bonds.get_bonds(i)
        if np.isin(array.element[neighbors], ["H", "D"]).any():
            return None
    return "Histidine side-chain microstate is not established by an observed ring N-H bond."


def _chemical_candidates(array, selected, key, value, excluded, unknown, notes):
    accepted, choices = set(), {}
    for mol, original, issue in _qualified_components(array, selected):
        relevant = sorted(set(original).intersection(selected))
        if issue:
            unknown.update(dict.fromkeys(relevant, issue))
            continue
        local = {index: i for i, index in enumerate(original)}
        donors = {match[0] for match in mol.GetSubstructMatches(Lipinski.HDonorSmarts)}
        acceptors = {match[0] for match in mol.GetSubstructMatches(Lipinski.HAcceptorSmarts)}
        aromatic = key == "pistack" or (key == "pication" and value in (1, 3))
        if aromatic:
            if key == "pication" and value == 3:
                unknown.update(dict.fromkeys(relevant, "Whole-ring aromatic and same-atom cation BOTH is not certified; use explicit custom hints if intended."))
                continue
            rings = [set(ring) for ring in mol.GetRingInfo().AtomRings()]
            for n, ring in enumerate(rings):
                touched = [i for i in relevant if local[i] in ring]
                if not touched:
                    continue
                if any(ring.intersection(other) for j, other in enumerate(rings) if j != n):
                    unknown.update(dict.fromkeys(touched, "Fused/overlapping ring systems are not certified by this simple-ring rule."))
                    continue
                ordered = mol.GetRingInfo().AtomRings()[n]
                edges = zip(ordered, (*ordered[1:], ordered[0]), strict=True)
                if not all(mol.GetAtomWithIdx(i).GetIsAromatic() for i in ring) or not all(mol.GetBondBetweenAtoms(a, b).GetIsAromatic() for a, b in edges):
                    continue
                atoms = sorted(original[i] for i in ring)
                microstates = [_microstate_issue(array, i) for i in atoms]
                microstate = next((issue for issue in microstates if issue), None)
                if microstate:
                    unknown.update(dict.fromkeys(touched, microstate))
                    continue
                choice_id = "ring:" + ",".join(map(str, atoms))
                choices[choice_id] = {"id": choice_id, "label": f"Aromatic ring ({len(atoms)} atoms): " + ", ".join(str(array.atom_name[i]) for i in atoms), "atom_indices": atoms, "kind": "ring"}
                accepted.update(atoms)
                if not set(atoms).issubset(selected):
                    notes.append("The preview completes the picked atoms to the listed whole ring; Apply must confirm that expansion.")
            for i in relevant:
                if i not in accepted and i not in unknown:
                    excluded[i] = "No certified complete simple aromatic ring at this atom in the represented graph."
            continue
        for i in relevant:
            atom = mol.GetAtomWithIdx(local[i])
            element, charge = atom.GetSymbol(), atom.GetFormalCharge()
            if element in ("H", "D"):
                excluded[i] = "The condition targets a heavy atom, not hydrogen."
                continue
            issue = _microstate_issue(array, i)
            if issue:
                unknown[i] = issue
                continue
            if key == "hbond":
                eligible = (local[i] in donors if value == 1 else local[i] in acceptors if value == 2 else local[i] in donors & acceptors)
                reason = "Not the requested heavy-atom Lipinski H-bond role in the represented state."
            elif key == "saltbridge" or key == "pication":
                eligible = charge > 0 if value == 1 or key == "pication" else charge < 0
                reason = "No explicit formal atom charge of the requested sign; residue names are not charge evidence."
            elif key == "hydrophobic":
                eligible = element == "C" and charge == 0 and bool(atom.GetDegree()) and all(n.GetSymbol() in ("C", "H") for n in atom.GetNeighbors())
                reason = "Outside the conservative neutral-carbon/C-H-neighborhood candidate rule."
            else:
                eligible = element.upper() in METAL_ELEMENTS if value == 1 else element in ("N", "O", "S") and charge <= 0 and local[i] in acceptors
                reason = "Outside the conservative metal-element or N/O/S Lipinski-acceptor candidate rule."
            if eligible:
                accepted.add(i)
                if key == "hbond":
                    choice_id = f"atom:{i}"
                    choices[choice_id] = {"id": choice_id, "label": f"{array.atom_name[i]} (atom {i}; charge {charge:+d}; represented H {atom.GetTotalNumHs(includeNeighbors=True)})", "atom_indices": [i], "kind": "atom"}
            else:
                excluded[i] = reason
    return accepted, list(choices.values())


def resolve_condition_targets(document, name, indices, value, *, enabled=True,
                              mode="current-chemistry", selected_ids=None):
    """Resolve exact preview candidates; does not mutate or validate model inference.

    Unknowns are withheld from automatic current-chemistry targets, not declared
    invalid model hints. An explicit custom-hint mode retains the input indices.
    """
    definition = CONDITION_DEFINITIONS_BY_NAME.get(name)
    if definition is None:
        raise ValueError(f"Unsupported condition: {name}")
    if mode not in ("current-chemistry", "custom-hint"):
        raise ValueError("mode must be current-chemistry or custom-hint")
    key = definition.key
    supplied = list(indices)
    # Clearing/custom hints must not be narrowed by positive chemical typing.
    selected = document.resolve_indices(supplied, "atom").astype(int).tolist() if supplied else []
    notes, excluded, unknown, choices = [], {}, {}, []
    rule = "Existing condition scope; no additional chemical typing."
    if not enabled:
        accepted = set(selected)
        rule = "Clear the supplied targets without positive chemical filtering."
    elif mode == "custom-hint":
        accepted = set(selected)
        rule = "Explicit custom atom hint; chemical validity unverified."
        notes.append("Chemical validity is unverified. The original condition/mutation contract still applies; no future identity or fragment is inferred.")
    else:
        # Token-level resolution can lazily materialize annotations in AtomWorks.
        # Resolve on a clone so even that incidental change cannot touch the input.
        scoped = document.clone() if selected and definition.level.value != "atom" else document
        selected = scoped._condition_indices(key, selected, "atom").astype(int).tolist() if selected else []
        accepted = set(selected)
        if key in ("coordinate", "internal_coordinate") or (
            key == "coordinate_group" and isinstance(value, int) and not isinstance(value, bool) and value > 0
        ):
            rule = "Three finite current-coordinate components per atom."
            for i in selected:
                if not np.isfinite(document.array.coord[i]).all():
                    accepted.discard(i)
                    excluded[i] = "Current coordinates are not entirely finite."
        elif key in ("secondary_structure", "cath_label", "na_ss_state"):
            rule = "Declared residue scope with known protein/nucleic-acid applicability."
            for i in selected:
                residue = str(document.array.res_name[i])
                applicable = residue in _NUCLEIC_ACIDS if key == "na_ss_state" else residue in _AMINO_ACIDS
                if not applicable:
                    accepted.discard(i)
                    if residue in _POLYMER_TYPES:
                        excluded[i] = "Known polymer type is not applicable to this condition."
                    else:
                        unknown[i] = "Residue type does not establish applicability; no protein/NA type is inferred."
        elif key in _CHEMICAL and not (definition.kind == "enum" and value == 0 and not isinstance(value, bool)):
            if definition.kind == "enum" and (isinstance(value, bool) or value not in {member.value for member in definition.enum_values}):
                raise ValueError(f"{key} requires a declared role value")
            rule = f"Complete represented graph and formal charges; explicit RDKit {rdkit_version} sanitization; no repair, bond inference or protonation."
            notes.append("Uses represented bonds, formal charges and RDKit implicit-H valence state, not an experimentally established protonation state. No existing partner or geometry is required.")
            if key == "hbond":
                if isinstance(value, bool) or value not in (1, 2, 3):
                    raise ValueError("H-bond role must be DONOR=1, ACCEPTOR=2 or BOTH=3")
                rule += " Heavy-atom Lipinski HDonorSmarts/HAcceptorSmarts."
                notes.append("Lipinski typing is an authoring aid, not a replacement for RFD4 training rules.")
                if value == 3:
                    notes.append("BOTH exists scientifically but current Studio validation rejects it; preview typing does not override that restriction.")
            elif key in ("pistack", "pication"):
                rule += " Complete simple aromatic rings; unsupported fused systems remain unknown."
            elif key == "saltbridge":
                rule += " Explicitly charged atoms only; no inferred charged groups."
            elif key == "hydrophobic":
                rule += " Neutral carbon with a nonempty carbon/hydrogen-only neighborhood."
            else:
                rule += " Metal elements or nonpositive N/O/S Lipinski acceptors; bonded metals remain unknown."
            accepted, choices = _chemical_candidates(document.array, selected, key, value, excluded, unknown, notes)
            if unknown:
                notes.append("Unknown sites are not automatically included. Custom-hint mode preserves explicit design intent without claiming current chemical qualification.")
        if key in _CHEMICAL:
            notes.append("Current chemical candidates do not restrict which identities a sequence-variable model may design. No identity or missing atom is added.")
    valid = {choice["id"]: choice for choice in choices}
    if selected_ids is not None:
        if not isinstance(selected_ids, (list, tuple)) or any(not isinstance(i, str) or i not in valid for i in selected_ids):
            raise ValueError("selected_ids must contain only choice IDs valid for this preview")
        accepted = {i for choice_id in selected_ids for i in valid[choice_id]["atom_indices"]} if choices else accepted
    needs_choice = bool(choices) and (not selected_ids if selected_ids is not None else len(choices) > 1)
    if needs_choice:
        accepted = set()
        notes.append("Choose one or more listed sites/fragments explicitly; candidates are not automatically combined.")
    return {
        "atom_indices": sorted(accepted),
        "excluded": [{"atom_index": int(i), "reason": reason} for i, reason in sorted(excluded.items())],
        "unknown": [{"atom_index": int(i), "reason": reason} for i, reason in sorted(unknown.items())],
        "notes": list(dict.fromkeys(notes)),
        "choices": sorted(choices, key=lambda choice: choice["atom_indices"]),
        "needs_choice": needs_choice,
        "rule": rule,
    }
