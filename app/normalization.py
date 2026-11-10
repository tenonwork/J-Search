"""Shared text normalisation for fetched and stored job postings.

Both the fetchers and the database read path use these helpers so a posting
scores and displays the same way whether it was just downloaded or has been
sitting in SQLite. Normalising is idempotent for clean text: applying it a
second time leaves an already-decoded string unchanged.
"""

import html
import re


REMOTEOK_BLOCK_MARKER = "Please mention the word **"
_REMOTEOK_BLOCK = re.compile(re.escape(REMOTEOK_BLOCK_MARKER), re.IGNORECASE)


def unescape_html(value):
    """Decode HTML entities once, leaving non-string and clean values alone."""
    if value is None:
        return value
    return html.unescape(str(value))


def strip_remoteok_block(text):
    """Drop Remote OK's hidden spam-check footer from a description.

    The footer starts at the marker and runs to the end of the description.
    Remote OK tags are appended to the end of the description at fetch time,
    so truncating here also removes that tag list.
    """
    text = "" if text is None else str(text)
    match = _REMOTEOK_BLOCK.search(text)
    if match is None:
        return text
    return text[:match.start()].rstrip()


def normalize_job(job):
    """Return a copy of ``job`` with display and scoring text normalised."""
    if not isinstance(job, dict):
        return job
    clean = dict(job)
    for field in ("title", "company", "location"):
        if field in clean:
            clean[field] = unescape_html(clean[field])
    if "desc" in clean:
        clean["desc"] = strip_remoteok_block(unescape_html(clean["desc"]))
    return clean
