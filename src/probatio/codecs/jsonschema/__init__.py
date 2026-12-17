"""JSON Schema codec: ``to_json_schema`` and ``from_json_schema``.

``to_json_schema`` renders a schema as a JSON Schema dictionary. Anything it does
not recognize becomes an open schema (``{}``) rather than an error.
``from_json_schema`` is the inverse: it builds a ``Schema`` from a JSON Schema
dictionary, for the constructs that map cleanly. ``from_openapi`` is the same
decoder with the OpenAPI 3.0 extras (the ``nullable`` keyword).

The decoder resolves ``$ref`` against ``$defs``/``definitions`` (JSON pointers),
memoizing each target so a reference that cycles back into a node still being
built ties the knot on that node, turning a recursive schema into a recursive
validator instead of looping. ``to_json_schema`` writes such a decoded reference
back as a ``$ref`` to a definition under ``$defs``, keeping the definition's name
where it had one.

The encoder lives in ``_encode`` and the decoder in ``_decode``. The validator
classes the decoder builds, which the encoders render back, live in ``_nodes``,
where both sides can import them.
"""

from __future__ import annotations

# The old single module bound UNSUPPORTED through its own import, so code
# that imports the sentinel next to to_json_schema keeps working.
from probatio.codecs._describe import UNSUPPORTED
from probatio.codecs.jsonschema._decode import from_json_schema, from_openapi
from probatio.codecs.jsonschema._encode import to_json_schema

__all__ = ["UNSUPPORTED", "from_json_schema", "from_openapi", "to_json_schema"]
