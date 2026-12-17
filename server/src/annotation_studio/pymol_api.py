"""Native PyMOL transport; scientific documents and generation stay in Studio.

Display atom IDs are canonical indices + 1. Edit payloads still use Studio's
zero-based atom indices. Jobs are process-local, owner-scoped consumption
handles, not durable backend submission IDs; an unknown handle is never retried.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .identity import current_owner

LOGGER = logging.getLogger(__name__)
MAX_JOBS = 32
JOB_TTL_SECONDS = 3600
MAX_RESULT_BYTES = 128 * 1024 * 1024
TERMINAL = {"complete", "failed", "cancelled", "stale"}


def generation_trajectories(designs: list[str], *, stride: int = 0) -> list[dict]:
    """Validate transport metadata and budget, without interpreting the science."""
    if not isinstance(designs, list) or not designs or any(
        not isinstance(cif, str) or not cif.strip() or "\0" in cif for cif in designs
    ):
        raise ValueError("The model returned invalid CIF results")
    trajectories = getattr(designs, "trajectories", None)
    if trajectories is None or trajectories == []:
        reason = ("Trajectory saving was disabled (trajectory_stride=0)" if stride == 0
                  else "Backend did not return a native x1 trajectory; no replay was attempted")
        trajectories = [
            {"candidate_index": index, "status": "unavailable", "kind": "x1",
             "frame_axis": "saved_frame", "stride": stride, "reason": reason}
            for index in range(len(designs))
        ]
    if not isinstance(trajectories, list) or len(trajectories) != len(designs):
        raise ValueError("Unexpected trajectory count")
    required = {"candidate_index", "status", "kind", "frame_axis", "stride"}
    for index, row in enumerate(trajectories):
        if (not isinstance(row, dict) or not required <= row.keys()
                or row.keys() - required - {"cif", "reason", "source_name"}
                or type(row["candidate_index"]) is not int or row["candidate_index"] != index
                or row["status"] not in {"available", "unavailable"}
                or row["kind"] != "x1" or row["frame_axis"] != "saved_frame"
                or type(row["stride"]) is not int or row["stride"] != stride):
            raise ValueError("Invalid trajectory metadata or candidate identity")
        for key in ("reason", "source_name"):
            if key in row and (not isinstance(row[key], str) or not row[key].strip()):
                raise ValueError(f"Invalid trajectory {key}")
        if row["status"] == "available":
            cif = row.get("cif")
            if stride == 0 or not isinstance(cif, str) or not cif.strip() or "\0" in cif:
                raise ValueError("Invalid trajectory CIF")
        elif "cif" in row or not row.get("reason"):
            raise ValueError("Unavailable trajectory must have a reason and no CIF")
    # Match the worker's UTF-8 JSON budget, including its 64 KiB envelope reserve.
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    size = 0
    for chunk in encoder.iterencode({"designs": designs, "trajectories": trajectories}):
        size += len(chunk.encode("utf-8"))
        if size > MAX_RESULT_BYTES - 64 * 1024:
            raise ValueError("Encoded designs and trajectories exceed the 128 MiB result limit")
    return [dict(row) for row in trajectories]


class ParseOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preset: Literal["minimal", "rcsb"] = "minimal"
    assembly: str = "1"
    model: int | None = None
    remove_waters: bool | None = None
    hydrogen_policy: Literal["keep", "remove"] | None = None
    advanced_options: dict[str, Any] = Field(default_factory=dict)


class SessionImport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cif: str | None = None
    name: str | None = None
    example_id: str | None = None
    parse_options: ParseOptions = Field(default_factory=ParseOptions)

    @model_validator(mode="after")
    def one_source(self):
        if (self.cif is None) == (self.example_id is None):
            raise ValueError("Supply exactly one of cif or example_id")
        return self


class EditRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0, strict=True)
    operation: str
    payload: dict[str, Any] = Field(default_factory=dict)


class JobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job_id: str = Field(pattern=r"^[0-9a-fA-F]{32}$")
    session_id: str
    revision: int = Field(ge=0, strict=True)
    options: dict[str, Any] = Field(default_factory=dict)

    @field_validator("job_id")
    @classmethod
    def canonical_id(cls, value: str) -> str:
        return value.lower()


@dataclass
class _Job:
    job_id: str
    fingerprint: str
    session_id: str
    revision: int
    backend: str
    accepted: asyncio.Future = field(repr=False)
    status: str = "queued"
    warnings: list[str] = field(default_factory=list)
    version: dict | None = None
    designs: list[str] | None = None
    error: str | None = None
    finished: float | None = None
    task: asyncio.Task | None = field(default=None, repr=False)
    generating: bool = False
    options: dict[str, Any] | None = None
    lineage: dict[str, Any] = field(default_factory=lambda: {"round": 1})
    input_cif: str | None = field(default=None, repr=False)
    trajectories: list[dict] = field(default_factory=list, repr=False)

    def discard(self, status: str) -> None:
        self.status = status
        self.designs = None
        self.trajectories = []
        self.finished = self.finished or time.monotonic()

    def response(self) -> dict:
        result = {
            "job_id": self.job_id, "status": self.status,
            "session_id": self.session_id, "revision": self.revision,
            "backend": self.backend, "warnings": list(self.warnings),
            "options": copy.deepcopy(self.options), "lineage": dict(self.lineage),
            "trajectories": [
                {key: value for key, value in row.items() if key != "cif"}
                for row in self.trajectories
            ] if self.status == "complete" else [],
        }
        if self.error:
            result["error"] = self.error
        if self.status == "complete":
            result["designs"] = self.designs
        return result


def install_pymol_api(studio: FastAPI, *, provider: Any, run_cifs: Any, generate_fn: Any) -> None:
    """Install before Studio's catch-all, inside its security/identity boundary."""
    from . import main

    # Recreating an app in a CPU harness must not accumulate duplicate routes.
    existing = getattr(studio.state, "pymol_api", None)
    if existing is not None:
        if any(job.task is not None and not job.task.done() for job in existing[1].values()):
            raise RuntimeError("Cannot replace a PyMOL API with active jobs")
        studio.router.routes[:] = [route for route in studio.router.routes if route not in existing[0]]

    configured_backends = getattr(provider, "backend_ids", None)
    backend_ids = list(configured_backends or ["default"])
    default_backend = getattr(provider, "default_backend", backend_ids[0])
    router_owner = getattr(generate_fn, "__self__", None)
    config = getattr(router_owner, "config", {})
    backend_modes = {row["id"]: row["mode"] for row in config.get("backends", [])}
    mode = getattr(provider, "mode", None)
    if mode is None:
        if backend_modes:
            mode = ",".join(sorted(set(backend_modes.values())))
        elif "replay" in (provider.title + " " + getattr(generate_fn, "__name__", "")).lower():
            mode = "replay"
        else:
            mode = "generation"

    operations = {
        "conditions": (main.ConditionMutation, main.set_condition),
        "conditions/batch": (main.ConditionBatchMutation, main.set_conditions),
        "groups": (main.GroupMutation, main.edit_group),
        "centroids": (main.CentroidMutation, main.edit_centroid),
        "distance-restraints": (main.DistanceRestraintMutation, main.edit_distance_restraint),
        "protonate": (main.ProtonationRequest, main.protonate),
        "charges": (main.ChargeMutation, main.set_charge),
        "chains": (main.ChainMutation, main.assign_chain),
        "bonds": (main.BondMutation, main.edit_bond),
        "bonds/infer-ccd": (None, main.infer_bonds_from_ccd),
        "internal-coords": (main.ConditionOperationMutation, main.set_internal_coordinates),
        "internal-coords/clear-targets": (main.ConditionOperationMutation, main.clear_internal_targets),
        "delete": (main.DeleteMutation, main.delete_atoms),
        "segments": (main.SegmentMutation, main.insert_segment),
        "segments/realize": (main.RealizeMutation, main.realize_segments),
        "segments/collapse": (None, main.collapse_segments),
        "conditions/reset": (main.ResetConditionsRequest, main.reset_conditions),
        "reset-residue-ids": (None, main.reset_residue_ids),
        "undo": (None, main.undo),
        "combine": (main.CombineMutation, main.combine),
    }
    router = APIRouter(prefix="/api/pymol", tags=["PyMOL"])
    jobs: dict[tuple[str, str], _Job] = {}
    # Origin metadata is process-local like jobs, not embedded into scientific
    # arrays. Bound it to the same handle count; document identity prevents a
    # reloaded/replaced session from inheriting unrelated origin metadata.
    session_lineages: OrderedDict[tuple[str, str], tuple[dict, dict]] = OrderedDict()

    def input_lineage(version: dict) -> dict:
        key = (current_owner(), version["session_id"])
        entry = session_lineages.get(key)
        if entry is not None:
            previous, lineage = entry
            if all(previous[field] == version[field] for field in ("store_id", "document_id")):
                session_lineages.move_to_end(key)
                return dict(lineage)
            del session_lineages[key]
        # Root generation is Round1; its first candidate fork becomes Round2.
        return {"round": 1}

    def check_revision(document, revision):
        if document.revision != revision:
            raise HTTPException(409, detail={
                "code": "revision_conflict", "revision": document.revision,
                "message": "The document changed; refresh before editing or submitting",
            })

    def parse_edit(document, request, model):
        check_revision(document, request.revision)
        if model is None:
            return None
        payload = dict(request.payload)
        if "expected_revision" in model.model_fields:
            payload.setdefault("expected_revision", request.revision)
        try:
            return model.model_validate(payload)
        except ValidationError as error:
            raise RequestValidationError(error.errors()) from error

    @router.get("/capabilities")
    def capabilities() -> dict:
        schema = main.schema()
        return {
            "protocol": 1, "title": provider.title,
            "features": ["candidate_rounds", "trajectories", "condition_assessment"],
            "backend_ids": backend_ids, "default_backend": default_backend,
            "k_defaults": list(getattr(provider, "k_defaults", ())),
            "mode": mode, "backend_modes": backend_modes,
            "conditions": schema["conditions"], "examples": main.list_examples(),
            "bond_types": schema["bond_types"], "loading": schema["loading"],
        }

    @router.post("/sessions")
    def import_session(request: SessionImport) -> dict:
        cif = request.cif
        name = request.name or "structure.cif"
        if request.example_id is not None:
            cif = main.example_cif(request.example_id)
            example = next(item for item in main.EXAMPLES if item["id"] == request.example_id)
            name = request.name or example["file"]
        filename = Path(name).name
        if not Path(filename).suffix:
            filename += ".cif"
        if not filename.lower().endswith((".cif", ".mmcif")):
            raise HTTPException(415, detail="only CIF/mmCIF uploads are accepted")
        if len(cif.encode("utf-8")) > main.MAX_UPLOAD_BYTES:
            raise HTTPException(413, detail=f"upload exceeds {main.MAX_UPLOAD_BYTES // 1024 // 1024} MiB")
        try:
            document = main.StudioDocument.from_cif(
                cif, Path(filename).stem, parse_options=request.parse_options.model_dump(),
                condition_provider=main.condition_provider,
                validation_provider=main.validation_provider,
            )
        except Exception as error:
            raise HTTPException(422, detail=f"invalid annotated CIF: {error}") from error
        try:
            session_id = main.store.add(document)
        except main.CapacityExceededError as error:
            raise HTTPException(429, detail=str(error)) from error
        return main._session_response(session_id, document.summary())

    @router.get("/sessions/{session_id}/view")
    def view(session_id: str) -> dict:
        import numpy as np
        from atomworks.io.utils.io_utils import CIFWriteConfig, to_cif_string
        from atomworks_studio_pymol.display import prepare_for_display

        def serialize(document):
            ids = np.arange(1, len(document.array) + 1)
            placeholders = ids[np.isnan(document.array.coord).any(axis=1)].tolist()
            display = prepare_for_display(document.array, nan_coord_policy="centroid")
            display.set_annotation("atom_id", ids)
            cif = to_cif_string(display, config=CIFWriteConfig(
                save_standard_annotations=False, include_entity_categories=False,
                include_nan_coords=False,
            ))
            return {
                "session_id": session_id, "revision": document.revision,
                "name": document.name, "cif": cif, "atom_ids": ids.tolist(),
                "placeholder_ids": placeholders, "annotations": document.annotation_details(),
                "structure": document.summary(),
            }

        return main._call(session_id, serialize)

    @router.post("/sessions/{session_id}/edit")
    def edit(session_id: str, request: EditRequest) -> dict:
        if request.operation not in operations:
            raise HTTPException(422, detail="Unknown PyMOL edit operation")
        model, endpoint = operations[request.operation]
        others = None
        if request.operation == "combine":
            mutation = main._call(session_id, lambda doc: parse_edit(doc, request, model))
            if session_id in mutation.session_ids:
                raise HTTPException(422, detail="cannot combine a session with itself")
            # As in Web combine, clone sources without holding the destination
            # lock. Two opposite combines must never acquire document locks ABBA.
            others = [main._call(key, lambda doc: doc.clone()) for key in mutation.session_ids]

        def apply(document):
            mutation = parse_edit(document, request, model)
            if others is not None:
                return main._apply(session_id, lambda doc: doc.combine(others))
            return endpoint(session_id) if model is None else endpoint(session_id, mutation)

        # Store uses RLocks: nested original handlers keep the revision guard,
        # model validation, mutation, persistence and summary in one transaction.
        return main._call(session_id, apply)

    def prune() -> None:
        now = time.monotonic()
        for key, job in list(jobs.items()):
            if (job.finished is not None and now - job.finished > JOB_TTL_SECONDS
                    and job.task is not None and job.task.done()):
                del jobs[key]

    def find(job_id: str) -> _Job:
        prune()
        job = jobs.get((current_owner(), job_id.lower()))
        if job is None:
            raise HTTPException(404, detail=(
                "Job not found: identity unknown, expired, or server restarted. "
                "Do not automatically resubmit."
            ))
        return job

    async def refresh(job: _Job) -> None:
        # A completed job is bound to its frozen input, not to future edits of
        # the original session. Only an in-flight consumer can become stale.
        if job.status not in {"queued", "running"} or job.version is None:
            return
        try:
            version = await asyncio.to_thread(main.store.version, job.session_id)
        except main.SessionNotFoundError:
            version = None
        if version != job.version and job.status in {"queued", "running"}:
            job.discard("stale")

    def prepare(request: JobRequest):
        def clone(document):
            check_revision(document, request.revision)
            return main.store._version(request.session_id, document), document.clone()

        version, document = main._call(request.session_id, clone)
        issues = document.validate(full_pipeline=True)
        for issue in issues:
            if issue.get("check") in provider.warning_checks:
                issue["severity"] = "warning"
        errors = [issue["message"] for issue in issues if issue["severity"] == "error"]
        if errors:
            raise HTTPException(422, detail="Fix Studio validation errors before generating: " + "; ".join(errors))
        snapshot = main.ExportResponse(
            cif=document.to_cif(), name=document.name, revision=document.revision,
            issues=issues, has_expandable_segments=document.has_expandable_segments,
        ).model_dump()
        if len(snapshot["cif"].encode("utf-8")) > main.MAX_UPLOAD_BYTES:
            raise HTTPException(413, detail="Exported input exceeds the PyMOL job input limit")
        options = dict(request.options)
        backend = options.pop("backend", default_backend)
        if not isinstance(backend, str) or backend not in backend_ids:
            raise HTTPException(422, detail="Unknown generation backend")
        # The single-backend provider forbids extra fields: never pass its
        # synthetic 'default' backend through validation or to generate_fn.
        if configured_backends:
            options["backend"] = backend
        options = provider.validate(options)
        hook = getattr(provider, "validate_input", None)
        if hook is not None:
            hook(snapshot, options)
        return version, snapshot, options, backend

    async def execute(job: _Job, request: JobRequest) -> None:
        try:
            version, snapshot, options, backend = await asyncio.to_thread(prepare, request)
            job.version = version
            job.backend = backend
            job.options = copy.deepcopy(options)
            job.lineage = input_lineage(version)
            job.input_cif = snapshot["cif"]
            job.warnings = [issue["message"] for issue in snapshot["issues"]]
            await refresh(job)
            job.accepted.set_result(None)
            if job.status in {"cancelled", "stale"}:
                return
            # 'running' includes waiting on run_cifs' original model lock; it
            # deliberately makes no claim about when a GPU starts work.
            job.status = "running"
            job.generating = True
            designs = await run_cifs(snapshot["cif"], options)
            await refresh(job)
            if job.status in {"cancelled", "stale"}:
                return
            trajectories = await asyncio.to_thread(
                generation_trajectories, designs, stride=options.get("trajectory_stride", 0),
            )
            await refresh(job)
            if job.status in {"cancelled", "stale"}:
                return
            job.designs = list(designs)
            job.trajectories = trajectories
            job.status = "complete"
        except asyncio.CancelledError:
            job.discard("cancelled")
            if not job.accepted.done():
                job.accepted.set_exception(HTTPException(503, detail="Job preparation was interrupted"))
        except Exception as error:
            await refresh(job)
            if job.status not in {"cancelled", "stale"}:
                job.discard("failed")
                job.error = str(getattr(error, "message", error))[:2000]
            if not job.accepted.done():
                failure = error if isinstance(error, HTTPException) else HTTPException(422, detail=job.error)
                job.accepted.set_exception(failure)
            else:
                LOGGER.warning("PyMOL job %s ended with %s", job.job_id, type(error).__name__)
        finally:
            job.generating = False
            if job.status in TERMINAL:
                job.finished = job.finished or time.monotonic()

    def consume(task: asyncio.Future) -> None:
        if not task.cancelled():
            task.exception()

    @router.post("/jobs")
    async def submit(request: JobRequest) -> dict:
        prune()
        try:
            encoded = json.dumps(request.model_dump(), sort_keys=True, separators=(",", ":"), allow_nan=False)
        except ValueError as error:
            raise HTTPException(422, detail="Job options must contain finite JSON values") from error
        fingerprint = hashlib.sha256(encoded.encode()).hexdigest()
        key = (current_owner(), request.job_id)
        job = jobs.get(key)
        if job is not None:
            if job.fingerprint != fingerprint:
                raise HTTPException(409, detail="job_id already belongs to a different request")
        else:
            if len(jobs) >= MAX_JOBS:
                raise HTTPException(429, detail="PyMOL job capacity reached; wait for terminal jobs to expire")
            accepted = asyncio.get_running_loop().create_future()
            accepted.add_done_callback(consume)
            job = _Job(request.job_id, fingerprint, request.session_id, request.revision,
                       default_backend, accepted)
            jobs[key] = job
            job.task = asyncio.create_task(execute(job, request))
            job.task.add_done_callback(consume)
        # A dropped HTTP consumer must not cancel preparation or its model owner.
        await asyncio.shield(job.accepted)
        await refresh(job)
        # A fast completion or idempotent replay must include its designs, just
        # like GET; never advertise 'complete' with the structures stripped.
        return job.response()

    @router.get("/jobs/{job_id}")
    async def status(job_id: str) -> dict:
        job = find(job_id)
        await refresh(job)
        return job.response()

    @router.post("/jobs/{job_id}/candidates/{candidate_index}/fork")
    async def fork_candidate(job_id: str, candidate_index: int) -> dict:
        job = find(job_id)
        if job.status != "complete":
            raise HTTPException(409, detail="Only a complete job can fork a candidate")
        if job.designs is None or not 0 <= candidate_index < len(job.designs):
            raise HTTPException(404, detail="Candidate index not found (indices start at zero)")
        cif = job.designs[candidate_index]
        lineage = {
            "parent_job_id": job.job_id, "candidate_index": candidate_index,
            "round": job.lineage["round"] + 1,
        }
        options = copy.deepcopy(job.options)

        def parse_candidate():
            try:
                return main.StudioDocument.from_cif(
                    cif, f"candidate_{candidate_index}_round_{lineage['round']}",
                    condition_provider=main.condition_provider,
                    validation_provider=main.validation_provider,
                )
            except Exception as error:
                raise HTTPException(422, detail=f"Cannot open candidate CIF: {error}") from error

        document = await asyncio.to_thread(parse_candidate)
        if job.status != "complete":
            raise HTTPException(409, detail="The source job is no longer complete")

        def add_candidate():
            try:
                session_id = main.store.add(document)
            except main.CapacityExceededError as error:
                raise HTTPException(429, detail=str(error)) from error
            return main._session_response(session_id, document.summary()), main.store.version(session_id)

        response, version = await asyncio.to_thread(add_candidate)
        key = (current_owner(), response["session_id"])
        session_lineages[key] = (version, lineage)
        while len(session_lineages) > MAX_JOBS:
            session_lineages.popitem(last=False)
        return {**response, "lineage": dict(lineage), "options": options}

    @router.post("/jobs/{job_id}/cancel")
    async def cancel(job_id: str) -> dict:
        job = find(job_id)
        job.discard("cancelled")
        if job.generating and job.task is not None:
            # run_cifs cancels only its not-yet-started worker. A started model
            # keeps its original shield, lock and retained worker reference.
            job.task.cancel()
        return job.response()

    from .trajectory_api import install_trajectory_routes

    install_trajectory_routes(router, find)
    before = {id(route) for route in studio.router.routes}
    studio.include_router(router)
    added = [route for route in studio.router.routes if id(route) not in before]
    studio.router.routes[:] = added + [route for route in studio.router.routes if route not in added]
    studio.openapi_schema = None
    studio.state.pymol_api = (added, jobs)
