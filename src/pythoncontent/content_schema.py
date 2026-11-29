"""Shared validated API and theme payloads for relational content."""

from datetime import date
from decimal import Decimal
import re
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, HttpUrl, TypeAdapter, field_validator, model_validator

from pythoncontent.media_keys import validate_s3_key

Text = Annotated[str, Field(min_length=1)]
Slug = Annotated[str, Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=200)]


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MonogramCover(Payload):
    kind: Literal["monogram"]
    initials: Annotated[str, Field(min_length=1, max_length=4)]
    tone: Literal["sage", "rose", "sand", "blue", "lilac", "peach"]


class ImageCover(Payload):
    kind: Literal["image"]
    src: Text
    alt: Text

    @field_validator("src")
    @classmethod
    def safe_image_url(cls, value: str) -> str:
        if value.startswith("/static/") and ".." not in value and "\\" not in value:
            return value
        return str(HttpUrl(value))


S3Key = Annotated[str, AfterValidator(validate_s3_key)]


class ImageVariants(Payload):
    card: S3Key | None = None
    detail: S3Key | None = None


class S3Image(Payload):
    kind: Literal["s3"]
    key: S3Key
    alt: Text
    variants: ImageVariants | None = None


class GalleryImage(Payload):
    id: Slug
    image: Annotated[ImageCover | S3Image, Field(discriminator="kind")]
    caption: Text | None = None
    width: Annotated[int, Field(strict=True, ge=1)] | None = None
    height: Annotated[int, Field(strict=True, ge=1)] | None = None


Cover = Annotated[MonogramCover | ImageCover | S3Image, Field(discriminator="kind")]


class BiographyCard(Payload):
    slug: Slug
    name: Text
    category: Text
    subtitle: Text
    summary: Text
    cover: Cover


class Fact(Payload):
    label: Text
    key: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]*$")] | None = None
    value: Text | None = None
    values: Annotated[list[Text], Field(min_length=1)] | None = None

    @model_validator(mode="after")
    def one_value_shape(self):
        if (self.value is None) == (self.values is None):
            raise ValueError("A fact must have either value or values")
        return self


def validate_inline_url(value: str) -> str:
    """Allow absolute HTTP URLs and canonical internal content detail paths."""
    if not isinstance(value, str) or '\\' in value or re.search(r'[\x00-\x1f\x7f]', value):
        raise ValueError("Inline links must not contain controls or backslashes")
    if re.fullmatch(r'/(biography|article|product)/[a-z0-9]+(?:-[a-z0-9]+)*', value):
        return value
    url = HttpUrl(value)
    if url.username or url.password:
        raise ValueError("Inline links must not contain credentials")
    return str(url)


class InlineLink(Payload):
    paragraph: Annotated[int, Field(strict=True, ge=0)]
    start: Annotated[int, Field(strict=True, ge=0)]
    end: Annotated[int, Field(strict=True, ge=1)]
    url: Annotated[str, AfterValidator(validate_inline_url)]


class Section(Payload):
    id: Slug
    title: Text
    paragraphs: Annotated[list[Text], Field(min_length=1)]
    links: list[InlineLink] | None = None

    @model_validator(mode="after")
    def valid_inline_links(self):
        previous = (-1, 0)
        for link in self.links or []:
            if link.paragraph >= len(self.paragraphs) or not link.start < link.end <= len(self.paragraphs[link.paragraph]):
                raise ValueError("Inline link offsets must fit their paragraph")
            if link.paragraph < previous[0] or (link.paragraph == previous[0] and link.start < previous[1]):
                raise ValueError("Inline links must be sorted and must not overlap")
            previous = (link.paragraph, link.end)
        return self


class Source(Payload):
    name: Text
    url: HttpUrl


class Updated(Payload):
    date: date
    label: Text


class SEO(Payload):
    title: Text
    description: Text


class Tag(Payload):
    slug: Slug
    label: Text


class Video(Payload):
    title: Text
    description: Text
    youtube_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{11}$")]


class TimelineEntry(Payload):
    year: Annotated[int, Field(strict=True, ge=1, le=9999)]
    title: Text
    description: Text


class BiographyDocument(BiographyCard):
    schema_version: Literal[1]
    kind: Literal["biography"]
    role: Text
    intro: Text
    facts: list[Fact]
    sections: Annotated[list[Section], Field(min_length=1)]
    sources: list[Source]
    updated: Updated | None = None
    seo: SEO
    reading_minutes: Annotated[int, Field(strict=True, ge=1)]
    related: list[BiographyCard]
    tags: list[Tag] = Field(default_factory=list)
    videos: list[Video] = Field(default_factory=list)
    timeline: list[TimelineEntry] = Field(default_factory=list)
    images: list[GalleryImage] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_sections_and_related_cards(self):
        section_ids = [section.id for section in self.sections]
        anchors = section_ids + [f"heading-{id}" for id in section_ids]
        reserved = {"main", "related", "facts-heading", "sources-heading", "related-heading", "topics-heading", "profile-navigation"}
        if len(set(anchors)) != len(anchors) or set(anchors) & reserved:
            raise ValueError("Section and heading IDs must be unique and avoid template anchors")
        related_slugs = [card.slug for card in self.related]
        if self.slug in related_slugs or len(set(related_slugs)) != len(related_slugs):
            raise ValueError("Related cards must be unique and exclude this biography")
        tag_slugs = [tag.slug for tag in self.tags]
        if len(set(tag_slugs)) != len(tag_slugs):
            raise ValueError("Topic slugs must be unique within a biography")
        image_ids = [image.id for image in self.images]
        if len(set(image_ids)) != len(image_ids):
            raise ValueError("Gallery image IDs must be unique within a biography")
        return self


ContentKind = Literal["biography", "article", "product"]


class ContentCard(Payload):
    kind: ContentKind
    slug: Slug
    title: Text
    category: Text
    summary: Text
    cover: Cover


class SharedContentDocument(Payload):
    kind: ContentKind
    schema_version: Literal[1]
    slug: Slug
    title: Text
    category: Text
    summary: Text
    cover: Cover
    intro: Text
    sections: Annotated[list[Section], Field(min_length=1)]
    sources: list[Source]
    seo: SEO
    updated: Updated | None = None
    tags: list[Tag] = Field(default_factory=list)
    images: list[GalleryImage] = Field(default_factory=list)
    related: list[ContentCard] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_render_identifiers(self):
        ids = [section.id for section in self.sections]
        anchors = ids + [f"heading-{id}" for id in ids]
        reserved = {"main", "related", "facts-heading", "sources-heading", "related-heading",
                    "topics-heading", "profile-navigation", "specifications", "features", "images"}
        if len(set(anchors)) != len(anchors) or set(anchors) & reserved:
            raise ValueError("Section and heading IDs must be unique and avoid template anchors")
        related = [(card.kind, card.slug) for card in self.related]
        if (self.kind, self.slug) in related or len(set(related)) != len(related):
            raise ValueError("Related cards must be unique and exclude this content")
        for values in ([tag.slug for tag in self.tags], [image.id for image in self.images]):
            if len(set(values)) != len(values):
                raise ValueError("Topic and gallery identifiers must be unique within content")
        return self


class AffiliateLink(Payload):
    url: HttpUrl
    cta_label: Text
    asin: Text | None = None


class ArticleDocument(SharedContentDocument):
    kind: Literal["article"]
    author: Text | None = None
    published: date | None = None
    reading_minutes: Annotated[int, Field(strict=True, ge=1)]
    video: Video | None = None
    affiliate: AffiliateLink | None = None


class ProductPrice(Payload):
    amount: Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=4)]
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]


class ProductDocument(SharedContentDocument):
    kind: Literal["product"]
    brand: Text | None = None
    model: Text | None = None
    specifications: list[Fact] = Field(default_factory=list)
    features: list[Text] = Field(default_factory=list)
    price: ProductPrice | None = None
    availability: Literal["in_stock", "out_of_stock", "preorder"] | None = None
    purchase_url: HttpUrl | None = None


ContentDocument = Annotated[BiographyDocument | ArticleDocument | ProductDocument, Field(discriminator="kind")]
CONTENT_MODELS = {"biography": BiographyDocument, "article": ArticleDocument, "product": ProductDocument}
content_document_adapter = TypeAdapter(ContentDocument)


def validated_document(data: dict) -> dict:
    """Return a fresh, validated JSON payload for its declared content kind."""
    return content_document_adapter.validate_python(data).model_dump(mode="json", exclude_none=True)
