"""Public reading pages and a browser-only contact message preview."""

from pathlib import Path

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse
from pythoncontent.rendering import templates

router = APIRouter()

ABOUT = {
    "title": "About the collection",
    "heading": "Lives worth knowing",
    "eyebrow": "OUR COLLECTION",
    "description": "Get to know pythoncontent, a collection of biographies exploring the people and experiences behind familiar names.",
    "intro": "A name can be familiar while the life behind it is still a discovery. This collection invites you to look a little closer.",
    "sections": [
        {"title": "People, in perspective", "paragraphs": [
            "From music and film to business, journalism and sport, every life has its own rhythm. Explore the experiences, influences and turning points that make each story distinctive.",
            "Begin with someone you know, or let a category lead you somewhere unexpected. Quick facts offer a starting point; the longer story makes room for context.",
        ]},
        {"title": "Keep your curiosity moving", "paragraphs": [
            "Read a biography, follow the sources and explore a related life. The collection brings different journeys together so there is always another perspective to discover.",
            "If a detail prompts a question or needs a correction, the contact page lets you draft and preview your message while this frontend is being developed.",
        ]},
    ],
}

POLICIES = {
    "terms-of-use": {
        "title": "Terms of use", "heading": "Terms of use", "eyebrow": "COLLECTION INFORMATION",
        "description": "Preview the terms-of-use page for the pythoncontent biography collection. Final publisher-provided policy copy is pending.",
        "intro": "This page is reserved for the collection’s terms of use.",
        "preview": True,
        "sections": [{"title": "Final terms are pending", "paragraphs": [
            "The publisher-provided terms have not been added to this frontend preview. This placeholder does not set out permissions, obligations or legal conditions.",
            "The final page will need to explain the publisher’s terms for accessing the collection and using its content. Return here once that copy has been supplied.",
        ]}],
    },
    "privacy-policy": {
        "title": "Privacy policy", "heading": "Privacy policy", "eyebrow": "COLLECTION INFORMATION",
        "description": "Preview the privacy-policy page for the pythoncontent biography collection. Final publisher-provided policy copy is pending.",
        "intro": "This page is reserved for the collection’s privacy policy.",
        "preview": True,
        "sections": [{"title": "Final privacy information is pending", "paragraphs": [
            "The publisher-provided privacy policy has not been added to this frontend preview. This placeholder does not describe or promise the publisher’s data-handling practices.",
            "The final page will need to reflect the services and data practices of the published site. Return here once that copy has been supplied.",
        ]}],
    },
}

CONTACT = {
    "title": "Contact", "heading": "Let’s talk", "eyebrow": "A NOTE TO THE COLLECTION",
    "description": "Draft a question or biography correction in the pythoncontent contact preview. Messages stay in your browser and are not sent.",
    "intro": "A question, a correction, or a new perspective. Start with a note about the story you have in mind.",
}


def reading_page(request: Request, page: dict) -> HTMLResponse:
    return templates.TemplateResponse(request=request, name="public_page.html", context={"page": page})


@router.get("/about", response_class=HTMLResponse, include_in_schema=False, name="about")
def about(request: Request) -> HTMLResponse:
    return reading_page(request, ABOUT)


@router.get("/static/terms-of-use", response_class=HTMLResponse, include_in_schema=False, name="terms_page")
def terms_page(request: Request) -> HTMLResponse:
    if request.state.database.get_content('article', 'terms-of-use') is not None:
        from pythoncontent.content_pages import render_detail
        return render_detail(request, 'article', 'terms-of-use')
    return reading_page(request, POLICIES["terms-of-use"])


@router.get("/static/privacy-policy", response_class=HTMLResponse, include_in_schema=False, name="privacy_page")
def privacy_page(request: Request) -> HTMLResponse:
    if request.state.database.get_content('article', 'privacy-policy') is not None:
        from pythoncontent.content_pages import render_detail
        return render_detail(request, 'article', 'privacy-policy')
    return reading_page(request, POLICIES["privacy-policy"])


@router.get("/contact", response_class=HTMLResponse, include_in_schema=False, name="contact")
def contact(request: Request, subject: str = Query(default="", max_length=200),
            legacy_subject: str = Query(default="", alias="Subject", max_length=200)) -> HTMLResponse:
    if 'subject' not in request.query_params:
        subject = legacy_subject
    return templates.TemplateResponse(
        request=request, name="contact.html", context={"page": CONTACT, "subject": subject},
    )
