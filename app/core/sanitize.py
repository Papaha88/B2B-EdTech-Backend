"""HTML sanitisation (nh3/ammonia) and a strict validator for email-template HTML."""

from html.parser import HTMLParser
from urllib.parse import urlparse

import nh3

BLOCK_TAGS = {
    "p",
    "br",
    "strong",
    "em",
    "ul",
    "ol",
    "li",
    "h1",
    "h2",
    "h3",
    "h4",
    "blockquote",
    "code",
    "pre",
    "a",
}
BLOCK_ATTRIBUTES = {"a": {"href", "title"}}
URL_SCHEMES = {"http", "https", "mailto"}


def sanitize_html(value: str) -> str:
    return nh3.clean(
        value,
        tags=BLOCK_TAGS,
        attributes=BLOCK_ATTRIBUTES,
        url_schemes=URL_SCHEMES,
        link_rel="noopener noreferrer",
        strip_comments=True,
    ).strip()


EMAIL_TAGS = {"p", "br", "strong", "em", "ul", "ol", "li", "a"}
EMAIL_ATTRIBUTES = {"a": {"href", "title"}}


class _EmailHtmlValidator(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.problems: list[tuple[str, str]] = []

    def _check(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in EMAIL_TAGS:
            self.problems.append(("UNSAFE_HTML", f"Tag <{tag}> is not allowed"))
            return
        allowed = EMAIL_ATTRIBUTES.get(tag, set())
        for name, value in attrs:
            if name not in allowed:
                self.problems.append(("UNSAFE_HTML", f"Attribute {name} is not allowed on <{tag}>"))
            elif name == "href":
                href = (value or "").strip()
                if "{{" in href:
                    self.problems.append(("UNSAFE_URL", "Template variables are not allowed inside href"))
                elif urlparse(href).scheme not in {"http", "https"}:
                    self.problems.append(("UNSAFE_HTML", "Only http/https links are allowed"))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._check(tag, attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._check(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag not in EMAIL_TAGS:
            self.problems.append(("UNSAFE_HTML", f"Tag </{tag}> is not allowed"))

    def handle_comment(self, data: str) -> None:
        self.problems.append(("UNSAFE_HTML", "HTML comments are not allowed"))

    def handle_decl(self, decl: str) -> None:
        self.problems.append(("UNSAFE_HTML", "Declarations are not allowed"))

    def handle_pi(self, data: str) -> None:
        self.problems.append(("UNSAFE_HTML", "Processing instructions are not allowed"))


def validate_email_html(value: str) -> list[tuple[str, str]]:
    parser = _EmailHtmlValidator()
    parser.feed(value)
    parser.close()
    return parser.problems
