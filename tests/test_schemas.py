"""Every stage schema must be something llama.cpp's grammar converter fully honours.

The converter (common/json-schema-to-grammar.cpp) silently ignores keywords it doesn't support,
so "it converted" isn't enough: the schemas are also checked for only-supported keywords.
The real converter runs if tests/tools/gbnf/build.sh has been run (or GBNF_BIN is set).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from app.llm import GRAMMAR_KEYWORDS, grammar_schema
from app.models import BuyResult, CatalogueResult, GapsResult, OutfitsResult, ReviewResult

STAGES = {"catalogue": CatalogueResult, "gaps": GapsResult, "outfits": OutfitsResult,
          "buy_or_skip": BuyResult, "buy_review": ReviewResult}
GBNF = os.environ.get("GBNF_BIN") or str(Path(__file__).parent / "tools" / "gbnf" / "gbnf")


def walk(node, path="$"):
    if isinstance(node, dict):
        yield path, node
        for k, v in node.items():
            if k == "properties":
                for name, sub in v.items():
                    yield from walk(sub, f"{path}.{name}")
            else:
                yield from walk(v, f"{path}/{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from walk(v, f"{path}[{i}]")


@pytest.mark.parametrize("stage", STAGES)
def test_schema_uses_only_supported_keywords(stage):
    schema = grammar_schema(STAGES[stage])
    text = json.dumps(schema)
    assert "$ref" not in text and "$defs" not in text and "patternProperties" not in text
    for path, node in walk(schema):
        if path.endswith("/enum") or path.endswith("/required"):
            continue
        extra = set(node) - GRAMMAR_KEYWORDS
        assert not extra, f"{stage} {path}: unsupported keywords {extra}"
        if node.get("type") == "object" and "properties" in node:
            assert node.get("additionalProperties") is False, f"{stage} {path} is not closed"
        if node.get("type") != "integer":
            assert "minimum" not in node and "maximum" not in node, f"{stage} {path}: bounds on a non-integer"


@pytest.mark.parametrize("stage", STAGES)
def test_schema_converts_with_llama_cpp(stage):
    if not (Path(GBNF).exists() or shutil.which(GBNF)):
        pytest.skip("llama.cpp converter not built: run tests/tools/gbnf/build.sh")
    schema = grammar_schema(STAGES[stage])
    out = subprocess.run([GBNF], input=json.dumps(schema), capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert "root ::=" in out.stdout
    # every top-level property becomes a rule in the grammar
    for name in schema["properties"]:
        assert f'\\"{name}\\"' in out.stdout, f"{stage}: {name} missing from grammar"


def test_enums_survive_into_the_schema():
    s = grammar_schema(CatalogueResult)
    item = s["properties"]["items"]["items"]
    assert "olive" in item["properties"]["colour_family"]["enum"]
    assert item["properties"]["formality"] == {"type": "integer", "minimum": 1, "maximum": 5,
                                               **({"description": item["properties"]["formality"]["description"]}
                                                  if "description" in item["properties"]["formality"] else {})}
    assert "minimum" not in item["properties"]["confidence"]  # float bounds left to Pydantic
