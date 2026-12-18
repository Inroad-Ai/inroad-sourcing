"""Loads every table first, as app.main and the worker do: a pipeline's model
imports app.models.base, whose package imports that model back."""

import app.models  # noqa: F401
