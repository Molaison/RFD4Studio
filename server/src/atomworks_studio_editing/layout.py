"""Shared editor navigation for Qt and browser hosts."""

EDITOR_TABS = (
    ("main", "Main"),
    ("annotations", "Annotations"),
    ("structure", "Structure"),
)

# Browser groups are independent of the legacy Qt widgets above. Keep in sync
# with editor-workflow.js; changing the Qt keys would break its widget mapping.
WEB_EDITOR_TABS = (
    ("main", "Input & structure"),
    ("annotations", "Design conditions"),
    ("view", "View & analysis"),
)
