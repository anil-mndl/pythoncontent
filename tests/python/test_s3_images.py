"""Storage is exercised with a recording SDK client; images use real Pillow codecs."""

from io import BytesIO
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID

import pytest
from PIL import Image
from botocore.exceptions import NoCredentialsError


def backend_module():
    # Keeping imports local lets missing implementation produce useful red tests.
    import pythoncontent.s3_images as module
    return module


class FakeS3:
    def __init__(self, fail_at=None, error=None):
        self.puts = []
        self.deletes = []
        self.signatures = []
        self.fail_at = fail_at
        self.error = error or RuntimeError("secret AWS diagnostic")

    def put_object(self, **kwargs):
        self.puts.append(kwargs)
        if len(self.puts) == self.fail_at:
            raise self.error

    def delete_object(self, **kwargs):
        self.deletes.append(kwargs)

    def generate_presigned_url(self, operation, **kwargs):
        self.signatures.append((operation, kwargs))
        raise AssertionError("Public image delivery must not sign URLs")


def encoded_image(format="JPEG", size=(1600, 800), *, exif=False):
    image = Image.new("RGB", size, "red")
    output = BytesIO()
    options = {}
    if exif:
        metadata = Image.Exif()
        metadata[274] = 6
        metadata[270] = "Private description"
        options["exif"] = metadata
    image.save(output, format=format, **options)
    return output.getvalue()


def service(client=None, **settings):
    module = backend_module()
    return module.S3Images(module.S3Settings(bucket="images.example", **settings), client=client or FakeS3())


def test_defaults_and_environment_aliases(monkeypatch):
    module = backend_module()
    for name in list(__import__("os").environ):
        if name.startswith(("PYTHONCONTENT_S3_", "AWS_")):
            monkeypatch.delenv(name)
    defaults = module.S3Settings.from_environment()
    assert defaults.bucket is None
    assert defaults.region == "us-east-1"
    assert defaults.max_upload_bytes == 8 * 1024**2
    assert defaults.max_pixels == 20_000_000
    monkeypatch.setenv("AWS_BUCKET", "legacy.bucket")
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    monkeypatch.setenv("AWS_KEY", "sensitive-key")
    monkeypatch.setenv("AWS_SECRET", "sensitive-secret")
    legacy = module.S3Settings.from_environment()
    assert (legacy.bucket, legacy.region) == ("legacy.bucket", "eu-west-1")
    assert legacy.access_key_id == "sensitive-key"
    assert legacy.secret_access_key == "sensitive-secret"
    assert "sensitive" not in repr(legacy)
    monkeypatch.setenv("PYTHONCONTENT_S3_BUCKET", "new.bucket")
    monkeypatch.setenv("PYTHONCONTENT_S3_REGION", "ap-south-1")
    monkeypatch.setenv("PYTHONCONTENT_S3_MAX_UPLOAD_BYTES", "1000")
    monkeypatch.setenv("PYTHONCONTENT_S3_MAX_PIXELS", "2000")
    explicit = module.S3Settings.from_environment()
    assert (explicit.bucket, explicit.region) == ("new.bucket", "ap-south-1")
    assert (explicit.max_upload_bytes, explicit.max_pixels) == (1000, 2000)


@pytest.mark.parametrize("settings", [
    {"bucket": "bad/bucket"}, {"bucket": "UPPERCASE"}, {"bucket": "127.0.0.1"},
    {"bucket": "ab"}, {"bucket": "bucket..name"},
    {"max_upload_bytes": 0}, {"max_pixels": -1},
    {"public_base_url": "ftp://cdn.example"},
    {"public_base_url": "https://user:pass@cdn.example"},
    {"public_base_url": "https://cdn.example?token=secret"},
    {"public_base_url": "https://cdn.example#fragment"},
    {"public_base_url": "https://cdn.example\n"},
])
def test_invalid_configuration(settings):
    with pytest.raises(ValueError):
        backend_module().S3Settings(**settings)


@pytest.mark.parametrize("format,mime,extension", [("JPEG", "image/jpeg", "jpg"), ("PNG", "image/png", "png"), ("WEBP", "image/webp", "webp")])
def test_upload_encodes_original_and_variants_in_tenant_namespace(format, mime, extension):
    client = FakeS3()
    entry = service(client).upload("people", "a-person", encoded_image(format), mime, "Portrait", "At work")
    image_id = entry["id"]
    UUID(image_id)
    prefix = f"tenants/people/images/a-person/{image_id}/"
    assert entry == {"id": image_id, "image": {"kind": "s3", "key": prefix + "original." + extension,
                    "alt": "Portrait", "variants": {"card": prefix + "card.webp", "detail": prefix + "detail.webp"}},
                    "width": 1600, "height": 800, "caption": "At work"}
    assert len(client.puts) == 3
    for obj, expected_format, expected_size in zip(client.puts, [format, "WEBP", "WEBP"], [(1600, 800), (600, 300), (1200, 600)]):
        assert obj["Bucket"] == "images.example"
        assert obj["Key"].startswith(prefix)
        assert obj["ContentType"] == (mime if expected_format == format and obj is client.puts[0] else "image/webp")
        assert obj["CacheControl"] == "public, max-age=31536000, immutable"
        assert "ACL" not in obj
        with Image.open(BytesIO(obj["Body"])) as decoded:
            assert (decoded.format, decoded.size) == (expected_format, expected_size)
            assert not decoded.getexif()


def test_exif_orientation_is_applied_and_metadata_removed_without_upscaling():
    client = FakeS3()
    entry = service(client).upload("default", "a-person", encoded_image(size=(100, 200), exif=True), "image/jpeg", "Portrait")
    assert (entry["width"], entry["height"]) == (200, 100)
    assert "caption" not in entry
    for obj in client.puts:
        with Image.open(BytesIO(obj["Body"])) as decoded:
            assert decoded.size == (200, 100)
            assert not decoded.getexif()
            assert "exif" not in decoded.info


@pytest.mark.parametrize("kwargs,error_name", [
    ({"content_type": "image/svg+xml"}, "UnsupportedImage"),
    ({"content_type": "image/png"}, "InvalidImage"),
    ({"body": b"not an image"}, "InvalidImage"),
    ({"tenant_id": "../other"}, "InvalidImage"),
    ({"slug": "../other"}, "InvalidImage"),
    ({"alt": ""}, "InvalidImage"),
    ({"caption": ""}, "InvalidImage"),
])
def test_invalid_uploads_do_not_write_to_s3(kwargs, error_name):
    module = backend_module()
    client = FakeS3()
    arguments = dict(tenant_id="default", slug="a-person", body=encoded_image(), content_type="image/jpeg", alt="Portrait")
    arguments.update(kwargs)
    with pytest.raises(getattr(module, error_name)):
        service(client).upload(**arguments)
    assert not client.puts


def test_byte_and_pixel_limits_reject_before_write():
    module = backend_module()
    client = FakeS3()
    with pytest.raises(module.ImageTooLarge):
        service(client, max_upload_bytes=10).upload("default", "person", encoded_image(), "image/jpeg", "Portrait")
    with pytest.raises(module.InvalidImage):
        service(client, max_pixels=100).upload("default", "person", encoded_image(), "image/jpeg", "Portrait")
    assert not client.puts


def test_animated_images_are_rejected():
    module = backend_module()
    client = FakeS3()
    output = BytesIO()
    Image.new("RGB", (8, 8), "red").save(output, format="PNG", save_all=True, append_images=[Image.new("RGB", (8, 8), "blue")])
    with pytest.raises(module.InvalidImage):
        service(client).upload("default", "person", output.getvalue(), "image/png", "Portrait")
    assert not client.puts


def test_partial_upload_cleans_created_objects_and_hides_sdk_errors():
    module = backend_module()
    client = FakeS3(fail_at=2)
    with pytest.raises(module.S3Unavailable) as caught:
        service(client).upload("default", "person", encoded_image(), "image/jpeg", "Portrait")
    assert "secret" not in str(caught.value)
    assert client.puts[0]["Key"] in {call["Key"] for call in client.deletes}
    assert all(call["Bucket"] == "images.example" for call in client.deletes)


def test_discard_only_deletes_uuid_namespaced_keys():
    client = FakeS3()
    storage = service(client)
    entry = storage.upload("default", "person", encoded_image(), "image/jpeg", "Portrait")
    storage.discard(entry)
    assert {call["Key"] for call in client.deletes} == {call["Key"] for call in client.puts}
    client.deletes.clear()
    storage.discard({"id": "legacy", "image": {"kind": "s3", "key": "person.jpg"}})
    storage.discard({"id": entry["id"], "image": {"kind": "s3", "key": f"tenants/default/images/person/{entry['id']}/original.jpg", "variants": {"card": "old.jpg"}}})
    assert not client.deletes


def test_public_bucket_url_selects_variant_and_falls_back_to_original():
    client = FakeS3()
    storage = service(client)
    asset = {"kind": "s3", "key": "person.jpg", "alt": "Portrait", "variants": {"card": "person-card.webp"}}
    assert storage.url("default", asset, "card") == "https://s3.us-east-1.amazonaws.com/images.example/person-card.webp"
    assert storage.url("default", asset, "detail") == "https://s3.us-east-1.amazonaws.com/images.example/person.jpg"
    assert not client.signatures


def test_public_url_quotes_keys_and_does_not_contact_sdk():
    client = FakeS3()
    storage = service(client, public_base_url="https://cdn.example/media/")
    assert storage.url("default", {"kind": "s3", "key": "a portrait #1.jpg", "alt": "Portrait"}) == "https://cdn.example/media/a%20portrait%20%231.jpg"
    assert not client.signatures


@pytest.mark.parametrize("asset", [
    {"kind": "s3", "key": "tenants/other/images/person/one/original.jpg", "alt": "Portrait"},
    {"kind": "s3", "key": "person.jpg", "alt": "Portrait", "variants": {"card": "tenants/other/images/person/one/card.webp"}},
    {"kind": "s3", "key": "../person.jpg", "alt": "Portrait"},
])
def test_url_rejects_unsafe_or_cross_tenant_assets(asset):
    client = FakeS3()
    with pytest.raises(ValueError):
        service(client).url("default", asset)
    assert not client.signatures


def test_missing_configuration_never_constructs_aws_client(monkeypatch):
    module = backend_module()
    def forbidden(*args, **kwargs):
        raise AssertionError("AWS client should not be created")
    monkeypatch.setattr(module.boto3, "client", forbidden)
    storage = module.S3Images(module.S3Settings())
    with pytest.raises(module.S3NotConfigured):
        storage.url("default", {"kind": "s3", "key": "person.jpg", "alt": "Portrait"})


def test_credential_and_backend_errors_are_safe():
    module = backend_module()
    with pytest.raises(module.S3NotConfigured):
        service(FakeS3(fail_at=1, error=NoCredentialsError())).upload("default", "person", encoded_image(), "image/jpeg", "Portrait")
    with pytest.raises(module.S3Unavailable) as caught:
        service(FakeS3(fail_at=1)).upload("default", "person", encoded_image(), "image/jpeg", "Portrait")
    assert "secret" not in str(caught.value)


def test_client_is_created_lazily_once_across_threads(monkeypatch):
    module = backend_module()
    calls = []
    client = FakeS3()
    def construct(*args, **kwargs):
        calls.append((args, kwargs))
        return client
    monkeypatch.setattr(module.boto3, "client", construct)
    storage = module.S3Images(module.S3Settings(bucket="images.example", access_key_id="key", secret_access_key="secret", session_token="token"))
    assert not calls
    body = encoded_image(size=(32, 24))
    with ThreadPoolExecutor(max_workers=5) as executor:
        list(executor.map(lambda _: storage.upload("default", "person", body, "image/jpeg", "Portrait"), range(10)))
    assert len(calls) == 1
    args, options = calls[0]
    assert args == ("s3",)
    assert options.pop("config").signature_version == "s3v4"
    assert options == {"region_name": "us-east-1", "aws_access_key_id": "key", "aws_secret_access_key": "secret", "aws_session_token": "token"}


def test_pixel_limit_is_checked_before_loading_image_pixels(monkeypatch):
    module = backend_module()
    body = encoded_image(size=(200, 100))
    def forbidden(*args, **kwargs):
        raise AssertionError("Oversized image pixels should not be loaded")
    monkeypatch.setattr(Image.Image, "load", forbidden)
    with pytest.raises(module.InvalidImage, match="pixel limit"):
        service(max_pixels=100).upload("default", "person", body, "image/jpeg", "Portrait")


@pytest.mark.parametrize("format,mime", [("PNG", "image/png"), ("WEBP", "image/webp")])
def test_transparency_survives_reencoding(format, mime):
    client = FakeS3()
    output = BytesIO()
    Image.new("RGBA", (20, 10), (255, 0, 0, 0)).save(output, format=format)
    service(client).upload("default", "person", output.getvalue(), mime, "Portrait")
    for obj in client.puts:
        with Image.open(BytesIO(obj["Body"])) as decoded:
            assert decoded.convert("RGBA").getpixel((0, 0))[3] == 0


def test_truncated_image_is_rejected_without_upload():
    module = backend_module()
    client = FakeS3()
    with pytest.raises(module.InvalidImage):
        service(client).upload("default", "person", encoded_image()[:-80], "image/jpeg", "Portrait")
    assert not client.puts


def test_cleanup_failures_do_not_mask_upload_failure():
    module = backend_module()
    class CannotDelete(FakeS3):
        def delete_object(self, **kwargs):
            super().delete_object(**kwargs)
            raise RuntimeError("private cleanup diagnostic")
    client = CannotDelete(fail_at=2)
    with pytest.raises(module.S3Unavailable, match="storage is unavailable"):
        service(client).upload("default", "person", encoded_image(), "image/jpeg", "Portrait")
    assert len(client.deletes) == 2
    client.fail_at = None
    entry = service(client).upload("default", "person", encoded_image(), "image/jpeg", "Portrait")
    service(client).discard(entry)  # Rollback is always best effort.


def test_sdk_creation_errors_use_safe_configuration_exception(monkeypatch):
    module = backend_module()
    def unavailable(*args, **kwargs):
        raise NoCredentialsError()
    monkeypatch.setattr(module.boto3, "client", unavailable)
    storage = module.S3Images(module.S3Settings(bucket="images.example"))
    with pytest.raises(module.S3NotConfigured):
        storage.upload("default", "person", encoded_image(), "image/jpeg", "Portrait")


def test_environment_configuration_does_not_read_files(monkeypatch):
    module = backend_module()
    def forbidden(*args, **kwargs):
        raise AssertionError("S3 settings must not load legacy environment files")
    monkeypatch.setattr("builtins.open", forbidden)
    monkeypatch.setenv("PYTHONCONTENT_S3_BUCKET", "images.example")
    assert module.S3Settings.from_environment().bucket == "images.example"


@pytest.mark.parametrize('region', ['us-east-1', 'eu-west-1'])
def test_public_delivery_needs_no_credentials_or_sdk(region, monkeypatch):
    module = backend_module()
    def forbidden(*args, **kwargs):
        raise AssertionError('Image URLs must not create an AWS client')
    monkeypatch.setattr(module.boto3,'client',forbidden)
    storage = module.S3Images(module.S3Settings(bucket='test-bucket',region=region))
    url = storage.url('default', {'kind':'s3','key':'a portrait #1.jpg','alt':'Portrait'})
    assert url == f'https://s3.{region}.amazonaws.com/test-bucket/a%20portrait%20%231.jpg'
    assert '?' not in url


def test_cdn_delivery_needs_no_bucket_or_credentials(monkeypatch):
    module = backend_module()
    def forbidden(*args, **kwargs):
        raise AssertionError('CDN delivery must not create an AWS client')
    monkeypatch.setattr(module.boto3,'client',forbidden)
    storage = module.S3Images(module.S3Settings(public_base_url='https://cdn.example/images'))
    assert storage.url('default',{'kind':'s3','key':'portrait.jpg','alt':'Portrait'}) == 'https://cdn.example/images/portrait.jpg'


def test_retired_url_signing_environment_is_ignored(monkeypatch):
    monkeypatch.setenv('PYTHONCONTENT_S3_SIGNED_URL_TTL_SECONDS','invalid')
    settings = backend_module().S3Settings.from_environment()
    assert not hasattr(settings,'signed_url_ttl_seconds')
