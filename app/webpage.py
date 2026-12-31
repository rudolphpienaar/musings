"""Serve the web client: spark in a browser.

The page is a client and nothing more. It signs in by device pairing, as
any message-only agent does, and then reads and posts through the same
``/rooms`` routes the terminal client uses. This module only hands out
the page's files: one HTML document, a style sheet, two scripts, the
fonts, and the three libraries the page lays documents out with, all
from ``app/web`` and all on a fixed list, so no path a browser sends is
ever joined to a directory.

Key components:
    - ASSETS: the files the page is made of, and the type each is served as.
    - page_serve: the route for ``GET /spark``.
    - asset_serve: the route for ``GET /spark/{name}``.
    - web_register: add both routes to an application.

Typical usage:
    app = FastAPI()
    web_register(app)

Dependencies:
    FastAPI. The files in ``app/web``, which are read from disk on each
    request so an edit to the page needs no restart.
"""

from __future__ import annotations

import re
from pathlib import Path

from fastapi import FastAPI, HTTPException, status
from fastapi.responses import Response

from app.models.pairing import USER_PATTERN

WEB_DIR: Path = Path(__file__).resolve().parent / "web"
PAGE_NAME: str = "spark.html"
PAGE_PATH: str = "/spark"
PAGE_TYPE: str = "text/html; charset=utf-8"
FONT_TYPE: str = "font/woff2"
TEXT_TYPE: str = "text/plain; charset=utf-8"
SCRIPT_TYPE: str = "text/javascript; charset=utf-8"
ASSETS: dict[str, str] = {
    "spark.css": "text/css; charset=utf-8",
    "spark.js": SCRIPT_TYPE,
    "spark-core.js": SCRIPT_TYPE,
    "vendor/marked.esm.js": SCRIPT_TYPE,
    "vendor/purify.es.js": SCRIPT_TYPE,
    "vendor/asciidoctor.js": SCRIPT_TYPE,
    "vendor/LICENSE-marked.txt": TEXT_TYPE,
    "vendor/LICENSE-dompurify.txt": TEXT_TYPE,
    "vendor/LICENSE-asciidoctor.txt": TEXT_TYPE,
    "fonts/chakra-petch-latin-400-normal.woff2": FONT_TYPE,
    "fonts/chakra-petch-latin-500-normal.woff2": FONT_TYPE,
    "fonts/chakra-petch-latin-600-normal.woff2": FONT_TYPE,
    "fonts/chakra-petch-latin-700-normal.woff2": FONT_TYPE,
    "fonts/jetbrains-mono-latin-400-normal.woff2": FONT_TYPE,
    "fonts/jetbrains-mono-latin-500-normal.woff2": FONT_TYPE,
    "fonts/roboto-latin-400-normal.woff2": FONT_TYPE,
    "fonts/roboto-latin-500-normal.woff2": FONT_TYPE,
    "fonts/roboto-latin-700-normal.woff2": FONT_TYPE,
    "fonts/LICENSE-OFL-chakra-petch.txt": TEXT_TYPE,
    "fonts/LICENSE-OFL-jetbrains-mono.txt": TEXT_TYPE,
    "fonts/LICENSE-OFL-roboto.txt": TEXT_TYPE,
}
# The page holds a grant in the browser, so it may load and talk to nothing
# but this server, may not be framed, and may not run script from markup.
CONTENT_POLICY: str = (
    "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; "
    "connect-src 'self'; img-src 'self' data: blob:; media-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
    "form-action 'none'"
)
PAGE_HEADERS: dict[str, str] = {
    "Content-Security-Policy": CONTENT_POLICY,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}


def _file_respond(name: str, mediaType: str) -> Response:
    """Answer with one of the page's files.

    Args:
        name: Path of the file under ``app/web``; always a name from this
            module, never one a browser sent.
        mediaType: The content type to serve it as.

    Returns:
        The file's bytes with the page's headers.

    Raises:
        HTTPException: 404 if the file is missing from the installation.
    """
    try:
        body: bytes = (WEB_DIR / name).read_bytes()
    except OSError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found.") from error
    return Response(content=body, media_type=mediaType, headers=PAGE_HEADERS)


async def page_serve() -> Response:
    """Serve the web client's page.

    Returns:
        The HTML document, with a content security policy that confines
        it to this server.

    Example:
        >>> import asyncio
        >>> asyncio.run(page_serve()).media_type
        'text/html; charset=utf-8'
    """
    return _file_respond(PAGE_NAME, PAGE_TYPE)


async def asset_serve(name: str) -> Response:
    """Serve one of the files the page loads, or the page itself for a user.

    ``/spark/reza`` is the web client for the user ``reza``: the same
    page, which reads the name from its own address. A user's name has
    no dot in it and every file of the page has one, so the two are
    never confused. The page is served whether or not there is such a
    user; it asks the server that itself.

    Args:
        name: What follows ``/spark/``: a file as the page names it, or
            a user's name.

    Returns:
        The file, served as the type ``ASSETS`` gives it; or the page,
        with the addresses of its files made to fit where it is served.

    Raises:
        HTTPException: 404 for a name that is neither.

    Example:
        >>> import asyncio
        >>> asyncio.run(asset_serve("spark.css")).media_type
        'text/css; charset=utf-8'
        >>> asyncio.run(asset_serve("reza")).media_type
        'text/html; charset=utf-8'
    """
    mediaType: str | None = ASSETS.get(name)
    if mediaType is not None:
        return _file_respond(name, mediaType)
    if re.fullmatch(USER_PATTERN, name) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found.")
    page: Response = _file_respond(PAGE_NAME, PAGE_TYPE)
    # The page names its files relative to /spark; one step deeper, the same files are beside it.
    body: bytes = bytes(page.body).replace(b'"spark/spark.', b'"spark.')
    return Response(content=body, media_type=PAGE_TYPE, headers=PAGE_HEADERS)


def web_register(app: FastAPI) -> None:
    """Add the web client's routes to an application.

    Args:
        app: The application to add ``GET /spark`` and
            ``GET /spark/{name}`` to.

    Example:
        >>> application = FastAPI()
        >>> web_register(application)
        >>> sorted(route.path for route in application.routes if "spark" in route.path)
        ['/spark', '/spark/{name:path}']
    """
    app.get(PAGE_PATH, include_in_schema=False)(page_serve)
    app.get(PAGE_PATH + "/{name:path}", include_in_schema=False)(asset_serve)
