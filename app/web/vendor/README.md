# Vendored libraries

The web client lays Markdown and AsciiDoc files out as documents. These three files do that work. They are copied here unchanged from the published npm packages, apart from one line: the `sourceMappingURL` comment at the end of `marked.esm.js` and `purify.es.js` is removed, since the maps are not shipped and a browser would ask for them.

The page loads them from this server, from the fixed list in `app/webpage.py`, and only when a document is first opened. Nothing is fetched from another site.

| File | Package | Version | Taken from | Licence |
|---|---|---|---|---|
| `marked.esm.js` | `marked` | 18.4.4 | `lib/marked.esm.js` | MIT, `LICENSE-marked.txt` |
| `purify.es.js` | `dompurify` | 3.5.2 | `dist/purify.es.mjs` | Apache-2.0 or MPL-2.0, `LICENSE-dompurify.txt` |
| `asciidoctor.js` | `@asciidoctor/core` | 4.4.0 | `build/browser/index.js` | MIT, `LICENSE-asciidoctor.txt` |

The sources are https://github.com/markedjs/marked, https://github.com/cure53/DOMPurify and https://github.com/asciidoctor/asciidoctor.js. The npm package of `@asciidoctor/core` carries no licence file, so `LICENSE-asciidoctor.txt` is the `LICENSE` of its repository.

To update one, run `npm pack NAME@VERSION` in an empty directory, copy the file named above over the one here, remove the `sourceMappingURL` line, change the version in this table and in `docs/roadmap.adoc`, and run `pytest tests/test_web`. The browser test opens a Markdown and an AsciiDoc file that each carry script, and fails if any of it runs.
