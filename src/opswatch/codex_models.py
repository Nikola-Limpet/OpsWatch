"""Public identifiers shared by the default configuration and local usage reports."""

DEFAULT_CODEX_MODEL = "gpt-6.1-sol"

# Operators may configure private aliases. Never infer a public name from its
# prefix, a worker setting or a provider response.
PUBLIC_CODEX_MODELS = frozenset(
    {
        DEFAULT_CODEX_MODEL,
        "gpt-6.3-astra",
        "gpt-6.2-astra",
        "gpt-6.2-sol",
        "gpt-6.1-terra",
        "gpt-6-astra",
        "gpt-6-sol",
        "gpt-6-luna",
        "gpt-5.6-luna",
    }
)
