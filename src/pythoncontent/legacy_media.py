"""Local copies of public Biog portraits, independent of the old domain/S3 ACLs."""
import json
from pathlib import Path
from types import MappingProxyType


_DIRECTORY = Path(__file__).resolve().parent / 'static' / 'legacy-images'
_MANIFEST = _DIRECTORY / 'manifest.json'
PORTRAITS = MappingProxyType(json.loads(_MANIFEST.read_text()) if _MANIFEST.is_file() else {})


def legacy_image_url(url: str) -> str:
    """Resolve known archived images; other sites and new media keep their URLs."""
    return PORTRAITS.get(url, url)
