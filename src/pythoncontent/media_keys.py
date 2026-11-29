"""S3 image key syntax and tenant ownership, independent of AWS configuration."""

import re


def validate_s3_key(key: str) -> str:
    if (not key or len(key.encode("utf-8")) > 1024 or not key.isprintable()
            or "\\" in key or key.startswith("/")
            or any(part in {"", ".", ".."} for part in key.split("/"))
            or "." not in key.rsplit("/", 1)[-1]
            or key.rsplit(".", 1)[-1].lower() not in {"jpg", "jpeg", "png", "webp", "gif"}):
        raise ValueError("Invalid S3 image object key")
    return key


def key_belongs_to_tenant(key: str, tenant_id: str) -> bool:
    validate_s3_key(key)
    if re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", tenant_id) is None:
        return False
    return key.startswith(f"tenants/{tenant_id}/images/") or (tenant_id == "default" and "/" not in key)


def assert_document_image_ownership(data: dict, tenant_id: str) -> None:
    assets = [data["cover"]]
    assets.extend(card["cover"] for card in data.get("related", []))
    assets.extend(item["image"] for item in data.get("images", []))
    for asset in assets:
        if asset["kind"] != "s3":
            continue
        keys = [asset["key"], *(asset.get("variants") or {}).values()]
        if any(not key_belongs_to_tenant(key, tenant_id) for key in keys):
            raise ValueError("S3 image keys must belong to the current tenant")
