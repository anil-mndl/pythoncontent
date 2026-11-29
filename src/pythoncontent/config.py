"""Load the Python project's environment without reading Laravel's .env."""

from dotenv import load_dotenv


def load_environment() -> None:
    # Explicit path prevents dotenv from discovering the legacy Laravel file.
    # Exported environment variables take precedence over the local file.
    load_dotenv(dotenv_path=".env.pythoncontent", override=False)
