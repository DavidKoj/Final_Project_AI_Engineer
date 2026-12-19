"""Policy knowledge base: the club policy PDF, split into quotable sentences and embedded into ChromaDB.

Extraction understands the PDF's structure: headings become the context line of each chunk, every
table row becomes one self-describing line ("Class: Zumba · Days & Time: Fri, 10:00 · ..."), and
body text is split into whole sentences. A chunk is one heading line plus whole sentences, one per
line, so the answer step can quote any sentence word for word.

The collection stores the PDF's SHA-256 in its metadata; the backend checks it at start-up and
rebuilds the collection only when the file changed.
"""

import hashlib
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import chromadb
import pdfplumber
from langchain_ollama import OllamaEmbeddings

from app.config import settings

logger = logging.getLogger(__name__)

_STOP_WORDS = frozenset(
    "a about an and any are as at be been but by can could did do does for from get had has have how i if in into is "
    "it its may me might must my no not of on or our please should so some than that the then there these this those "
    "to up was we were what when where which who why will with would yes you your".split()
)
_RRF_K = 60  # the usual reciprocal-rank-fusion constant


def keywords(text: str) -> set[str]:
    """Content words of a text, lower-cased, with a plural 's' removed ("classes" -> "classe", "caps" -> "cap")."""
    words = [word for word in re.findall(r"[a-z0-9]+", text.lower()) if len(word) > 2 and word not in _STOP_WORDS]
    return {word[:-1] if word.endswith("s") and not word.endswith("ss") and len(word) > 3 else word for word in words}


def fuse_rankings(question: str, by_meaning: list[str]) -> list[str]:
    """Re-rank passages (given in embedding order) by fusing in how many of the question's keywords each one has."""
    wanted = keywords(question)
    matches = {doc: len(wanted & keywords(doc)) for doc in by_meaning}
    by_keyword = sorted((doc for doc in by_meaning if matches[doc]), key=lambda doc: -matches[doc])  # stable: ties keep meaning order
    keyword_rank = {doc: rank for rank, doc in enumerate(by_keyword)}

    def score(item: tuple[int, str]) -> float:
        """The reciprocal-rank-fusion score of a chunk: its meaning rank plus its keyword rank, if it has one."""
        rank, doc = item
        return 1 / (_RRF_K + rank) + (1 / (_RRF_K + keyword_rank[doc]) if doc in keyword_rank else 0)

    return [doc for _, doc in sorted(enumerate(by_meaning), key=score, reverse=True)]


HEADING_MARK = "## "
_BULLETS = ("•", "(cid:127)")  # the bullet glyph, as text or as an unmapped font code
_FOOTER = re.compile(r"Page \d+ of \d+$")
_NUMBERED_HEADING = re.compile(r"^\d+\.\s+")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z])")


@dataclass
class Line:
    """One line of a page, in reading order: a heading, body text or a table (its rows)."""

    top: float
    text: str = ""
    heading: bool = False
    rows: tuple[tuple[str, ...], ...] = ()


@dataclass
class Section:
    """A titled section of the policy PDF and its sentences."""
    title: str
    page: int
    sentences: list[str]


def sentences(text: str) -> list[str]:
    """Split a paragraph into whole sentences."""
    return [part.strip() for part in _SENTENCE_END.split(text) if part.strip()]


def table_lines(rows: Iterable[Iterable[str]]) -> list[str]:
    """Each table row as one line that names its columns: 'Header: value · Header: value'."""
    header, *body = [[" ".join((cell or "").split()) for cell in row] for row in rows]
    return [" · ".join(f"{name}: {value}" for name, value in zip(header, row) if value) for row in body]


def sections(pages: Iterable[list[Line]]) -> list[Section]:
    """Group the lines of all pages into sections of whole sentences (text before the first numbered heading is the cover)."""
    result: list[Section] = []
    chapter, block = None, []

    def flush():
        """Move the collected paragraph lines into the current section as sentences."""
        if block and result:
            result[-1].sentences += sentences(" ".join(block))
        block.clear()

    for page_number, lines in enumerate(pages, start=1):
        for line in lines:
            if line.heading:
                flush()
                if _NUMBERED_HEADING.match(line.text):
                    chapter = _NUMBERED_HEADING.sub("", line.text)
                    result.append(Section(chapter, page_number, []))
                elif chapter:
                    result.append(Section(f"{chapter} — {line.text}", page_number, []))
            elif line.rows:
                flush()
                if result:
                    result[-1].sentences += table_lines(line.rows)
            elif line.text.startswith(_BULLETS):
                flush()
                block.append(line.text.removeprefix("•").removeprefix("(cid:127)").strip())
            else:
                block.append(line.text)
    flush()
    return [section for section in result if section.sentences]


def chunks(all_sections: Iterable[Section], size: int) -> tuple[list[str], list[int]]:
    """Pack each section's sentences into chunks of at most `size` characters, each starting with its heading line."""
    texts, pages = [], []
    for section in all_sections:
        current: list[str] = []
        for sentence in section.sentences:
            if current and sum(len(each) + 1 for each in current + [sentence]) > size:
                texts.append("\n".join([HEADING_MARK + section.title, *current]))
                pages.append(section.page)
                current = []
            current.append(sentence)
        texts.append("\n".join([HEADING_MARK + section.title, *current]))
        pages.append(section.page)
    return texts, pages


def read_pdf(path: Path) -> list[list[Line]]:
    """The lines of each page in reading order; tables are found and kept apart from the text around them."""
    pages = []
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            tables = page.find_tables()
            text_area = page
            for found in tables:
                text_area = text_area.outside_bbox(found.bbox)
            lines = [Line(top=found.bbox[1], rows=tuple(map(tuple, found.extract()))) for found in tables]
            for text_line in text_area.extract_text_lines(return_chars=True):
                text = text_line["text"].strip()
                if not text or _FOOTER.search(text):
                    continue
                fonts = {char["fontname"] for char in text_line["chars"] if char["text"].strip()}
                lines.append(Line(top=text_line["top"], text=text, heading=all("Helvetica" in font for font in fonts)))
            pages.append(sorted(lines, key=lambda line: line.top))
    return pages


class PolicyKnowledgeBase:
    """The policy PDF indexed in ChromaDB, with hybrid (meaning + keyword) search."""

    def __init__(self):
        """Prepare the embedding model and the path of the policy PDF."""
        self._embeddings = OllamaEmbeddings(base_url=settings.ollama_base_url, model=settings.ollama_embed_model)
        self._pdf = Path(settings.policy_pdf_path)

    def _client(self):
        """An HTTP client of the ChromaDB server."""
        return chromadb.HttpClient(host=settings.chroma_host, port=settings.chroma_port)

    def ensure_indexed(self) -> bool:
        """(Re)build the collection when the PDF changed. Returns True when it was rebuilt."""
        if not self._pdf.exists():
            logger.warning("Policy PDF not found at %s", self._pdf)
            return False
        digest = hashlib.sha256(self._pdf.read_bytes()).hexdigest()
        client = self._client()
        try:
            collection = client.get_collection(settings.chroma_collection, embedding_function=None)
        except Exception:  # the collection does not exist yet
            collection = None
        if collection is not None:
            if (collection.metadata or {}).get("source_sha256") == digest and collection.count():
                return False
            client.delete_collection(settings.chroma_collection)
        chunks, pages = self._chunks()
        collection = client.create_collection(
            settings.chroma_collection, metadata={"source_sha256": digest}, embedding_function=None
        )
        collection.add(
            ids=[f"chunk-{i}" for i in range(len(chunks))],
            documents=chunks,
            embeddings=self._embeddings.embed_documents(chunks),
            metadatas=[{"page": page} for page in pages],
        )
        logger.info("Indexed %d policy chunks from %s", len(chunks), self._pdf)
        return True

    def search(self, question: str) -> list[str]:
        """Return the policy passages most relevant to the question (hybrid search).

        The embedding ranking is fused with a keyword ranking (reciprocal rank fusion), so a passage
        that names the asked term ("swim cap", "towel") is found even when its embedding ranks it low.
        The policy is small, so every passage is ranked.
        """
        collection = self._client().get_collection(settings.chroma_collection, embedding_function=None)
        result = collection.query(query_embeddings=[self._embeddings.embed_query(question)], n_results=collection.count())
        by_meaning = [doc for doc in (result.get("documents") or [[]])[0] if doc and doc.strip()]
        return fuse_rankings(question, by_meaning)[: settings.rag_top_k]

    def _chunks(self) -> tuple[list[str], list[int]]:
        """The PDF split into chunks, with the page number of each chunk."""
        return chunks(sections(read_pdf(self._pdf)), settings.rag_chunk_size)
