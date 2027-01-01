#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
EPUB extractor with hierarchical chunking, quality routing, and Catholic cross-refs.

Refactored from book_parser_no_footnotes.py to use core utilities and BaseExtractor.
Maintains exact backward compatibility with original parser behavior.
"""

import hashlib
import logging
import os
import posixpath
import re
from collections import Counter, OrderedDict
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import ebooklib
from bs4 import BeautifulSoup, NavigableString, Tag
from ebooklib import epub

from .base import BaseExtractor
from .configs import EpubExtractorConfig
from ..analyzers.base import BaseAnalyzer
from ..exceptions import ParseError
from ..core.chunking import (
    heading_level,
    heading_path,
    hierarchy_depth,
    is_heading_tag,
    split_sentences,
)
from ..core.noise_filter import NoiseFilter
from ..core.strategies import drop_skippable_sections
from ..core.extraction import (
    extract_cross_references,
    extract_dates,
    extract_scripture_references,
)
from ..core.identifiers import sha1, stable_id
from ..core.models import Chunk, Metadata
from ..core.text import (
    MONTHS,
    clean_text,
    clean_code_text,
    clean_toc_title,
    estimate_word_count,
    normalize_ascii,
)

# ====================== Constants ======================

PARSER_VERSION = "2.0.0-refactored"
MD_SCHEMA_VERSION = "2026-03-21"
FOOTNOTE_MAX = 999  # cap to reduce false positives

_TABLE_MIN_WORDS = 10
# Leaves room under the usual 500-word chunk maximum for one long row.
_TABLE_MAX_WORDS = 400
_TABLE_LABEL_RE = re.compile(r"^Table\s+[A-Z]?[\dIVX]", re.I)
_CAPTION_MAX_WORDS = 40

LOGGER = logging.getLogger("epub_parser")


class _MissingFileTolerantReader(epub.EpubReader):
    """Loads a manifest item whose file is absent from the archive as empty, and lists it.

    Kobo injects `js/kobo.js` into some manifests at a path where the file is not stored;
    ebooklib's reader refuses the whole book for it.
    """

    def __init__(self, epub_file_name, options=None):
        super().__init__(epub_file_name, options)
        self.missing: List[str] = []

    def read_file(self, name):
        try:
            return super().read_file(name)
        except KeyError:
            if not self.opf_file or posixpath.normpath(name) == posixpath.normpath(self.opf_file):
                raise
            self.missing.append(posixpath.normpath(name))
            return b""


# ====================== Footnote Detection ======================

# Text of a superscript that marks a note: "298", "b", "*", "iv". Ordinals ("st", "th") are not markers.
_NOTE_MARKER_RE = re.compile(r'^(?:\d{1,4}|[a-z]|[*†‡§]{1,3}|[ivx]{2,5})$')

def remove_note_markers(soup) -> None:
    """Delete note reference markers in place. Coverage measurement calls this too, so it sees the same text."""
    for t in soup.select(
        'a[epub|type="noteref"], a[epub\\:type="noteref"], sup.noteref, sup.footnote, a.footnote, a.noteref'
    ):
        t.decompose()
    for t in soup.select('sup, [class*="super"], [style*="super"]'):
        if not t.decomposed and _NOTE_MARKER_RE.match(t.get_text("", strip=True)):
            t.decompose()



def detect_trailing_footnotes(sentence: str) -> List[int]:
    """
    Detect footnote numbers at end of a sentence.
    Recognizes: "... 10", "...[10]", "...(10)" (optionally followed by period/quote).
    Guards:
      - ignore verse-like endings "... 3:16"
      - ignore decimals "... 3.14"
      - cap number at FOOTNOTE_MAX
    """
    tail = sentence.strip()

    # bail if we see a colon near the end (likely verse refs like 3:16)
    if re.search(r'[:]\s*\d{1,4}\s*[""\'.)]*$', tail):
        return []

    # bail if decimal like 3.14 at end
    if re.search(r'\b\d+\.\d+\s*[""\'.)]*$', tail):
        return []

    # collect patterns near the very end (allow quotes/period after)
    candidates: List[str] = []
    patterns = [
        r'(?:\(|\[)\s*(\d{1,4})\s*(?:\)|\])\s*[""\'.)]*$',  # (10) or [10]
        r'[\s,;](\d{1,4})\s*[""\'.)]*$',  # ... 10."
    ]
    for pat in patterns:
        m = re.search(pat, tail)
        if m:
            candidates.append(m.group(1))

    nums: List[int] = []
    for c in candidates:
        try:
            n = int(c)
            if 1 <= n <= FOOTNOTE_MAX:
                nums.append(n)
        except ValueError:
            pass

    # dedupe while preserving order
    seen = set()
    out: List[int] = []
    for n in nums:
        if n not in seen:
            out.append(n)
            seen.add(n)
    return out


# ====================== Metadata Extractor ======================


class MetadataExtractor:
    """
    Extract rich metadata from EPUB + chunks.
    Unchanged from original implementation except for import changes.
    """

    def __init__(self, href_to_toc_title: Dict[str, str]):
        self.href_to_toc_title = href_to_toc_title
        self.metadata: Dict[str, Any] = {
            "title": "",
            "author": "",
            "document_type": "",
            "date_promulgated": "",
            "subject": [],
            "key_themes": [],
            "related_documents": [],
            "time_period": "",
            "geographic_focus": "",
            "language": "",
            "publisher": "",
            "pages": "",
            "word_count": "",
            "source_identifiers": {"toc_map": href_to_toc_title or {}},
            "md_schema_version": MD_SCHEMA_VERSION,
        }

    def extract_from_epub(
        self, book: epub.EpubBook, chunks: List[Dict]
    ) -> Dict[str, Any]:
        """Extract all metadata from EPUB and chunks."""
        self.metadata["title"] = clean_text(
            book.get_metadata("DC", "title")[0][0]
            if book.get_metadata("DC", "title")
            else ""
        )
        self.metadata["author"] = clean_text(
            book.get_metadata("DC", "creator")[0][0]
            if book.get_metadata("DC", "creator")
            else ""
        )
        self.metadata["language"] = clean_text(
            book.get_metadata("DC", "language")[0][0]
            if book.get_metadata("DC", "language")
            else ""
        )
        self.metadata["publisher"] = clean_text(
            book.get_metadata("DC", "publisher")[0][0]
            if book.get_metadata("DC", "publisher")
            else ""
        )

        all_text = " ".join(ch["text"] for ch in chunks)
        self._infer_document_type(all_text)
        self._extract_dates(all_text)
        self._extract_subjects_and_themes(all_text, chunks)
        self._extract_related_documents(all_text)
        self._infer_geographic_focus(all_text)
        self._calculate_stats(chunks)
        self._rollup_footnotes(chunks)
        return self.metadata

    def _infer_document_type(self, text: str):
        """Infer document type from text patterns."""
        doc_type_patterns = {
            "Dogmatic Constitution": [
                r"\bdogmatic constitution\b",
                r"constitutio dogmatica",
            ],
            "Pastoral Constitution": [
                r"\bpastoral constitution\b",
                r"constitutio pastoralis",
            ],
            "Apostolic Constitution": [
                r"apostolic constitution",
                r"constitutio apostolica",
            ],
            "Encyclical": [r"\bencyclical\b", r"litterae encyclicae"],
            "Apostolic Exhortation": [r"apostolic exhortation", r"adhortatio"],
            "Apostolic Letter": [r"apostolic letter", r"\bepistula\b"],
            "Motu Proprio": [r"\bmotu proprio\b"],
            "Decree": [r"\bdecree\b", r"\bdecretum\b"],
            "Instruction": [r"\binstruction\b", r"\binstructio\b"],
            "Declaration": [r"\bdeclaration\b", r"\bdeclaratio\b"],
            "Constitution": [r"\bconstitution\b", r"\bconstitutio\b"],
        }
        tl = text.lower()
        for name, pats in doc_type_patterns.items():
            if any(re.search(p, tl) for p in pats):
                self.metadata["document_type"] = name
                break

    def _extract_dates(self, text: str):
        """Extract promulgation date from text."""
        dates = extract_dates(text)
        if dates:
            ctx = re.search(
                rf"(?:promulgated?|given|issued|published).*?((?:{MONTHS})\s+\d{{1,2}}(?:st|nd|rd|th)?\,?\s+\d{{4}})",
                text,
                re.IGNORECASE,
            )
            self.metadata["date_promulgated"] = ctx.group(1) if ctx else dates[0]

    def _extract_subjects_and_themes(self, text: str, chunks: List[Dict]):
        """Extract subject areas and key themes."""
        subject_patterns = {
            "Liturgy": [
                r"\blitur(?:gy|gica|gical)\b",
                r"liturgy of the hours",
                r"officium divinum",
            ],
            "Mass": [r"\bmass\b", r"eucharist", r"holy sacrifice"],
            "Divine Office": [r"divine office", r"breviary", r"breviarium"],
            "Sacraments": [
                r"\bsacrament",
                r"\bbaptism\b",
                r"\bconfirmation\b",
                r"\borders\b",
                r"\bmarriage\b",
                r"\breconciliation\b",
                r"\banointing\b",
            ],
            "Magisterium": [r"\bmagisterium\b", r"\bapostolic see\b", r"\bholy see\b"],
            "Ecclesiology": [
                r"\bchurch\b",
                r"\becclesia\b",
                r"\bepiscopal\b",
                r"\bbishop\b",
                r"\bdiocese\b",
                r"\bparish\b",
            ],
            "Mariology": [
                r"\bmary\b",
                r"\bimmaculate conception\b",
                r"\bassumption\b",
                r"\btheotokos\b",
            ],
            "Moral Theology": [
                r"\bmoral\b",
                r"\bethics\b",
                r"\bconscience\b",
                r"\bvirtue\b",
            ],
            "Scripture": [r"\bscripture\b", r"\bverbum\b", r"\bdivine revelation\b"],
            "Canon Law": [r"canon law", r"code of canon law", r"\bcic\b", r"\bcceo\b"],
            "Prayer": [r"\bprayer\b", r"\boratio\b", r"\bdevotion\b", r"\bro\sary\b"],
            "Council Documents": [
                r"vatican\s*(?:i|ii)",
                r"council of trent",
                r"lumen gentium",
                r"dei verbum",
            ],
        }
        tl = text.lower()
        subjects = [
            name
            for name, pats in subject_patterns.items()
            if any(re.search(p, tl) for p in pats)
        ]
        self.metadata["subject"] = subjects

        themes: List[str] = []
        for ch in chunks:
            h = ch.get("hierarchy", {})
            for level in ["level_1", "level_2", "level_3", "level_4"]:
                head = h.get(level, "")
                if head and len(head) > 10:
                    themes.append(head)
        self.metadata["key_themes"] = list(OrderedDict.fromkeys(themes))[:10]

    def _extract_related_documents(self, text: str):
        """Extract references to related Catholic documents."""
        doc_patterns = [
            "Sacrosanctum Concilium",
            "Lumen Gentium",
            "Dei Verbum",
            "Gaudium et Spes",
            "Dei Filius",
            "Pastor Aeternus",
            "Syllabus of Errors",
            "Council of Trent",
            "Trent",
            "Quo Primum",
            "Humanae Vitae",
            "Laudato Si'",
            "Fidei Depositum",
            "Evangelii Nuntiandi",
            "Missale Romanum",
            "Liturgiam Authenticam",
            "Mysterii Paschalis",
            "Mediator Dei",
            "Catechism of the Catholic Church",
            "Roman Catechism",
            "General Instruction of the Roman Missal",
        ]
        related = [p for p in doc_patterns if re.search(p, text, re.IGNORECASE)]
        self.metadata["related_documents"] = sorted(set(related))

    def _infer_geographic_focus(self, text: str):
        """Infer geographic focus from text patterns."""
        patterns = {
            "Vatican City (Rome)": [
                r"vatican",
                r"\brome\b",
                r"apostolic see",
                r"holy see",
            ],
            "Universal Church": [
                r"universal church",
                r"catholic church",
                r"whole church",
            ],
            "Diocese": [r"\bdiocese\b", r"\bepiscopal\b", r"\bbishop\b"],
            "Parish": [r"\bparish\b", r"\bpastor\b", r"\bfaithful\b"],
        }
        tl = text.lower()
        for loc, pats in patterns.items():
            if any(re.search(p, tl) for p in pats):
                self.metadata["geographic_focus"] = loc
                break

    def _calculate_stats(self, chunks: List[Dict]):
        """Calculate word count and page estimates."""
        total_words = sum(ch["word_count"] for ch in chunks)
        self.metadata["word_count"] = f"approximately {total_words:,}"
        pages = max(1, total_words // 250)
        self.metadata["pages"] = f"approximately {pages}"

    def _rollup_footnotes(self, chunks: List[Dict]):
        """Aggregate footnote citations across all chunks."""
        all_nums: List[int] = []
        for ch in chunks:
            f = ch.get("footnote_citations", {})
            all_nums.extend(f.get("all", []))
        if all_nums:
            counts = Counter(all_nums)
            self.metadata["footnotes_summary"] = {
                "unique_citations": sorted(int(n) for n in set(all_nums)),
                "counts": {str(k): int(v) for k, v in sorted(counts.items())},
            }


# ====================== EPUB Extractor ======================


class EpubExtractor(BaseExtractor):
    """
    Extract hierarchical chunks from EPUB files.

    Refactored from EpubParser to inherit from BaseExtractor while maintaining
    exact backward compatibility with original parser behavior.
    """

    def __init__(
        self,
        epub_path: str,
        config: Optional[EpubExtractorConfig] = None,
        analyzer: Optional[BaseAnalyzer] = None
    ):
        """
        Initialize EPUB extractor.

        Args:
            epub_path: Path to .epub file
            config: Optional configuration dict with keys:
                - toc_hierarchy_level: int (default 1) - Where TOC entries appear in hierarchy
                    1 = Most books (Book Title → TOC chapters)
                    2 = Books with parts (Book Title → Part → Chapters)
                    3 = Document collections (Collection → Book → Chapters)
                - min_paragraph_words: int (default 6)
                - min_block_words: int (default 30)
                - preserve_hierarchy_across_docs: bool (default False)
                - reset_depth: int (default 2)
                - class_denylist: str regex (default "^(?:note|footnote)$")
        """
        super().__init__(epub_path, config or EpubExtractorConfig(), analyzer)

        self.__book: Optional[epub.EpubBook] = None
        self.__chunks_dict: List[Dict[str, Any]] = []  # temporary dict format
        self.href_to_toc_title: Dict[str, str] = {}

        # Config
        self.toc_level = int(self.config.toc_hierarchy_level)
        self.min_paragraph_words = int(self.config.min_paragraph_words)
        self.min_block_words = int(self.config.min_block_words)
        self.preserve_hierarchy_across_docs = bool(
            self.config.preserve_hierarchy_across_docs
        )
        self.reset_depth = int(self.config.reset_depth)
        self.class_denylist_re = re.compile(
            self.config.class_denylist or r"^(?:note|footnote)$", re.I
        )

        # Tiny chunk filtering config
        self.filter_tiny_chunks = self.config.filter_tiny_chunks
        # Options: "off", "conservative", "standard", "aggressive"
        # Default: "conservative" (removes index/TOC/punctuation/figure labels - 47.6% reduction)

        self._table_units: List[Dict[str, Any]] = []

        # Current hierarchy state
        self.current_hierarchy = {f"level_{i}": "" for i in range(1, 7)}

        # Optional debug dump flag
        self.debug_dump: bool = False

    @property
    def chunks_dict(self) -> List[Dict[str, Any]]:
        """Get chunks in dict format (backward compatibility)."""
        return self.__chunks_dict
    
    @chunks_dict.setter
    def chunks_dict(self, value: List[Dict[str, Any]]):
        """Set chunks in dict format."""
        self.__chunks_dict = value


    def _do_load(self) -> None:
        """Load EPUB file and build TOC mapping."""
        LOGGER.info("Opening EPUB: %s", self.source_path)
        try:
            reader = _MissingFileTolerantReader(self.source_path)
            self.__book = reader.load()
            reader.process()
        except Exception as e:
            raise ParseError(self.source_path, f"Failed to load EPUB: {e}")

        if reader.missing:
            missing_documents = [
                item.file_name for item in self.__book.get_items()
                if isinstance(item, epub.EpubHtml)
                and posixpath.normpath(posixpath.join(reader.opf_dir, item.file_name)) in reader.missing
            ]
            if missing_documents:
                raise ParseError(self.source_path, f"Failed to load EPUB: documents missing from archive: {missing_documents}")
            LOGGER.warning("Manifest files missing from archive, loaded empty: %s", reader.missing)

        if not self.__book.spine:
            raise ParseError(self.source_path, "EPUB has no spine (reading order)")

        self._build_toc_mapping()
        toc_count = len(self.href_to_toc_title) + len(getattr(self, 'anchor_to_toc_title', {}))
        LOGGER.info("✓ EPUB loaded. TOC entries: %d", toc_count)

        with open(self.source_path, "rb") as f:
            file_hash = hashlib.file_digest(f, "sha1").hexdigest()
        self._set_provenance(PARSER_VERSION, MD_SCHEMA_VERSION, content_hash=file_hash)

    def _norm_href(self, href: Optional[str], keep_fragment: bool = False) -> str:
        """
        Normalize href by removing leading ./ and optionally the fragment.

        Args:
            href: The href to normalize
            keep_fragment: If True, preserve the fragment identifier (for single-file EPUBs)
        """
        if not href:
            return ""
        href = href.lstrip("./")
        if not keep_fragment:
            href = href.split("#")[0]
        return href

    def _should_filter_tiny_chunk(self, chunk_dict: Dict[str, Any]) -> bool:
        """
        Determine if a tiny chunk (<5 words) should be filtered as noise.

        Filter levels:
        - "off": No filtering
        - "conservative" (Tier 1): Filter obvious noise (index, TOC, punctuation, figure labels)
        - "standard" (Tier 1+2): Add answer keys, single-word bullets, page references
        - "aggressive" (All tiers): Add appendix content, cross-references

        Returns:
            True if chunk should be filtered (excluded), False to keep it.
        """
        if self.filter_tiny_chunks == "off":
            return False

        word_count = chunk_dict.get("word_count", 0)
        if word_count >= 5:
            return False  # Not tiny, keep it

        text = chunk_dict.get("text", "").strip()
        h = chunk_dict.get("hierarchy", {})
        level_1 = h.get("level_1", "").lower()

        # ===== TIER 1: Conservative Filters (Safe to remove) =====

        # Filter 1.1: Index entries
        if "index" in level_1:
            return True

        # Filter 1.2: Table of Contents entries
        if "table of contents" in level_1 or "contents" in level_1:
            return True

        # Filter 1.3: Punctuation-only chunks (single letters, bullets, symbols)
        alpha_chars = sum(c.isalnum() for c in text)
        if alpha_chars <= 2:
            return True

        # Filter 1.4: Number-only chunks (page numbers)
        if text.replace('.', '').replace(',', '').replace('-', '').replace(' ', '').isdigit():
            return True

        # Filter 1.5: Standalone figure/table/listing labels
        if re.match(r'^(Figure|Table|Listing|Example|Diagram)\s+\d+', text, re.I):
            return True

        if self.filter_tiny_chunks == "conservative":
            return False  # Only apply Tier 1 filters

        # ===== TIER 2: Standard Filters (Likely noise) =====

        # Filter 2.1: Answer keys in appendixes
        if 'answer' in level_1 and re.match(r'^\d+\.\s+\w+$', text):
            return True

        # Filter 2.2: Single-word bullets (likely navigation)
        if re.match(r'^[•·◦▪–—]\s+\w+$', text):
            return True

        # Filter 2.3: Page reference ranges
        if re.match(r'^\d+\s*[–—-]\s*\d+$', text):
            return True

        if self.filter_tiny_chunks == "standard":
            return False  # Only apply Tier 1+2 filters

        # ===== TIER 3: Aggressive Filters (May remove valid content) =====

        # Filter 3.1: All tiny chunks in appendixes
        if 'appendix' in level_1 or 'appendices' in level_1:
            return True

        # Filter 3.2: Cross-references
        if re.search(r'\bsee\s+(also|chapter|section|page)\b', text, re.I):
            return True

        return False

    def _build_toc_mapping(self):
        self.anchor_to_toc_title: Dict[str, str] = {}
        self.anchor_to_toc_depth: Dict[str, int] = {}
        self.href_to_toc_depth: Dict[str, int] = {}
        self.title_to_toc_depth: Dict[str, int] = {}

        def _store(full_href, base_href, title, depth):
            if base_href and title:
                if base_href not in self.href_to_toc_title:
                    self.href_to_toc_title[base_href] = title
                    self.href_to_toc_depth[base_href] = depth
            if "#" in full_href and title:
                anchor = full_href.split("#", 1)[1]
                if anchor:
                    self.anchor_to_toc_title[anchor] = title
                    self.anchor_to_toc_depth[anchor] = depth
            if title:
                normalized = title.lower().strip()
                if normalized not in self.title_to_toc_depth:
                    self.title_to_toc_depth[normalized] = depth

        def walk(node, depth=1):
            try:
                if isinstance(node, epub.Link):
                    full_href = self._norm_href(node.href, keep_fragment=True)
                    base_href = self._norm_href(node.href, keep_fragment=False)
                    raw_title = clean_text(node.title)
                    title = clean_toc_title(raw_title)
                    _store(full_href, base_href, title, depth)
                elif isinstance(node, (list, tuple)):
                    header = node[0] if node else None
                    if header and isinstance(header, (epub.Link, epub.Section)):
                        href_val = getattr(header, 'href', '') or ''
                        full_href = self._norm_href(href_val, keep_fragment=True)
                        base_href = self._norm_href(href_val, keep_fragment=False)
                        raw_title = clean_text(header.title)
                        title = clean_toc_title(raw_title)
                        _store(full_href, base_href, title, depth)
                    for child in node[1] if len(node) > 1 else []:
                        walk(child, depth + 1)
            except Exception as e:
                LOGGER.debug("TOC node error: %s", e)

        if getattr(self.__book, "toc", None):
            for n in self.__book.toc:
                walk(n)

        # Log anchor count for debugging single-file EPUBs
        if self.anchor_to_toc_title:
            LOGGER.debug("Built anchor TOC mapping with %d entries", len(self.anchor_to_toc_title))

    def _clean_description(self, desc: str) -> str:
        """Clean description by stripping HTML tags and normalizing text."""
        if not desc:
            return ""

        # Parse HTML and extract text content
        soup = BeautifulSoup(desc, "html.parser")
        text = soup.get_text(separator=" ", strip=True)

        # Apply standard text cleaning
        return clean_text(text)

    def _deduplicate_paragraphs(self) -> None:
        """
        Remove duplicate paragraphs with identical text and hierarchy.

        Fixes bug where TOC entries can cause the same paragraph to be extracted
        multiple times as separate chunks.

        Note: Normalizes whitespace before comparison to catch near-duplicates
        that differ only in spacing (e.g., "\\n\\n" vs " ").
        """
        if not self._BaseExtractor__raw_chunks:
            return

        def normalize_whitespace(text: str) -> str:
            """Normalize whitespace for deduplication comparison."""
            import re
            # Replace multiple whitespace (including newlines) with single space
            normalized = re.sub(r'\s+', ' ', text)
            return normalized.strip()

        def normalize_for_substring_check(text: str) -> str:
            """More aggressive normalization for substring detection."""
            import re
            # Remove punctuation and normalize whitespace
            text = re.sub(r'[^\w\s]', '', text.lower())
            text = re.sub(r'\s+', ' ', text)
            return text.strip()

        # Group chunks by normalized text to find potential duplicates
        text_groups = {}
        for chunk in self._BaseExtractor__raw_chunks:
            chunk_dict = chunk.to_dict() if hasattr(chunk, 'to_dict') else chunk
            text = chunk_dict.get('text', '')
            normalized_text = normalize_whitespace(text)

            if normalized_text not in text_groups:
                text_groups[normalized_text] = []
            text_groups[normalized_text].append(chunk)

        # For each group with duplicates, keep only unique text+hierarchy combinations
        deduplicated = []
        total_removed = 0

        for text, chunks in text_groups.items():
            if len(chunks) == 1:
                deduplicated.append(chunks[0])
                continue

            # Multiple chunks with same normalized text - log them all first
            if len(chunks) > 2:  # Only log if significantly duplicated
                LOGGER.debug(f"Found {len(chunks)} chunks with same normalized text (preview: {normalized_text[:40]}...)")
                for i, chunk in enumerate(chunks):
                    chunk_dict = chunk.to_dict() if hasattr(chunk, 'to_dict') else chunk
                    para_id = chunk_dict.get('paragraph_id', 'N/A')
                    hierarchy = chunk_dict.get('hierarchy', {})
                    original_text = chunk_dict.get('text', '')
                    # Show if whitespace differs
                    if original_text != normalized_text:
                        ws_diff = repr(original_text[:60])
                        LOGGER.debug(f"  [{i}] para_id={para_id}, hierarchy={hierarchy}, whitespace_diff={ws_diff}")
                    else:
                        LOGGER.debug(f"  [{i}] para_id={para_id}, hierarchy={hierarchy}")

            # Sort by paragraph_id to maintain document order and keep first occurrence
            chunks_sorted = sorted(
                chunks,
                key=lambda c: (c.to_dict() if hasattr(c, 'to_dict') else c).get('paragraph_id', 999999)
            )

            # Deduplicate by hierarchy, keeping first occurrence
            seen_hierarchies = set()
            for chunk in chunks_sorted:
                chunk_dict = chunk.to_dict() if hasattr(chunk, 'to_dict') else chunk
                hierarchy = chunk_dict.get('hierarchy', {})
                hier_tuple = tuple(sorted(hierarchy.items()))

                if hier_tuple not in seen_hierarchies:
                    seen_hierarchies.add(hier_tuple)
                    deduplicated.append(chunk)
                else:
                    total_removed += 1
                    para_id = chunk_dict.get('paragraph_id', 'N/A')
                    text_preview = text[:50] + '...' if len(text) > 50 else text
                    LOGGER.debug(
                        f"  Removed duplicate para_id={para_id}: {text_preview} "
                        f"(hierarchy={dict(hierarchy)})"
                    )

        if total_removed > 0:
            LOGGER.debug(f"Removed {total_removed} duplicate paragraphs")

        self._BaseExtractor__raw_chunks = deduplicated

    def _sanitize_dom(self, soup: BeautifulSoup):
        """Remove scripts, styles, footnote refs, and flatten small-caps."""
        for t in soup(["script", "style"]):
            t.decompose()
        remove_note_markers(soup)
        for br in soup.find_all("br"):
            br.replace_with(" ")
        # flatten small-caps/dropcaps
        for sc in soup.select('.smallcaps, .smcap, .sc, .caps, [style*="small-caps"]'):
            txt = sc.get_text("", strip=True)
            sc.clear()
            sc.append(txt)

        # Fix dropcaps by unwrapping and merging with following text
        from bs4 import NavigableString
        for dc in soup.select(".dropcap, .dropcaps, .drop-cap, .initial"):
            # Get the drop cap letter (stripping whitespace from nested elements)
            txt = dc.get_text("", strip=True)

            # Find the next text node (might be a sibling or in a following element)
            next_node = dc.next_sibling

            # Skip whitespace-only text nodes
            while isinstance(next_node, NavigableString) and not next_node.strip():
                next_node = next_node.next_sibling

            # If next sibling is text, merge dropcap letter with it
            if isinstance(next_node, NavigableString):
                # Strip all leading whitespace from next text
                next_text = str(next_node).lstrip()
                # Concatenate drop cap letter directly with following text
                merged = txt + next_text
                dc.replace_with(merged)
                next_node.extract()
            else:
                # Just replace with the letter and a space
                # The next element's text will follow naturally
                dc.replace_with(txt + " ")

    def _do_parse(self) -> None:
        """Parse EPUB and extract chunks."""
        if self.__book is None:
            raise ParseError(self.source_path, "Must call load() before parse()")

        spine_ids = [sid for (sid, _) in self.__book.spine if sid != "nav"]
        id_to_item = {it.get_id(): it for it in self.__book.get_items()}

        # Use tqdm if processing many documents
        from tqdm import tqdm
        iterator = (
            spine_ids
            if len(spine_ids) < 3
            else tqdm(spine_ids, desc="Processing documents")
        )

        global_para_id = 0
        full_text_accum: List[str] = []

        for order_idx, sid in enumerate(iterator):
            try:
                item = id_to_item.get(sid)
                is_doc = item and (
                    isinstance(item, epub.EpubHtml)
                    or (
                        hasattr(item, "get_type")
                        and item.get_type() == getattr(ebooklib, "ITEM_DOCUMENT", None)
                    )
                )
                if not is_doc:
                    try:
                        _ = item.get_content()
                    except Exception:
                        continue

                # Skip TOC files (they are used for hierarchy only, not content extraction).
                # Anchor on the basename so genuine content files whose names merely END in
                # these words (e.g. Leanpub/pandoc's single-spine "all_chapter_contents.xhtml")
                # are not discarded as navigation.
                if item:
                    href = self._norm_href(item.get_name())
                    basename = href.rsplit('/', 1)[-1]
                    if re.match(r'(toc|nav|contents)\.x?html?$', basename, re.I):
                        LOGGER.debug("Skipping TOC file: %s", href)
                        continue

                href, para_id_after, doc_text = self._process_document(
                    item, order_idx, global_para_id
                )
                global_para_id = para_id_after
                if doc_text:
                    full_text_accum.append(doc_text)

            except Exception as e:
                LOGGER.warning("Error processing document %s: %s", sid, e)

        # Compute quality
        normalized_doc_text = clean_text("\n".join(full_text_accum))
        self._compute_quality(normalized_doc_text)

        # Update provenance with normalized hash
        self._BaseExtractor__provenance.normalized_hash = sha1(normalized_doc_text.encode("utf-8"))

        # Deduplicate consecutive identical paragraphs (fixes TOC-related duplication bug)
        self._deduplicate_paragraphs()

        # Store raw paragraph chunks for strategy processing
        # Apply chunking strategy (default: 'rag')
        self._apply_chunking_strategy()

        LOGGER.info(
            "✓ Extracted %d paragraphs → %d chunks (strategy: %s); route=%s (%.2f)",
            len(self._BaseExtractor__raw_chunks),
            len(self._BaseExtractor__chunks),
            self.config.chunking_strategy,
            self._BaseExtractor__doc_route,
            self._BaseExtractor__doc_quality_score,
        )

    def _reset_lower_hierarchy(self):
        """Reset hierarchy levels >= reset_depth."""
        for i in range(self.reset_depth, 7):
            self.current_hierarchy[f"level_{i}"] = ""

    def _clear_inherited_skippable_headings(self):
        """A contents or index heading covers only the spine document that set it."""
        from ..core.strategies import is_skippable_heading

        for i in range(1, 7):
            if is_skippable_heading(self.current_hierarchy[f"level_{i}"]):
                for j in range(i, 7):
                    self.current_hierarchy[f"level_{j}"] = ""
                return

    def _set_heading_level(self, level: int, text: str):
        """Set heading at level and clear deeper levels."""
        level = max(1, min(6, level))
        self.current_hierarchy[f"level_{level}"] = text
        for deeper in range(level + 1, 7):
            self.current_hierarchy[f"level_{deeper}"] = ""

    def _parse_inline_font_size(self, style_attr: str) -> Optional[Tuple[float, str]]:
        """
        Extract font-size from inline style attribute.

        Returns:
            (value, unit) tuple or None if not found

        Supports: em, rem, %, pt, px
        """
        if not style_attr:
            return None

        match = re.search(
            r'font-size\s*:\s*([0-9.]+)(em|rem|%|pt|px)',
            style_attr,
            re.IGNORECASE
        )

        if not match:
            return None

        value_str, unit = match.groups()
        try:
            value = float(value_str)
            return (value, unit.lower())
        except ValueError:
            return None

    def _is_large_font_size(self, style_attr: str) -> bool:
        """
        Check if inline font-size exceeds threshold.

        Threshold comparison:
        - em/rem: >= threshold (e.g., 1.3)
        - %: >= threshold * 100 (e.g., 130%)
        - pt: >= 16pt (≈1.3em at 12pt base)
        - px: >= 20px (≈1.3em at 16px base)
        """
        result = self._parse_inline_font_size(style_attr)
        if not result:
            return False

        value, unit = result
        threshold = self.config.visual_heading_font_threshold

        if unit in ('em', 'rem'):
            return value >= threshold
        elif unit == '%':
            return value >= (threshold * 100)
        elif unit == 'pt':
            return value >= 16
        elif unit == 'px':
            return value >= 20

        return False

    def _is_heading_like_text(self, text: str, word_count: int) -> bool:
        """
        Check if text matches heading patterns (from PDF extractor logic).

        Criteria:
        - Word count <= 15 (short text)
        - All uppercase OR >70% capitalized words
        """
        if word_count > 15 or word_count == 0:
            return False

        if text.isupper():
            return True

        words = text.split()
        if words:
            capitalized_count = sum(1 for w in words if w and w[0].isupper())
            if capitalized_count / len(words) > 0.7:
                return True

        return False

    def _is_visual_heading(self, element) -> bool:
        """
        Detect if element is a visual heading (non-semantic).

        Requires at least 2 signals from:
        1. Large font-size in inline style
        2. <strong> or <b> emphasis
        3. Heading-like text pattern
        """
        text = clean_text(element.get_text())
        word_count = estimate_word_count(text)

        if word_count > 15 or word_count == 0:
            return False

        style = element.get('style', '')
        has_large_font = self._is_large_font_size(style)

        has_emphasis = bool(element.find(['strong', 'b']))

        is_heading_text = self._is_heading_like_text(text, word_count)

        signal_count = sum([has_large_font, has_emphasis, is_heading_text])
        return signal_count >= 2

    def _infer_heading_level_from_font_size(self, element) -> int:
        """
        Map font-size to heading level (1-6).

        Mapping:
        - ≥2.0em → level 1
        - 1.5-2.0em → level 2
        - 1.3-1.5em → level 3
        - Default → level 2
        """
        style = element.get('style', '')
        result = self._parse_inline_font_size(style)

        if not result:
            return 2

        value, unit = result

        if unit == '%':
            em_value = value / 100.0
        elif unit == 'pt':
            em_value = value / 12.0
        elif unit == 'px':
            em_value = value / 16.0
        else:
            em_value = value

        if em_value >= 2.0:
            return 1
        elif em_value >= 1.5:
            return 2
        elif em_value >= 1.3:
            return 3
        else:
            return 2

    @staticmethod
    def _class_tokens(el) -> List[str]:
        classes = el.get("class") or []
        return classes.split() if isinstance(classes, str) else list(classes)

    def _class_denied(self, el) -> bool:
        return any(self.class_denylist_re.search(c) for c in self._class_tokens(el))

    _FALLBACK_INLINE = frozenset({
        "span", "a", "em", "strong", "i", "b", "u", "s", "sup", "sub", "small", "big",
        "font", "cite", "abbr", "code", "q", "mark", "td", "th",
    })
    _INLINE_RUN = _FALLBACK_INLINE - {"td", "th"}

    def _fallback_text_groups(self, body) -> List[Tuple[str, str, List[Any]]]:
        """Group each text node under its nearest non-inline ancestor, so every text node is emitted once.

        Table cells count as inline, so a row's cells stay together.
        """
        groups: "OrderedDict[int, Tuple[str, List[Any]]]" = OrderedDict()
        for s in body.find_all(string=True):
            if type(s) is not NavigableString:
                continue
            owner = s.parent
            if any(is_heading_tag((p.name or "").lower()) for p in [owner, *owner.parents]):
                continue
            while owner is not body and (owner.name or "").lower() in self._FALLBACK_INLINE:
                owner = owner.parent
            groups.setdefault(id(owner), ((owner.name or "node").lower(), []))[1].append(s)
        return [(tag, clean_text(" ".join(map(str, nodes))), nodes) for tag, nodes in groups.values()]

    def _inline_code_tables(self, soup: BeautifulSoup) -> None:
        """Replace each table that holds a code listing with a <pre>, one line per row.

        Pragmatic Bookshelf marks listings up this way: a `codeinfo` cell for the line number, then a
        `codeline` cell for the code.
        """
        parents = {}
        for table in soup.find_all("table"):
            def owned(names):
                return [el for el in table.find_all(names) if el.find_parent("table") is table]

            def code_cells(cells):
                return [c for c in cells if "codeline" in self._class_tokens(c)]

            if "processedcode" not in self._class_tokens(table) and not code_cells(owned(["td", "th"])):
                continue

            lines = []
            for row in owned("tr"):
                cells = [c for c in row.find_all(["td", "th"]) if c.find_parent("tr") is row]
                cells = code_cells(cells) or [c for c in cells if "codeinfo" not in self._class_tokens(c)]
                line = clean_code_text("".join(c.get_text() for c in cells))
                lines.append(re.sub(r"\s*[\r\n]+\s*", " ", line).rstrip())
            code = "\n".join(lines).strip("\n")
            if not code:
                continue

            pre = soup.new_tag("pre", attrs={"data-from-table": "true"})
            pre.string = code
            for attr in ("id", "class"):
                if table.get(attr):
                    pre[attr] = table[attr]
            table.replace_with(pre)
            parents[id(pre.parent)] = pre.parent

        # An element holding a block yields only its blocks, so text beside the new <pre> would be lost.
        for parent in parents.values():
            run: List[Any] = []
            for child in [*parent.children, None]:
                if type(child) is NavigableString or getattr(child, "name", None) in self._INLINE_RUN:
                    run.append(child)
                    continue
                if "".join(n.get_text() for n in run).strip():
                    wrapper = soup.new_tag("p")
                    run[0].insert_before(wrapper)
                    for node in run:
                        wrapper.append(node.extract())
                run = []

    @staticmethod
    def _loses_cell_text(table, settled: set) -> bool:
        return any(
            id(s) not in settled and clean_text(str(s)) and s.find_parent(["td", "th"])
            for s in table.find_all(string=True)
        )

    @staticmethod
    def _table_text(el) -> str:
        """Text of a cell or caption on one line, without the text of tables nested in it."""
        owner = el.find_parent("table")
        parts: List[str] = []
        for node in el.descendants:
            if node.find_parent("table") is not owner:
                continue
            if isinstance(node, Tag):
                if node.name in {"p", "div", "li", "pre", "table"}:
                    parts.append(" ")
            elif type(node) is NavigableString:
                parts.append(str(node))
        return clean_text("".join(parts))

    def _table_caption(self, table) -> str:
        caption = table.find("caption")
        if caption is not None and caption.find_parent("table") is table:
            return self._table_text(caption)
        before = table.find_previous(["p", "div", "figcaption", "h3", "h4", "h5", "h6", "td"])
        if before is None or before.name == "td" or any(p is before for p in table.parents):
            return ""
        text = clean_text(before.get_text())
        if _TABLE_LABEL_RE.match(text) and estimate_word_count(text) <= _CAPTION_MAX_WORDS:
            return text
        return ""

    def _table_passages(self, table) -> List[List[str]]:
        """Render a table as passages of lines: caption, header rows, then whole data rows."""
        caption = self._table_caption(table)
        header: List[str] = []
        rows: List[str] = []
        words = estimate_word_count(caption)
        for tr in table.find_all("tr"):
            cells = [c for c in tr.find_all(["td", "th"]) if c.find_parent("tr") is tr]
            texts = [self._table_text(c) for c in cells]
            if not any(texts):
                continue
            words += sum(estimate_word_count(t) for t in texts)
            is_header = tr.find_parent(["thead", "table"]).name == "thead" or all(c.name == "th" for c in cells)
            (header if is_header and not rows else rows).append(" | ".join(texts))
        if words < _TABLE_MIN_WORDS:
            return []

        top = [caption] if caption else []
        if not rows:
            header, rows = [], header
        top += header
        top_words = sum(map(estimate_word_count, top))
        passages: List[List[str]] = []
        size = 0
        for row in rows:
            row_words = estimate_word_count(row)
            if not passages or size + row_words > _TABLE_MAX_WORDS:
                passages.append(list(top))
                size = top_words
            passages[-1].append(row)
            size += row_words
        return passages

    def _process_document(
        self, item, order_idx: int, global_para_id: int
    ) -> Tuple[str, int, str]:
        """Process a single spine document and extract paragraphs."""
        href = self._norm_href(item.get_name())

        try:
            raw_html = item.get_content()
            try:
                # EPUB content is XHTML (XML), use lxml-xml parser
                # The XML builder has no whitespace-preserving tags, so code indentation held in
                # whitespace-only nodes between highlighting spans collapses to "\n" or " ".
                preserve = {"pre", "textarea"} | ({"td"} if self.config.extract_tables else set())
                soup = BeautifulSoup(raw_html, "lxml-xml", preserve_whitespace_tags=preserve)
            except Exception:
                try:
                    # Fallback to HTML parser if XML parsing fails
                    LOGGER.debug("Falling back to lxml-html for %s", href)
                    soup = BeautifulSoup(raw_html, "lxml")
                except Exception:
                    try:
                        import html5lib  # noqa: F401

                        LOGGER.debug("Falling back to html5lib for %s", href)
                        soup = BeautifulSoup(raw_html, "html5lib")
                    except Exception:
                        LOGGER.debug("Falling back to html.parser for %s", href)
                        soup = BeautifulSoup(raw_html, "html.parser")
            self._sanitize_dom(soup)
            if self.config.extract_tables:
                self._inline_code_tables(soup)
        except Exception as e:
            LOGGER.warning("Failed to parse HTML in %s: %s", href, e)
            return href, global_para_id, ""

        if not self.preserve_hierarchy_across_docs:
            self._reset_lower_hierarchy()
        self._clear_inherited_skippable_headings()

        toc_title = self.href_to_toc_title.get(href, "")
        toc_depth = self.href_to_toc_depth.get(href, 1)
        if toc_title:
            target_level = min(self.toc_level + toc_depth - 1, 6)
            self._set_heading_level(target_level, toc_title)

        # For single-file EPUBs with anchor-based TOC, track the current section
        # by detecting anchor targets as we iterate through elements
        anchor_map = getattr(self, 'anchor_to_toc_title', {})
        current_anchor_title = [toc_title]  # Use list to allow mutation in nested function

        def check_anchor_hierarchy(el):
            if not anchor_map:
                return
            anchor_id = el.get('id') or el.get('name')
            if anchor_id and anchor_id in anchor_map:
                new_title = anchor_map[anchor_id]
                if new_title != current_anchor_title[0]:
                    current_anchor_title[0] = new_title
                    depth = self.anchor_to_toc_depth.get(anchor_id, 1)
                    target_level = min(self.toc_level + depth - 1, 6)
                    self._set_heading_level(target_level, new_title)

        def h_snapshot():
            return {
                f"level_{i}": self.current_hierarchy[f"level_{i}"] for i in range(1, 7)
            }

        def build_unit(
            text: str, sents: List[str], source_tag: str, para_id: int, h: Dict[str, str], key: str
        ) -> Dict[str, Any]:
            return {
                "stable_id": stable_id(href, str(order_idx), key, text[:80]),
                "paragraph_id": para_id,
                "text": text,
                "hierarchy": h,
                "chapter_href": href,
                "source_order": order_idx,
                "source_tag": source_tag,
                "text_length": len(text),
                "word_count": estimate_word_count(text),
                "cross_references": extract_cross_references(text),
                "scripture_references": extract_scripture_references(text),
                "dates_mentioned": extract_dates(text),
                "heading_path": heading_path(h),
                "hierarchy_depth": hierarchy_depth(h),
                "doc_stable_id": self.provenance.doc_id,
                "sentence_count": len(sents),
                "sentences": sents,
                "normalized_text": text.lower(),
                "content_type": {"pre": "code", "code": "code", "li": "list", "table": "table"}.get(
                    source_tag, "prose"
                ),
            }

        def flush_paragraph(
            text: str, source_tag: str, classes: Optional[List[str]] = None, from_table: bool = False
        ) -> bool:
            """Add a paragraph unit; False when its text will not reach the chunks."""
            nonlocal global_para_id
            if source_tag == "pre":
                text = clean_code_text(text)
            else:
                text = clean_text(text)
            if not text or (source_tag != "pre" and estimate_word_count(text) < self.min_paragraph_words):
                return False

            h = h_snapshot()

            # OPTIONAL: strip enumerators at start of NOTES items
            if any(x == "NOTES" for x in h.values()):
                text = re.sub(r"^\s*(?:\d+|[IVXLC]+)\s*[.)]?\s*", "", text)

            # --- sentence split + footnote detection
            sents = split_sentences(text)
            by_sentence = []
            footnote_all: List[int] = []
            for idx, s in enumerate(sents):
                nums = detect_trailing_footnotes(s)
                if nums:
                    by_sentence.append({"index": idx, "numbers": nums})
                    for n in nums:
                        if n not in footnote_all:
                            footnote_all.append(n)

            global_para_id += 1
            chunk = build_unit(text, sents, source_tag, global_para_id, h, str(global_para_id))
            if classes:
                chunk["source_classes"] = classes

            # Attach footnote citations (NEW)
            if footnote_all:
                chunk["footnote_citations"] = {
                    "all": footnote_all,
                    "by_sentence": by_sentence,
                }

            # Apply tiny chunk filter if enabled
            if from_table:
                chunk["from_table"] = True
            elif self._should_filter_tiny_chunk(chunk):
                return False
            self._add_raw_chunk(chunk)
            # The unit stage applies the same test later and would delete a numeric table kept as one paragraph.
            return from_table or not (self.config.filter_noise and NoiseFilter.has_low_semantic_value(chunk))

        body = soup.find("body") or soup

        # PASS 2: Visual heading detection (opt-in)
        if self.config.detect_visual_headings:
            for el in body.find_all(['p', 'div', 'span']):
                check_anchor_hierarchy(el)  # Update section context
                if is_heading_tag(el.name.lower()):
                    continue

                if self._is_visual_heading(el):
                    htxt = clean_text(el.get_text())
                    if htxt:
                        lvl = self._infer_heading_level_from_font_size(el)
                        self._set_heading_level(lvl, htxt)
                        el['data-processed-as-heading'] = 'true'

        # Block-level chunking (route-sensitive)
        BLOCK_TAGS = {
            "h1", "h2", "h3", "h4", "h5", "h6",
            "p",
            "blockquote",
            "li",
            "pre",
            "figure",
            "section",
            "article",
            "div",
            "aside",
            "header",
            "footer",
            "main",
            "span",
            "a",
            "em",
            "strong",
        }
        INLINE_TAGS = {"span", "a", "em", "strong"}
        LEAF_BLOCKERS = list(BLOCK_TAGS - INLINE_TAGS)
        BLOCK_PARENTS = {"p", "li", "blockquote", "pre", "figure"}
        texts_for_doc_hash: List[str] = []
        consumed: set = set()
        # Text nodes that became a paragraph or heading, or were excluded on purpose.
        settled: set = set()
        tables: List[Tuple[Any, int, Dict[str, str]]] = []

        def settle(el) -> None:
            if self.config.extract_tables:
                settled.update(id(s) for s in el.find_all(string=True))

        def flush_element(el, text: str, source_tag: str) -> None:
            consumed.update(
                id(d) for d in el.find_all(BLOCK_TAGS) if not is_heading_tag((d.name or "").lower())
            )
            if flush_paragraph(text, source_tag, self._class_tokens(el), el.get("data-from-table") is not None):
                settle(el)

        for el in body.find_all(BLOCK_TAGS | ({"table"} if self.config.extract_tables else set())):
            if el.name == "table":
                if not el.find_parent("table"):
                    tables.append((el, global_para_id, h_snapshot()))
                continue

            # Check for TOC anchors to update hierarchy (important for single-file EPUBs)
            check_anchor_hierarchy(el)

            tag = (el.name or "").lower()
            if id(el) in consumed:
                continue
            if is_heading_tag(tag):
                settle(el)
                htxt = clean_text(el.get_text())
                if htxt:
                    raw_lvl = heading_level(tag)
                    htxt_cleaned = clean_toc_title(htxt)
                    toc_depth = self.title_to_toc_depth.get((htxt_cleaned or htxt).lower().strip())
                    if toc_depth is not None:
                        target_lvl = min(self.toc_level + toc_depth - 1, 6)
                    else:
                        target_lvl = min(raw_lvl + self.toc_level, 6)
                    if target_lvl > self.toc_level:
                        self._set_heading_level(target_lvl, htxt)
                continue

            if el.get('data-processed-as-heading'):
                settle(el)
                continue

            # prevent double-chunking: skip inline elements if they live inside a block parent
            if tag in INLINE_TAGS and el.find_parent(tuple(BLOCK_PARENTS)):
                continue

            if self._class_denied(el):
                settle(el)
                consumed.update(id(d) for d in el.find_all(BLOCK_TAGS))
                denied_text = clean_text(el.get_text())
                if denied_text:
                    self._record_excluded(denied_text, "class_denylist")
                continue

            if tag == "pre":
                txt = clean_code_text(el.get_text())
            else:
                txt = clean_text(el.get_text())
            if not txt:
                continue

            texts_for_doc_hash.append(txt)

            if self._BaseExtractor__doc_route == "C":
                continue  # fixed windows later

            if tag == "li":
                has_nested_blocks = el.find(['p', 'blockquote', 'pre', 'figure', 'div'])
                if not has_nested_blocks:
                    flush_element(el, f"• {txt}", "li")
            elif tag in {"p", "blockquote", "pre", "figure"}:
                flush_element(el, txt, tag)
            elif tag in {
                "section",
                "article",
                "div",
                "aside",
                "header",
                "footer",
                "main",
                "span",
                "a",
                "em",
                "strong",
            }:
                # Only extract container tags if they're leaf nodes (no nested extractable elements)
                # This prevents extracting wrapper divs/spans that contain nested content
                has_nested_extractables = el.find(LEAF_BLOCKERS)
                if not has_nested_extractables and estimate_word_count(txt) >= max(
                    2 * self.min_paragraph_words, self.min_block_words
                ):
                    flush_element(el, txt, tag)

        # Fixed windows for route C
        fixed_text = " ".join(texts_for_doc_hash)
        if self._BaseExtractor__doc_route == "C" and fixed_text:
            words = fixed_text.split()
            window, overlap = 120, 20
            i = 0
            while i < len(words):
                chunk_words = words[i : i + window]
                if len(chunk_words) >= self.min_paragraph_words:
                    flush_paragraph(" ".join(chunk_words), "fixed_window")
                i += window - overlap

        # Aggressive fallbacks
        if not texts_for_doc_hash:
            doc_text = clean_text(soup.get_text())
            if doc_text:
                texts_for_doc_hash.append(doc_text)
                words = doc_text.split()
                window, overlap = 100, 20
                i = 0
                while i < len(words):
                    chunk_words = words[i : i + window]
                    i += window - overlap
                    if len(chunk_words) >= self.min_paragraph_words:
                        if flush_paragraph(" ".join(chunk_words), "fallback_window"):
                            settle(soup)

        # Check if we extracted any chunks for this document
        # Need to check __raw_chunks since chunks_dict is only populated after parsing
        current_doc_chunks = [
            c.to_dict() if hasattr(c, 'to_dict') else c
            for c in self._BaseExtractor__raw_chunks
            if (c.to_dict() if hasattr(c, 'to_dict') else c).get("chapter_href") == href
        ]

        if not current_doc_chunks:
            for group_tag, txt, nodes in self._fallback_text_groups(body):
                if txt and estimate_word_count(txt) >= max(3, self.min_paragraph_words):
                    if flush_paragraph(txt, f"fallback:{group_tag}"):
                        settled.update(map(id, nodes))

        for table, last_para_id, hierarchy in tables:
            if self._loses_cell_text(table, settled):
                for lines in self._table_passages(table):
                    self._table_units.append(
                        build_unit("\n".join(lines), lines, "table", last_para_id, hierarchy,
                                   f"table{len(self._table_units)}")
                    )

        # Optional debug dump (prefixed with file base)
        if self.debug_dump:
            try:
                os.makedirs("./debug", exist_ok=True)
                file_base = os.path.splitext(os.path.basename(self.source_path))[0]
                raw_txt = clean_text((soup.get_text() or "")[:2000])
                with open(
                    f"./debug/{file_base}_{order_idx:03d}_{os.path.basename(href) or 'doc'}.raw.txt",
                    "w",
                    encoding="utf-8",
                ) as f:
                    f.write(raw_txt)
                from collections import Counter as _C

                tag_counts = _C([el.name.lower() for el in soup.find_all(True)])
                stats = {
                    "file": os.path.basename(self.source_path),
                    "href": href,
                    "order_idx": order_idx,
                    "body_present": bool(soup.find("body")),
                    "total_text_len": len(soup.get_text() or ""),
                    "first_300_text": raw_txt[:300],
                    "tag_counts_top10": dict(tag_counts.most_common(10)),
                    "p_count": len(soup.find_all("p")),
                    "div_count": len(soup.find_all("div")),
                    "li_count": len(soup.find_all("li")),
                    "span_count": len(soup.find_all("span")),
                    "a_count": len(soup.find_all("a")),
                }
                import json
                with open(
                    f"./debug/{file_base}_{order_idx:03d}_{os.path.basename(href) or 'doc'}.stats.json",
                    "w",
                    encoding="utf-8",
                ) as f:
                    f.write(json.dumps(stats, ensure_ascii=False, indent=2))
            except Exception as _e:
                LOGGER.debug("debug dump failed for %s: %s", href, _e)

        return href, global_para_id, " ".join(texts_for_doc_hash)

    def _do_extract_metadata(self) -> Metadata:
        """
        Extract document-level metadata.

        Must be called after parse().

        Args:
            analyzer: Optional analyzer instance for domain-specific enrichment.
                     If None, no domain enrichment is performed.

        Returns:
            Metadata object with all fields populated
        """
        if not self.chunks:
            raise ParseError(self.source_path, "No chunks available. Call parse() first.")

        # Extract base metadata from EPUB
        base_metadata = {
            "title": clean_text(
                self.__book.get_metadata("DC", "title")[0][0]
                if self.__book.get_metadata("DC", "title")
                else ""
            ),
            "author": clean_text(
                self.__book.get_metadata("DC", "creator")[0][0]
                if self.__book.get_metadata("DC", "creator")
                else ""
            ),
            "description": self._clean_description(
                self.__book.get_metadata("DC", "description")[0][0]
                if self.__book.get_metadata("DC", "description")
                else ""
            ),
            "language": clean_text(
                self.__book.get_metadata("DC", "language")[0][0]
                if self.__book.get_metadata("DC", "language")
                else ""
            ),
            "publisher": clean_text(
                self.__book.get_metadata("DC", "publisher")[0][0]
                if self.__book.get_metadata("DC", "publisher")
                else ""
            ),
            "source_identifiers": {"toc_map": self.href_to_toc_title or {}},
            "md_schema_version": MD_SCHEMA_VERSION,
        }

        # Optionally enrich with domain-specific metadata
        if self.analyzer is not None:
            chunks_as_dicts = [c.to_dict() for c in self.chunks]
            full_text = " ".join(ch["text"] for ch in chunks_as_dicts)
            metadata_dict = self.analyzer.enrich_metadata(base_metadata, full_text, chunks_as_dicts)
        else:
            metadata_dict = base_metadata

        # Convert dict to Metadata object
        return Metadata(
            title=metadata_dict.get("title", ""),
            author=metadata_dict.get("author", ""),
            description=metadata_dict.get("description", ""),
            document_type=metadata_dict.get("document_type", ""),
            date_promulgated=metadata_dict.get("date_promulgated", ""),
            subject=metadata_dict.get("subject", []),
            key_themes=metadata_dict.get("key_themes", []),
            related_documents=metadata_dict.get("related_documents", []),
            time_period=metadata_dict.get("time_period", ""),
            geographic_focus=metadata_dict.get("geographic_focus", ""),
            language=metadata_dict.get("language", ""),
            publisher=metadata_dict.get("publisher", ""),
            pages=metadata_dict.get("pages", ""),
            word_count=metadata_dict.get("word_count", ""),
            source_identifiers=metadata_dict.get("source_identifiers", {}),
            md_schema_version=MD_SCHEMA_VERSION,
        )

    def _insert_table_chunks(self) -> None:
        """Place table passages after the chunk holding the paragraph before them.

        They bypass the strategy so that merging and paragraph ids are the same with and without them.
        """
        if not self._table_units:
            return
        paragraphs = [c if isinstance(c, dict) else c.to_dict() for c in self._get_raw_chunks()]
        kept = {id(u) for u in drop_skippable_sections([*paragraphs, *self._table_units])}
        pending = [Chunk(**u) for u in self._table_units if id(u) in kept]

        merged: List[Chunk] = []
        for chunk in self._BaseExtractor__chunks:
            while pending and pending[0].paragraph_id < chunk.paragraph_id:
                merged.append(pending.pop(0))
            merged.append(chunk)
        self._set_chunks(merged + pending)

    def _apply_chunking_strategy(self):
        """
        Apply chunking strategy with EPUB-specific front matter and reference detection.

        Extends base implementation to add front matter and reference detection after noise filtering.
        """
        super()._apply_chunking_strategy()
        self._insert_table_chunks()

        if self.config.detect_front_matter or self.config.detect_references:
            total_chunks = len(self._BaseExtractor__chunks)
            processed = []
            flagged_chunks = []
            filtered_count = 0
            removed_parent_ids = set()

            for chunk in self._BaseExtractor__chunks:
                chunk_dict = chunk.to_dict() if hasattr(chunk, 'to_dict') else chunk
                should_filter = False

                if self.config.detect_front_matter:
                    is_fm, reason = NoiseFilter.is_front_matter(chunk_dict)
                    if is_fm:
                        if self.config.filter_front_matter:
                            should_filter = True
                            flagged_chunks.append((chunk, reason))
                        else:
                            if chunk.quality_flags is None:
                                chunk.quality_flags = []
                            chunk.quality_flags.append(f'likely_noncore_matter_{reason}')

                if self.config.detect_references:
                    text = chunk_dict.get('text', '')
                    has_refs, ref_start, ref_count = NoiseFilter.detect_reference_block(text)
                    if has_refs:
                        if chunk.quality_flags is None:
                            chunk.quality_flags = []
                        chunk.quality_flags.append(f'contains_reference_block_{ref_count}_refs')

                if chunk.parent_chunk_id and chunk.parent_chunk_id in removed_parent_ids:
                    should_filter = True

                if should_filter:
                    filtered_count += 1
                    if getattr(chunk, 'chunk_level', None) == 'parent' and chunk.child_chunk_ids:
                        removed_parent_ids.add(chunk.stable_id)
                else:
                    processed.append(chunk)

            # Safeguard: if >90% would be filtered, skip filtering (likely a TOC mapping bug)
            if filtered_count > 0 and total_chunks > 0:
                filter_ratio = filtered_count / total_chunks
                if filter_ratio > 0.9:
                    LOGGER.warning(
                        "Front matter filter would remove %d/%d chunks (%.0f%%). "
                        "This likely indicates a TOC hierarchy issue. Skipping filter, "
                        "flagging chunks instead.",
                        filtered_count, total_chunks, filter_ratio * 100
                    )
                    # Don't filter, just flag
                    for chunk, reason in flagged_chunks:
                        if chunk.quality_flags is None:
                            chunk.quality_flags = []
                        chunk.quality_flags.append(f'likely_noncore_matter_{reason}')
                    processed = self._BaseExtractor__chunks
                    filtered_count = 0
                else:
                    LOGGER.info("Filtered %d front/back matter chunks", filtered_count)

            self._BaseExtractor__chunks = processed

    def get_output_data(self, analyzer=None) -> Dict[str, Any]:
        """
        Get complete output data structure.

        Overridden to maintain exact backward compatibility with original parser
        which uses dict format for chunks with complex footnote_citations structure.

        Args:
            analyzer: Optional analyzer instance for domain-specific enrichment.
                     If None, no domain enrichment is performed.

        Returns:
            Dictionary with keys: metadata, chunks, extraction_info
        """
        if not self.chunks:
            raise ParseError(self.source_path, "No chunks available. Call parse() first.")
        if self.metadata is None:
            raise RuntimeError("No metadata available. Call extract_metadata() first.")

        # Get the raw metadata dict using CatholicAnalyzer (has footnotes_summary)
        base_metadata = {
            "title": clean_text(
                self.__book.get_metadata("DC", "title")[0][0]
                if self.__book.get_metadata("DC", "title")
                else ""
            ),
            "author": clean_text(
                self.__book.get_metadata("DC", "creator")[0][0]
                if self.__book.get_metadata("DC", "creator")
                else ""
            ),
            "description": self._clean_description(
                self.__book.get_metadata("DC", "description")[0][0]
                if self.__book.get_metadata("DC", "description")
                else ""
            ),
            "language": clean_text(
                self.__book.get_metadata("DC", "language")[0][0]
                if self.__book.get_metadata("DC", "language")
                else ""
            ),
            "publisher": clean_text(
                self.__book.get_metadata("DC", "publisher")[0][0]
                if self.__book.get_metadata("DC", "publisher")
                else ""
            ),
            "source_identifiers": {"toc_map": self.href_to_toc_title or {}},
            "md_schema_version": MD_SCHEMA_VERSION,
        }

        # Optionally enrich with domain-specific metadata
        output_chunks = [c.to_dict() for c in self.chunks]
        if self.analyzer is not None:
            full_text = " ".join(ch["text"] for ch in output_chunks)
            raw_metadata = self.analyzer.enrich_metadata(base_metadata, full_text, output_chunks)
        else:
            raw_metadata = base_metadata

        raw_metadata["provenance"] = self.provenance.to_dict()
        raw_metadata["quality"] = self.quality.to_dict()

        return {
            "metadata": raw_metadata,
            "chunks": output_chunks,
            "extraction_info": {
                "total_paragraphs": len(output_chunks),
                "extraction_date": datetime.now().isoformat(),
                "source_file": os.path.basename(self.source_path),
                "parser_version": PARSER_VERSION,
                "md_schema_version": MD_SCHEMA_VERSION,
                "route": self.route,
                "quality_score": round(self.quality_score, 4),
            },
            "unit_report": self.unit_report,
        }
