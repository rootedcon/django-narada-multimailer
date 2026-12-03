"""Variable substitution for mailings: {{name}} and nothing else.

There is no logic, no filters and no attribute access: a value is looked up by
its exact name. Values are HTML-escaped in the HTML body and used as they are in
the subject, the text body and the headers.
"""

import re
from html import escape

PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_.-]*)\s*\}\}")


def placeholders(*templates):
    """Names used by these template strings."""
    names = set()
    for template in templates:
        if template:
            names.update(PLACEHOLDER.findall(template))
    return names


def render(template, variables, html=False):
    """Replace every placeholder; a missing name raises KeyError."""
    if not template:
        return template

    def replace(match):
        value = variables[match.group(1)]
        value = "" if value is None else str(value)
        return escape(value, quote=True) if html else value

    return PLACEHOLDER.sub(replace, template)


def render_header(template, variables):
    """Render a header value; line breaks would let a value add headers."""
    value = render(template, variables)
    if "\r" in value or "\n" in value:
        raise ValueError("header values cannot contain line breaks")
    return value
