"""Stdlib-only backend worker. Deployment configuration is trusted; stdin is not.

Usage: python backend_worker.py --config /absolute/backends.json --backend f102
stdin: {"job_id": "<32 lowercase hex>", "cif": "...", "options": {...}}
Add --probe for read-only inspection (stdin then contains only job_id).
Add --collect to recover an existing native job using its exact saved envelope;
only collection.json is created, leaving result.json and the original owner alone.
Exactly one JSON response is written to stdout; no credentials enter job evidence.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import math
import os
import re
import shlex
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

MAX_CIF_BYTES = 16 * 1024 * 1024
MAX_REQUEST_BYTES = MAX_CIF_BYTES + 64 * 1024
MAX_RESULT_BYTES = 128 * 1024 * 1024
JOB_ID = re.compile(r"[0-9a-f]{32}\Z")
BACKEND_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
OPTION_DEFAULTS = {
    "thinking": "medium", "samples": 1, "seed": 42,
    "backbone_k": None, "latent_k": None, "partial_diffusion": False,
    "partial_diffusion_percent": 70, "trajectory_stride": 0,
}
COMMON_FIELDS = {
    "id", "mode", "transport", "host", "python", "worker_path", "worker_config",
    "job_root",
}
NATIVE_FIELDS = {"scheduler_path", "native_command", "native_job_root", "min_free_memory_mib"}
HTTP_FIELDS = {"token_file"}


class BackendFailure(RuntimeError):
    """An intentionally credential-free operational failure."""


class CollectionRefused(BackendFailure):
    """Recovery is not authorized by matching, completed job evidence."""


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def decode_json(raw):
    def invalid_constant(_):
        raise ValueError("Non-finite JSON number")
    return json.loads(raw, object_pairs_hook=_pairs, parse_constant=invalid_constant)


def encode_json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def _text(value):
    return isinstance(value, str) and bool(value) and not any(ord(c) < 32 for c in value)


def _absolute(value):
    return _text(value) and Path(value).is_absolute()


def load_config(path):
    if not _absolute(str(path)):
        raise ValueError("Configuration path must be absolute")
    with open(path, "rb") as handle:
        raw = handle.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("Configuration is too large")
    config = decode_json(raw)
    if not isinstance(config, dict) or set(config) - {"backends", "default_backend", "timeout_seconds"}:
        raise ValueError("Invalid configuration fields")
    timeout = config.get("timeout_seconds", 3600)
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 1 <= timeout <= 3600:
        raise ValueError("timeout_seconds must be between 1 and 3600")
    rows = config.get("backends")
    if not isinstance(rows, list) or not rows:
        raise ValueError("backends must be a nonempty array")
    backends = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid backend entry")
        kind = row.get("mode")
        allowed = COMMON_FIELDS | (NATIVE_FIELDS if kind == "native" else HTTP_FIELDS)
        if kind not in ("native", "warm_http") or set(row) - allowed:
            raise ValueError("Invalid backend mode or fields")
        name = row.get("id")
        if not isinstance(name, str) or not BACKEND_ID.fullmatch(name) or name in backends:
            raise ValueError("Backend IDs must be unique simple identifiers")
        if row.get("transport") not in ("local", "ssh"):
            raise ValueError("Invalid backend transport")
        host = row.get("host")
        if row["transport"] == "ssh":
            if not isinstance(host, str) or not re.fullmatch(r"(?:[A-Za-z0-9_.-]+@)?[A-Za-z0-9][A-Za-z0-9_.-]*", host):
                raise ValueError("SSH host must be a fixed host alias or user@host")
        elif host is not None:
            raise ValueError("Local backend must not specify host")
        for key in ("python", "worker_path", "worker_config", "job_root"):
            if not _absolute(row.get(key)):
                raise ValueError(f"{key} must be an absolute path")
        if kind == "native":
            if not _absolute(row.get("scheduler_path")):
                raise ValueError("scheduler_path must be an absolute path")
            if "native_job_root" in row and not _absolute(row["native_job_root"]):
                raise ValueError("native_job_root must be an absolute path")
            if "min_free_memory_mib" in row:
                threshold = row["min_free_memory_mib"]
                if type(threshold) is not int or threshold <= 0:
                    raise ValueError("min_free_memory_mib must be a positive integer")
            command = row.get("native_command")
            if not isinstance(command, list) or not command or not all(_text(arg) for arg in command) or not _absolute(command[0]):
                raise ValueError("native_command must be argv starting with an absolute executable")
        elif not _absolute(row.get("token_file")):
            raise ValueError("token_file must be an absolute path")
        backends[name] = dict(row)
    if config.get("default_backend") not in backends:
        raise ValueError("default_backend must name a configured backend")
    return config, backends


def validate_options(options):
    """Mirror GenerationOptions' exact allowlist without importing its GPU/UI stack."""
    if not isinstance(options, dict) or set(options) - OPTION_DEFAULTS.keys():
        raise ValueError("Unknown generation option")
    values = {**OPTION_DEFAULTS, **options}
    if values["thinking"] not in ("low", "medium", "high"):
        raise ValueError("Invalid thinking")
    for key, lower, upper in (("samples", 1, 8), ("seed", 0, 2**32 - 1), ("trajectory_stride", 0, 1000)):
        if type(values[key]) is not int or not lower <= values[key] <= upper:
            raise ValueError(f"Invalid {key}")
    if type(values["partial_diffusion"]) is not bool:
        raise ValueError("Invalid partial_diffusion")
    for key, upper in (("backbone_k", 20), ("latent_k", 6), ("partial_diffusion_percent", 100)):
        value = values[key]
        if value is None and key != "partial_diffusion_percent":
            continue
        if type(value) not in (int, float) or not math.isfinite(value) or not 1 <= value <= upper:
            raise ValueError(f"Invalid {key}")
    return values


def validate_envelope(payload, probe=False):
    expected = {"job_id"} if probe else {"job_id", "cif", "options"}
    if not isinstance(payload, dict) or set(payload) != expected:
        raise ValueError("Invalid request envelope")
    job_id = payload["job_id"]
    if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
        raise ValueError("Invalid job_id")
    if probe:
        return dict(payload)
    cif = payload["cif"]
    if not isinstance(cif, str) or not cif.strip() or "\0" in cif or len(cif.encode("utf-8")) > MAX_CIF_BYTES:
        raise ValueError("CIF must be nonempty UTF-8 text, at most 16 MiB")
    return {"job_id": job_id, "cif": cif, "options": validate_options(payload["options"])}


def validate_designs(designs, count):
    if not isinstance(designs, list) or len(designs) != count:
        raise BackendFailure("Unexpected design count")
    total = 0
    for design in designs:
        if not isinstance(design, str) or not design.strip() or "\0" in design:
            raise BackendFailure("Empty or invalid design")
        size = len(design.encode("utf-8"))
        total += size
        if size > MAX_CIF_BYTES or total > MAX_RESULT_BYTES:
            raise BackendFailure("Design result exceeds size limit")
    if len(encode_json(designs)) > MAX_RESULT_BYTES - 64 * 1024:
        raise BackendFailure("Encoded design result exceeds size limit")
    return designs


def unavailable_trajectory(index, stride, reason, **metadata):
    return {"candidate_index": index, "status": "unavailable", "kind": "x1",
            "frame_axis": "saved_frame", "stride": stride, "reason": reason, **metadata}


def validate_result(designs, trajectories, count, stride):
    """Validate both result channels, including their combined JSON byte budget."""
    designs = validate_designs(designs, count)
    if trajectories is None or trajectories == []:
        reason = ("Trajectory saving was disabled (trajectory_stride=0)" if stride == 0
                  else "Backend did not return a native x1 trajectory; no replay was attempted")
        trajectories = [unavailable_trajectory(i, stride, reason) for i in range(count)]
    if not isinstance(trajectories, list) or len(trajectories) != count:
        raise BackendFailure("Unexpected trajectory count")
    required = {"candidate_index", "status", "kind", "frame_axis", "stride"}
    for index, row in enumerate(trajectories):
        if (not isinstance(row, dict) or not required <= row.keys()
                or row.keys() - required - {"cif", "reason", "source_name"}
                or type(row["candidate_index"]) is not int or row["candidate_index"] != index
                or row["status"] not in ("available", "unavailable")
                or row["kind"] != "x1" or row["frame_axis"] != "saved_frame"
                or type(row["stride"]) is not int or row["stride"] != stride):
            raise BackendFailure("Invalid trajectory metadata or candidate identity")
        if "reason" in row and not _text(row["reason"]):
            raise BackendFailure("Invalid trajectory reason")
        if "source_name" in row:
            name = row["source_name"]
            if (not _text(name) or "\\" in name or name.startswith("/")
                    or any(part in ("", ".", "..") for part in name.split("/"))):
                raise BackendFailure("Invalid trajectory source name")
        if row["status"] == "available":
            cif = row.get("cif")
            if stride == 0 or not isinstance(cif, str) or not cif.strip() or "\0" in cif:
                raise BackendFailure("Invalid trajectory CIF")
        elif "cif" in row:
            raise BackendFailure("Unavailable trajectory must not contain a CIF")
    if len(encode_json({"designs": designs, "trajectories": trajectories})) > MAX_RESULT_BYTES - 64 * 1024:
        raise BackendFailure("Encoded designs and trajectories exceed result size limit")
    return {"designs": designs, "trajectories": trajectories}


def _check_result_path(path, output_root):
    if output_root not in path.resolve().parents:
        raise BackendFailure("Native CIF escaped result directory")
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents if parent != output_root and output_root in parent.parents):
        raise BackendFailure("Symlinked native result refused")


def collect_outputs(output_root, count, stride):
    """Read final CIFs and exact same-candidate native x1 files before cleanup.

    Recognize direct candidate directories and native inference_samples/candidate
    directories. Never infer identity from trajectory ordering. Noncanonical
    legacy final paths remain usable, but cannot claim a trajectory association.
    """
    output_root = Path(output_root)
    if output_root.is_symlink() or not output_root.is_dir():
        raise BackendFailure("Invalid native results directory")
    output_root = output_root.resolve()
    files = sorted(path for path in output_root.rglob("*.cif")
                   if "trajectories" not in path.relative_to(output_root).parts[:-1])
    if len(files) != count:
        raise BackendFailure("Unexpected native CIF file count")
    designs = []
    for path in files:
        _check_result_path(path, output_root)
        if not path.is_file() or not 0 < path.stat().st_size <= MAX_CIF_BYTES:
            raise BackendFailure("Invalid native CIF file")
        designs.append(_read_limited(path, MAX_CIF_BYTES).decode("utf-8"))
    result = validate_result(designs, None, count, stride)
    if stride == 0:
        return result, files
    # Reserve all unavailable entries and envelope space before reading any large
    # trajectory. JSON escaping counts toward the limit, not just raw file size.
    encoded_size = len(encode_json(result))
    limit = MAX_RESULT_BYTES - 64 * 1024
    # Later candidates still need room for their source paths/failure reasons.
    trajectory_limit = limit - 4096 * count
    for index, final in enumerate(files):
        example_id = final.parent.name
        if (final.parent.parent not in (output_root, output_root / "inference_samples")
                or final.name != f"{example_id}_generated.cif"):
            row = unavailable_trajectory(index, stride, "Final CIF path does not uniquely identify a native candidate")
        else:
            path = final.parent / "trajectories" / f"{example_id}_trajectory_x1.cif"
            metadata = {"source_name": path.relative_to(output_root).as_posix()}
            try:
                _check_result_path(path, output_root)
                if not path.is_file():
                    raise BackendFailure("Native x1 trajectory file was not produced")
                if not 0 < path.stat().st_size <= max(0, trajectory_limit - encoded_size):
                    raise BackendFailure("Native x1 trajectory is empty or exceeds the combined result size limit")
                cif = _read_limited(path, max(0, trajectory_limit - encoded_size)).decode("utf-8")
                if not cif.strip() or "\0" in cif:
                    raise BackendFailure("Native x1 trajectory contains invalid text")
                row = {"candidate_index": index, "status": "available", "kind": "x1",
                       "frame_axis": "saved_frame", "stride": stride, "cif": cif, **metadata}
            except (OSError, UnicodeError, BackendFailure) as exc:
                reason = str(exc) if isinstance(exc, BackendFailure) else "Native x1 trajectory could not be read as UTF-8"
                row = unavailable_trajectory(index, stride, reason, **metadata)
        old_size = len(encode_json(result["trajectories"][index]))
        new_size = len(encode_json(row))
        if row["status"] == "available" and encoded_size - old_size + new_size > trajectory_limit:
            row = unavailable_trajectory(index, stride, "Encoded x1 trajectory exceeds the combined result size limit")
            new_size = len(encode_json(row))
        result["trajectories"][index] = row
        encoded_size += new_size - old_size
    return validate_result(designs, result["trajectories"], count, stride), files


def _write_new(path, value, raw=False):
    data = value if raw else encode_json(value)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _event(root, event, **facts):
    with os.fdopen(os.open(root / "events.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "ab") as handle:
        handle.write(encode_json({"time": time.time(), "event": event, **facts}) + b"\n")


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Backend deadline reached")
    return remaining


# sub13 has relative imports even when deployed as two task-private source files.
# Load it unchanged as a synthetic package, using the configured stdlib Python.
SCHEDULER_BOOTSTRAP = """import sys, types
from pathlib import Path
path = Path(sys.argv[1]).resolve()
package = types.ModuleType('_rfd4_queue')
package.__path__ = [str(path.parent)]
sys.modules[package.__name__] = package
sys.argv = sys.argv[1:]
module = types.ModuleType('__main__')
module.__file__ = str(path)
module.__package__ = package.__name__
sys.modules['__main__'] = module
exec(compile(path.read_bytes(), str(path), 'exec'), module.__dict__)
"""


def native_argv(cfg, payload):
    root = Path(cfg.get("native_job_root", cfg["job_root"])) / payload["job_id"]
    options = payload["options"]
    overrides = [f"recycle_strategy=thinking_{options['thinking']}"]
    if options["partial_diffusion"]:
        overrides.append(f"generation.args.partial_trajectory_fraction_steps={options['partial_diffusion_percent'] / 100}")
    for modality, key in (("bb_ca", "backbone_k"), ("local_latents", "latent_k")):
        if options[key] is not None:
            overrides.append(f"generation.model.{modality}.simulation_step_params.tsr_k={options[key]}")
    if options.get("trajectory_stride", 0):
        overrides.extend([
            f"generation.args.save_trajectory_every={options['trajectory_stride']}",
            "generation.args.bb_ca_only_trajectories=false",
            "generation.args.dump_noisy_trajectories=false",
        ])
    return [
        *cfg["native_command"], *overrides,
        f"inputs={json.dumps(str(root / 'input.cif'))}",
        f"out_dir={json.dumps(str(root / 'results'))}",
        f"seed={options['seed']}", f"batch_size={options['samples']}",
        f"num_replicates={options['samples']}", "num_workers=0", "~metrics",
        "inference_backend=native", "compile_lengths=null", "skip_existing=false",
        "compress_outputs=false",
    ]


def native_task_bytes(cfg, payload):
    return (payload["job_id"] + "|" + shlex.join(native_argv(cfg, payload)) + "\n").encode("utf-8")


def _read_limited(path, limit):
    if path.is_symlink():
        raise BackendFailure("Symlinked job evidence refused")
    with path.open("rb") as handle:
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise BackendFailure("Job evidence exceeds size limit")
    return raw


def collect_native(cfg, payload, root):
    """Read-only collection: never starts a queue/model or modifies job evidence.

    The original envelope, regenerated exact task bytes and manifest SHA bind the
    terminal claim to this job and current trusted native command configuration.
    Transient .exitcode files are intentionally not consulted.
    """
    if cfg["mode"] != "native":
        raise CollectionRefused("Collection is only supported for native jobs")
    validated = validate_envelope(payload)
    root = Path(root)
    expected_root = Path(cfg["job_root"]).resolve() / validated["job_id"]
    if root.is_symlink() or root.resolve() != expected_root or not root.is_dir():
        raise CollectionRefused("Original job directory does not match configured job identity")
    root = expected_root
    saved = decode_json(_read_limited(root / "request.json", MAX_REQUEST_BYTES))
    validate_envelope(saved)
    # JSON object order is irrelevant; missing fields and numeric representations
    # are not silently normalized into a different recovery request.
    canonical = lambda value: json.dumps(value, ensure_ascii=False, allow_nan=False,
                                         sort_keys=True, separators=(",", ":"))
    if canonical(saved) != canonical(payload):
        raise CollectionRefused("Collection envelope differs from original request")
    if _read_limited(root / "input.cif", MAX_CIF_BYTES) != validated["cif"].encode("utf-8"):
        raise BackendFailure("Original input CIF does not match the bound request")
    expected_tasks = native_task_bytes(cfg, validated)
    tasks = _read_limited(root / "tasks.txt", 1024 * 1024)
    if tasks != expected_tasks:
        raise BackendFailure("Original task command differs from exact configured request")
    tasks_sha256 = hashlib.sha256(tasks).hexdigest()
    claims_path = root / "queue" / "claims.json"
    if claims_path.parent.is_symlink():
        raise BackendFailure("Symlinked queue evidence refused")
    claims = decode_json(_read_limited(claims_path, 1024 * 1024))
    contract = {"tasks_file": str(root / "tasks.txt"), "tasks_sha256": tasks_sha256,
                "task_count": 1, "log_root": str(root / "logs")}
    if (not isinstance(claims, dict) or type(claims.get("version")) is not int
            or claims["version"] != 1 or claims.get("claim_recovery") != "strict"
            or claims.get("contract") != contract):
        raise BackendFailure("Persistent queue contract does not match this exact job")
    task_key = "0000_" + validated["job_id"]
    records = claims.get("tasks")
    if not isinstance(records, dict) or set(records) != {task_key}:
        raise BackendFailure("Queue must contain exactly this job's single task")
    record = records[task_key]
    if (not isinstance(record, dict) or record.get("task_name") != validated["job_id"]
            or type(record.get("task_index")) is not int or record["task_index"] != 0):
        raise BackendFailure("Persistent task identity mismatch")
    if record.get("status") != "done" or record.get("claim_uncertain"):
        raise CollectionRefused("Original task is not confirmed done; leave its owner untouched")
    finished = record.get("finished_ts")
    if (type(record.get("exit_code")) is not int or record["exit_code"] != 0
            or type(finished) not in (int, float) or not math.isfinite(finished) or finished <= 0):
        raise BackendFailure("Persistent task has no successful terminal receipt")
    outputs, files = collect_outputs(root / "results", validated["options"]["samples"],
                                     validated["options"]["trajectory_stride"])
    return {"ok": True, "status": "complete",
            **outputs,
            "evidence": {"tasks_sha256": tasks_sha256,
                         "command_sha256": hashlib.sha256(tasks.split(b"|", 1)[1][:-1]).hexdigest(),
                         "claim_task": task_key, "exit_code": 0, "finished_ts": finished,
                         "cif_files": [str(path.relative_to(root)) for path in files]}}


def collect_existing(cfg, payload):
    """Explicit recovery writes one new receipt only after all checks pass."""
    validated = validate_envelope(payload)
    root = Path(cfg["job_root"]).resolve() / validated["job_id"]
    identity = {"job_id": validated["job_id"], "backend": cfg["id"], "job_dir": str(root)}
    collection = root / "collection.json"
    try:
        if collection.exists() or collection.is_symlink():
            raise CollectionRefused("Collection receipt already exists; overwrite refused")
        result = {**collect_native(cfg, payload, root), **identity}
        _write_new(collection, result)
        return result
    except (CollectionRefused, FileExistsError) as exc:
        error = str(exc) if isinstance(exc, CollectionRefused) else "Collection receipt already exists; overwrite refused"
        return {**identity, "ok": False, "status": "refused", "error": error}
    except BackendFailure as exc:
        return {**identity, "ok": False, "status": "failed", "error": str(exc)}
    except Exception:
        return {**identity, "ok": False, "status": "failed", "error": "Could not verify or collect original native job evidence"}


def run_native(cfg, payload, root, deadline):
    _write_new(root / "input.cif", payload["cif"].encode("utf-8"), raw=True)
    (root / "results").mkdir(mode=0o700)
    tasks = root / "tasks.txt"
    # Only trusted argv and generated paths enter the scheduler's shell task file.
    _write_new(tasks, native_task_bytes(cfg, payload), raw=True)
    # An explicit host threshold is shared admission, not a measured peak budget.
    admission_mode = "shared" if "min_free_memory_mib" in cfg else "calibrate"
    command = [
        cfg["python"], "-c", SCHEDULER_BOOTSTRAP, cfg["scheduler_path"],
        "local-queue", "--tasks-file", str(tasks), "--state-dir", str(root / "queue"),
        "--log-dir", str(root / "logs"), "--admission-mode", admission_mode,
        "--task-memory-mib", "0", "--min-free-memory-mib", str(cfg.get("min_free_memory_mib", 0)), "--devices", "auto",
        "--claim-recovery", "strict", "--env-file", "/dev/null", "--poll-interval", "2",
    ]
    (root / "logs").mkdir(mode=0o700)
    with os.fdopen(os.open(root / "logs" / "scheduler.log", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as log:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                   cwd=root, start_new_session=True)
    _event(root, "scheduler_started", scheduler_pid=process.pid)
    try:
        code = process.wait(timeout=_remaining(deadline))
    except (TimeoutError, subprocess.TimeoutExpired):
        # No terminate/kill: the original scheduler retains monitoring and ownership.
        return {"ok": False, "status": "uncertain", "error": "Deadline reached; original queue may still be running. Do not resubmit.",
                "scheduler_pid": process.pid}
    _event(root, "scheduler_exited", returncode=code)
    if code != 0:
        raise BackendFailure("Native scheduler/CLI failed; inspect this job's queue and logs")
    return collect_native(cfg, payload, root)


class WarmClient:
    def __init__(self, cfg, deadline):
        with open(cfg["token_file"], "rb") as handle:
            raw = handle.read(8193)
        if len(raw) > 8192:
            raise BackendFailure("Invalid warm service credential file")
        token = raw.decode("ascii").strip()
        if not 32 <= len(token) <= 8192 or any(ord(c) < 33 or ord(c) > 126 for c in token):
            raise BackendFailure("Invalid warm service credential file")
        self.headers = {"Authorization": "Bearer " + token}
        self.deadline = deadline

    @contextmanager
    def open(self, path, data=None):
        headers = dict(self.headers)
        if data is not None:
            headers["Content-Type"] = "application/json"
        # Direct loopback only: no proxy, redirect handler, cookie jar or retries.
        connection = http.client.HTTPConnection("127.0.0.1", 17860, timeout=_remaining(self.deadline))
        response = None
        try:
            connection.connect()
            sock = connection.sock
            sock.settimeout(_remaining(self.deadline))
            connection.request("POST" if data is not None else "GET", path, body=data, headers=headers)
            sock.settimeout(_remaining(self.deadline))
            response = connection.getresponse()
            if response.status != 200:
                raise BackendFailure(f"Warm service HTTP {response.status}; redirects refused")
            yield response, sock
        finally:
            if response is not None:
                response.close()
            connection.close()

    def chunks(self, response, sock, limit):
        size = 0
        while True:
            sock.settimeout(_remaining(self.deadline))
            chunk = response.read1(min(64 * 1024, limit - size + 1))
            _remaining(self.deadline)
            if not chunk:
                return
            size += len(chunk)
            if size > limit:
                raise BackendFailure("Warm service response exceeds size limit")
            yield chunk

    def read_json(self, path, data=None, limit=1024 * 1024):
        with self.open(path, data) as (response, sock):
            raw = b"".join(self.chunks(response, sock, limit))
        return decode_json(raw)

    def terminal(self, event_id):
        with self.open("/design/gradio_api/call/generate_cif/" + event_id) as (response, sock):
            if "text/event-stream" not in response.headers.get("Content-Type", ""):
                raise BackendFailure("Warm service did not return SSE")
            event, parts, pending = "", [], b""
            for chunk in self.chunks(response, sock, MAX_RESULT_BYTES):
                lines = (pending + chunk).split(b"\n")
                pending = lines.pop()
                for raw in lines:
                    line = raw.decode("utf-8").rstrip("\r")
                    if not line:
                        if event == "error":
                            # Never reflect arbitrary upstream error payloads.
                            raise BackendFailure("Warm service reported generation failure")
                        if event == "complete":
                            return decode_json("\n".join(parts))
                        event, parts = "", []
                    elif line.startswith("event:"):
                        event = line[6:].lstrip(" ")
                    elif line.startswith("data:"):
                        parts.append(line[5:].lstrip(" "))
            raise BackendFailure("Warm service SSE ended before terminal event; submission state uncertain")


def run_warm(cfg, payload, root, deadline):
    client = WarmClient(cfg, deadline)
    # Persist uncertainty before issuing the sole submission; never retry a POST.
    _event(root, "http_submit_started")
    options = dict(payload["options"])
    if options.get("trajectory_stride", 0) == 0:
        # Old warm services forbid unknown options. Only ordinary runs are
        # backward-compatible; requested trajectories must reach the new host.
        options.pop("trajectory_stride", None)
    response = client.read_json("/design/gradio_api/call/generate_cif",
                                encode_json({"data": [payload["cif"], options]}))
    event_id = response.get("event_id") if isinstance(response, dict) else None
    if not isinstance(event_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", event_id):
        raise BackendFailure("Invalid warm service event ID; submission state uncertain")
    _write_new(root / "event.json", {"event_id": event_id})
    _event(root, "http_submitted", event_id=event_id)
    result = client.terminal(event_id)
    if not isinstance(result, list) or len(result) != 1 or not isinstance(result[0], dict):
        raise BackendFailure("Invalid warm service terminal payload")
    outputs = validate_result(result[0].get("designs"), result[0].get("trajectories"),
                              payload["options"]["samples"], payload["options"].get("trajectory_stride", 0))
    return {"ok": True, "status": "complete", "event_id": event_id, **outputs}


def probe_backend(cfg, deadline):
    root = Path(cfg["job_root"])
    facts = {"mode": cfg["mode"], "job_root_exists": root.is_dir(),
             "job_root_writable": root.is_dir() and os.access(root, os.W_OK | os.X_OK)}
    if cfg["mode"] == "native":
        scheduler = Path(cfg["scheduler_path"])
        raw_sub13 = scheduler.name == "sub13_gpu_task_scheduler.py"
        dependency = scheduler.parent / "sub10_common.py"
        facts.update({"native_executable": os.path.isfile(cfg["native_command"][0]) and os.access(cfg["native_command"][0], os.X_OK),
                      "python_executable": os.path.isfile(cfg["python"]) and os.access(cfg["python"], os.X_OK),
                      "scheduler_readable": scheduler.is_file() and os.access(scheduler, os.R_OK),
                      "scheduler_kind": "raw_sub13" if raw_sub13 else "launcher",
                      "scheduler_dependency_readable": dependency.is_file() and os.access(dependency, os.R_OK) if raw_sub13 else None,
                      "scheduler_dependency_check": "sibling_sub10" if raw_sub13 else "launcher_owned_not_executed",
                      "native_paths_mapped": cfg.get("native_job_root", cfg["job_root"]) != cfg["job_root"]})
        required = ("job_root_writable", "native_executable", "python_executable", "scheduler_readable")
        facts["ready"] = all(facts[key] for key in required) and (not raw_sub13 or facts["scheduler_dependency_readable"])
    else:
        config = WarmClient(cfg, deadline).read_json("/design/config", limit=8 * 1024 * 1024)
        dependencies = config.get("dependencies", []) if isinstance(config, dict) else []
        available = isinstance(dependencies, list) and any(isinstance(row, dict) and row.get("api_name") == "generate_cif" for row in dependencies)
        facts.update({"config_reachable": True, "generate_cif_available": available,
                      "ready": available and facts["job_root_writable"]})
    return facts


def execute(cfg, payload, timeout):
    root = Path(cfg["job_root"]).resolve() / payload["job_id"]
    identity = {"job_id": payload["job_id"], "backend": cfg["id"], "job_dir": str(root)}
    root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        root.mkdir(mode=0o700)
    except FileExistsError:
        return {**identity, "ok": False, "status": "refused", "error": "Job already exists; replay refused"}
    deadline = time.monotonic() + timeout
    try:
        _write_new(root / "request.json", payload)
        _event(root, "accepted", backend=cfg["id"], mode=cfg["mode"], worker_pid=os.getpid())
        if cfg["mode"] == "native":
            result = run_native(cfg, payload, root, deadline)
        else:
            result = run_warm(cfg, payload, root, deadline)
    except (TimeoutError, subprocess.TimeoutExpired, socket.timeout):
        result = {"ok": False, "status": "uncertain", "error": "Deadline reached; do not resubmit. Inspect original job evidence."}
    except BackendFailure as exc:
        result = {"ok": False, "status": "uncertain" if cfg["mode"] == "warm_http" else "failed", "error": str(exc)}
    except Exception:
        # Avoid leaking token contents, headers or arbitrary upstream payloads.
        result = {"ok": False, "status": "uncertain", "error": "Backend operation failed; inspect original job evidence before any new submission"}
    result.update(identity)
    _write_new(root / "result.json", result)
    _event(root, "response_recorded", status=result["status"])
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--backend", required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--probe", action="store_true")
    mode.add_argument("--collect", action="store_true")
    args = parser.parse_args(argv)
    identity = {"backend": args.backend}
    operation_started = False
    try:
        config, backends = load_config(args.config)
        if args.backend not in backends:
            raise ValueError("Unknown backend")
        raw = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
        if len(raw) > MAX_REQUEST_BYTES:
            raise ValueError("Request exceeds size limit")
        original_payload = decode_json(raw)
        payload = validate_envelope(original_payload, probe=args.probe)
        identity["job_id"] = payload["job_id"]
        if args.probe:
            result = {**identity, "ok": True, "status": "probed", "facts": probe_backend(backends[args.backend], time.monotonic() + min(30, config.get("timeout_seconds", 3600)))}
        elif args.collect:
            result = collect_existing(backends[args.backend], original_payload)
        else:
            operation_started = True
            result = execute(backends[args.backend], payload, config.get("timeout_seconds", 3600))
    except Exception:
        result = {**identity, "ok": False, "status": "uncertain" if operation_started else "refused",
                  "error": "Worker operation failed; inspect original job evidence" if operation_started else "Worker configuration, request or probe failed"}
    sys.stdout.buffer.write(encode_json(result) + b"\n")
    sys.stdout.buffer.flush()
    if not result["ok"]:
        print("Backend request failed; retain job_id and inspect job evidence.", file=sys.stderr)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
