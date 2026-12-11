"""Admin backend write path for the config pipeline (design doc 8.3).
Any code that changes config_data must call these functions, never write the table directly."""
from reconciler.pipeline import set_config_data, set_template, update_config_data  # noqa: F401
