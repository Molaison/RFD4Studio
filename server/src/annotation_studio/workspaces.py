"""Owner-scoped durable workspaces, independent of the disposable session cache.

Lock order is workspace -> store -> document. Store callbacks enter here only
once store/document locks have been released. Public views never contain states.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
from threading import RLock
import time
from typing import Any, TYPE_CHECKING

from fastapi import HTTPException

from .core import StudioDocument
from .contracts import SessionNotFoundError
from .identity import current_owner

if TYPE_CHECKING:
    from .main import DocumentStore

_ID = re.compile(r"^[A-Za-z0-9_-]{20,64}$")
_ACTIVE = {"pending", "queued", "running", "uncertain", "recovering"}
_STATUSES = _ACTIVE | {"completed", "failed", "cancelled"}


def _id() -> str:
    return secrets.token_urlsafe(24)


def _json(value: Any) -> Any:
    # Own mutable inputs and reject NaN/non-JSON options before writing anything.
    return json.loads(json.dumps(value, allow_nan=False))


def _missing() -> HTTPException:
    return HTTPException(404, "workspace or node not found")


class WorkspaceManager:
    def __init__(self, store: DocumentStore, directory: Path) -> None:
        self.store = store
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)
        self.lock = RLock()
        self._owners: dict[str, dict[str, dict]] = {}

    def _owner_dir(self) -> Path:
        return self.directory / hashlib.sha256(current_owner().encode()).hexdigest()

    def _all(self) -> dict[str, dict]:
        owner = current_owner()
        if owner not in self._owners:
            loaded = {}
            for path in self._owner_dir().glob("*.json"):
                if not _ID.fullmatch(path.stem):
                    continue
                workspace = json.loads(path.read_text(encoding="utf-8"))
                if workspace.get("owner_id") != owner or workspace.get("id") != path.stem:
                    continue
                # Never suggest resubmission after losing the in-process owner.
                interrupted = False
                for run in workspace["runs"]:
                    if run["status"] in {"pending", "queued", "running", "recovering"}:
                        run["status"] = "uncertain"
                        run["message"] = "Server restarted; recover the original job before resubmitting."
                        interrupted = True
                if interrupted:
                    self._write(workspace)
                loaded[workspace["id"]] = workspace
            self._owners[owner] = loaded
        return self._owners[owner]

    def _write(self, workspace: dict) -> None:
        directory = self._owner_dir()
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        workspace["updated_at"] = time.time()
        target = directory / f'{workspace["id"]}.json'
        temporary = directory / f'.{target.name}.{_id()}.tmp'
        try:
            with temporary.open("x", encoding="utf-8") as output:
                os.chmod(temporary, 0o600)
                json.dump(workspace, output, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
                output.flush()
                os.fsync(output.fileno())
            temporary.replace(target)
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            temporary.unlink(missing_ok=True)

    def _commit(self, workspace: dict) -> dict:
        self._write(workspace)
        self._all()[workspace["id"]] = workspace
        return self._public(workspace)

    @staticmethod
    def _public(workspace: dict) -> dict:
        public = {key: value for key, value in workspace.items() if key not in {"owner_id", "_navigation", "_selection_updates"}}
        # Histories have their own node endpoint; repeatedly shipping every saved
        # atom list with navigation and Run polling would grow with the whole tree.
        public["nodes"] = [{k: v for k, v in node.items() if k not in {"state", "selection_history"}}
                           for node in workspace["nodes"]]
        public["runs"] = [{k: v for k, v in run.items() if k != "_artifacts"} for run in workspace["runs"]]
        selected = next((n for n in workspace["nodes"] if n["id"] == workspace["selected_node_id"]), None)
        public["selection"] = selected.get("selection") if selected else None
        return copy.deepcopy(public)

    def _get(self, workspace_id: str) -> dict:
        if not _ID.fullmatch(workspace_id) or workspace_id not in self._all():
            raise _missing()
        return self._all()[workspace_id]

    @staticmethod
    def _node(workspace: dict, node_id: str) -> dict:
        return next((n for n in workspace["nodes"] if n["id"] == node_id), None) or _raise_missing()

    def _locate(self, session_id: str) -> tuple[dict, dict] | None:
        for workspace in self._all().values():
            for node in workspace["nodes"]:
                if node["session_id"] == session_id:
                    return workspace, node
        return None

    def context_for_session(self, session_id: str) -> dict | None:
        with self.lock:
            found = self._locate(session_id)
            if found is None:
                return None
            workspace, node = found
            return {"workspace_id": workspace["id"], "node_id": node["id"],
                    **{k: copy.deepcopy(v) for k, v in node.items() if k not in {"id", "state"}}}

    def state_for_session(self, session_id: str) -> dict | None:
        """Borrow a read-only state for hydration (workspace updates copy on write)."""
        with self.lock:
            found = self._locate(session_id)
            return found[1]["state"] if found else None

    def assert_mutable(self, session_id: str) -> None:
        with self.lock:
            found = self._locate(session_id)
            if found and found[1]["kind"] != "draft":
                raise HTTPException(409, "This node is immutable. Use Continue to create an editable draft.")

    def sync_state(self, session_id: str, state: dict) -> None:
        """Called after successful persist, outside all store/document locks."""
        with self.lock:
            found = self._locate(session_id)
            if found:
                workspace = copy.deepcopy(found[0])
                node = self._node(workspace, found[1]["id"])
                node["state"] = state
                node["revision"] = state["revision"]
                self._commit(workspace)

    @staticmethod
    def _new_node(state: dict, kind: str, parent_id: str | None = None, **fields: Any) -> dict:
        return {"id": _id(), "parent_id": parent_id, "kind": kind, "name": state["name"],
                "session_id": _id(), "revision": state["revision"], "state": state, **fields}

    def ensure(self, session_id: str) -> dict:
        with self.lock:
            found = self._locate(session_id)
            if found:
                self.store.get(session_id)  # hydrate, including after cache eviction
                return self._public(found[0])
            try:
                state = self.store.call(session_id, lambda document: document.export_state())
            except SessionNotFoundError:
                raise HTTPException(404, "session not found or expired") from None
            node = self._new_node(state, "draft")
            node["session_id"] = session_id
            now = time.time()
            workspace = {"id": _id(), "owner_id": current_owner(), "name": state["name"],
                         "selected_node_id": node["id"],
                         "options": {}, "nodes": [node], "runs": [],
                         "created_at": now, "updated_at": now}
            return self._commit(workspace)

    def get(self, workspace_id: str) -> dict:
        with self.lock:
            return self._public(self._get(workspace_id))

    def list(self) -> dict:
        with self.lock:
            summaries = []
            for workspace in self._all().values():
                summaries.append({key: copy.deepcopy(workspace[key]) for key in
                                  ("id", "name", "selected_node_id", "created_at", "updated_at")})
            tracked = {n["session_id"] for w in self._all().values() for n in w["nodes"]}
            legacy = [item for item in self.store.legacy_sessions() if item["session_id"] not in tracked]
            return {"workspaces": sorted(summaries, key=lambda w: w["updated_at"], reverse=True),
                    "legacy_sessions": legacy}

    def patch(self, workspace_id: str, fields: dict) -> dict:
        with self.lock:
            workspace = copy.deepcopy(self._get(workspace_id))
            fields = _json(fields)
            client = fields.pop("navigation_client", None)
            sequence = fields.pop("navigation_sequence", None)
            if "selected_node_id" in fields:
                self._node(workspace, fields["selected_node_id"])
                if client and sequence:
                    cursors = workspace.setdefault("_navigation", {})
                    if sequence <= cursors.get(client, 0):
                        return self._public(workspace)
                    cursors[client] = sequence
                    # A cursor belongs to a browser incarnation, never another owner's workspace.
                    if len(cursors) > 128:
                        del cursors[next(iter(cursors))]
            selected = fields.pop("selection_node_id", None)
            revision = fields.pop("selection_revision", None)
            selection_client = fields.pop("selection_client", None)
            selection_sequence = fields.pop("selection_sequence", None)
            if "selection" in fields:
                selected = selected or fields.get("selected_node_id", workspace["selected_node_id"])
                node = self._node(workspace, selected)
                cursors = workspace.setdefault("_selection_updates", {})
                cursor_key = f"{selection_client}:{selected}" if selection_client else None
                stale = (cursor_key and selection_sequence and
                         selection_sequence <= cursors.get(cursor_key, 0))
                if stale or (revision is not None and node["revision"] != revision):
                    fields.pop("selection")  # A topology edit invalidated the delayed selection.
                else:
                    if cursor_key and selection_sequence:
                        cursors[cursor_key] = selection_sequence
                        if len(cursors) > 128:
                            del cursors[next(iter(cursors))]
                    node["selection"] = fields.pop("selection")
            workspace.update(fields)
            return self._commit(workspace)

    def _selection_document(self, node: dict, session_id: str, *, revision: int | None = None,
                            selection_topology: str | None = None) -> dict:
        """Validate the owned node/session and read its current topology under the store lock."""
        if node["session_id"] != session_id:
            raise HTTPException(409, "Selection session does not match this workspace node.")
        try:
            summary = self.store.call(session_id, lambda document: {
                "revision": document.revision,
                "atom_count": len(document.array),
                "selection_topology": document.selection_topology(),
            })
        except SessionNotFoundError:
            raise HTTPException(404, "session not found or expired") from None
        if revision is not None and summary["revision"] != revision:
            raise HTTPException(409, "Selection revision changed; refresh before continuing.")
        if selection_topology is not None and selection_topology != summary.get("selection_topology"):
            raise HTTPException(409, "Selection topology changed; indices cannot be reused.")
        return summary

    def _selection_history_view(self, workspace: dict, node: dict, summary: dict) -> dict:
        entries = copy.deepcopy(node.get("selection_history", [])[-40:])

        def describe(document):
            topology = document.selection_topology()
            labels = {}
            for entry in entries:
                compatible = entry["session_id"] == node["session_id"] and (
                    entry.get("selection_topology") == topology
                    if entry.get("selection_topology") is not None
                    else entry["revision"] == document.revision)
                if not compatible:
                    continue
                # Keep history outside the polled workspace payload and bound
                # labels even for whole-design selections. Old entries benefit
                # without rewriting their saved identities or indices.
                targets = entry["indices"][:8]
                for index in targets:
                    if index not in labels and 0 <= index < len(document.array):
                        labels[index] = document.atom_label(index)
                entry["target_labels"] = [
                    labels.get(index, f"Atom {index + 1}") for index in targets
                ]
        if entries:
            self.store.call(node["session_id"], describe)
        return {"workspace_id": workspace["id"], "node_id": node["id"],
                "session_id": node["session_id"], "revision": summary["revision"],
                "selection_topology": summary.get("selection_topology"),
                "entries": entries}

    def selection_history(self, workspace_id: str, node_id: str, session_id: str) -> dict:
        with self.lock:
            workspace = self._get(workspace_id)
            node = self._node(workspace, node_id)
            summary = self._selection_document(node, session_id)
            return self._selection_history_view(workspace, node, summary)

    def record_selection(self, workspace_id: str, node_id: str, fields: dict) -> dict:
        """Persist user history only; never modify the document, current selection or Runs."""
        with self.lock:
            workspace = copy.deepcopy(self._get(workspace_id))
            node = self._node(workspace, node_id)
            summary = self._selection_document(node, fields["session_id"], revision=fields["revision"],
                                               selection_topology=fields.get("selection_topology"))
            indices = fields["indices"]
            if fields["scope"] not in {"atom", "residue", "chain"} or not isinstance(indices, list) or any(
                type(index) is not int or not 0 <= index < summary["atom_count"] for index in indices
            ):
                raise HTTPException(422, "Selection scope or atom indices are invalid for this document.")
            # Emptying the editor must leave all previous non-empty selections recoverable.
            if not indices:
                return self._selection_history_view(workspace, node, summary)
            entry = {key: fields.get(key) for key in
                     ("session_id", "revision", "selection_topology", "scope")}
            entry.update(indices=sorted(set(indices)), label=str(fields.get("label") or "Selection")[:160])
            entries = node.setdefault("selection_history", [])
            previous = entries[-1] if entries else None
            same = previous and all(previous.get(key) == entry[key] for key in
                                    ("session_id", "selection_topology", "scope", "indices"))
            # Legacy entries have no topology proof: revision is part of their identity.
            same = same and (entry["selection_topology"] is not None or previous["revision"] == entry["revision"])
            now = time.time()
            if same:
                previous.update(entry, updated_at=now)
            else:
                entries.append({"id": _id(), "created_at": now, "updated_at": now, **entry})
            node["selection_history"] = entries[-40:]
            self._commit(workspace)
            return self._selection_history_view(workspace, node, summary)

    def delete_selection_history(self, workspace_id: str, node_id: str, history_id: str,
                                 session_id: str) -> dict:
        with self.lock:
            workspace = copy.deepcopy(self._get(workspace_id))
            node = self._node(workspace, node_id)
            summary = self._selection_document(node, session_id)
            entries = node.get("selection_history", [])
            if not any(entry["id"] == history_id for entry in entries):
                raise HTTPException(404, "selection history entry not found")
            node["selection_history"] = [entry for entry in entries if entry["id"] != history_id]
            self._commit(workspace)
            return self._selection_history_view(workspace, node, summary)

    def restore_selection_history(self, workspace_id: str, node_id: str, history_id: str,
                                  fields: dict) -> dict:
        """Return validated indices at the current revision; the caller applies them in the editor."""
        with self.lock:
            node = self._node(self._get(workspace_id), node_id)
            summary = self._selection_document(node, fields["session_id"], revision=fields["revision"],
                                               selection_topology=fields.get("selection_topology"))
            entry = next((item for item in node.get("selection_history", []) if item["id"] == history_id), None)
            if entry is None:
                raise HTTPException(404, "selection history entry not found")
            if entry["session_id"] != node["session_id"]:
                raise HTTPException(409, "Saved selection belongs to another document session.")
            topology = entry.get("selection_topology")
            if topology is not None:
                compatible = topology == summary.get("selection_topology")
            else:
                compatible = entry["revision"] == summary["revision"]
            indices = entry["indices"]
            if not compatible or any(type(index) is not int or not 0 <= index < summary["atom_count"]
                                     for index in indices):
                raise HTTPException(409, "Saved selection no longer matches this document topology.")
            return {"history_id": history_id, "session_id": node["session_id"],
                    "revision": summary["revision"], "selection_topology": summary.get("selection_topology"),
                    "scope": entry["scope"], "atom_indices": copy.deepcopy(indices)}

    def open(self, workspace_id: str, node_id: str, *, continuation: bool = False) -> dict:
        with self.lock:
            workspace = copy.deepcopy(self._get(workspace_id))
            node = self._node(workspace, node_id)
            if continuation:
                state = copy.deepcopy(node["state"])
                state["name"] = f'{node["name"]} · Continue'
                node = self._new_node(state, "draft", node_id)
                workspace["nodes"].append(node)
                public = self._commit(workspace)
            else:
                public = self._public(workspace)
            version = self.store.version(node["session_id"])
            return {"session_id": node["session_id"], "target_version": version,
                    "workspace": public, "node": next(n for n in public["nodes"] if n["id"] == node["id"])}

    def cif(self, workspace_id: str, node_id: str) -> tuple[str, str]:
        with self.lock:
            node = self._node(self._get(workspace_id), node_id)
            return node["state"]["cif"], node["name"]

    def begin_run(self, session_id: str, options: dict, revision: int) -> tuple[str, str]:
        with self.lock:
            self.assert_mutable(session_id)
            self.ensure(session_id)
            state = self.store.call(session_id, lambda document: document.export_state())
            if state["revision"] != revision:
                raise HTTPException(409, {"code": "revision_conflict", "revision": state["revision"],
                                          "message": "Input changed; reload before generating."})
            found = self._locate(session_id)
            assert found is not None
            workspace, draft = found
            if any(run["parent_id"] == draft["id"] and run["status"] in _ACTIVE
                   and self._node(workspace, run["input_node_id"])["revision"] == revision
                   for run in workspace["runs"]):
                raise HTTPException(409, "This input already has a pending, running or uncertain run; recover its original job.")
            workspace = copy.deepcopy(workspace)
            options = _json(options)
            run_id = _id()
            snapshot = self._new_node(state, "input_snapshot", run_id, run_id=run_id)
            snapshot["name"] = f"Submitted input · revision {revision}"
            if draft.get("extra_sources"):
                snapshot["extra_sources"] = copy.deepcopy(draft["extra_sources"])
            workspace["nodes"].append(snapshot)
            workspace["runs"].append({"id": run_id, "parent_id": draft["id"], "input_node_id": snapshot["id"],
                                      "status": "queued", "options": options, "backend": options.get("backend"),
                                      "output_node_ids": []})
            workspace["options"] = options
            self._commit(workspace)
            return workspace["id"], run_id

    @staticmethod
    def _run(workspace: dict, run_id: str) -> dict:
        return next((r for r in workspace["runs"] if r["id"] == run_id), None) or _raise_missing()

    def mark_run(self, workspace_id: str, run_id: str, status: str, **fields: Any) -> dict:
        with self.lock:
            if status not in _STATUSES:
                raise HTTPException(422, "invalid run status")
            workspace = copy.deepcopy(self._get(workspace_id))
            run = self._run(workspace, run_id)
            if run["status"] == "completed" and status != "completed":
                raise HTTPException(409, "completed run cannot be changed")
            if status == "completed" and not run["output_node_ids"]:
                raise HTTPException(409, "Use complete_run to attach completed outputs")
            for key in ("backend", "job_id", "message", "error"):
                if key in fields and fields[key] is not None:
                    value = str(fields[key])[:4096]
                    if key in {"backend", "job_id"} and run.get(key) and run[key] != value:
                        raise HTTPException(409, "original backend/job identity cannot be replaced")
                    run[key] = value
            run["status"] = status
            return self._commit(workspace)

    def complete_run(self, workspace_id: str, run_id: str, results: list[str]) -> dict:
        with self.lock:
            workspace = copy.deepcopy(self._get(workspace_id))
            run = self._run(workspace, run_id)
            if run["status"] == "completed":
                return self._public(workspace)
            if not results:
                raise HTTPException(422, "run has no outputs")
            for index, cif in enumerate(results, 1):
                document = StudioDocument.from_cif(cif, f"Design{index}",
                    condition_provider=self.store._condition_provider,
                    validation_provider=self.store._validation_provider)
                state = document.export_state()
                state["cif"] = cif  # Preserve the backend's exact original, not a re-serialization.
                node = self._new_node(state, "output", run_id, run_id=run_id)
                workspace["nodes"].append(node)
                run["output_node_ids"].append(node["id"])
            run["_artifacts"] = _json({key: getattr(results, key) for key in
                ("trajectories", "metadata", "backend", "job_id", "evidence") if hasattr(results, key)})
            run["status"] = "completed"
            run["message"] = f"Completed; {len(results)} original outputs saved."
            return self._commit(workspace)

    def fail_run(self, workspace_id: str, run_id: str, error: Any) -> dict:
        with self.lock:
            run = self._run(self._get(workspace_id), run_id)
            evidence = getattr(error, "evidence", None)
            evidence = evidence if isinstance(evidence, dict) else {}
            fields = {key: getattr(error, key, None) or evidence.get(key) for key in ("backend", "job_id")}
            fields["error"] = str(error)[:4096]
            fields["message"] = fields["error"]
            # A transport/collection error does not establish remote termination.
            # "refused" can be a refused collect of an existing/live job.
            definitive = evidence.get("status") in {"failed", "cancelled", "rejected"}
            uncertain = not definitive and (run["status"] in {"running", "uncertain"}
                                            or run.get("job_id") or fields.get("job_id"))
            return self.mark_run(workspace_id, run_id, "uncertain" if uncertain else "failed", **fields)

    def add_sources(self, session_id: str, sources: list[dict]) -> None:
        with self.lock:
            found = self._locate(session_id)
            if not found or not sources:
                return
            workspace = copy.deepcopy(found[0])
            node = self._node(workspace, found[1]["id"])
            extra = node.setdefault("extra_sources", [])
            for source in sources:
                reference = {key: source[key] for key in ("workspace_id", "node_id", "revision")}
                if reference not in extra:
                    extra.append(reference)
            self._commit(workspace)


def _raise_missing() -> Any:
    raise _missing()
