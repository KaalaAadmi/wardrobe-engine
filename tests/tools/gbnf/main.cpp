// Converts a JSON schema (stdin) to a GBNF grammar with llama.cpp's own converter.
// Exit 0 + grammar on stdout, or exit 1 + the converter's error on stderr.
#include "json-schema-to-grammar.h"
#include <iostream>
#include <iterator>
int main() {
    std::string text((std::istreambuf_iterator<char>(std::cin)), std::istreambuf_iterator<char>());
    try {
        auto schema = common_json::parse(text);
        std::cout << json_schema_to_grammar(schema, /*force_gbnf=*/true);
        return 0;
    } catch (const std::exception & e) {
        std::cerr << e.what() << std::endl;
        return 1;
    }
}
