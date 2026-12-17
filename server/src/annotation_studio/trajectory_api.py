"""Owner-scoped access to saved native trajectories and CPU condition analysis."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from threading import RLock

from fastapi import HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal


class AssessmentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # -1 is the separately decoded final candidate, never the last x1 frame.
    frame_index: int = Field(ge=-1, strict=True)
    condition_ids: list[str] | None = Field(default=None, max_length=10000)
    hbond_model: Literal["rosetta", "plip"] = "rosetta"
    inter_chain_only: bool = True


def install_trajectory_routes(router, find_job):
    from .trajectory_analysis import TrajectoryAnalysis

    cache = OrderedDict()
    cache_lock = RLock()

    def candidate(job_id, candidate_index):
        job = find_job(job_id)
        if job.status != "complete" or job.designs is None:
            raise HTTPException(409, detail="Only completed candidates can be inspected")
        if not 0 <= candidate_index < len(job.designs):
            raise HTTPException(404, detail="Candidate not found")
        return job

    def record(job, candidate_index):
        return next((item for item in job.trajectories if item.get("candidate_index") == candidate_index),
                    {"status": "unavailable", "reason": "generation_did_not_save_trajectory",
                     "candidate_index": candidate_index, "kind": "x1"})

    def analyze(job, candidate_index, operation, *, final=False):
        key = (id(job), candidate_index, final)
        try:
            with cache_lock:
                if key not in cache:
                    trajectory = ({"status": "available", "kind": "final_candidate",
                                   "cif": job.designs[candidate_index], "frame_axis": "candidate"}
                                  if final else record(job, candidate_index))
                    if trajectory.get("status") != "available":
                        raise HTTPException(409, detail=trajectory.get("reason", "Trajectory unavailable"))
                    # Retain the owner-scoped job object so Python cannot reuse
                    # its id while this cache entry is alive. A caller-supplied
                    # job_id alone is not unique across owners or expirations.
                    cache[key] = (job, TrajectoryAnalysis(
                        job.input_cif, job.designs[candidate_index], trajectory), RLock())
                    while len(cache) > 8:
                        cache.popitem(last=False)
                cache.move_to_end(key)
                _, analyzer, lock = cache[key]
            with lock:
                return operation(analyzer)
        except HTTPException:
            raise
        except (IndexError, KeyError, ValueError) as error:
            raise HTTPException(422, detail=str(error)) from error

    @router.get("/jobs/{job_id}/candidates/{candidate_index}/trajectory")
    async def metadata(job_id: str, candidate_index: int):
        job = candidate(job_id, candidate_index)
        trajectory = record(job, candidate_index)
        if trajectory.get("status") != "available":
            # Final-condition inspection remains possible without a trajectory.
            result = await asyncio.to_thread(analyze, job, candidate_index,
                                             lambda a: a.metadata(), final=True)
            return {**result, "status": "unavailable", "frame_count": 0,
                    "reason": trajectory.get("reason", "generation_did_not_save_trajectory"),
                    "kind": "x1", "final_candidate_available": True}
        result = await asyncio.to_thread(analyze, job, candidate_index, lambda a: a.metadata())
        return {**result, "final_candidate_available": True}

    @router.get("/jobs/{job_id}/candidates/{candidate_index}/trajectory/frames/{frame_index}")
    async def frame(job_id: str, candidate_index: int, frame_index: int):
        if frame_index < -1:
            raise HTTPException(422, detail="Invalid frame index")
        job = candidate(job_id, candidate_index)
        result = await asyncio.to_thread(
            analyze, job, candidate_index, lambda a: a.frame(0 if frame_index == -1 else frame_index),
            final=frame_index == -1)
        return {**result, "session_id": f"trajectory:{job_id}:{candidate_index}",
                "frame_index": frame_index, "frame_kind": "final_candidate" if frame_index == -1 else "x1"}

    @router.post("/jobs/{job_id}/candidates/{candidate_index}/trajectory/evaluate")
    async def evaluate(job_id: str, candidate_index: int, request: AssessmentRequest):
        job = candidate(job_id, candidate_index)
        result = await asyncio.to_thread(
            analyze, job, candidate_index,
            lambda a: a.evaluate(0 if request.frame_index == -1 else request.frame_index,
                                 request.condition_ids, hbond_model=request.hbond_model,
                                 inter_chain_only=request.inter_chain_only),
            final=request.frame_index == -1)
        return {**result, "frame_index": request.frame_index,
                "frame_kind": "final_candidate" if request.frame_index == -1 else "x1"}

    @router.get("/jobs/{job_id}/candidates/{candidate_index}/trajectory/cif")
    async def raw_cif(job_id: str, candidate_index: int):
        job = candidate(job_id, candidate_index)
        trajectory = record(job, candidate_index)
        if trajectory.get("status") != "available":
            raise HTTPException(409, detail="This generation has no saved trajectory")
        return PlainTextResponse(trajectory["cif"], media_type="chemical/x-mmcif",
                                 headers={"Content-Disposition":
                                          f'attachment; filename="candidate-{candidate_index}-x1.cif"'})
