#!/usr/bin/env bash
# Builds llama.cpp's own JSON-schema-to-grammar converter (the code llama-server runs for
# response_format json_schema) into ./gbnf, for tests/test_schemas.py.
#   tests/tools/gbnf/build.sh            (needs git and g++; about a minute)
set -euo pipefail
LLAMA_COMMIT=${LLAMA_COMMIT:-a48159cd9903ccaaa585f393ec086a0a921d89b5}
here=$(cd "$(dirname "$0")" && pwd)
src="$here/.llama.cpp"
if [ ! -d "$src/.git" ]; then
  git init -q "$src"
  git -C "$src" remote add origin https://github.com/ggml-org/llama.cpp
fi
git -C "$src" sparse-checkout set --no-cone /common /include /ggml/include /vendor /LICENSE
git -C "$src" fetch -q --depth 1 --filter=blob:none origin "$LLAMA_COMMIT"
git -C "$src" checkout -q FETCH_HEAD
L="$src"
g++ -std=c++17 -O1 -I"$L/common" -I"$L/include" -I"$L/ggml/include" -I"$L/vendor" \
  "$here/main.cpp" "$here/helpers.cpp" \
  "$L/common/json-schema-to-grammar.cpp" "$L/common/json-schema.cpp" "$L/common/json.cpp" \
  "$L/common/trie.cpp" "$L/common/unicode.cpp" -o "$here/gbnf"
echo "built $here/gbnf (llama.cpp $LLAMA_COMMIT)"
