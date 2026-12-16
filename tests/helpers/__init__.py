"""Test helpers package for shared fixtures and builders."""

from .docs import (
    BUILD_PREREQUISITES_HEADING,
    TROUBLESHOOTING_HEADING,
    contains_case_insensitive,
    read_doc,
    read_users_guide,
    repo_root,
)
from .markdown import extract_markdown_subsection, fenced_line_indexes

__all__ = (
    "BUILD_PREREQUISITES_HEADING",
    "TROUBLESHOOTING_HEADING",
    "contains_case_insensitive",
    "extract_markdown_subsection",
    "fenced_line_indexes",
    "read_doc",
    "read_users_guide",
    "repo_root",
)
