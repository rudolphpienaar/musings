"""Tests for the routes that serve the web client, and for its logic under Node."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.webpage import ASSETS, WEB_DIR

HERE = Path(__file__).resolve().parent


def test_the_page_is_served_without_a_token_and_confined_to_this_server(
    test_client: TestClient,
) -> None:
    """Anyone may load the page; what it may load and talk to is this server only."""
    answer = test_client.get("/spark")
    assert answer.status_code == 200
    assert answer.headers["content-type"] == "text/html; charset=utf-8"
    policy = answer.headers["content-security-policy"]
    assert "default-src 'none'" in policy and "script-src 'self'" in policy
    assert "connect-src 'self'" in policy and "frame-ancestors 'none'" in policy
    assert "unsafe" not in policy
    assert answer.headers["x-content-type-options"] == "nosniff"
    assert 'src="spark/spark.js"' in answer.text and 'href="spark/spark.css"' in answer.text


def test_the_page_carries_no_script_or_style_in_its_markup(test_client: TestClient) -> None:
    """The policy forbids inline script and style, so the page must not need any."""
    page = test_client.get("/spark").text
    assert "<style" not in page and " style=" not in page and " onclick=" not in page
    assert page.count("<script") == 1 and '<script type="module" src=' in page


def test_every_file_the_page_is_made_of_is_served_as_its_type(test_client: TestClient) -> None:
    """Each listed file exists in the installation and is served with its content type."""
    for name, mediaType in ASSETS.items():
        answer = test_client.get(f"/spark/{name}")
        assert answer.status_code == 200, name
        assert answer.headers["content-type"] == mediaType, name
        assert answer.content == (WEB_DIR / name).read_bytes(), name
    for used in ("spark/spark.css", "spark/spark.js"):
        assert used.removeprefix("spark/") in ASSETS
    sheet = (WEB_DIR / "spark.css").read_text()
    for name in ASSETS:
        if name.endswith(".woff2"):
            assert f"./{name}" in sheet, name


def test_nothing_but_the_listed_files_is_served(test_client: TestClient) -> None:
    """A name that is not on the list is not looked for on disk at all."""
    for name in (
        "webpage.py",
        "spark.html",
        "../pyproject.toml",
        "%2e%2e/pyproject.toml",
        "fonts/",
        "",
    ):
        assert test_client.get(f"/spark/{name}").status_code == 404, name


def test_the_fonts_are_shipped_with_their_licences() -> None:
    """Every family is under the SIL Open Font License, which must travel with it."""
    for family in ("chakra-petch", "jetbrains-mono", "roboto"):
        text = (WEB_DIR / "fonts" / f"LICENSE-OFL-{family}.txt").read_text()
        assert "SIL OPEN FONT LICENSE" in text.upper()


def test_the_libraries_are_shipped_with_their_licences() -> None:
    """Each library the page lays documents out with travels with its licence and a note of its origin."""
    for library, words in (
        ("marked", "MIT"),
        ("dompurify", "APACHE LICENSE"),
        ("asciidoctor", "MIT LICENSE"),
    ):
        text = (WEB_DIR / "vendor" / f"LICENSE-{library}.txt").read_text()
        assert words in text.upper(), library
    origins = (WEB_DIR / "vendor" / "README.md").read_text()
    for name in ("marked.esm.js", "purify.es.js", "asciidoctor.js"):
        assert name in origins and f"vendor/{name}" in ASSETS, name


def test_the_page_needs_nothing_from_outside(test_client: TestClient) -> None:
    """No file of the page names another host, so it works on a closed network."""
    for name in ("spark.html", "spark.css", "spark.js", "spark-core.js"):
        text = (WEB_DIR / name).read_text()
        withoutComments = "\n".join(
            line for line in text.splitlines() if "github.com/FNNDSC" not in line
        )
        assert "http://" not in withoutComments and "https://" not in withoutComments, name
        assert "//fonts." not in text and "cdn" not in text.lower(), name


def test_the_pages_logic_passes_its_own_tests_under_node() -> None:
    """What a line is, who is here and what a clock reads are tested without a browser."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    ran = subprocess.run(
        [node, "--test", str(HERE / "core.test.mjs")],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert ran.returncode == 0, ran.stdout[-3000:] + ran.stderr[-2000:]


def test_a_users_page_is_the_same_page_with_its_files_found_from_one_step_deeper(
    test_client: TestClient,
) -> None:
    """/spark/NAME serves the page for a user; a name with a dot in it is a file or nothing."""
    plain = test_client.get("/spark")
    user = test_client.get("/spark/reza")
    assert user.status_code == 200 and user.headers["content-type"] == plain.headers["content-type"]
    assert user.headers["content-security-policy"] == plain.headers["content-security-policy"]
    assert 'href="spark.css"' in user.text and 'src="spark.js"' in user.text
    assert 'href="spark/spark.css"' in plain.text and "spark/spark." not in user.text
    assert user.text.replace('"spark.', '"spark/spark.') == plain.text
    for name in ("reza.js", "Reza", "a/b", "-x", "x" * 64):
        assert test_client.get(f"/spark/{name}").status_code == 404, name
