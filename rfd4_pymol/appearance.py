"""Standalone reversible PyMOL views, adapted from PymolPlugins 0.26.0."""

from __future__ import annotations

from copy import copy
from typing import Callable, Iterable, Optional
from uuid import uuid4
from weakref import WeakKeyDictionary

IDENTITY_PROPERTY_KEY = "_pp_review_identity"


def _is_molecule_object(api, name: str) -> bool:
    """Return True iff ``name`` refers to an actual ``object:molecule`` in PyMOL."""
    if not name:
        return False
    if hasattr(api, "get_type"):
        try:
            return str(api.get_type(name) or "") == "object:molecule"
        except Exception:
            return False
    try:
        return name in set(api.get_names("objects") or ())
    except Exception:
        return False


def molecule_identity(api, name: str, *, create: bool = True) -> Optional[str]:
    """Return a stable lifetime token attached to a PyMOL molecule object.

    Returns ``None`` for non-molecule objects (CGOs, groups, named selections,
    or missing names) so callers never crash with ``CmdException`` or overwrite
    an underlying molecule's property through a selection alias.
    """
    if not _is_molecule_object(api, name):
        return None
    token = api.get_property(IDENTITY_PROPERTY_KEY, name)
    if token is None and create:
        token = uuid4().hex
        api.set_property(IDENTITY_PROPERTY_KEY, token, name)
    return token


REP_COLOR_SETTINGS = (
    "cartoon_color",
    "ribbon_color",
    "stick_color",
    "surface_color",
    "line_color",
    "sphere_color",
    "mesh_color",
    "dot_color",
)


def _setting_index(api, key):
    if hasattr(api, "setting_index"):
        return api.setting_index(key)
    from pymol import setting

    return setting._get_index(key)


# View owners hold their baselines strongly. The index only tracks their order
# within one PyMOL instance. Temporary rollback checkpoints never join it.
_VIEW_BASELINES = WeakKeyDictionary()
REFERENCE_VIEW_SETTINGS = (
    *REP_COLOR_SETTINGS,
    "cartoon_transparency",
    "stick_transparency",
    "transparency",
    "sphere_transparency",
    "cartoon_side_chain_helper",
)


class AppearanceSnapshot:
    """Reversible per-atom color/rep and object-setting snapshot keyed by identity."""

    def __init__(
        self,
        api,
        name: str,
        *,
        settings: Iterable[str] = REFERENCE_VIEW_SETTINGS,
    ) -> None:
        self.name = name
        self.identity = molecule_identity(api, name)
        self.atoms = {}
        self.atom_cartoon_colors = {}
        if self.identity is not None:
            api.iterate(
                f"%{name}",
                "atoms[index] = (color, reps)",
                space={"atoms": self.atoms},
            )
            try:
                api.iterate(
                    f"%{name}",
                    "cartoon_colors[index] = s.cartoon_color",
                    space={"cartoon_colors": self.atom_cartoon_colors},
                )
            except Exception:
                self.atom_cartoon_colors = {}
        observed = {
            index: value for index, _, value in (api.get_object_settings(name) or ())
        }
        self.settings = {}
        for key in settings:
            try:
                idx = _setting_index(api, key)
            except KeyError:
                continue
            self.settings[key] = observed.get(idx)

    def original_view(self, api):
        """Return the appearance preceding all active views on this molecule."""
        for baseline in _VIEW_BASELINES.get(api, ()):
            if (self.name, self.identity) == (baseline.name, baseline.identity):
                return baseline
        return self

    def track_view(self, api, *, independent=False):
        """Register a committed view's baseline in draw order."""
        if self.identity is not None:
            self.independent = independent
            _VIEW_BASELINES.setdefault(api, WeakKeyDictionary())[self] = None
        return self

    def restore_view(self, api) -> bool:
        """Withdraw this view while retaining changes made by later views."""
        removal = ViewRemoval(api, self)
        if not removal.remaining.restore(api):
            return False
        removal.commit()
        return True

    def rebased(self, before, replacement):
        """Replay the differences from before to self on a replacement baseline."""
        result = copy(self)
        result.atoms = {}
        for index, (color, reps) in self.atoms.items():
            old_color, old_reps = before.atoms.get(index, (color, reps))
            base_color, base_reps = replacement.atoms.get(index, (color, reps))
            # PyMOL stores visibility of independent representations as bits.
            changed = reps ^ old_reps
            result.atoms[index] = (
                color if color != old_color else base_color,
                (reps & changed) | (base_reps & ~changed),
            )

        def rebase_values(current, old, base):
            return {
                key: base.get(key, value) if value == old.get(key) else value
                for key, value in current.items()
            }

        result.settings = rebase_values(self.settings, before.settings, replacement.settings)
        result.atom_cartoon_colors = rebase_values(
            self.atom_cartoon_colors, before.atom_cartoon_colors, replacement.atom_cartoon_colors
        )
        return result

    def restore(
        self,
        api,
        name: Optional[str] = None,
        *,
        cleanup: Optional[Callable[[], None]] = None,
    ) -> bool:
        """Restore captured settings and per-atom reps/colors if identity still matches."""
        target = self.name if name is None else name
        if cleanup is not None:
            cleanup()
        if (
            self.identity is None
            or target not in (api.get_names("objects") or ())
            or molecule_identity(api, target, create=False) != self.identity
        ):
            return False
        for key, value in self.settings.items():
            if value is None:
                api.unset(key, target, quiet=1)
            else:
                api.set(key, value, target)
        api.alter(
            f"%{target}",
            "color, reps = atoms.get(index, (color, reps))",
            space={"atoms": self.atoms},
        )
        if self.atom_cartoon_colors:
            current_cc = {}
            try:
                api.iterate(
                    f"%{target}",
                    "current_cc[index] = s.cartoon_color",
                    space={"current_cc": current_cc},
                )
            except Exception:
                current_cc = {}
            if current_cc:
                restore_buckets = {}
                for index, saved in self.atom_cartoon_colors.items():
                    if index in current_cc and current_cc[index] != saved:
                        bucket_key = int(saved) if isinstance(saved, int) else None
                        restore_buckets.setdefault(bucket_key, []).append(index)
                for color_val, ids in restore_buckets.items():
                    atom_sel = f"%{target} and index " + "+".join(map(str, ids))
                    if color_val is None:
                        api.unset("cartoon_color", atom_sel, quiet=1)
                    else:
                        api.set("cartoon_color", color_val, atom_sel)
        api.rebuild(f"%{target}")
        return True


class ViewRemoval:
    """Stage a view withdrawal until the enclosing redraw succeeds."""

    def __init__(self, api, baseline, live=None):
        self._index = _VIEW_BASELINES.get(api, {})
        self._baseline = baseline
        self._updates = []
        self.remaining = baseline
        if baseline not in self._index:
            return
        ordered = list(self._index)
        later = [
            snap for snap in ordered[ordered.index(baseline) + 1:]
            if (snap.name, snap.identity) == (baseline.name, baseline.identity)
        ]
        if not later:
            return
        if live is None:
            live = AppearanceSnapshot(api, baseline.name)
        if live.identity != baseline.identity:
            return
        for before, after in zip(later, [*later[1:], live]):
            # The next owner's baseline is the outgoing view's rendered result.
            # Update that undo point too, so later Undo cannot resurrect this view.
            self._updates.append((before, self.remaining))
            if before.independent:
                # A complete base view owns even repeated writes of the same
                # color/representation. Only its undo point needs to change.
                self.remaining = live
                break
            self.remaining = after.rebased(before, self.remaining)

    def commit(self):
        self._index.pop(self._baseline, None)
        for snapshot, replacement in self._updates:
            snapshot.atoms = replacement.atoms
            snapshot.settings = replacement.settings
            snapshot.atom_cartoon_colors = replacement.atom_cartoon_colors
