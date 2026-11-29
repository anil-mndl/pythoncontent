from html.parser import HTMLParser

from fastapi.testclient import TestClient

from pythoncontent.main import app


class FormElements(HTMLParser):
    def __init__(self):
        super().__init__()
        self.elements = []

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))


def test_about_has_reading_content_metadata_and_support_navigation():
    with TestClient(app) as client:
        response = client.get('/about')
    assert response.status_code == 200
    assert '<title>About the collection · pythoncontent</title>' in response.text
    assert 'aria-label="Breadcrumb"' in response.text
    assert 'Lives worth knowing' in response.text
    assert 'aria-label="Related pages"' in response.text
    assert '/contact' in response.text
    assert '/static/privacy-policy' in response.text
    assert '/static/terms-of-use' in response.text


def test_policy_pages_explain_preview_status_and_assets_remain_available():
    with TestClient(app) as client:
        for slug, title in (('terms-of-use', 'Terms of use'), ('privacy-policy', 'Privacy policy')):
            response = client.get('/static/' + slug)
            assert response.status_code == 200
            assert '<title>' + title + ' · pythoncontent</title>' in response.text
            assert 'Preview policy' in response.text
            assert 'publisher-provided' in response.text
        missing = client.get('/static/unknown-policy')
        assert missing.status_code == 404
        assert client.get('/static/site.css').status_code == 200


def test_contact_has_validated_accessible_local_only_preview():
    with TestClient(app) as client:
        response = client.get('/contact')
        assert response.status_code == 200
        assert '<title>Contact · pythoncontent</title>' in response.text
        assert 'does not send' in response.text
        assert 'Preview message' in response.text
        assert '<noscript>' in response.text
        assert 'JavaScript' in response.text
        assert 'method="dialog"' in response.text
        assert 'aria-labelledby="preview-heading"' in response.text
        assert '/static/contact.js' in response.text
        assert client.post('/contact', data={'email': 'reader@example.com'}).status_code == 405
    parser = FormElements()
    parser.feed(response.text)
    fields = {attrs['name']: attrs for tag, attrs in parser.elements if tag in ('input', 'textarea') and 'name' in attrs}
    assert set(fields) == {'name', 'email', 'subject', 'message'}
    assert fields['email']['type'] == 'email' and 'required' in fields['email']
    assert fields['subject']['maxlength'] == '200' and 'required' in fields['subject']
    assert fields['message']['maxlength'] == '5000' and 'required' in fields['message']
    labels = {attrs['for'] for tag, attrs in parser.elements if tag == 'label' and 'for' in attrs}
    assert all(field['id'] in labels for field in fields.values())
    preview_button = next(attrs for tag, attrs in parser.elements if tag == 'button' and attrs.get('id') == 'preview-message')
    assert preview_button['type'] == 'button'


def test_contact_subject_prefill_is_escaped_and_limited():
    subject = 'Correction: <script>alert("Ada")</script>'
    with TestClient(app) as client:
        response = client.get('/contact', params={'subject': subject})
        assert response.status_code == 200
        assert '<script>alert(' not in response.text
        parser = FormElements()
        parser.feed(response.text)
        field = next(attrs for tag, attrs in parser.elements if tag == 'input' and attrs.get('name') == 'subject')
        assert field['value'] == subject
        assert client.get('/contact', params={'subject': 'x' * 201}).status_code == 422


def test_legacy_contact_subject_is_supported_without_overriding_current_subject():
    with TestClient(app) as client:
        for query, expected in [({'Subject': 'Adam Sandler'}, 'Adam Sandler'),
                                ({'Subject': 'Old', 'subject': 'Current'}, 'Current')]:
            response = client.get('/contact', params=query)
            parser = FormElements()
            parser.feed(response.text)
            field = next(attrs for tag, attrs in parser.elements if tag == 'input' and attrs.get('name') == 'subject')
            assert field['value'] == expected
        assert client.get('/contact', params={'Subject': 'x' * 201}).status_code == 422
