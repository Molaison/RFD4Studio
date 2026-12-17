"""RFD4 controls for Studio's optional Gradio generation host; no model runtime."""

from typing import Literal

import gradio as gr
from pydantic import BaseModel, ConfigDict, Field

# Sampling temperature is parameterised as K rather than a 0-1 noise scale: the model's own config carries K, so a
# deployment can seed the sliders from the checkpoint it loaded instead of translating. Ceilings are the useful end
# of each range, past which designs stop varying.
BACKBONE_K_MAX = 20.0
LATENT_K_MAX = 6.0


class GenerationOptions(BaseModel):
    """Bounded options shared by the UI and model adapter.

    There is deliberately no task field: the annotated CIF already says what is being designed — which residues are
    held, which are new, what is marked a hotspot — and Studio infers and shows that. Asking again would let the two
    disagree, and the model reads the document, not the dropdown.
    """

    model_config = ConfigDict(extra="forbid", strict=True)
    thinking: Literal["low", "medium", "high"] = "medium"
    samples: int = Field(default=1, ge=1, le=8)
    seed: int = Field(default=42, ge=0, lt=2**32)
    # Opt-in native x1 snapshots. All-atom snapshots need extra AE decoding;
    # saving is not guaranteed to leave outputs bitwise identical.
    trajectory_stride: int = Field(default=0, ge=0, le=1000, strict=True)
    backbone_k: float | None = Field(default=None, ge=1, le=BACKBONE_K_MAX, allow_inf_nan=False)
    latent_k: float | None = Field(default=None, ge=1, le=LATENT_K_MAX, allow_inf_nan=False)
    partial_diffusion: bool = False
    partial_diffusion_percent: float = Field(default=70, ge=1, le=100, allow_inf_nan=False)


class RFD4GenerationProvider:
    """Present model options; the deployment supplies a CIF-to-CIF callback."""

    title = "RFD4-Proteina"
    warning_checks = frozenset({"missing_atoms"})
    # Land on something runnable rather than an empty editor.
    default_example = "enzyme_design"

    # Grey out the percentage while partial diffusion is off.
    css = """
    #partial-diffusion-percent:has(input:disabled) { opacity: 0.5; filter: grayscale(1); }
    """

    def __init__(self, *, k_defaults: tuple[float, float]):
        self.k_defaults = k_defaults

    def controls(self) -> dict[str, gr.Component]:
        with gr.Row():
            thinking = gr.Radio(
                ["low", "medium", "high"], value="medium", label="Thinking",
                elem_id="generation-thinking", scale=2, min_width=260,
            )
            samples = gr.Number(value=1, precision=0, minimum=1, maximum=8, label="Designs", elem_id="generation-samples")
            seed = gr.Number(value=42, precision=0, minimum=0, maximum=2**32 - 1, label="Seed", elem_id="generation-seed")
        partial_diffusion = gr.Checkbox(
            value=False, label="Refine input coordinates", elem_id="generation-partial",
        )
        with gr.Accordion("Sampling", open=False):
            with gr.Row():
                backbone_k = gr.Slider(
                    1, BACKBONE_K_MAX, value=self.k_defaults[0], step=0.1,
                    label="Backbone K", elem_id="generation-backbone-k",
                )
                latent_k = gr.Slider(
                    1, LATENT_K_MAX, value=self.k_defaults[1], step=0.1,
                    label="Latents (sequence) K", elem_id="generation-latent-k",
                )
            partial_diffusion_percent = gr.Slider(
                1,
                100,
                value=70,
                step=1,
                label="Partial diffusion (% of trajectory)",
                interactive=False,
                elem_id="partial-diffusion-percent",
            )
        partial_diffusion.change(
            lambda enabled: gr.update(interactive=enabled),
            partial_diffusion,
            partial_diffusion_percent,
            queue=False,
            api_name=False,
        )
        # Round-trip each slider through the browser so a typed value commits without needing focus to leave.
        for slider in (backbone_k, latent_k, partial_diffusion_percent):
            slider.change(None, slider, slider, js="value => value", queue=False)
        return dict(
            thinking=thinking,
            samples=samples,
            seed=seed,
            backbone_k=backbone_k,
            latent_k=latent_k,
            partial_diffusion_percent=partial_diffusion_percent,
            partial_diffusion=partial_diffusion,
        )

    def validate(self, options: dict) -> dict:
        return GenerationOptions.model_validate(options).model_dump()

    def validate_input(self, snapshot: dict, options: dict) -> None:
        """Partial diffusion needs a starting structure, which expandable segments do not yet provide."""
        if options["partial_diffusion"] and snapshot.get("has_expandable_segments"):
            raise gr.Error(
                "Partial diffusion requires defined residues. This input contains expandable segments "
                "with undefined residues. Generate an input first, or use the partial diffusion example."
            )

    def example_options(self, example: dict) -> dict:
        # A new example brings its own residues, which may be undefined; start it from a runnable combination.
        return {
            "partial_diffusion": False,
            "partial_diffusion_percent": gr.update(interactive=False),
        }
