"""Model-retirement migrations: find and replace LLM model IDs before they stop working."""

from depfix.llmmodels.catalog import (
    ModelRetirement,
    RetirementCatalog,
    default_catalog,
    load_catalog,
)
from depfix.llmmodels.scan import (
    ModelUsage,
    find_model_usages,
    iter_text_files,
    restore,
    rewrite_models,
    rewrite_text,
)

__all__ = [
    "ModelRetirement",
    "ModelUsage",
    "RetirementCatalog",
    "default_catalog",
    "find_model_usages",
    "iter_text_files",
    "load_catalog",
    "restore",
    "rewrite_models",
    "rewrite_text",
]
