"""Same-origin Studio editor and Gradio controls for a separately hosted model."""

import asyncio
import html
import json
import logging
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import CodeType
from typing import Literal, Protocol
from urllib.parse import quote
from uuid import uuid4

import gradio as gr
import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError

from .generation_result import generation_job_observer


_LIFECYCLE_BOOT_ID = uuid4().hex
_Document = tuple[str | None, int, int]


def _document(data: dict | None) -> _Document | None:
    if not isinstance(data, dict):
        return None
    session_id = data.get("session_id")
    if session_id is not None and not isinstance(session_id, str):
        return None
    if any(type(data.get(key)) is not int for key in ("revision", "epoch")):
        return None
    return session_id, data["revision"], data["epoch"]


@dataclass(eq=False)
class _GenerationRun:
    owner: str | None
    document: _Document | None
    sequence: int
    owner_alias: str
    trace: bool = False
    run_alias: str = field(default_factory=lambda: uuid4().hex)
    doc_alias: str = field(default_factory=lambda: uuid4().hex)
    consumer: str = "attached"
    invalidated: bool = False
    drop_reason: str | None = None
    cancelled: bool = False
    outer_closed: bool = False
    submitted: bool = False
    task_done: bool = False
    yielded: bool = False
    flushed: bool = False
    task_outcome: str | None = None
    exception_class: str | None = None
    ack_sequence: int = 0
    events: list[dict] = field(default_factory=list)
    documents: dict[_Document | None, str] = field(default_factory=dict)
    capture_issues: list[str] = field(default_factory=list)
    profile_callbacks: int = 0
    profile_calls: int = 0
    profile_returns: int = 0
    profile_installed: bool = False
    profile_restored: bool = False
    identity: str | None = None
    workspace_id: str | None = None
    workspace_run_id: str | None = None
    backend: str | None = None
    job_id: str | None = None
    archived: bool = False

    def record(self, event: str, *, doc_alias: str | None = None, **scalars) -> None:
        if self.trace:
            self.events.append({
                "event": event, "monotonic_ns": time.monotonic_ns(),
                "boot_id": _LIFECYCLE_BOOT_ID, "run_alias": self.run_alias,
                "owner_alias": self.owner_alias, "doc_alias": doc_alias or self.doc_alias,
                **scalars,
            })

    def call(self, generate_fn: Callable, cif: str, options: dict) -> list[str]:
        previous = sys.getprofile()
        code = getattr(generate_fn, "__code__", None)

        def profile(frame, event, arg):
            self.profile_callbacks += 1
            if frame.f_code is code:
                if event == "call":
                    self.profile_calls += 1
                    self.record("fn_enter")
                elif event == "return":
                    self.profile_returns += 1
                    self.record("fn_exit")

        if previous is not None:
            self.capture_issues.append("existing_profile")
        elif not isinstance(code, CodeType):
            self.capture_issues.append("code_unavailable")
        else:
            try:
                sys.setprofile(profile)
                self.profile_installed = True
            except Exception:
                self.capture_issues.append("profile_install_failed")
        try:
            result = generate_fn(cif, options)
        except BaseException as error:
            self.record("native_raise", exception_class=type(error).__name__)
            raise
        else:
            self.record("native_return", outcome="success")
            return result
        finally:
            if self.profile_installed:
                if sys.getprofile() is not profile:
                    self.capture_issues.append("profile_replaced")
                sys.setprofile(previous)
                self.profile_restored = sys.getprofile() is previous


class GenerationProvider(Protocol):
    """UI and validation supplied by a model's Studio provider.

    `title`, `warning_checks`, `controls`, `validate` and `example_options` are required. The rest are optional and
    read with a default, so a provider written against an earlier release keeps working unchanged.
    """

    title: str
    warning_checks: frozenset[str]

    # Optional. An example id to open Studio on, so a visitor lands on something runnable instead of an empty editor.
    default_example: str | None
    # Optional. Extra CSS for the provider's own controls, appended to Studio's. Keeps provider element ids out of
    # this module.
    css: str

    def controls(self) -> dict[str, gr.Component]: ...
    def validate(self, options: dict) -> dict: ...
    def example_options(self, example: dict) -> dict: ...

    # Optional. Reject an input the chosen options cannot be run on, before any GPU time is spent. Receives the
    # export snapshot (`cif`, `issues`, `has_expandable_segments`, ...) and the already-validated options, and
    # raises `gr.Error` to stop the run.
    def validate_input(self, snapshot: dict, options: dict) -> None: ...


class _SafeGenerationError(RuntimeError):
    """Only deliberate public messages, never raw model/transport diagnostics."""

    def __init__(self, message: str, *, backend=None, job_id=None, evidence=None):
        self.safe_message = message
        self.backend = backend
        self.job_id = job_id
        self.evidence = dict(evidence or {})
        identity = ", ".join(f"{key}={value}" for key, value in (("backend", backend), ("job_id", job_id)) if value)
        super().__init__(f"{message} [{identity}]" if identity else message)


def _safe_generation_error(error: BaseException, ui_run: _GenerationRun | None = None) -> _SafeGenerationError:
    backend = getattr(error, "backend", None) or (ui_run.backend if ui_run else None)
    job_id = getattr(error, "job_id", None) or (ui_run.job_id if ui_run else None)
    evidence = getattr(error, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    message = getattr(error, "safe_message", None)
    if not message:
        if isinstance(error, asyncio.CancelledError) and ui_run and not ui_run.job_id:
            message = "Generation was cancelled before backend submission."
            evidence = {"status": "cancelled"}
        elif isinstance(error, gr.Error):
            message = str(error.message)
        elif isinstance(error, ValidationError):
            message = "Generation options are invalid. Check the selected settings."
        elif isinstance(error, HTTPException) and error.status_code == 409:
            message = error.detail if isinstance(error.detail, str) else "The input changed. Reload the current input before generating."
        elif isinstance(error, (HTTPException, httpx.HTTPStatusError)):
            status_code = error.status_code if isinstance(error, HTTPException) else error.response.status_code
            message = {
                401: "Authenticated user identity is required.",
                403: "This workspace is not available to the authenticated user.",
                404: "This input or workspace is no longer available.",
                409: "The input changed or is immutable. Reopen the draft before generating.",
                422: "The input could not be validated for generation.",
            }.get(status_code, "Studio could not confirm the request. Inspect the workspace before submitting another run.")
        elif ui_run and ui_run.submitted:
            message = "The generation or result archival could not be confirmed. Inspect the original job; do not resubmit or switch backends."
        elif ui_run is not None:
            message = "Generation could not be prepared; no backend submission was started by this request."
        else:
            message = "The request outcome could not be confirmed. Inspect the original backend job; do not resubmit or switch backends."
    return _SafeGenerationError(message, backend=backend, job_id=job_id, evidence=evidence)


# Keep Gradio's actual progress description visible without a decorative status overlay.
STUDIO_CSS = """
.gradio-container { max-width: 1600px !important; }
#studio-editor { padding: 0; }
#generation-status:has([data-testid="status-tracker"]:not(.hide)) { min-height: 48px; }
#generation-status [data-testid="status-tracker"]:not(.hide) {
    min-height: 48px; flex-direction: row; gap: 8px;
}
""" + (Path(__file__).parent / "web/assets/host-design.css").read_text()

HOST_BRIDGE = """
const frame = element.querySelector('iframe');
if (frame && !frame.dataset.hostConfigured) {
  frame.dataset.hostConfigured = 'true';
  frame.studioRequestSelection = (selected) => {
    const current = frame.studioDocument;
    if (!current || typeof selected !== 'string' || !/^[\\w-]{1,128}$/.test(selected)) return;
    frame.studioServerAck = null;
    frame.studioRequestedSession = selected;
    frame.studioSelectionIntent = (frame.studioSelectionIntent || 0) + 1;
    frame.dataset.navigating = 'true';
    frame.dataset.ready = 'false';
    const button = document.querySelector('button#generate-design, #generate-design button');
    if (button) button.disabled = true;
    frame.contentWindow.postMessage({source: 'atomworks-studio-host',
      type: 'navigation-intent', session_id: selected,
      document: {session_id: current.session_id, revision: current.revision,
        epoch: current.epoch}, intent: frame.studioSelectionIntent}, location.origin);
  };
  document.addEventListener('change', (event) => {
    const input = event.target;
    if (input instanceof HTMLInputElement && input.type === 'radio' &&
        input.closest('#result-view')) frame.studioRequestSelection(input.value);
  }, true);
  window.addEventListener('message', (event) => {
    if (event.origin !== location.origin || event.source !== frame.contentWindow ||
        event.data?.source !== 'atomworks-annotation-studio') return;
    const data = event.data;
    if (!['ready', 'changed', 'changing', 'example', 'navigation', 'navigation-error'].includes(data.type)) return;
    if (data.session_id !== null && typeof data.session_id !== 'string') return;
    if (!Number.isSafeInteger(data.epoch) || !Number.isSafeInteger(data.revision)) return;
    if (['changing', 'navigation-error'].includes(data.type)) frame.studioRequestedSession = null;
    if (frame.studioRequestedSession && ['ready', 'navigation'].includes(data.type) &&
        data.session_id !== frame.studioRequestedSession) return;
    const sequence = (frame.studioDocumentSequence || 0) + 1;
    frame.studioDocumentSequence = sequence;
    frame.studioDocument = {session_id: data.session_id, revision: data.revision, epoch: data.epoch, sequence};
    if (data.type === 'changing') frame.studioApplied = null;
    if (data.type === 'ready' && data.session_id) frame.studioApplied = {...frame.studioDocument};
    frame.studioEvent = data;
    if (data.type === 'example') frame.studioExample = {epoch: data.epoch, task: data.task};
    frame.dataset.sessionId = data.session_id || '';
    frame.dataset.navigating = String(!!data.navigation);
    if (!data.busy && !data.navigation && data.session_id) frame.studioRestoreSelection?.();
    frame.dataset.ready = String(!data.busy && !data.navigation && !!data.session_id);
    if (data.type === 'navigation' || (data.type === 'ready' && data.navigation)) {
      const applied = frame.studioApplied;
      if (data.type === 'navigation' && data.navigation === false &&
          frame.dataset.ready === 'true' && applied &&
          applied.session_id === data.session_id && applied.revision === data.revision &&
          applied.epoch === data.epoch) trigger('navigation', {});
      return;
    }
    trigger('document', data);
  });
  const url = new URL(frame.dataset.src, location.href);
  url.searchParams.set('parent_origin', location.origin);
  import(new URL('host-workspace.js', new URL(frame.dataset.assets || 'assets/', url)).href)
    .then(async ({installWorkspace}) => {
      const workspace = await installWorkspace({frame, trigger: (name, data) => {
        if (name === 'workspace_options') trigger('workspace_options', data);
        if (name === 'workspace_save_options') trigger('workspace_save_options', data);
        if (name === 'document') trigger('document', data);
      }, url});
      await workspace.start();
      frame.src = url.href;
    }).catch(error => {
      console.error('Workspace initialization failed', error);
      frame.src = url.href;
    });
  import(new URL('studio-help.js', new URL(frame.dataset.assets || 'assets/', url)).href).then(({installHelp}) => installHelp(document));
}
"""

READ_DOCUMENT = """(session, ...values) => {
  const frame = document.querySelector('iframe[title="AtomWorks Studio"]');
  const current = frame?.studioDocument;
  if (!current) return [{session_id: null, busy: false}, ...values];
  const example = frame.studioExample;
  const applied = frame.studioApplied;
  const matching = applied && applied.session_id === current.session_id &&
    applied.revision === current.revision && applied.epoch === current.epoch;
  return [{...current, type: frame.studioEvent?.type, busy: frame.dataset.ready !== 'true',
    ...(matching ? {applied: {...applied}} : {}),
    ...(example?.epoch === current.epoch ? {example: true, task: example.task} : {})}, ...values];
}"""

CURRENT_SESSION = """(session, ...values) => {
  const frame = document.querySelector('iframe[title="AtomWorks Studio"]');
  return [frame?.dataset.ready === 'true' && frame.dataset.navigating !== 'true' &&
    !frame.studioWorkspaceOpening && !frame.studioWorkspaceReadOnly && !frame.studioWorkspacePending
    ? frame.studioDocument : null, ...values];
}"""

LOAD_SESSION = """(navigation) => {
  const frame = document.querySelector('iframe[title="AtomWorks Studio"]');
  if (navigation?.result && navigation.session_id !== frame?.studioRequestedSession) return;
  if (!frame || !navigation || (frame.dataset.ready !== 'true' &&
      !(navigation.result && frame.dataset.navigating === 'true'))) return;
  const current = frame.studioDocument;
  const expected = navigation.document;
  if (!current || !expected || current.epoch !== expected.epoch ||
      (!navigation.result && (current.session_id !== expected.session_id ||
                             current.revision !== expected.revision))) return;
  if (!navigation.result) frame.studioRequestedSession = null;
  const version = navigation.target_version;
  const targetVersion = version ? {
    session_id: version.session_id,
    store_id: version.store_id,
    document_id: version.document_id,
    revision: version.revision,
  } : null;
  frame.dataset.navigating = 'true';
  frame.dataset.ready = 'false';
  frame.studioServerAck = null;
  const button = document.querySelector('button#generate-design, #generate-design button');
  if (button) button.disabled = true;
  frame.contentWindow.postMessage({source: 'atomworks-studio-host', type: 'load-session',
    session_id: navigation.session_id,
    document: {session_id: expected.session_id, revision: expected.revision, epoch: expected.epoch},
    result: !!navigation.result, target_version: targetVersion,
    ...(navigation.result ? {intent: frame.studioSelectionIntent} : {})}, location.origin);
}"""

APPLY_NAV_ACK = """(ack) => {
  const frame = document.querySelector('iframe[title="AtomWorks Studio"]');
  if (!frame || frame.dataset.ready !== 'true' || frame.dataset.navigating === 'true' ||
      ack?.ready !== true) return;
  const current = frame.studioDocument;
  const applied = frame.studioApplied;
  const confirmed = ack.applied;
  const matches = (doc) => doc && current && doc.session_id === current.session_id &&
    doc.revision === current.revision && doc.epoch === current.epoch;
  if (!matches(ack) || !matches(applied) || !matches(confirmed) ||
      !Number.isSafeInteger(ack.sequence) || !Number.isSafeInteger(current.sequence) ||
      !Number.isSafeInteger(applied.sequence) || !Number.isSafeInteger(confirmed.sequence) ||
      confirmed.sequence < 1 || confirmed.sequence > ack.sequence ||
      ack.sequence > current.sequence || ack.sequence < applied.sequence) return;
  const button = document.querySelector('button#generate-design, #generate-design button');
  if (!button) return;
  frame.studioServerAck = {
    session_id: ack.session_id, revision: ack.revision, epoch: ack.epoch,
    sequence: ack.sequence, ready: ack.ready,
    applied: {session_id: confirmed.session_id, revision: confirmed.revision,
      epoch: confirmed.epoch, sequence: confirmed.sequence},
  };
  button.disabled = !!frame.studioWorkspaceOpening || !!frame.studioWorkspaceReadOnly || !!frame.studioWorkspacePending;
  if (button.disabled) button.setAttribute('aria-disabled', 'true');
  else button.removeAttribute('aria-disabled');
}"""


class StudioHandoff:
    """Use Studio's versioned HTTP contract without sharing document internals."""

    def __init__(self, studio: FastAPI, editor_path: str = "/"):
        self.editor_path = editor_path
        self.transport = httpx.ASGITransport(app=studio)

    @staticmethod
    def headers() -> dict:
        from .identity import current_owner
        from .main import IDENTITY_HEADER

        return {IDENTITY_HEADER: current_owner()} if IDENTITY_HEADER else {}

    async def open(self, name: str, cif: str) -> tuple[str, str]:
        async with httpx.AsyncClient(transport=self.transport, base_url="http://studio", headers=self.headers()) as client:
            response = await client.post("/api/v1/sessions", files={"file": (name, cif.encode())})
            response.raise_for_status()
        session = response.json()
        session_id = session["session_id"]
        return session_id, self.frame(session_id)

    def frame(self, session_id: str | None = None, *, example: str | None = None) -> str:
        query = "embed=1"
        if session_id:
            query += "&amp;session=" + html.escape(quote(session_id, safe=""))
        elif example:
            query += "&amp;example=" + html.escape(quote(example, safe=""))
        # The CDN may retain old immutable /assets URLs. Every entrypoint uses
        # the release namespace, including modules imported by the outer host.
        packaged_index = Path(__file__).parent / "web/index.html"
        namespace = re.search(r"assets/studio-[0-9a-f]+/", packaged_index.read_text())
        asset_path = namespace.group(0) if namespace else "assets/"
        return (
            f'<iframe data-assets="{asset_path}" data-src="{self.editor_path}?{query}" title="AtomWorks Studio" '
            'style="width:100%;height:76vh;min-height:620px;border:0" '
            'allow="clipboard-write; fullscreen; webgpu"></iframe>'
        )

    async def export(self, session_id: str, warning_checks: frozenset[str]) -> dict:
        if not session_id:
            raise gr.Error("Open a structure in Studio first")
        session_id = quote(session_id, safe="")
        async with httpx.AsyncClient(transport=self.transport, base_url="http://studio", headers=self.headers()) as client:
            response = await client.post(f"/api/v1/sessions/{session_id}/export")
            response.raise_for_status()
        snapshot = response.json()
        for issue in snapshot["issues"]:
            if issue.get("check") in warning_checks:
                issue["severity"] = "warning"
        errors = [issue["message"] for issue in snapshot["issues"] if issue["severity"] == "error"]
        if errors:
            raise gr.Error("Fix Studio validation errors before generating: " + "; ".join(errors))
        return snapshot


def create_demo(
    studio: FastAPI,
    *,
    provider: GenerationProvider,
    generate_fn: Callable[[str, dict], list[str]],
    editor_path: str = "/",
) -> gr.Blocks:
    """Export current edits, call a model off the API loop, and inspect returned CIFs."""
    from annotation_studio.main import IDENTITY_HEADER, store

    from .contracts import SessionNotFoundError
    from .identity import reset_current_owner, set_current_owner

    handoff = StudioHandoff(studio, editor_path)
    with gr.Blocks(delete_cache=(3600, 3600)) as demo:
        gr.Markdown(f"# {provider.title}", elem_id="design-title")
        session = gr.JSON(visible=False)
        navigation = gr.JSON(visible=False)
        navigation_ack = gr.JSON(visible=False)
        views = gr.State({})
        navigation_recovery = gr.State({"sequence": 0, "error": None, "message": None})
        with gr.Row(elem_id="design-workbench"):
            with gr.Column(scale=1, min_width=210, elem_id="design-navigation"):
                gr.HTML("", elem_id="workspace-panel")
            with gr.Column(scale=5, min_width=360, elem_id="design-main"):
                gr.HTML("", elem_id="design-context")
                with gr.Row(elem_id="generation-dock"):
                    with gr.Column(scale=3, min_width=260, elem_id="generation-options"):
                        with gr.Accordion("Generation settings", open=False, elem_id="generation-settings"):
                            controls = provider.controls()
                        gr.HTML("", elem_id="generation-context")
                    with gr.Column(scale=2, min_width=220, elem_id="generation-actions"):
                        run = gr.Button("Generate design", variant="primary", elem_id="generate-design", interactive=False)
                        status = gr.Markdown(
                            "Open an input in Studio to generate.", elem_id="generation-status"
                        )
                editor = gr.HTML(
                    handoff.frame(example=getattr(provider, "default_example", None)),
                    elem_id="studio-editor",
                    js_on_load=HOST_BRIDGE,
                )
                with gr.Row(visible=False, elem_id="design-results") as results_row:
                    view = gr.Radio(choices=[], label="View", container=False, scale=4, elem_id="result-view", visible=False)
                    download = gr.DownloadButton("Download CIF", size="sm", min_width=150, scale=1, elem_id="download-design")
                    download_all = gr.DownloadButton("Download all", size="sm", min_width=150, scale=1, elem_id="download-all")
        api_cif = gr.Textbox(visible=False)
        api_options = gr.JSON(visible=False)
        api_result = gr.JSON(visible=False)
        api_run = gr.Button(visible=False)
        workspace_options = gr.JSON(visible=False)
        workspace_options_result = gr.JSON(visible=False, elem_id="workspace-options-result")

        def request_identity(request: gr.Request) -> str:
            owner = request.headers.get(IDENTITY_HEADER, "").strip() if IDENTITY_HEADER and request else "local"
            if (IDENTITY_HEADER and request is None) or not owner or len(owner) > 256 or any(ord(c) < 32 for c in owner):
                raise gr.Error("Authenticated user identity is required.")
            return owner

        def session_ready(data: dict, request: gr.Request) -> bool:
            if data.get("busy") or not data.get("session_id"):
                return False
            token = set_current_owner(request_identity(request))
            try:
                context = store.workspaces.context_for_session(data["session_id"])
                if not context:
                    return True
                if context["kind"] != "draft":
                    return False
                workspace = store.workspaces.get(context["workspace_id"])
                return not any(
                    item["parent_id"] == context["node_id"]
                    and item["status"] in {"pending", "queued", "running", "uncertain", "recovering"}
                    and any(node["id"] == item["input_node_id"] and node["revision"] == data.get("revision")
                            for node in workspace["nodes"])
                    for item in workspace["runs"]
                )
            finally:
                reset_current_owner(token)

        def restore_workspace_options(payload: dict | None, request: gr.Request) -> tuple:
            """Validate complete options and optionally save an explicit copy before restoring controls."""
            owner_token = None
            persisted = {}
            try:
                if not isinstance(payload, dict) or not isinstance(payload.get("options"), dict):
                    raise _SafeGenerationError("Workspace options must be a JSON object.")
                context = payload.get("context")
                if context is not None and not isinstance(context, dict):
                    raise _SafeGenerationError("Workspace options context must be a JSON object.")
                persist = context is not None and context.get("persist") is True
                persisted = {
                    "saved": False,
                    **{key: context.get(key) for key in ("workspace_id", "session_id", "revision")},
                } if persist else {}
                validated = provider.validate(payload["options"])
                updates = [validated.get(key, gr.skip()) for key in controls]
                if "partial_diffusion_percent" in controls:
                    index = list(controls).index("partial_diffusion_percent")
                    updates[index] = gr.update(value=validated["partial_diffusion_percent"],
                                               interactive=bool(validated.get("partial_diffusion")))
                if persist:
                    if (not isinstance(context.get("workspace_id"), str) or not context["workspace_id"]
                            or not isinstance(context.get("session_id"), str) or not context["session_id"]
                            or type(context.get("revision")) is not int or context["revision"] < 0):
                        raise _SafeGenerationError("Copying settings requires the current workspace, session and revision.")
                    owner_token = set_current_owner(request_identity(request))
                    with store.workspaces.lock:
                        workspace = store.workspaces.get(context["workspace_id"])
                        node = store.workspaces.context_for_session(context["session_id"])
                        if (not node or node["workspace_id"] != workspace["id"]
                                or node["node_id"] != workspace["selected_node_id"]):
                            raise _SafeGenerationError("The selected workspace input changed. Copy the settings again.")
                        if (node["revision"] != context["revision"]
                                or store.version(context["session_id"])["revision"] != context["revision"]):
                            raise _SafeGenerationError("The input changed. Copy the settings again.")
                        if not session_ready(context, request):
                            raise _SafeGenerationError("Settings can only be copied to an editable input without an unresolved run.")
                        store.workspaces.patch(workspace["id"], {"options": validated})
                    persisted = {"saved": True, "workspace_id": workspace["id"],
                                 "session_id": context["session_id"], "revision": context["revision"]}
            except Exception as error:
                return (*(gr.skip() for _ in controls), {
                    "schema": "studio.workspace.options.v1", "ok": False, **persisted,
                    "message": str(_safe_generation_error(error)),
                })
            finally:
                if owner_token is not None:
                    reset_current_owner(owner_token)
            return (*updates, {"schema": "studio.workspace.options.v1", "ok": True, **persisted,
                              "options": validated, "control_ids": {key: control.elem_id for key, control in controls.items()}})

        def save_workspace_options(document: dict | None, request: gr.Request, *values) -> dict:
            """Persist user edits, including settings not yet submitted to a model."""
            if not document or not document.get("session_id"):
                return gr.skip()
            token = set_current_owner(request_identity(request))
            try:
                options = provider.validate(dict(zip(controls, values, strict=True)))
                workspace = store.workspaces.ensure(document["session_id"])
                store.workspaces.patch(workspace["id"], {"options": options})
                return {"schema": "studio.workspace.options.v1", "ok": True, "saved": True,
                        "workspace_id": workspace["id"], "options": options}
            except Exception as error:
                return {"schema": "studio.workspace.options.v1", "ok": False, "saved": False,
                        "message": str(_safe_generation_error(error))}
            finally:
                reset_current_owner(token)

        def check_input(snapshot: dict, options: dict) -> None:
            """Give the provider the last word on whether these options suit this input."""
            hook = getattr(provider, "validate_input", None)
            if hook is not None:
                hook(snapshot, options)

        model_locks: dict[str, asyncio.Lock] = {}
        concurrency_limit = getattr(provider, "concurrency_limit", 1)
        workers: set[asyncio.Task[list[str]]] = set()
        worker_finalizers: set[asyncio.Task] = set()
        active_owners: dict[str, set[_GenerationRun]] = {}

        def settle(ui_run: _GenerationRun) -> None:
            if not ui_run.outer_closed or (ui_run.submitted and not ui_run.task_done):
                return
            if ui_run.owner in active_owners:
                active_owners[ui_run.owner].discard(ui_run)
                if not active_owners[ui_run.owner]:
                    del active_owners[ui_run.owner]
            if not ui_run.trace or not ui_run.task_done or ui_run.flushed:
                return
            ui_run.flushed = True
            if ui_run.drop_reason is not None and not ui_run.yielded:
                ui_run.record("projection_discarded", outcome=ui_run.task_outcome, reason=ui_run.drop_reason)
            if ui_run.invalidated and not any(
                event["event"] == "server_ack" and event["doc_alias"] != ui_run.doc_alias
                for event in ui_run.events
            ):
                ui_run.capture_issues.append("new_document_ack_missing")
            names = {event["event"] for event in ui_run.events}
            required = {"fn_enter", "fn_exit", "worker_terminal", "task_done", "outer_closed"}
            if ui_run.workspace_run_id and ui_run.task_outcome == "success":
                required.add("result_archived")
            complete = (
                not ui_run.capture_issues and ui_run.profile_installed and ui_run.profile_restored
                and ui_run.profile_calls == ui_run.profile_returns == 1
                and required <= names and bool({"native_return", "native_raise"} & names)
            )
            logging.getLogger(__name__).warning("%s", json.dumps({
                "schema": "studio.lifecycle.v1", "boot_id": _LIFECYCLE_BOOT_ID,
                "run_alias": ui_run.run_alias, "owner_alias": ui_run.owner_alias,
                "input_doc_alias": ui_run.doc_alias, "capture_complete": complete,
                "capture_issues": ui_run.capture_issues,
                "profile": {"callbacks": ui_run.profile_callbacks, "calls": ui_run.profile_calls,
                            "returns": ui_run.profile_returns, "installed": ui_run.profile_installed,
                            "restored": ui_run.profile_restored},
                "consumer": ui_run.consumer, "invalidated": ui_run.invalidated, "drop_reason": ui_run.drop_reason,
                "cancelled": ui_run.cancelled, "outer_closed": ui_run.outer_closed,
                "task_done": ui_run.task_done, "task_outcome": ui_run.task_outcome,
                "exception_class": ui_run.exception_class,
                "events": sorted(ui_run.events, key=lambda event: event["monotonic_ns"]),
            }, separators=(",", ":")))

        def detach(ui_run: _GenerationRun, reason: str) -> None:
            if reason == "cancelled" and not ui_run.cancelled:
                ui_run.cancelled = True
                ui_run.record("outer_cancelled", exception_class="CancelledError")
            if ui_run.drop_reason is None:
                ui_run.drop_reason = reason
            if ui_run.consumer not in {"detached", "closed"}:
                ui_run.consumer = "detached"
                ui_run.record("consumer_detached", reason=reason)

        def current(ui_run: _GenerationRun) -> bool:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                detach(ui_run, "cancelled")
            if ui_run.drop_reason is not None or ui_run.outer_closed:
                if ui_run.drop_reason == "stale" and ui_run.consumer == "invalidated":
                    ui_run.record("stale_drop")
                    detach(ui_run, "stale")
                return False
            return True

        def acknowledge(data: dict, request: gr.Request) -> None:
            owner = request.session_hash if request is not None else None
            runs = active_owners.get(owner, ())
            if not runs:
                return
            document = _document(data)
            sequence = data.get("sequence")
            if document is None or type(sequence) is not int or sequence < 1:
                for ui_run in runs:
                    if ui_run.trace and "document_evidence_missing" not in ui_run.capture_issues:
                        ui_run.capture_issues.append("document_evidence_missing")
                return
            applied = data.get("applied")
            applied_sequence = applied.get("sequence") if isinstance(applied, dict) else None
            confirmed = (
                bool(document[0]) and _document(applied) == document
                and type(applied_sequence) is int and 0 < applied_sequence <= sequence
            )
            for ui_run in runs:
                if sequence < ui_run.sequence:
                    ui_run.record("document_ignored", sequence=sequence, reason="out_of_order")
                    continue
                ui_run.sequence = sequence
                if confirmed and applied_sequence > ui_run.ack_sequence:
                    ui_run.ack_sequence = applied_sequence
                    alias = ui_run.documents.setdefault(document, uuid4().hex)
                    ui_run.record("server_ack", doc_alias=alias, sequence=sequence,
                                  applied_sequence=applied_sequence, revision=document[1], epoch=document[2])
                if document != ui_run.document or data.get("type") == "changing":
                    if not ui_run.invalidated:
                        ui_run.invalidated = True
                        if ui_run.drop_reason is None:
                            ui_run.drop_reason = "stale"
                        if ui_run.consumer == "attached":
                            ui_run.consumer = "invalidated"
                        ui_run.record("consumer_invalidated", sequence=sequence, reason="document_changed")

        def attach(document: dict | None, request: gr.Request) -> _GenerationRun:
            owner = request.session_hash if request is not None else None
            runs = active_owners.get(owner, ())
            sequence = document.get("sequence", 0) if isinstance(document, dict) else 0
            # Authentication is supplied by the existing outer TokenGate, not by document data.
            nonce = getattr(request, "headers", {}).get("x-studio-lifecycle-trace", "") if request else ""
            ui_run = _GenerationRun(
                owner=owner, document=_document(document),
                sequence=sequence if type(sequence) is int else 0,
                owner_alias=next(iter(runs)).owner_alias if runs else uuid4().hex,
                trace=isinstance(request, gr.Request) and bool(owner)
                and isinstance(nonce, str) and re.fullmatch(r"[0-9a-fA-F]{32}", nonce) is not None,
            )
            ui_run.documents[ui_run.document] = ui_run.doc_alias
            ui_run.record("consumer_attached", sequence=ui_run.sequence,
                          revision=ui_run.document[1] if ui_run.document else None,
                          epoch=ui_run.document[2] if ui_run.document else None)
            if ui_run.trace and (ui_run.document is None or ui_run.sequence < 1):
                ui_run.capture_issues.append("input_document_evidence_missing")
            if owner:
                active_owners.setdefault(owner, set()).add(ui_run)
            return ui_run

        async def finish_worker(task: asyncio.Task[list[str]], ui_run: _GenerationRun | None = None) -> None:
            workers.discard(task)
            error = None if task.cancelled() else task.exception()
            if ui_run is not None:
                # A task cancelled before its coroutine ever starts has no worker finally.
                if task.cancelled() and ui_run.workspace_run_id and not ui_run.archived:
                    await asyncio.to_thread(archive_failure, ui_run, asyncio.CancelledError())
                ui_run.task_done = True
                ui_run.task_outcome = "cancelled" if task.cancelled() else "error" if error is not None else "success"
                if error is not None:
                    ui_run.exception_class = type(error).__name__
                elif task.cancelled():
                    ui_run.exception_class = "CancelledError"
                ui_run.record("task_done", outcome=ui_run.task_outcome, exception_class=ui_run.exception_class)
                settle(ui_run)

        def archive_failure(ui_run: _GenerationRun, error: BaseException) -> None:
            if not ui_run.workspace_run_id or ui_run.archived:
                return
            token = set_current_owner(ui_run.identity)
            try:
                store.workspaces.fail_run(ui_run.workspace_id, ui_run.workspace_run_id,
                                          _safe_generation_error(error, ui_run))
                ui_run.archived = True
            except Exception as archive_error:
                logging.getLogger(__name__).error("Could not persist generation failure (%s)", type(archive_error).__name__)
            finally:
                reset_current_owner(token)

        async def run_cifs(cif: str, options: dict, *, ui_run: _GenerationRun | None = None) -> list[str]:
            started = False
            key = getattr(provider, "concurrency_key", lambda options: "model")(options)
            model_lock = model_locks.setdefault(key, asyncio.Lock())

            def submitted_job(*, backend: str, job_id: str) -> None:
                store.workspaces.mark_run(ui_run.workspace_id, ui_run.workspace_run_id, "running",
                                          backend=backend, job_id=job_id,
                                          message="Submitted to the selected backend; includes queue and transport wait.")
                ui_run.backend, ui_run.job_id = backend, job_id

            async def worker() -> list[str]:
                nonlocal started
                outcome = "cancelled"
                exception_class = None
                owner_token = set_current_owner(ui_run.identity) if ui_run is not None else None
                try:
                    async with model_lock:
                        started = True
                        if ui_run is not None and ui_run.workspace_run_id:
                            await asyncio.to_thread(
                                store.workspaces.mark_run, ui_run.workspace_id, ui_run.workspace_run_id, "running",
                                message="Starting generation on the selected backend.",
                            )
                        with generation_job_observer(submitted_job if ui_run and ui_run.workspace_run_id else None):
                            if ui_run is not None and ui_run.trace:
                                results = await asyncio.to_thread(ui_run.call, generate_fn, cif, options)
                            else:
                                results = await asyncio.to_thread(generate_fn, cif, options)
                        if not results:
                            raise gr.Error("The model returned no structures")
                        if ui_run is not None and ui_run.workspace_run_id:
                            ui_run.backend = getattr(results, "backend", None) or ui_run.backend
                            ui_run.job_id = getattr(results, "job_id", None) or ui_run.job_id
                            await asyncio.to_thread(
                                store.workspaces.mark_run, ui_run.workspace_id, ui_run.workspace_run_id, "running",
                                backend=ui_run.backend, job_id=ui_run.job_id,
                                message="Backend completed; saving original results.",
                            )
                            # Pass the original list-compatible object, not a designs-only copy.
                            await asyncio.to_thread(
                                store.workspaces.complete_run, ui_run.workspace_id, ui_run.workspace_run_id, results,
                            )
                            ui_run.archived = True
                            ui_run.record("result_archived", outcome="success")
                        outcome = "success"
                        return results
                except BaseException as error:
                    exception_class = type(error).__name__
                    outcome = "cancelled" if isinstance(error, asyncio.CancelledError) else "error"
                    if ui_run is not None:
                        await asyncio.to_thread(archive_failure, ui_run, error)
                    raise
                finally:
                    if ui_run is not None:
                        ui_run.record("worker_terminal", outcome=outcome, exception_class=exception_class)
                    if owner_token is not None:
                        reset_current_owner(owner_token)

            task = asyncio.create_task(worker())
            if ui_run is not None:
                ui_run.submitted = True
                ui_run.record("worker_submitted")
            workers.add(task)
            def finalize(task: asyncio.Task[list[str]]) -> None:
                finalizer = asyncio.create_task(finish_worker(task, ui_run))
                worker_finalizers.add(finalizer)
                finalizer.add_done_callback(worker_finalizers.discard)

            task.add_done_callback(finalize)
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                if not started:
                    task.cancel()
                raise

        async def generate_cif(cif: str, options: dict, request: gr.Request) -> dict:
            """Generate from an annotated CIF through the same Studio validation and model path."""
            from .pymol_api import generation_trajectories

            owner_token = set_current_owner(request_identity(request))
            try:
                validated = provider.validate(options or {})
                session_id, _ = await handoff.open("input.cif", cif)
                snapshot = await handoff.export(session_id, provider.warning_checks)
                check_input(snapshot, validated)
                designs = await run_cifs(snapshot["cif"], validated)
                trajectories = await asyncio.to_thread(
                    generation_trajectories, designs, stride=validated.get("trajectory_stride", 0),
                )
                return {
                    "designs": list(designs),
                    "trajectories": trajectories,
                    "warnings": [issue["message"] for issue in snapshot["issues"]],
                    "backend": getattr(designs, "backend", None),
                    "job_id": getattr(designs, "job_id", None),
                }
            except Exception as error:
                raise gr.Error(str(_safe_generation_error(error))) from None
            finally:
                reset_current_owner(owner_token)

        async def generate(
            document: dict | None,
            request: gr.Request,
            *values,
            progress: gr.Progress = gr.Progress(),  # noqa: B008
        ):
            ui_run = attach(document, request)
            owner_token = None
            try:
                ui_run.identity = request_identity(request)
                owner_token = set_current_owner(ui_run.identity)
                if not document:
                    raise gr.Error("Wait for Studio to finish opening or editing the structure")
                session_id = document["session_id"]
                progress(None, desc="Checking current edits…")
                options = provider.validate(dict(zip(controls, values, strict=True)))
                ui_run.backend = options.get("backend")
                snapshot = await handoff.export(session_id, provider.warning_checks)
                if not current(ui_run):
                    return
                if snapshot["revision"] != document["revision"]:
                    raise gr.Error("The input changed. Generate again from the current edits.")
                check_input(snapshot, options)
                # This short synchronous commit cannot be orphaned by cancelling an
                # awaited to_thread preparation after it has created the durable run.
                ui_run.workspace_id, ui_run.workspace_run_id = store.workspaces.begin_run(
                    session_id, options, snapshot["revision"],
                )
                workspace = store.workspaces.get(ui_run.workspace_id)
                saved_run = next(item for item in workspace["runs"] if item["id"] == ui_run.workspace_run_id)
                submitted_cif, _ = store.workspaces.cif(ui_run.workspace_id, saved_run["input_node_id"])
                progress(None, desc="Generating design (including backend queue wait)…")
                await run_cifs(submitted_cif, options, ui_run=ui_run)
                if not current(ui_run):
                    return
                warnings = "; ".join(issue["message"] for issue in snapshot["issues"])
                identity = ", ".join(f"{key}={value}" for key, value in
                                     (("backend", ui_run.backend), ("job_id", ui_run.job_id)) if value)
                message = (f"Completed from input revision {snapshot['revision']}. "
                           f"Results are saved in the workspace tree. {identity}. {warnings}").strip()
                if not current(ui_run):
                    return
                ui_run.record("yield_attempt", outcome="success")
                ui_run.yielded = True
                reset_current_owner(owner_token)
                owner_token = None
                yield (
                    gr.skip(), gr.skip(), gr.skip(), gr.skip(),
                    gr.Markdown(value=html.escape(message), visible=True), gr.skip(), gr.skip(),
                )
            except asyncio.CancelledError:
                detach(ui_run, "cancelled")
                raise
            except GeneratorExit:
                detach(ui_run, "closed")
                raise
            except Exception as error:
                ui_run.exception_class = type(error).__name__
                if not ui_run.submitted:
                    archive_failure(ui_run, error)
                if not current(ui_run):
                    return
                if not ui_run.trace:
                    logging.getLogger(__name__).error("Studio generation failed (%s)", type(error).__name__)
                message = str(_safe_generation_error(error, ui_run))
                failure = gr.Markdown(value=f"**Generation not completed.** {html.escape(message)} Your input is unchanged.")
                if not current(ui_run):
                    return
                ui_run.record("yield_attempt", outcome="error", exception_class=type(error).__name__)
                ui_run.yielded = True
                if owner_token is not None:
                    reset_current_owner(owner_token)
                    owner_token = None
                yield gr.skip(), gr.skip(), gr.skip(), gr.skip(), failure, gr.skip(), gr.skip()
            finally:
                if not ui_run.yielded and ui_run.drop_reason is None:
                    detach(ui_run, "closed")
                if ui_run.trace and ui_run.drop_reason == "stale" and not ui_run.yielded:
                    if not any(event["event"] == "stale_drop" for event in ui_run.events):
                        ui_run.record("stale_drop")
                ui_run.outer_closed = True
                ui_run.consumer = "closed"
                ui_run.record("outer_closed", consumer=ui_run.consumer, reason=ui_run.drop_reason)
                settle(ui_run)
                if owner_token is not None:
                    reset_current_owner(owner_token)

        async def inspect(session_id: str, paths: dict, document: dict | None, request: gr.Request) -> tuple:
            if session_id not in paths or not document:
                return gr.skip(), gr.skip()
            owner = request_identity(request)
            owner_token = set_current_owner(owner)
            try:
                target_version = await asyncio.to_thread(store.version, session_id)
            except SessionNotFoundError:
                raise gr.Error("This result is no longer available. Open its downloaded CIF again.") from None
            finally:
                reset_current_owner(owner_token)
            return (
                {"session_id": session_id, "document": document, "result": True,
                 "target_version": target_version},
                gr.DownloadButton(value=paths[session_id], visible=paths[session_id] is not None),
            )

        async def editor_document(data: dict, current_status: str, recovery: dict, request: gr.Request) -> tuple:
            acknowledge(data, request)
            sequence = data.get("sequence", 0)
            if sequence < recovery["sequence"]:
                return tuple(gr.skip() for _ in range(len(controls) + 8))
            if data.get("type") == "navigation-error":
                # Retain the pre-error message; repeated failures must not save the error itself.
                recovery = {
                    "sequence": sequence,
                    "error": {"epoch": data.get("epoch"), "sequence": sequence},
                    "message": recovery["message"] if recovery["error"] else current_status,
                }
                return (*(gr.skip() for _ in controls), gr.skip(), gr.skip(), gr.skip(),
                        gr.Markdown(value="Could not open this result. Select it again to retry."),
                        gr.skip(), gr.skip(), gr.skip(), recovery)
            updates = provider.example_options(data) if data.get("example") else {}
            options = tuple(updates.get(key, gr.skip()) for key in controls)
            ready = session_ready(data, request)
            return (
                *options, gr.skip(), gr.skip(), gr.skip(),
                gr.Markdown(value="Ready to generate." if ready else
                            "Generate is unavailable while this view is read-only, loading, or has an unresolved run."),
                gr.skip(), gr.skip(),
                gr.Button(interactive=ready),
                {"sequence": sequence, "error": None, "message": None},
            )

        async def editor_navigation(data: dict, current_status: str, recovery: dict, request: gr.Request) -> tuple:
            acknowledge(data, request)
            sequence = data.get("sequence", 0)
            if sequence < recovery["sequence"]:
                return gr.skip(), gr.skip(), gr.skip(), gr.skip()
            ready = not data.get("busy") and bool(data.get("session_id"))
            recovery = {**recovery, "sequence": sequence}
            error = recovery["error"]
            applied = data.get("applied")
            confirmed = (
                ready and error and error["epoch"] == data.get("epoch")
                and _document(data) is not None
                and _document(applied) == _document(data)
                and type(applied.get("sequence")) is int
                and error["sequence"] < applied["sequence"] <= sequence
            ) if isinstance(applied, dict) else False
            restored = gr.skip()
            if confirmed:
                if current_status == "Could not open this result. Select it again to retry.":
                    restored = gr.Markdown(value=recovery["message"] or "Ready to generate.")
                recovery = {"sequence": sequence, "error": None, "message": None}
            ack = {
                "session_id": data.get("session_id"), "revision": data.get("revision"),
                "epoch": data.get("epoch"), "sequence": sequence, "ready": ready,
                "applied": {key: applied.get(key) for key in ("session_id", "revision", "epoch", "sequence")}
                if isinstance(applied, dict) else None,
            }
            return gr.skip(), restored, recovery, ack

        generation = run.click(
            generate,
            [session, *controls.values()],
            [navigation, views, view, download, status, results_row, download_all],
            concurrency_limit=concurrency_limit,
            # Durable per-input admission rejects duplicates. Independent branches
            # may submit while an older consumer waits for its original worker.
            trigger_mode="multiple",
            show_progress="full",
            show_progress_on=status,
            js=CURRENT_SESSION,
            api_name="generate_from_studio",
        )
        editor.document(
            editor_document, inputs=[session, status, navigation_recovery],
            outputs=[*controls.values(), views, view, download, status, results_row, download_all, run,
                     navigation_recovery],
            js=READ_DOCUMENT,
            # A late document-sync request must never cancel a newer generation.
            # acknowledge() detaches stale projections; workers retain their Run.
            queue=False, trigger_mode="always_last", api_name=False,
        )
        editor.navigation(
            editor_navigation, inputs=[session, status, navigation_recovery],
            outputs=[run, status, navigation_recovery, navigation_ack], js=READ_DOCUMENT,
            queue=False, trigger_mode="always_last", api_name=False,
        )
        editor.workspace_options(
            restore_workspace_options, inputs=[workspace_options],
            outputs=[*controls.values(), workspace_options_result],
            js="""() => {
              const frame = document.querySelector('iframe[title="AtomWorks Studio"]');
              return [{options: frame?.studioWorkspaceOptions,
                context: frame?.studioWorkspaceOptionsContext ?? null}];
            }""",
            queue=False, trigger_mode="always_last", api_name=False,
        )
        editor.workspace_save_options(
            save_workspace_options, inputs=[session, *controls.values()], outputs=workspace_options_result,
            js=READ_DOCUMENT, queue=False, trigger_mode="always_last", api_name=False,
            show_progress="hidden",
        )
        # input fires for user edits only: a multi-control restore must not write
        # half-restored defaults back over the saved settings.
        gr.on(
            triggers=[control.input for control in controls.values()],
            fn=save_workspace_options, inputs=[session, *controls.values()], outputs=workspace_options_result,
            js=CURRENT_SESSION, queue=False, trigger_mode="always_last", api_name=False,
            show_progress="hidden",
        )
        workspace_options_result.change(
            None, inputs=[workspace_options_result], outputs=[],
            js="""result => {
              window.dispatchEvent(new CustomEvent('studio-workspace-options-result', {detail: result}));
            }""",
            queue=False, api_name=False,
        )
        navigation.change(None, navigation, js=LOAD_SESSION, queue=False)
        api_run.click(
            generate_cif,
            [api_cif, api_options],
            api_result,
            api_name="generate_cif",
            concurrency_limit=concurrency_limit,
            show_progress="hidden",
        )
        view.input(
            inspect, [view, views, session], [navigation, download],
            js="""(selected, paths, session) => {
              const frame = document.querySelector('iframe[title="AtomWorks Studio"]');
              const current = frame && (frame.dataset.ready === 'true' ||
                frame.dataset.navigating === 'true') ? frame.studioDocument : null;
              const selectedNow = document.querySelector('#result-view input[type=radio]:checked')?.value;
              if (frame && selectedNow === selected && frame.studioRequestedSession !== selected)
                frame.studioRequestSelection?.(selected);
              return [selected, paths, current];
            }""",
            cancels=[generation], queue=False, trigger_mode="always_last", api_name=False,
        )
        navigation_ack.change(None, navigation_ack, js=APPLY_NAV_ACK, queue=False)
    demo._studio_run_cifs = run_cifs
    demo._studio_workspace_options_contract = {
        "schema": "studio.workspace.options.v1", "event": "workspace_options",
        "source": "frame.studioWorkspaceOptions", "result_elem_id": "workspace-options-result",
        "context_source": "frame.studioWorkspaceOptionsContext",
        "persist_context": {"persist": True, "workspace_id": "string", "session_id": "string", "revision": "integer"},
        "save_event": "workspace_save_options",
        "persistence": "provider control input events or explicit persist context; validated options saved to workspace.options",
        "control_ids": {key: control.elem_id for key, control in controls.items()},
    }
    return demo.queue(max_size=8)


class _SelectionHistoryDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(pattern=r"^[A-Za-z0-9_-]{20,64}$")
    revision: StrictInt = Field(ge=0)
    selection_topology: str | None = Field(default=None, min_length=1, max_length=256)


class _SelectionHistoryCapture(_SelectionHistoryDocument):
    scope: Literal["atom", "residue", "chain"] = "atom"
    indices: list[StrictInt]
    label: str = Field(default="Selection", max_length=160)


def install_selection_history(studio: FastAPI) -> None:
    """Add node-local history behind Studio's existing trusted-owner middleware."""
    from . import main

    if getattr(studio.state, "selection_history_routes", None) is not None:
        return

    def read(workspace_id: str, node_id: str, session_id: str) -> dict:
        return main.store.workspaces.selection_history(workspace_id, node_id, session_id)

    def capture(workspace_id: str, node_id: str, body: _SelectionHistoryCapture) -> dict:
        return main.store.workspaces.record_selection(workspace_id, node_id, body.model_dump())

    def remove(workspace_id: str, node_id: str, history_id: str, session_id: str) -> dict:
        return main.store.workspaces.delete_selection_history(workspace_id, node_id, history_id, session_id)

    def restore(workspace_id: str, node_id: str, history_id: str, body: _SelectionHistoryDocument) -> dict:
        return main.store.workspaces.restore_selection_history(workspace_id, node_id, history_id, body.model_dump())

    before = {id(route) for route in studio.router.routes}
    for prefix in ("/api", "/api/v1"):
        root = prefix + "/workspaces/{workspace_id}/nodes/{node_id}/selection-history"
        for path, endpoint, method in ((root, read, "GET"), (root, capture, "POST"),
                                       (root + "/{history_id}", remove, "DELETE"),
                                       (root + "/{history_id}/restore", restore, "POST")):
            studio.add_api_route(path, endpoint, methods=[method], include_in_schema=prefix == "/api/v1")
    added = [route for route in studio.router.routes if id(route) not in before]
    # Main's StaticFiles catch-all must remain last.
    studio.router.routes[:] = added + [route for route in studio.router.routes if route not in added]
    studio.openapi_schema = None
    studio.state.selection_history_routes = added


def install_workspace_recovery(studio: FastAPI, *, generate_fn: Callable) -> None:
    """Install original-job recovery inside Studio's trusted-owner middleware."""
    from . import main

    existing = getattr(studio.state, "workspace_recovery", None)
    if existing is not None:
        if existing[1]:
            raise RuntimeError("Cannot replace workspace recovery with active recoveries")
        studio.router.routes[:] = [route for route in studio.router.routes if route not in existing[0]]
    recover_fn = getattr(getattr(generate_fn, "__self__", None), "recover", None)
    tasks: set[asyncio.Task] = set()

    def prepare(workspace_id: str, run_id: str) -> tuple:
        manager = main.store.workspaces
        with manager.lock:
            workspace = manager.get(workspace_id)
            run = next((item for item in workspace["runs"] if item["id"] == run_id), None)
            if run is None:
                raise HTTPException(404, "run not found")
            if run["status"] not in {"uncertain", "failed"} or not run.get("job_id") or not run.get("backend"):
                raise HTTPException(409, "Only an uncertain or failed run with its original backend/job ID can be recovered.")
            snapshot = next((node for node in workspace["nodes"] if node["id"] == run["input_node_id"]), None)
            if not snapshot or snapshot["kind"] not in {"input", "snapshot", "input_snapshot"} or snapshot.get("run_id") != run_id:
                raise HTTPException(409, "The original immutable input snapshot is unavailable.")
            options = dict(run["options"])
            if options.get("backend", run["backend"]) != run["backend"]:
                raise HTTPException(409, "The saved backend identity does not match the original run.")
            options["backend"] = run["backend"]
            cif, _ = manager.cif(workspace_id, snapshot["id"])
            manager.mark_run(workspace_id, run_id, "recovering",
                             message="Recovering the original backend job; no new generation is submitted.")
            return manager, cif, options, run["backend"], run["job_id"]

    def record_failure(manager, workspace_id: str, run_id: str, error: _SafeGenerationError) -> dict:
        with manager.lock:
            workspace = manager.get(workspace_id)
            # A late original worker may already have archived the same job.
            if any(run["id"] == run_id and run["status"] == "completed" for run in workspace["runs"]):
                return workspace
            return manager.fail_run(workspace_id, run_id, error)

    async def recover_original(workspace_id: str, run_id: str) -> dict:
        manager, cif, options, backend, job_id = await asyncio.to_thread(prepare, workspace_id, run_id)
        try:
            results = await asyncio.to_thread(recover_fn, cif, options, job_id=job_id)
            if getattr(results, "backend", None) != backend or getattr(results, "job_id", None) != job_id:
                raise _SafeGenerationError("Recovered result identity does not match the original job. Do not resubmit.")
            return await asyncio.to_thread(manager.complete_run, workspace_id, run_id, results)
        except BaseException as error:
            safe = _safe_generation_error(error)
            safe = _SafeGenerationError(safe.safe_message, backend=backend, job_id=job_id,
                                        evidence={"status": "failed" if safe.evidence.get("status") == "failed"
                                                  else "uncertain"})
            workspace = await asyncio.to_thread(record_failure, manager, workspace_id, run_id, safe)
            if any(run["id"] == run_id and run["status"] == "completed" for run in workspace["runs"]):
                return workspace
            if isinstance(error, asyncio.CancelledError):
                raise
            raise HTTPException(409, str(safe)) from None

    def settled(task: asyncio.Task) -> None:
        tasks.discard(task)
        if not task.cancelled():
            task.exception()

    async def recover_workspace_run(workspace_id: str, run_id: str) -> dict:
        if not callable(recover_fn):
            raise HTTPException(503, "This generation backend does not support original-job recovery.")
        task = asyncio.create_task(recover_original(workspace_id, run_id))
        tasks.add(task)
        task.add_done_callback(settled)
        return await asyncio.shield(task)

    before = {id(route) for route in studio.router.routes}
    for prefix in ("/api", "/api/v1"):
        studio.add_api_route(
            prefix + "/workspaces/{workspace_id}/runs/{run_id}/recover",
            recover_workspace_run, methods=["POST"], include_in_schema=prefix == "/api/v1",
        )
    added = [route for route in studio.router.routes if id(route) not in before]
    studio.router.routes[:] = added + [route for route in studio.router.routes if route not in added]
    studio.openapi_schema = None
    studio.state.workspace_recovery = (added, tasks)


def create_app(*, provider: GenerationProvider, generate_fn: Callable[[str, dict], list[str]]) -> FastAPI:
    """Mount the optional generation UI at /design beside the existing editor."""
    from annotation_studio.main import app as studio
    from .pymol_api import install_pymol_api

    demo = create_demo(studio, provider=provider, generate_fn=generate_fn)
    install_pymol_api(studio, provider=provider, run_cifs=demo._studio_run_cifs, generate_fn=generate_fn)
    install_workspace_recovery(studio, generate_fn=generate_fn)
    install_selection_history(studio)

    app = FastAPI()

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon():
        return FileResponse(Path(__file__).parent / "web/favicon.svg", media_type="image/svg+xml")

    @app.middleware("http")
    async def landing(request, call_next):
        if request.url.path == "/" and not ({"session", "embed"} & request.query_params.keys()):
            return RedirectResponse("/design/")
        return await call_next(request)

    app = gr.mount_gradio_app(
        app,
        demo,
        path="/design",
        root_path="/design",
        theme=gr.themes.Default(primary_hue="blue"),
        css=STUDIO_CSS + getattr(provider, "css", ""),
        max_file_size="10mb",
        show_error=False,
        ssr_mode=False,
        footer_links=["api"],
        run_history=False,
    )
    app.mount("/", studio)
    return app
