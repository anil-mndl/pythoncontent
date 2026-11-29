"""Load the Python project's environment without reading Laravel's .env."""

import os

from dotenv import dotenv_values, load_dotenv


def load_environment() -> None:
    # Explicit path prevents dotenv from discovering the legacy Laravel file.
    # Exported environment variables take precedence over the local file.
    exported = set(os.environ)
    raw = dotenv_values('.env.pythoncontent', interpolate=False)
    load_dotenv(dotenv_path=".env.pythoncontent", override=False)
    # Provider snippets are executable literals, not dotenv interpolation
    # templates. Preserve JS `${...}` and prevent unrelated environment values
    # from being substituted into HTML. Exported platform settings still win.
    suffixes = ('_ADS_HEAD_CODE', '_ADS_BODY_CODE', '_ANALYTICS_HEAD_CODE', '_ANALYTICS_BODY_CODE')
    for key, value in raw.items():
        if key.endswith(suffixes) and key not in exported and value is not None:
            os.environ[key] = value
