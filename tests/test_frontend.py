"""Integration tests for frontend templates, static assets, and UI context."""

from html.parser import HTMLParser

from fastapi.testclient import TestClient

from docustruct.main import app

client = TestClient(app)


def test_home_page_serves_html():
    """The home page returns HTML5."""
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "<!DOCTYPE html>" in response.text


def test_home_page_contains_expected_model_and_reasoning_context():
    """The template includes the active model and UI context."""
    from docustruct.core.config import settings

    response = client.get("/")
    assert response.status_code == 200
    assert settings.OPENAI_MODEL in response.text
    assert "DocuStruct" in response.text
    assert 'id="dropzone"' in response.text
    assert 'id="resultsSection"' in response.text


class UploadParser(HTMLParser):
    void_tags = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}

    def __init__(self) -> None:
        super().__init__()
        self.elements: list[str] = []
        self.notice: list[str] = []
        self.in_notice = False
        self.hidden: list[bool] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        element = attributes.get("id")
        if element in {"uploadSection", "uploadPrivacy", "dropzone", "fileInput"}:
            self.elements.append(element)
        if element == "uploadPrivacy":
            assert tag == "p"
            self.in_notice = True
        if tag not in self.void_tags:
            style = "".join((attributes.get("style") or "").lower().split())
            self.hidden.append(
                tag in {"script", "style", "template", "head"}
                or "hidden" in attributes
                or "x-cloak" in attributes
                or attributes.get("aria-hidden") == "true"
                or not {"hidden", "invisible"}.isdisjoint((attributes.get("class") or "").split())
                or "display:none" in style
                or "visibility:hidden" in style
            )

    def handle_endtag(self, tag: str) -> None:
        if tag not in self.void_tags:
            self.hidden.pop()
        if tag == "p":
            self.in_notice = False

    def handle_data(self, data: str) -> None:
        if self.in_notice and not any(self.hidden):
            self.notice.append(data)


def test_upload_notice_precedes_file_selection():
    upload = UploadParser()
    upload.feed(client.get("/").text)
    assert upload.elements == ["uploadSection", "uploadPrivacy", "dropzone", "fileInput"]
    notice = " ".join("".join(upload.notice).split())
    assert "Use only synthetic PDFs" in notice
    assert "without personal or confidential data" in notice
    assert "processes PDFs in memory" in notice
    assert "sends page images to the configured model provider" in notice
    assert "provider's data policies apply" in notice
    assert "cache extracted results" in notice
    assert "visitors who upload identical files" in notice
    assert "tracing" in notice
    assert "Daily limits may store a hash of your IP address and the date" in notice


def test_static_css_asset_is_served():
    """FastAPI serves the stylesheet."""
    response = client.get("/static/css/styles.css")
    assert response.status_code == 200
    assert "text/css" in response.headers["content-type"]
    assert "font-feature-settings" in response.text


def test_static_js_asset_is_served_and_secure():
    """The client includes HTML escaping and omits block confidence."""
    response = client.get("/static/js/app.js")
    assert response.status_code == 200
    assert (
        "application/javascript" in response.headers["content-type"]
        or "text/javascript" in response.headers["content-type"]
    )
    assert "escapeHtml" in response.text
    assert "DATO_CENSURADO" in response.text
    assert "handleFileSelection" in response.text
    assert "confidence" not in response.text
