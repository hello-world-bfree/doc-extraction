#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Configuration dataclasses for document extractors.

All config classes inherit from BaseExtractorConfig and add format-specific
options. Validation happens in __post_init__ to catch errors early.
"""

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Optional

from ..exceptions import InvalidConfigValueError


_VALID_STRATEGIES = (
    "rag", "nlp", "semantic", "embeddings", "paragraph",
    "token_aware", "technical", "small_to_big",
)

_TOKEN_STRATEGIES = ("token_aware", "technical", "small_to_big")


@dataclass
class BaseExtractorConfig:

    chunking_strategy: str = "rag"
    min_chunk_words: int = 100
    max_chunk_words: int = 500
    preserve_hierarchy_levels: int = 5
    filter_noise: bool = True
    preserve_small_chunks: bool = True
    target_tokens: int = 400
    min_tokens: int = 256
    max_tokens: int = 512
    overlap_percent: float = 0.10
    code_max_tokens: int = 256
    tokenizer_name: str = "google/embeddinggemma-300m"
    allow_word_estimate: bool = False
    structural_rules: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    unit_judge: Optional[Any] = None
    judge_drop_threshold: float = 0.2
    judge_keep_threshold: float = 0.8

    def __post_init__(self):
        if self.chunking_strategy not in _VALID_STRATEGIES:
            raise InvalidConfigValueError(
                "chunking_strategy",
                self.chunking_strategy,
                list(_VALID_STRATEGIES)
            )

        if self.min_chunk_words < 1:
            raise InvalidConfigValueError(
                "min_chunk_words",
                self.min_chunk_words,
                "Must be >= 1"
            )

        if self.max_chunk_words < self.min_chunk_words:
            raise InvalidConfigValueError(
                "max_chunk_words",
                self.max_chunk_words,
                f"Must be >= min_chunk_words ({self.min_chunk_words})"
            )

        if self.preserve_hierarchy_levels < 0 or self.preserve_hierarchy_levels > 6:
            raise InvalidConfigValueError(
                "preserve_hierarchy_levels",
                self.preserve_hierarchy_levels,
                "Must be between 0 and 6"
            )

        if not (0 <= self.overlap_percent <= 1.0):
            raise InvalidConfigValueError(
                "overlap_percent",
                self.overlap_percent,
                "Must be between 0.0 and 1.0"
            )

        if self.min_tokens < 1:
            raise InvalidConfigValueError(
                "min_tokens", self.min_tokens, "Must be >= 1"
            )

        if self.max_tokens < self.min_tokens:
            raise InvalidConfigValueError(
                "max_tokens",
                self.max_tokens,
                f"Must be >= min_tokens ({self.min_tokens})"
            )

        if self.target_tokens > self.max_tokens:
            raise InvalidConfigValueError(
                "target_tokens",
                self.target_tokens,
                f"Must be <= max_tokens ({self.max_tokens})"
            )

        if self.code_max_tokens < 1:
            raise InvalidConfigValueError(
                "code_max_tokens", self.code_max_tokens, "Must be >= 1"
            )

        if not (0 <= self.judge_drop_threshold < self.judge_keep_threshold <= 1):
            raise InvalidConfigValueError(
                "judge_drop_threshold",
                (self.judge_drop_threshold, self.judge_keep_threshold),
                "Must satisfy 0 <= drop < keep <= 1",
            )

        if self.chunking_strategy in ("semantic", "embeddings"):
            self.chunking_strategy = "rag"
        elif self.chunking_strategy == "paragraph":
            self.chunking_strategy = "nlp"

    @property
    def is_token_strategy(self) -> bool:
        return self.chunking_strategy in _TOKEN_STRATEGIES


@dataclass
class EpubExtractorConfig(BaseExtractorConfig):
    """
    Configuration for EPUB extractor.

    Attributes:
        toc_hierarchy_level: TOC hierarchy level to use (1-6, default: 1)
            - 1: Most books (Book Title at level 1, TOC entries at level 2)
            - 2: Books with parts (Book Title at level 1, Part at level 2, TOC entries at level 3)
            - 3: Document collections (Collection at level 1, Book at level 2, TOC entries at level 3)
        min_paragraph_words: Minimum words to consider text as paragraph
        min_block_words: Minimum words to consider a block valid
        preserve_hierarchy_across_docs: Whether to preserve hierarchy across spine documents
        reset_depth: Hierarchy depth at which to reset across documents
        class_denylist: Regex pattern for CSS classes to exclude
        filter_tiny_chunks: Tiny chunk filtering level ('off', 'conservative', 'standard', 'aggressive')
        detect_visual_headings: Enable visual heading detection from inline styles
        visual_heading_font_threshold: Font-size threshold for visual headings (em/rem multiplier)
        detect_front_matter: Enable front/back matter detection (dedications, glossaries, indexes, etc.)
        filter_front_matter: Hard filter detected front/back matter (requires detect_front_matter=True)
        detect_references: Enable end-of-chapter reference/citation block detection
        extract_tables: Recover text in tables. Code listings marked up as tables become code, in place;
            any other table that would lose cell text becomes its own chunk (content_type "table").
    """

    toc_hierarchy_level: int = 1
    min_paragraph_words: int = 6
    min_block_words: int = 30
    preserve_hierarchy_across_docs: bool = False
    reset_depth: int = 2
    class_denylist: str = r"^(?:note|footnote)$"
    filter_tiny_chunks: Literal["off", "conservative", "standard", "aggressive"] = "conservative"
    detect_visual_headings: bool = True
    visual_heading_font_threshold: float = 1.3
    detect_front_matter: bool = False
    filter_front_matter: bool = False
    detect_references: bool = False
    extract_tables: bool = False

    def __post_init__(self):
        super().__post_init__()

        if self.toc_hierarchy_level < 1 or self.toc_hierarchy_level > 6:
            raise InvalidConfigValueError(
                "toc_hierarchy_level",
                self.toc_hierarchy_level,
                "Must be between 1 and 6"
            )

        if self.min_paragraph_words < 1:
            raise InvalidConfigValueError(
                "min_paragraph_words",
                self.min_paragraph_words,
                "Must be >= 1"
            )

        if self.min_block_words < 1:
            raise InvalidConfigValueError(
                "min_block_words",
                self.min_block_words,
                "Must be >= 1"
            )

        if self.reset_depth < 1 or self.reset_depth > 6:
            raise InvalidConfigValueError(
                "reset_depth",
                self.reset_depth,
                "Must be between 1 and 6"
            )

        try:
            re.compile(self.class_denylist, re.I)
        except re.error as e:
            raise InvalidConfigValueError(
                "class_denylist",
                self.class_denylist,
                f"Invalid regex pattern: {e}"
            )

        if self.filter_tiny_chunks not in ("off", "conservative", "standard", "aggressive"):
            raise InvalidConfigValueError(
                "filter_tiny_chunks",
                self.filter_tiny_chunks,
                ["off", "conservative", "standard", "aggressive"]
            )

        if not (1.0 <= self.visual_heading_font_threshold <= 3.0):
            raise InvalidConfigValueError(
                "visual_heading_font_threshold",
                self.visual_heading_font_threshold,
                "Must be between 1.0 and 3.0"
            )


@dataclass
class PdfExtractorConfig(BaseExtractorConfig):
    """
    Configuration for PDF extractor.

    Attributes:
        min_paragraph_words: Minimum words to consider text as paragraph
        heading_font_threshold: Font size multiplier to detect headings
        use_ocr: Whether to use OCR for image-based PDFs
        ocr_lang: OCR language code (e.g., 'eng', 'fra', 'spa')
    """

    min_paragraph_words: int = 5
    heading_font_threshold: float = 1.2
    use_ocr: bool = False
    ocr_lang: str = "eng"

    def __post_init__(self):
        super().__post_init__()

        if self.min_paragraph_words < 1:
            raise InvalidConfigValueError(
                "min_paragraph_words",
                self.min_paragraph_words,
                "Must be >= 1"
            )

        if self.heading_font_threshold < 1.0 or self.heading_font_threshold > 3.0:
            raise InvalidConfigValueError(
                "heading_font_threshold",
                self.heading_font_threshold,
                "Must be between 1.0 and 3.0"
            )

        if not isinstance(self.ocr_lang, str) or len(self.ocr_lang) < 2:
            raise InvalidConfigValueError(
                "ocr_lang",
                self.ocr_lang,
                "Must be a valid language code (e.g., 'eng', 'fra')"
            )


@dataclass
class MuPdfPdfExtractorConfig(BaseExtractorConfig):
    min_paragraph_words: int = 5
    heading_font_threshold: float = 1.2
    max_memory_mb: int = 512
    use_ocr: bool = False
    ocr_lang: str = "eng"

    def __post_init__(self):
        super().__post_init__()

        if self.min_paragraph_words < 1:
            raise InvalidConfigValueError(
                "min_paragraph_words",
                self.min_paragraph_words,
                "Must be >= 1"
            )

        if not (1.0 <= self.heading_font_threshold <= 3.0):
            raise InvalidConfigValueError(
                "heading_font_threshold",
                self.heading_font_threshold,
                "Must be between 1.0 and 3.0"
            )

        if self.max_memory_mb < 0:
            raise InvalidConfigValueError(
                "max_memory_mb",
                self.max_memory_mb,
                "Must be >= 0 (0 = no limit)"
            )


@dataclass
class HtmlExtractorConfig(BaseExtractorConfig):
    """
    Configuration for HTML extractor.

    Attributes:
        min_paragraph_words: Minimum words to consider text as paragraph
        preserve_links: Whether to preserve hyperlinks in output
    """

    min_paragraph_words: int = 1
    preserve_links: bool = False

    def __post_init__(self):
        super().__post_init__()

        if self.min_paragraph_words < 0:
            raise InvalidConfigValueError(
                "min_paragraph_words",
                self.min_paragraph_words,
                "Must be >= 0"
            )


@dataclass
class MarkdownExtractorConfig(BaseExtractorConfig):
    """
    Configuration for Markdown extractor.

    Attributes:
        min_paragraph_words: Minimum words to consider text as paragraph
        preserve_code_blocks: Whether to preserve code blocks
        extract_frontmatter: Whether to extract YAML frontmatter
    """

    min_paragraph_words: int = 1
    preserve_code_blocks: bool = True
    extract_frontmatter: bool = True

    def __post_init__(self):
        super().__post_init__()

        if self.min_paragraph_words < 0:
            raise InvalidConfigValueError(
                "min_paragraph_words",
                self.min_paragraph_words,
                "Must be >= 0"
            )


@dataclass
class JsonExtractorConfig(BaseExtractorConfig):
    """
    Configuration for JSON extractor.

    Attributes:
        mode: Import mode ('import' or 'rechunk')
        import_chunks: Whether to import chunks from JSON
        import_metadata: Whether to import metadata from JSON
    """

    mode: Literal["import", "rechunk"] = "import"
    import_chunks: bool = True
    import_metadata: bool = True

    def __post_init__(self):
        super().__post_init__()

        if self.mode not in ("import", "rechunk"):
            raise InvalidConfigValueError(
                "mode",
                self.mode,
                ["import", "rechunk"]
            )


@dataclass
class DivineOfficeExtractorConfig(HtmlExtractorConfig):
    date: str = ""
    hours: Optional[List[str]] = None
    playwright_timeout: int = 30000
    wait_for_selector: Optional[str] = None
    min_chunk_words: int = 5
    min_paragraph_words: int = 1
    words_only: bool = True

    def __post_init__(self):
        super().__post_init__()
        if self.date and not re.fullmatch(r"\d{8}", self.date):
            raise InvalidConfigValueError("date", self.date, "Must be YYYYMMDD format")
        if self.playwright_timeout < 1000:
            raise InvalidConfigValueError(
                "playwright_timeout", self.playwright_timeout, "Must be >= 1000ms"
            )
