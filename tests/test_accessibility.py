"""Automated accessibility checks on every page (a subset of WCAG that static HTML can prove).

axe-core can't be injected under our CSP (no third-party scripts), so these checks parse the
rendered HTML: language, one <h1>, no skipped heading levels, image alt text, labelled form
controls, buttons with text, unique ids. Colour contrast is checked separately (DECISIONS D-015).
"""

from html.parser import HTMLParser

import pytest
import respx
from fastapi.testclient import TestClient

from tests.conftest import API, Signer, sample_account, sample_connection, sign_in


class PageAudit(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.lang: str | None = None
        self.headings: list[int] = []
        self.problems: list[str] = []
        self.ids: list[str] = []
        self.label_depth = 0
        self.label_for: set[str] = set()
        self.controls: list[tuple[str | None, bool, bool]] = []  # (id, inside label, has aria-label)
        self.button_open = False
        self.button_text = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if "id" in a and a["id"]:
            self.ids.append(a["id"])
        if tag == "html":
            self.lang = a.get("lang")
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self.headings.append(int(tag[1]))
        if tag == "img" and "alt" not in a:
            self.problems.append(f"<img src={a.get('src')!r}> has no alt attribute")
        if tag == "label":
            self.label_depth += 1
            if a.get("for"):
                self.label_for.add(a["for"] or "")
        if tag in {"input", "select", "textarea"} and a.get("type") != "hidden":
            self.controls.append((a.get("id"), self.label_depth > 0, bool(a.get("aria-label"))))
        if tag == "button":
            self.button_open, self.button_text = True, a.get("aria-label") or ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "label":
            self.label_depth -= 1
        if tag == "button":
            if not self.button_text.strip():
                self.problems.append("a <button> has no text")
            self.button_open = False

    def handle_data(self, data: str) -> None:
        if self.button_open:
            self.button_text += data

    def report(self) -> list[str]:
        problems = list(self.problems)
        if not self.lang:
            problems.append("<html> has no lang attribute")
        if self.headings.count(1) != 1:
            problems.append(f"expected exactly one <h1>, found {self.headings.count(1)}")
        for prev, cur in zip(self.headings, self.headings[1:], strict=False):
            if cur > prev + 1:
                problems.append(f"heading level skipped: h{prev} -> h{cur}")
        for cid, in_label, aria in self.controls:
            if not (in_label or aria or (cid and cid in self.label_for)):
                problems.append(f"form control {cid!r} has no label")
        dupes = {i for i in self.ids if self.ids.count(i) > 1}
        if dupes:
            problems.append(f"duplicate ids: {sorted(dupes)}")
        return problems


def audit(html: str) -> list[str]:
    parser = PageAudit()
    parser.feed(html)
    return parser.report()


@pytest.mark.parametrize("path", ["/", "/demo", "/privacy", "/nope"])
def test_public_pages_are_accessible(client: TestClient, path: str) -> None:
    assert audit(client.get(path).text) == []


@pytest.mark.parametrize("path", ["/dashboard", "/settings"])
def test_signed_in_pages_are_accessible(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer, path: str
) -> None:
    snaptrade.get(f"{API}/authorizations").respond(json=[sample_connection(disabled=True), sample_connection(id="c2")])
    snaptrade.get(f"{API}/accounts/all").respond(json={"results": [sample_account(None)]})
    sign_in(client, snaptrade, signer)
    assert audit(client.get(path).text) == []


def test_auditor_catches_problems() -> None:
    bad = '<html><body><h1>a</h1><h3>b</h3><img src="x"><input id="q"><button></button></body></html>'
    problems = audit(bad)
    assert any("lang" in p for p in problems)
    assert any("skipped" in p for p in problems)
    assert any("alt" in p for p in problems)
    assert any("no label" in p for p in problems)
    assert any("button" in p for p in problems)
