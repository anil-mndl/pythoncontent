"""Validated image processing and S3 storage without persisted delivery URLs."""

from dataclasses import dataclass, field
from io import BytesIO
import ipaddress
import os
import re
from threading import Lock
from urllib.parse import quote, urlsplit
from uuid import UUID, uuid4
import warnings

import boto3
from botocore.config import Config
from botocore.exceptions import NoCredentialsError, PartialCredentialsError
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import ValidationError

from pythoncontent.content_schema import GalleryImage, S3Image
from pythoncontent.media_keys import key_belongs_to_tenant


class S3NotConfigured(Exception):
    """Storage needs a bucket or usable AWS credentials."""


class S3Unavailable(Exception):
    """Storage failed; its private diagnostics must not reach the response."""


class InvalidImage(ValueError):
    """Image bytes or metadata cannot be accepted."""


class UnsupportedImage(ValueError):
    """Only JPEG, PNG, and WebP uploads are supported."""


class ImageTooLarge(ValueError):
    """Encoded upload exceeds the configured byte budget."""


@dataclass(frozen=True)
class S3Settings:
    bucket: str | None = None
    region: str = "us-east-1"
    public_base_url: str | None = None
    max_upload_bytes: int = 8 * 1024**2
    max_pixels: int = 20_000_000
    access_key_id: str | None = field(default=None, repr=False)
    secret_access_key: str | None = field(default=None, repr=False)
    session_token: str | None = field(default=None, repr=False)

    def __post_init__(self):
        if self.bucket is not None:
            if (not isinstance(self.bucket, str)
                    or re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", self.bucket) is None
                    or ".." in self.bucket or ".-" in self.bucket or "-." in self.bucket
                    or self.bucket.startswith(("xn--", "sthree-", "amzn-s3-demo-"))
                    or self.bucket.endswith(("-s3alias", "--ol-s3", ".mrap", "--x-s3", "--table-s3"))):
                raise ValueError("Invalid S3 bucket configuration")
            try:
                ipaddress.ip_address(self.bucket)
            except ValueError:
                pass
            else:
                raise ValueError("Invalid S3 bucket configuration")
        if not isinstance(self.region, str) or re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)+", self.region) is None:
            raise ValueError("Invalid S3 region configuration")
        for name in ("max_upload_bytes", "max_pixels"):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if self.public_base_url is not None:
            value = self.public_base_url
            try:
                if not isinstance(value, str) or not value.isprintable() or "\\" in value or any(c.isspace() for c in value):
                    raise ValueError
                parsed = urlsplit(value)
                if (parsed.scheme not in {"https", "http"} or not parsed.hostname
                        or parsed.username is not None or parsed.password is not None
                        or parsed.query or parsed.fragment or "?" in value or "#" in value):
                    raise ValueError
                parsed.port  # Reject malformed/out-of-range ports during configuration.
            except (ValueError, TypeError):
                raise ValueError("Invalid S3 public base URL configuration") from None

    @classmethod
    def from_environment(cls):
        """Read the process environment only; file loading belongs to the app."""
        def setting(primary, *aliases, default=None):
            for name in (primary, *aliases):
                if name in os.environ:
                    return os.environ[name] or None
            return default

        def positive_integer(name, default):
            try:
                return int(setting(name, default=str(default)))
            except (ValueError, TypeError):
                raise ValueError(f"Invalid {name} configuration") from None

        return cls(
            bucket=setting("PYTHONCONTENT_S3_BUCKET", "AWS_BUCKET"),
            region=setting("PYTHONCONTENT_S3_REGION", "AWS_REGION", "AWS_DEFAULT_REGION", default="us-east-1"),
            public_base_url=setting("PYTHONCONTENT_S3_PUBLIC_BASE_URL"),
            max_upload_bytes=positive_integer("PYTHONCONTENT_S3_MAX_UPLOAD_BYTES", 8 * 1024**2),
            max_pixels=positive_integer("PYTHONCONTENT_S3_MAX_PIXELS", 20_000_000),
            access_key_id=setting("PYTHONCONTENT_S3_ACCESS_KEY_ID", "AWS_ACCESS_KEY_ID", "AWS_KEY"),
            secret_access_key=setting("PYTHONCONTENT_S3_SECRET_ACCESS_KEY", "AWS_SECRET_ACCESS_KEY", "AWS_SECRET"),
            session_token=setting("PYTHONCONTENT_S3_SESSION_TOKEN", "AWS_SESSION_TOKEN"),
        )


_FORMATS = {"image/jpeg": ("JPEG", "jpg"), "image/png": ("PNG", "png"), "image/webp": ("WEBP", "webp")}
_CACHE_CONTROL = "public, max-age=31536000, immutable"


def _storage_error(error):
    if isinstance(error, (NoCredentialsError, PartialCredentialsError)):
        return S3NotConfigured("S3 image storage credentials are not configured")
    return S3Unavailable("S3 image storage is unavailable")


class S3Images:
    def __init__(self, settings: S3Settings, client=None):
        self.settings = settings
        self._client = client
        self._client_lock = Lock()

    def _require_bucket(self):
        if not self.settings.bucket:
            raise S3NotConfigured("S3 image storage is not configured")

    def _get_client(self):
        self._require_bucket()
        if self._client is None:
            with self._client_lock:
                if self._client is None:
                    options = {"region_name": self.settings.region, "config": Config(signature_version="s3v4")}
                    for field_name, sdk_name in (("access_key_id", "aws_access_key_id"),
                                                 ("secret_access_key", "aws_secret_access_key"),
                                                 ("session_token", "aws_session_token")):
                        value = getattr(self.settings, field_name)
                        if value is not None:
                            options[sdk_name] = value
                    try:
                        self._client = boto3.client("s3", **options)
                    except Exception as error:
                        raise _storage_error(error) from None
        return self._client

    def _decode(self, body, content_type):
        if not isinstance(body, bytes):
            raise InvalidImage("Image upload must contain bytes")
        if len(body) > self.settings.max_upload_bytes:
            raise ImageTooLarge("Image upload exceeds the byte limit")
        mime = content_type.split(";", 1)[0].strip().lower() if isinstance(content_type, str) else ""
        if mime not in _FORMATS:
            raise UnsupportedImage("Only JPEG, PNG, and WebP images are supported")
        format_name, extension = _FORMATS[mime]
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(BytesIO(body)) as source:
                    if source.format != format_name:
                        raise InvalidImage("Image bytes do not match the declared content type")
                    if source.width * source.height > self.settings.max_pixels:
                        raise InvalidImage("Image exceeds the pixel limit")
                    if getattr(source, "is_animated", False) or getattr(source, "n_frames", 1) > 1:
                        raise InvalidImage("Animated images are not supported")
                    source.verify()
                with Image.open(BytesIO(body)) as source:
                    source.load()
                    oriented = ImageOps.exif_transpose(source)
                    mode = "RGBA" if format_name != "JPEG" and ("A" in oriented.getbands() or "transparency" in oriented.info) else "RGB"
                    # Fresh pixels prevent EXIF/ICC/text metadata from surviving normalization.
                    clean = Image.new(mode, oriented.size)
                    clean.paste(oriented.convert(mode))
        except InvalidImage:
            raise
        except (UnidentifiedImageError, OSError, ValueError, SyntaxError, Image.DecompressionBombError, Image.DecompressionBombWarning):
            raise InvalidImage("Image could not be decoded safely") from None
        return clean, format_name, extension, mime

    @staticmethod
    def _encode(image, format_name):
        output = BytesIO()
        options = {"quality": 90} if format_name in {"JPEG", "WEBP"} else {}
        try:
            image.save(output, format=format_name, **options)
        except (OSError, ValueError):
            raise InvalidImage("Image could not be encoded safely") from None
        return output.getvalue()

    def upload(self, tenant_id, slug, body: bytes, content_type: str, alt: str, caption: str | None = None) -> dict:
        self._require_bucket()
        if (not isinstance(tenant_id, str) or re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", tenant_id) is None
                or not isinstance(slug, str) or len(slug) > 200 or re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug) is None
                or not isinstance(alt, str) or not alt.strip()
                or caption is not None and (not isinstance(caption, str) or not caption.strip())):
            raise InvalidImage("Invalid image metadata")
        image, format_name, extension, mime = self._decode(body, content_type)
        image_id = str(uuid4())
        prefix = f"tenants/{tenant_id}/images/{slug}/{image_id}/"
        try:
            entry = GalleryImage.model_validate({
                "id": image_id,
                "image": {"kind": "s3", "key": prefix + f"original.{extension}", "alt": alt,
                          "variants": {"card": prefix + "card.webp", "detail": prefix + "detail.webp"}},
                "width": image.width, "height": image.height, "caption": caption,
            }).model_dump(mode="json", exclude_none=True)
        except ValidationError:
            raise InvalidImage("Invalid image metadata") from None
        objects = [(entry["image"]["key"], self._encode(image, format_name), mime)]
        for variant, size in (("card", 600), ("detail", 1200)):
            resized = image.copy()
            resized.thumbnail((size, size), Image.Resampling.LANCZOS)
            objects.append((entry["image"]["variants"][variant], self._encode(resized, "WEBP"), "image/webp"))
        client = self._get_client()
        attempted = []
        try:
            for key, encoded, object_mime in objects:
                # A failed response may still have stored the object; clean attempted keys too.
                attempted.append(key)
                client.put_object(Bucket=self.settings.bucket, Key=key, Body=encoded,
                                  ContentType=object_mime, CacheControl=_CACHE_CONTROL)
        except Exception as error:
            self._delete_keys(client, attempted)
            raise _storage_error(error) from None
        return entry

    def _delete_keys(self, client, keys):
        for key in keys:
            try:
                client.delete_object(Bucket=self.settings.bucket, Key=key)
            except Exception:
                pass

    def discard(self, gallery_entry) -> None:
        """Best-effort rollback for fresh UUID objects, never legacy/shared keys."""
        try:
            entry = GalleryImage.model_validate(gallery_entry)
            image_id = entry.id
            if str(UUID(image_id)) != image_id or entry.image.kind != "s3":
                return
            match = re.fullmatch(r"tenants/([a-z][a-z0-9_-]{0,62})/images/([a-z0-9]+(?:-[a-z0-9]+)*)/([a-f0-9-]+)/original\.(jpg|png|webp)", entry.image.key)
            if match is None or match.group(3) != image_id:
                return
            prefix = entry.image.key.rsplit("/", 1)[0] + "/"
            keys = [entry.image.key]
            if entry.image.variants is not None:
                variants = entry.image.variants.model_dump(exclude_none=True)
                if any(key != prefix + variant + ".webp" for variant, key in variants.items()):
                    return
                keys.extend(variants.values())
            self._delete_keys(self._get_client(), keys)
        except Exception:
            pass

    def url(self, tenant_id, asset: dict, variant="original") -> str:
        """Build a public object URL without credentials or SDK calls."""
        if variant not in {"original", "card", "detail"}:
            raise ValueError("Invalid image variant")
        try:
            image = S3Image.model_validate(asset)
            variants = image.variants.model_dump(exclude_none=True) if image.variants is not None else {}
            if any(not key_belongs_to_tenant(key, tenant_id) for key in [image.key, *variants.values()]):
                raise ValueError
        except (ValidationError, ValueError, TypeError):
            raise ValueError("Invalid image asset for this tenant") from None
        key = variants.get(variant, image.key)
        if self.settings.public_base_url:
            return self.settings.public_base_url.rstrip("/") + "/" + quote(key, safe="/")
        self._require_bucket()
        # Path-style HTTPS also supports Laravel's dotted bucket names.
        suffix = "amazonaws.com.cn" if self.settings.region.startswith("cn-") else "amazonaws.com"
        return f"https://s3.{self.settings.region}.{suffix}/{self.settings.bucket}/" + quote(key, safe="/")
