"""CPU frontend router; importing this module never imports a scientific runtime.

BackendRouter('/absolute/backends.json').generate(cif, {**options, 'backend': 'f102'})
Configuration may instead be supplied by RFD4_BACKENDS_FILE. Selection is captured
per call, not shared between sessions. All request data travels exclusively on stdin.
See backend_worker.py for the stdlib worker protocol and option bounds.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import threading
import uuid
from pathlib import Path

from annotation_studio.generation_result import GenerationResult, report_generation_job

try:
    from .backend_worker import (
        MAX_REQUEST_BYTES, MAX_RESULT_BYTES, decode_json, encode_json, load_config,
        validate_result, validate_envelope,
    )
except ImportError:
    from backend_worker import (
        MAX_REQUEST_BYTES, MAX_RESULT_BYTES, decode_json, encode_json, load_config,
        validate_result, validate_envelope,
    )


class BackendError(RuntimeError):
    """Preserves original submission identity, including uncertain transports."""

    def __init__(self, message, *, job_id, backend, evidence=None):
        self.job_id = job_id
        self.backend = backend
        self.evidence = evidence or {}
        self.safe_message = message
        super().__init__(f"{message} [backend={backend}, job_id={job_id}]")


def _drain_worker(process, payload):
    """Keep a local worker's pipes open after caller timeout; never signal its owner."""
    try:
        process.communicate(payload)
    except (OSError, ValueError):
        pass


# Runs only the configured worker's stdlib helpers, never its CLI/main/execute.
# Request data is stdin, not shell text. Both transports use this same operation.
_RECOVER_JOB = r'''
import json
from pathlib import Path
import runpy
import sys

worker = runpy.run_path(sys.argv[1], run_name="backend_recovery_helpers")
decode, encode = worker["decode_json"], worker["encode_json"]
identity = {}
try:
    raw = sys.stdin.buffer.read(worker["MAX_REQUEST_BYTES"] + 1)
    if len(raw) > worker["MAX_REQUEST_BYTES"]:
        raise ValueError("request size")
    def compatible(value):
        if isinstance(value, dict) and isinstance(value.get("options"), dict) and value["options"].get("trajectory_stride") == 0:
            return {**value, "options": {key: item for key, item in value["options"].items() if key != "trajectory_stride"}}
        return value
    original = decode(raw)
    identity = {"job_id": original["job_id"], "backend": sys.argv[3]}
    payload = worker["validate_envelope"](compatible(original))
    _, backends = worker["load_config"](sys.argv[2])
    cfg = backends[sys.argv[3]]
    identity = {"job_id": payload["job_id"], "backend": cfg["id"]}
    if cfg["mode"] != sys.argv[5] or Path(cfg["job_root"]).resolve() != Path(sys.argv[4]).resolve():
        raise ValueError("backend configuration differs")
    root = Path(cfg["job_root"]).resolve() / payload["job_id"]
    identity["job_dir"] = str(root)
    if root.is_symlink() or not root.is_dir() or root.resolve() != root:
        raise ValueError("job directory identity")
    read = worker["_read_limited"]
    saved = decode(read(root / "request.json", worker["MAX_REQUEST_BYTES"]))
    worker["validate_envelope"](compatible(saved))
    def canonical(value):
        value = {**value, "options": dict(value["options"])}
        # The only compatibility equivalence: an omitted trajectory key means 0.
        if value["options"].get("trajectory_stride") == 0:
            value["options"].pop("trajectory_stride")
        # These validated options accept both JSON integer and real numbers.
        # Persistence/browser serialization may change 16.0 to 16 without
        # changing the scientific request. Integer-only seed/counts stay exact.
        for key in ("backbone_k", "latent_k", "partial_diffusion_percent"):
            if value["options"].get(key) is not None:
                value["options"][key] = float(value["options"][key])
        return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    if canonical(saved) != canonical(payload):
        raise ValueError("original request differs")
    result = None
    for name in ("result.json", "collection.json"):
        path = root / name
        if path.is_symlink():
            raise ValueError("symlinked receipt")
        if not path.exists():
            continue
        candidate = decode(read(path, worker["MAX_RESULT_BYTES"]))
        if not isinstance(candidate, dict) or any(candidate.get(key) != value for key, value in identity.items()):
            raise ValueError("saved result identity")
        if candidate.get("ok") is True and candidate.get("status") == "complete":
            # Older deployed workers have no trajectory validator. The current
            # frontend always validates both channels again before archival.
            worker["validate_designs"](candidate.get("designs"), payload["options"]["samples"])
            result = candidate
            break
        if (cfg["mode"] == "warm_http" and name == "result.json" and
                candidate.get("ok") is False and
                candidate.get("error") == "Warm service reported generation failure"):
            # This fixed worker message is emitted only after an SSE error
            # event. A transport timeout never establishes a failed model run.
            result = {**identity, "ok": False, "status": "failed",
                      "recovery_code": "warm_terminal_error"}
            break
    if result is None and cfg["mode"] == "native":
        # Existing collector verifies the exact task bytes, strict terminal queue
        # claim and exit 0, then writes only collection.json. Never resubmits.
        result = worker["collect_existing"](cfg, saved)
        if result.get("ok") is not True:
            result = {**identity, "ok": False, "status": "uncertain", "recovery_code": "native_unconfirmed"}
    elif result is None:
        result = {**identity, "ok": False, "status": "uncertain", "recovery_code": "warm_unconfirmed"}
except Exception:
    result = {**identity, "ok": False, "status": "uncertain", "recovery_code": "evidence_mismatch"}
sys.stdout.buffer.write(encode(result) + b"\n")
'''


class BackendRouter:
    def __init__(self, config_path=None):
        selected = config_path or os.environ.get("RFD4_BACKENDS_FILE")
        if not selected:
            raise ValueError("Provide config_path or RFD4_BACKENDS_FILE")
        self.config_path = str(Path(selected).absolute())
        self.config, self._backends = load_config(self.config_path)
        self.backend_ids = tuple(self._backends)
        self.default_backend = self.config["default_backend"]
        self.timeout_seconds = self.config.get("timeout_seconds", 3600)

    def _call(self, backend, payload, *, probe=False, collect=False, recover=False):
        cfg = self._backends[backend]
        job_id = payload["job_id"]
        args = [cfg["python"], cfg["worker_path"], "--config", cfg["worker_config"], "--backend", backend]
        if probe:
            args.append("--probe")
        if collect:
            args.append("--collect")
        if recover:
            args = [cfg["python"], "-c", _RECOVER_JOB, cfg["worker_path"], cfg["worker_config"],
                    backend, cfg["job_root"], cfg["mode"]]
        remote = cfg["transport"] == "ssh"
        if remote:
            # Only trusted configuration enters the remote shell command. No CIF,
            # option, job ID, environment override, token or cookie is interpolated.
            args = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                    "-o", "ConnectionAttempts=1", "-o", "StrictHostKeyChecking=yes",
                    cfg["host"], shlex.join(args)]
        wire_payload = payload
        if not probe and payload.get("options", {}).get("trajectory_stride") == 0:
            # Old deployed workers reject this new key even when disabled.
            # Do not omit nonzero requests or mutate the captured run options.
            wire_payload = {**payload, "options": {key: value for key, value in payload["options"].items()
                                                   if key != "trajectory_stride"}}
        request = encode_json(wire_payload)
        if len(request) > MAX_REQUEST_BYTES:
            raise ValueError("Request exceeds size limit")
        evidence = {"job_id": job_id, "backend": backend, "job_dir": str(Path(cfg["job_root"]) / job_id)}
        worker_env = None
        if not remote and cfg["mode"] == "native" and os.environ.get("CUDA_VISIBLE_DEVICES") == "":
            # CPU frontend's empty mask must not hide GPUs from the native queue.
            # Preserve explicit nonempty masks and every other inherited variable.
            worker_env = os.environ.copy()
            worker_env.pop("CUDA_VISIBLE_DEVICES")
        try:
            process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, start_new_session=True, env=worker_env)
        except OSError:
            message = ("Could not start recovery transport; the original job is unchanged. Do not resubmit."
                       if recover else "Could not start backend transport; no job was submitted by this call")
            raise BackendError(message, job_id=job_id, backend=backend,
                               evidence={**evidence, "status": "uncertain" if recover else "rejected"}) from None
        try:
            # Worker has its own scientific deadline. A small transport grace lets
            # it persist uncertainty and return scheduler/event identity first.
            stdout, _ = process.communicate(request, timeout=(min(30, self.timeout_seconds) if probe or recover else self.timeout_seconds) + 15)
        except subprocess.TimeoutExpired:
            if remote:
                # Stop only this local SSH transport, not the remote queue/model.
                process.kill()
                process.communicate()
            else:
                threading.Thread(target=_drain_worker, args=(process, None), daemon=True).start()
            raise BackendError("Transport deadline reached; original job may remain active. Do not retry or migrate.",
                               job_id=job_id, backend=backend, evidence=evidence) from None
        except OSError:
            threading.Thread(target=_drain_worker, args=(process, None), daemon=True).start()
            raise BackendError("Backend transport interrupted; original job state is uncertain. Do not retry or migrate.",
                               job_id=job_id, backend=backend, evidence=evidence) from None
        try:
            if len(stdout) > MAX_RESULT_BYTES:
                raise ValueError("Oversized worker response")
            result = decode_json(stdout)
            if not isinstance(result, dict) or result.get("job_id") != job_id or result.get("backend") != backend:
                raise ValueError("Worker identity mismatch")
        except (ValueError, UnicodeError):
            raise BackendError("Invalid worker response; submission state uncertain. Do not retry.",
                               job_id=job_id, backend=backend, evidence=evidence) from None
        if process.returncode != 0 or result.get("ok") is not True:
            # Do not reflect arbitrary remote stderr into UI (it may contain secrets).
            status = result.get("status")
            terminal_error = (cfg["mode"] == "warm_http" and (
                result.get("recovery_code") == "warm_terminal_error" or
                result.get("error") == "Warm service reported generation failure"))
            if terminal_error:
                raise BackendError(
                    "The original model request ended with an error and produced no result. "
                    "Review its input conditions before starting a new design; this request was not retried.",
                    job_id=job_id, backend=backend,
                    evidence={**evidence, "status": "failed", "terminal_event": "error"})
            if recover:
                message = {
                    "native_unconfirmed": "The original native job is not yet collectable with confirmed successful evidence. Its owner was not touched; do not resubmit.",
                    "warm_unconfirmed": "The original warm job has no saved successful result yet. No new job was submitted; check the original backend job.",
                    "evidence_mismatch": "Recovery refused: the original request, job directory or saved result could not be verified. No new job was submitted.",
                }.get(result.get("recovery_code"), "Original-job recovery could not be confirmed. No new job was submitted; inspect the original evidence.")
                raise BackendError(message, job_id=job_id, backend=backend,
                                   evidence={**evidence, "status": "uncertain"})
            raise BackendError(f"Backend did not complete successfully (status={status if status in ('refused', 'failed', 'uncertain') else 'unknown'}). Inspect original job evidence; do not retry automatically.",
                               job_id=job_id, backend=backend, evidence={**evidence, "status": status})
        return result

    def generate(self, cif, options_with_backend):
        if not isinstance(options_with_backend, dict):
            raise ValueError("options must be an object")
        options = dict(options_with_backend)
        backend = options.pop("backend", self.default_backend)
        if not isinstance(backend, str) or backend not in self._backends:
            raise ValueError("Unknown backend")
        payload = validate_envelope({"job_id": uuid.uuid4().hex, "cif": cif, "options": options})
        report_generation_job(backend=backend, job_id=payload["job_id"])
        result = self._call(backend, payload)
        try:
            if result.get("status") != "complete":
                raise ValueError("Worker did not report completion")
            outputs = validate_result(result.get("designs"), result.get("trajectories"),
                                      payload["options"]["samples"], payload["options"]["trajectory_stride"])
            return GenerationResult(
                outputs["designs"], outputs["trajectories"], backend=backend, job_id=payload["job_id"],
                evidence={"backend": backend, "job_id": payload["job_id"], "status": "complete"},
                metadata={key: value for key, value in result.items() if key not in {"designs", "trajectories"}},
            )
        except (ValueError, RuntimeError):
            raise BackendError("Invalid completed result; retain original job evidence", job_id=payload["job_id"],
                               backend=backend, evidence={"job_id": payload["job_id"]}) from None

    def probe(self, backend=None):
        """Read-only paths/CLI inspection or authenticated warm-service config GET.

        Does not execute CLI help, query a GPU, create a job, or load any model.
        A ready fact is a preflight observation, not scientific-run qualification.
        """
        selected = self.default_backend if backend is None else backend
        if not isinstance(selected, str) or selected not in self._backends:
            raise ValueError("Unknown backend")
        return self._call(selected, {"job_id": uuid.uuid4().hex}, probe=True)

    def recover(self, cif, options_with_backend, job_id):
        """Recover only the original saved job; never allocate an ID or generate.

        Reads matching result/collection receipts for either backend mode. Native
        jobs without a successful receipt use the existing strict collector only.
        """
        if not isinstance(options_with_backend, dict):
            raise ValueError("options must be an object")
        options = dict(options_with_backend)
        backend = options.pop("backend", self.default_backend)
        if not isinstance(backend, str) or backend not in self._backends:
            raise ValueError("Unknown backend")
        payload = validate_envelope({"job_id": job_id, "cif": cif, "options": options})
        result = self._call(backend, payload, recover=True)
        try:
            if result.get("status") != "complete":
                raise ValueError("Original job has no successful result")
            outputs = validate_result(result.get("designs"), result.get("trajectories"),
                                      payload["options"]["samples"], payload["options"]["trajectory_stride"])
            return GenerationResult(
                outputs["designs"], outputs["trajectories"], backend=backend, job_id=job_id,
                evidence={"backend": backend, "job_id": job_id, "status": "complete"},
                metadata={key: value for key, value in result.items() if key not in {"designs", "trajectories"}},
            )
        except (ValueError, RuntimeError):
            raise BackendError("Invalid recovered result; retain the original job evidence. Do not resubmit.",
                               job_id=job_id, backend=backend, evidence={"status": "uncertain"}) from None

    def collect(self, cif, options_with_backend, *, job_id):
        """Explicit zero-model recovery; pass the exact original saved options.

        Does not resubmit a job, and refuses jobs without bound done/exit-0 claims.
        The worker creates collection.json once, preserving the old result.json.
        """
        if not isinstance(options_with_backend, dict):
            raise ValueError("options must be an object")
        options = dict(options_with_backend)
        backend = options.pop("backend", self.default_backend)
        if not isinstance(backend, str) or backend not in self._backends:
            raise ValueError("Unknown backend")
        if self._backends[backend]["mode"] != "native":
            raise ValueError("Collection is only supported for native jobs")
        payload = {"job_id": job_id, "cif": cif, "options": options}
        validated = validate_envelope(payload)
        result = self._call(backend, payload, collect=True)
        try:
            if result.get("status") != "complete":
                raise ValueError("Worker did not report completion")
            outputs = validate_result(result.get("designs"), result.get("trajectories"),
                                      validated["options"]["samples"], validated["options"]["trajectory_stride"])
            return GenerationResult(
                outputs["designs"], outputs["trajectories"], backend=backend, job_id=job_id,
                evidence={"backend": backend, "job_id": job_id, "status": "complete"},
                metadata={key: value for key, value in result.items() if key not in {"designs", "trajectories"}},
            )
        except (ValueError, RuntimeError):
            raise BackendError("Invalid collected result; retain original job evidence", job_id=job_id,
                               backend=backend, evidence={"job_id": job_id}) from None
