"""Render validated paragraph links while retaining plaintext as the source."""
from markupsafe import Markup, escape

from pythoncontent.content_schema import Section


def linked_paragraph(section: dict | Section, index: int) -> Markup:
    """Escape text and emit anchors only for validated, nonoverlapping spans."""
    section = Section.model_validate(section)
    paragraph = section.paragraphs[index]
    pieces = []
    cursor = 0
    for link in section.links or []:
        if link.paragraph != index:
            continue
        pieces.append(escape(paragraph[cursor:link.start]))
        pieces.append(Markup('<a href="{}" class="text-forest underline underline-offset-4">{}</a>').format(
            str(link.url), paragraph[link.start:link.end]))
        cursor = link.end
    pieces.append(escape(paragraph[cursor:]))
    return Markup('').join(pieces)
