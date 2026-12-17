"""CPU Studio host; each generation is pinned to a configured compute backend."""

import os

os.environ.setdefault("GRADIO_ANALYTICS_ENABLED", "false")
os.environ.setdefault("ALLOW_BIOTITE_CCD", "true")
os.environ.setdefault("ANNOTATION_STUDIO_FRAME_ANCESTORS", "'self'")

import gradio as gr
import uvicorn

from annotation_studio.gradio import create_app
from atomworks_studio_rfd4.generation import RFD4GenerationProvider
from .backends import BackendRouter
from .private_auth import TokenGate


class MultiBackendProvider(RFD4GenerationProvider):
    title = "RFD4-Proteina"
    concurrency_limit = 4

    def __init__(self, router):
        super().__init__(k_defaults=(16.0, 4.0))
        self.backend_ids = tuple(router.backend_ids)
        self.default_backend = router.default_backend

    def controls(self):
        backend = gr.Radio(
            choices=list(self.backend_ids), value=self.default_backend,
            label="Generate on", elem_id="generation-backend",
        )
        return {"backend": backend, **super().controls()}

    def validate(self, options):
        options = dict(options)
        backend = options.pop("backend", self.default_backend)
        if not isinstance(backend, str) or backend not in self.backend_ids:
            raise gr.Error("Choose an available generation backend.")
        return {"backend": backend, **super().validate(options)}

    def concurrency_key(self, options):
        return options["backend"]


def main():
    router = BackendRouter(os.environ["RFD4_BACKENDS_FILE"])
    provider = MultiBackendProvider(router)
    app = create_app(provider=provider, generate_fn=router.generate)

    @app.get("/__backends", include_in_schema=False)
    def backends():
        return {"backends": list(provider.backend_ids), "default": provider.default_backend}

    # Studio's catch-all mount must follow this gateway endpoint.
    app.router.routes.insert(0, app.router.routes.pop())
    for route in app.router.routes:
        get_blocks = getattr(getattr(route, "app", None), "get_blocks", None)
        if callable(get_blocks):
            get_blocks().show_error = True

    uvicorn.run(
        TokenGate(app), host="127.0.0.1",
        port=int(os.environ.get("GRADIO_SERVER_PORT", "17865")),
        access_log=False, proxy_headers=True, forwarded_allow_ips="127.0.0.1",
    )


if __name__ == "__main__":
    main()
