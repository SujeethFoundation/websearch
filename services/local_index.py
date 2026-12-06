"""In-process hybrid search over chunks kept in Azure Table Storage.

Every instance loads the chunks from one Table Storage table into memory and answers searches itself, so a search
costs CPU on the instance it runs on and nothing per query.

What is stored, one table row per chunk (PartitionKey = the page id, RowKey = the chunk number, zero padded):
  title, url, domain, concepts   what the filters and the results need
  text                           the chunk text (optional in memory, see LOCAL_INDEX_TEXT_IN_MEMORY)
  vec                            the embedding reduced to one bit per dimension (192 bytes for 1,536 dimensions)
  tid, tcnt                      the chunk's words, as 64-bit hashes and counts, worked out once when the chunk is
                                 written so that loading an instance does not have to read and tokenize every text

How a search works (a hybrid of keywords and vectors):
  1. keep the chunks whose domain is in the list and that carry at least one of the concepts
  2. keyword half: BM25 over the question's words (any word may match), the best 1,000
  3. vector half: the nearest 50 by the 1-bit codes, re-ranked by cosine similarity on smaller copies of the stored vectors (4 bits, first 1,024 dimensions)
  4. merge the two lists by reciprocal rank fusion (1 / (60 + rank)), add the concept and phrase bonuses, and
     return the best few, one per page

A separate small table holds one row with a random version token. Writers change it after they change chunks, and
every instance checks it now and then; a changed token makes the instance rebuild its index in the background and
swap it in. A failed rebuild keeps the index it already has.
"""
import gc
import hashlib
import logging
import random
import re
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from functools import lru_cache

import numpy as np

from services.config import settings
from services.ontology_client import OntologyClient
from services.diagnostics import add_stage as _add_stage


def _lap(name, began):
    """Add the time since `began` to this request's `name` stage; returns the new starting point."""
    now = time.perf_counter()
    _add_stage(name, now - began)
    return now

log = logging.getLogger("sujeeth-web-search.local-index")

FORMAT_VERSION = 1
VECTOR_FIELD = "contentVector"  # the key that carries a chunk's embedding in the documents built by SearchService._search_doc
BM25_K1 = 1.2
BM25_B = 0.75
RRF_K = 60
# In a concept-weights dict, a key that starts with this names a concept the ontology relates to the question, not one
# the question named. Its weight may be negative (rank the page lower). See concept_coverage.
RELATED_PREFIX = "~"
META_PARTITION = "index"
META_ROW = "version"
MAX_TEXT_CHARS = 30000  # a Table Storage string property holds at most 32,768 characters

# Lucene's default English stop words, which the standard analyzer of the search service drops as well.
STOPWORDS = frozenset(
    "a an and are as at be but by for if in into is it no not of on or such that the their then there these they "
    "this to was will with".split()
)
# Words that hold a question together but say nothing about its topic. Two of the question's words are only looked for as
# a phrase when both are outside this list, so "how do" and "do I" can never earn the phrase bonus on a page that merely
# happens to be written as questions and answers.
FUNCTION_WORDS = STOPWORDS | frozenset(
    "about am any been can could did do does from get had has have how i just may me might must my our should so than "
    "those us we what when where which who why would you your describe explain please show tell".split()
)
PHRASE_SPAN = 4  # two of the question's content words make a phrase when at most this many words apart in the question
_TOKEN = re.compile(r"[^\W_]+")  # runs of letters and digits in any script


class LocalIndexReloadSkipped(RuntimeError):
    """An automatic reload was not done because only a current snapshot may be loaded and there is none yet."""


def share_strings(values):
    """The same list with equal strings replaced by one shared object, so the chunks of a page hold their title and url once."""
    seen = {}
    return [seen.setdefault(v, v) for v in values]


def share_lists(values):
    """The same list of lists with equal lists replaced by one shared list (callers only read them)."""
    seen = {}
    out = []
    for v in values:
        key = tuple(v)
        out.append(seen.setdefault(key, v if isinstance(v, list) else list(v)))
    return out


class LocalIndexLoading(RuntimeError):
    """This instance is still loading its first index and LOCAL_INDEX_FAIL_FAST is on: try again in a moment."""


class LocalIndexUnavailable(RuntimeError):
    """The in-memory index is not loaded, is empty, or could not be loaded."""


# ---------------------------------------------------------------------------------------------------------------
# Text and vectors
# ---------------------------------------------------------------------------------------------------------------

def tokens(text, drop_stopwords=True):
    """Lower-cased words, without stop words unless drop_stopwords is False."""
    words = _TOKEN.findall(str(text or "").lower())
    return [t for t in words if t not in STOPWORDS] if drop_stopwords else words


@lru_cache(maxsize=500000)
def term_hash(token):
    """A stable 64-bit number for a word (Python's own hash() changes from run to run)."""
    return int.from_bytes(hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest(), "little")


def query_terms(text):
    """The distinct words of a question, as an array of hashes. Common words are searched for like any other (as the
    standard analyzer does) unless LOCAL_INDEX_STOPWORDS=english."""
    seen = sorted({term_hash(t) for t in tokens(text, settings.local_index_stopwords == "english")})
    return np.array(seen, dtype=np.uint64)


def analyze(title, content, title_weight=3):
    """(hashes, counts) for one chunk as raw bytes: the word hashes in ascending order and how often each occurs.

    Words in the title count title_weight times, like the title boost in the wiki search. Counts stop at 255.
    Every word is kept, common ones too: whether a
    question searches for them is decided when it is asked (LOCAL_INDEX_STOPWORDS), so no rewrite is needed to change it."""
    counts = {}
    for token in tokens(content, False):
        h = term_hash(token)
        counts[h] = counts.get(h, 0) + 1
    for token in tokens(title, False):
        h = term_hash(token)
        counts[h] = counts.get(h, 0) + max(1, int(title_weight))
    ordered = sorted(counts)
    hashes = np.array(ordered, dtype="<u8")
    values = np.array([min(255, counts[h]) for h in ordered], dtype=np.uint8)
    return hashes.tobytes(), values.tobytes()


def quantize_int8(vector):
    """The vector at 8 bits a dimension: scaled so its largest value is 127. Cosine similarity does not depend on a
    vector's overall scale, so the scale is not kept."""
    v = np.asarray(vector, dtype=np.float32)
    peak = float(np.abs(v).max()) if v.size else 0.0
    if peak == 0.0:
        return np.zeros(v.shape, dtype=np.int8).tobytes()
    return np.round(v * (127.0 / peak)).astype(np.int8).tobytes()


def binary_code(vector):
    """One bit per dimension (set when the value is above zero), packed into bytes."""
    return np.packbits(np.asarray(vector, dtype=np.float32) > 0).tobytes()


def _words(codes, nbytes):
    """Rows of packed bits as an (n, words) array of 64-bit integers, padding each row with zero bits."""
    padded = (nbytes + 7) // 8 * 8
    block = np.zeros((len(codes), padded), dtype=np.uint8)
    for i, code in enumerate(codes):
        block[i, :len(code)] = np.frombuffer(code, dtype=np.uint8)
    return np.ascontiguousarray(block).view(np.uint64)


_POP8 = np.array([bin(i).count("1") for i in range(256)], dtype=np.uint8)


def _popcount_rows(words):
    """Number of set bits in each row of a uint64 array."""
    if hasattr(np, "bitwise_count"):
        return np.bitwise_count(words).sum(axis=1, dtype=np.int32)
    return _POP8[words.view(np.uint8)].sum(axis=1, dtype=np.int32)


# ---------------------------------------------------------------------------------------------------------------
# The vectors that re-rank the shortlist
# ---------------------------------------------------------------------------------------------------------------

RESCORE_BLOCK = 4096


def rescore_params(source_dims):
    """(dimensions, bits) the rescoring vectors are held at for stored vectors of `source_dims` dimensions."""
    want = int(settings.local_rescore_dims)
    dims = int(source_dims) if want <= 0 or want >= int(source_dims) else want
    bits = 8 if int(settings.local_rescore_bits) >= 8 else 4
    return dims, bits


def rescore_clip(bits):
    """The clip the packed vectors were made with: LOCAL_RESCORE_CLIP at 4 bits, None at 8 (where it plays no part)."""
    return round(float(settings.local_rescore_clip), 3) if bits == 4 else None


def rescore_width(dims, bits):
    """Bytes one rescoring vector takes."""
    return int(dims) if bits == 8 else (int(dims) + 1) // 2


def pack_rescore(block, dims, bits, clip=None):
    """(packed, norms) for a block of stored int8 vectors, shape (m, source dims).

    The first `dims` dimensions are kept. At 8 bits they are used as stored. At 4 bits each row is rescaled so that
    LOCAL_RESCORE_CLIP root-mean-squares of it fill the range of 7 steps (values beyond that are clipped), rounded, and two
    dimensions go in a byte (each stored as value + 8, so zero is 8). Scaling to the row's largest value instead wastes
    most of the 15 levels on a few outliers and ranks close neighbours noticeably worse. `norms` is the length of the
    vector as it is held (1 for an all-zero row), which is what cosine similarity divides by; a row's overall scale does
    not matter to it."""
    v = np.asarray(block)[:, :dims]
    if bits == 8:
        data = np.ascontiguousarray(v, dtype=np.int8)
        f = data.astype(np.float32)
        norms = np.sqrt((f * f).sum(axis=1))
    else:
        f = v.astype(np.float32)
        ref = (settings.local_rescore_clip if clip is None else clip) * np.sqrt((f * f).mean(axis=1))
        scale = np.where(ref > 0, 7.0 / np.where(ref > 0, ref, 1.0), 0.0).astype(np.float32)
        q = np.clip(np.rint(f * scale[:, None]), -7, 7)
        norms = np.sqrt((q * q).sum(axis=1))
        nib = (q + 8).astype(np.uint8)
        if nib.shape[1] % 2:
            nib = np.concatenate([nib, np.full((nib.shape[0], 1), 8, dtype=np.uint8)], axis=1)
        data = (nib[:, 0::2] << 4) | nib[:, 1::2]
    norms = norms.astype(np.float32)
    norms[norms == 0] = 1.0
    return data, norms


def unpack_rescore(packed, dims, bits):
    """The rows of `packed` as float32, shape (m, dims)."""
    if bits == 8:
        return packed.astype(np.float32)
    out = np.empty((packed.shape[0], packed.shape[1] * 2), dtype=np.float32)
    out[:, 0::2] = (packed >> 4).astype(np.float32) - 8.0
    out[:, 1::2] = (packed & 15).astype(np.float32) - 8.0
    return out[:, :dims]


class RescoreBuilder:
    """Packs stored vectors into the rescoring array one row at a time, in row order, a block at a time, so the full
    8-bit matrix is never held. A row without a vector (empty, or another size) makes the result None: a mix of rows
    with and without vectors would rank some chunks on a different scale from the rest."""

    def __init__(self, n, source_dims):
        self.n, self.source_dims = int(n), int(source_dims)
        self.dims, self.bits = rescore_params(self.source_dims)
        self.data = np.zeros((self.n, rescore_width(self.dims, self.bits)), dtype=np.int8 if self.bits == 8 else np.uint8)
        self.norms = np.ones(self.n, dtype=np.float32)
        self.missing = 0
        self._buf = np.zeros((min(RESCORE_BLOCK, max(1, self.n)), self.source_dims), dtype=np.int8)
        self._fill, self._start = 0, 0

    def add(self, raw):
        """The next row's stored vector (bytes), or None/empty when it has none."""
        if self.missing:
            return
        if raw is None or len(raw) != self.source_dims:
            self.missing += 1
            return
        self._buf[self._fill] = np.frombuffer(raw, dtype=np.int8)
        self._fill += 1
        if self._fill == len(self._buf):
            self._flush()

    def _flush(self):
        if not self._fill:
            return
        packed, norms = pack_rescore(self._buf[:self._fill], self.dims, self.bits)
        end = self._start + self._fill
        self.data[self._start:end], self.norms[self._start:end] = packed, norms
        self._start, self._fill = end, 0

    def finish(self):
        """(data, norms), or (None, None) when any row lacked a vector."""
        if self.missing or self._start + self._fill != self.n:
            return None, None
        self._flush()
        return self.data, self.norms


# ---------------------------------------------------------------------------------------------------------------
# Keyword postings: chunk numbers at 3 bytes each
# ---------------------------------------------------------------------------------------------------------------

POSTING_DOC_BYTES = 3     # a chunk number takes 3 bytes in the postings (up to 16.7 million chunks), not 4


def pack_docs(docs):
    """Chunk numbers (any integer array) as an (m, 3) uint8 array, least significant byte first."""
    a = np.ascontiguousarray(np.asarray(docs), dtype="<u4")
    if a.size and int(a.max()) >= 1 << (8 * POSTING_DOC_BYTES):
        raise ValueError("a chunk number does not fit in 3 bytes: the index is limited to 16.7 million chunks")
    return np.ascontiguousarray(a.view(np.uint8).reshape(-1, 4)[:, :POSTING_DOC_BYTES])


def unpack_docs(packed):
    """Chunk numbers (int64, ready to index with) from a slice of packed postings, shape (m, 3)."""
    p = np.asarray(packed)
    return p[:, 0].astype(np.int64) | (p[:, 1].astype(np.int64) << 8) | (p[:, 2].astype(np.int64) << 16)


def page_key(url):
    """One key for a page however it was reached: no scheme, no leading www., no fragment, no trailing slash, host in
    lower case. https://www.sujeeth.org/circle/ and http://sujeeth.org/circle#top are the same page."""
    text = str(url or "").strip().split("#", 1)[0]
    text = re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", "", text)
    host, slash, rest = text.partition("/")
    host = host.lower()
    if host.startswith("www."):
        host = host[4:]
    return (host + slash + rest).rstrip("/")


def split_chunk_id(chunk_id):
    """('<page id>', number) from '<page id>-<number>'."""
    page_id, _, number = str(chunk_id).rpartition("-")
    if not page_id or not number.isdigit():
        raise ValueError(f"chunk id must look like <page>-<number>: {chunk_id!r}")
    return page_id, int(number)


def chunk_number(chunk_id):
    """The number at the end of a chunk id, or 0 when it has none."""
    try:
        return split_chunk_id(chunk_id)[1]
    except ValueError:
        return 0


# ---------------------------------------------------------------------------------------------------------------
# Chunk ids without a string per chunk
# ---------------------------------------------------------------------------------------------------------------

class ChunkIds:
    """The chunk ids of an index, read like the list of strings they replace (ids[row], len, iteration, index, ==).

    A chunk id is '<page id>-<chunk number>', and an index holds about five chunks a page, so the ids are kept as a table
    of page ids, the page's place in it for each row, and the chunk numbers the index holds anyway: about 2 MB for 95,000
    chunks where the strings took 11 MB. An id is built when something asks for it."""

    def __init__(self, page_ids, id_page, numbers):
        self.page_ids = page_ids
        self.id_page = id_page
        self.numbers = numbers
        self._codes = None

    @classmethod
    def compact(cls, ids):
        """ChunkIds for a list of id strings, or None when some id would not read back exactly (a number with a leading
        zero, no number at all): the caller then keeps the list."""
        ids = list(ids)
        pages, codes = {}, np.empty(len(ids), dtype=np.int32)
        numbers = np.empty(len(ids), dtype=np.int32)
        for row, cid in enumerate(ids):
            page, _, number = str(cid).rpartition("-")
            if not page or not number.isdigit() or (number != "0" and number[0] == "0") or len(number) > 9:
                return None
            codes[row] = pages.setdefault(page, len(pages))
            numbers[row] = int(number)
        return cls(list(pages), codes, numbers)

    def __len__(self):
        return len(self.id_page)

    def __getitem__(self, i):
        if isinstance(i, slice):
            return [self[j] for j in range(*i.indices(len(self)))]
        i = int(i)
        if i < 0:
            i += len(self)
        if not 0 <= i < len(self):
            raise IndexError(i)
        return f"{self.page_ids[self.id_page[i]]}-{int(self.numbers[i])}"

    def __iter__(self):
        page_ids, numbers = self.page_ids, self.numbers.tolist()
        for code, number in zip(self.id_page.tolist(), numbers):
            yield f"{page_ids[code]}-{number}"

    def __contains__(self, value):
        try:
            self.index(value)
            return True
        except ValueError:
            return False

    def index(self, value):
        """The first row with this id (ValueError when there is none), like list.index."""
        if self._codes is None:
            self._codes = {p: c for c, p in enumerate(self.page_ids)}
        page, _, number = str(value).rpartition("-")
        code = self._codes.get(page)
        if code is None or not number.isdigit():
            raise ValueError(value)
        rows = np.flatnonzero((self.id_page == code) & (self.numbers == int(number)))
        if not len(rows) or f"{page}-{int(number)}" != value:
            raise ValueError(value)
        return int(rows[0])

    def __eq__(self, other):
        try:
            return len(other) == len(self) and all(a == b for a, b in zip(self, other))
        except TypeError:
            return NotImplemented

    __hash__ = None

    def total_chars(self):
        """Characters in all the ids together, worked out without making them."""
        lengths = np.fromiter((len(p) for p in self.page_ids), dtype=np.int64, count=len(self.page_ids))
        digits = np.where(self.numbers > 0, np.floor(np.log10(np.maximum(self.numbers, 1))) + 1, 1).astype(np.int64)
        return int(lengths[self.id_page].sum() + digits.sum() + len(self))

    def memory_bytes(self):
        return int(self.id_page.nbytes) + sum(sys.getsizeof(p) for p in self.page_ids) + sys.getsizeof(self.page_ids)


class IdIndex:
    """index.by_id for ChunkIds: the row of a chunk id, found through its page's rows (no dictionary of every id)."""

    def __init__(self, pages, chunk_numbers):
        self._pages = pages
        self._numbers = chunk_numbers

    def _row(self, cid):
        try:
            page, number = split_chunk_id(cid)
        except ValueError:
            return None
        for row in self._pages.get(page) or ():
            if self._numbers[row] == number:
                return row
        return None

    def __contains__(self, cid):
        return self._row(cid) is not None

    def __getitem__(self, cid):
        row = self._row(cid)
        if row is None:
            raise KeyError(cid)
        return row

    def get(self, cid, default=None):
        row = self._row(cid)
        return default if row is None else row

    def __len__(self):
        return sum(len(rows) for rows in self._pages.values())

    def items(self):
        for page, rows in self._pages.items():
            for row in rows:
                yield f"{page}-{int(self._numbers[row])}", row

    def __eq__(self, other):
        if isinstance(other, IdIndex):
            return self._pages == other._pages and np.array_equal(self._numbers, other._numbers)
        if isinstance(other, dict):
            return dict(self.items()) == other
        return NotImplemented

    __hash__ = None


def build_entity(doc_id, title, url, domain, concepts, content, vector, title_weight=None):
    """The table row for one chunk."""
    page_id, number = split_chunk_id(doc_id)
    weight = settings.local_index_title_weight if title_weight is None else title_weight
    tid, tcnt = analyze(title, content, weight)
    return {
        "PartitionKey": page_id,
        "RowKey": str(number).zfill(6),
        "id": str(doc_id),
        "title": str(title or "")[:MAX_TEXT_CHARS],
        "url": str(url or ""),
        "domain": str(domain or "").lower(),
        "concepts": ",".join(str(c) for c in (concepts or [])),
        "text": str(content or "")[:MAX_TEXT_CHARS],
        "vec": binary_code(vector),
        "v8": quantize_int8(vector),
        "tid": tid,
        "tcnt": tcnt,
        "fmt": FORMAT_VERSION,
    }


def entity_from_search_doc(item):
    """The table row for a document built by SearchService._search_doc (it carries the vector)."""
    return build_entity(
        item["id"], item.get("title"), item.get("url"), item.get("domain"), item.get("concepts"),
        item.get("content"), item[VECTOR_FIELD],
    )


def row_from_entity(entity):
    """The dict the index is built from. Binary values may come back as bytes or as a wrapper with a .value."""
    def raw(value):
        value = getattr(value, "value", value)
        return bytes(value) if value is not None else b""

    concepts = [c for c in str(entity.get("concepts") or "").split(",") if c]
    return {
        "id": str(entity.get("id") or f"{entity['PartitionKey']}-{int(entity['RowKey'])}"),
        "title": entity.get("title") or "",
        "url": entity.get("url") or "",
        "domain": str(entity.get("domain") or "").lower(),
        "concepts": concepts,
        "text": entity.get("text"),
        "vec": raw(entity.get("vec")),
        "v8": raw(entity.get("v8")),
        "tid": raw(entity.get("tid")),
        "tcnt": raw(entity.get("tcnt")),
    }


# ---------------------------------------------------------------------------------------------------------------
# The in-memory index
# ---------------------------------------------------------------------------------------------------------------

_UNSET = object()


class QueryWork:
    """What searches for the same question over the same index have in common, worked out at most once.

    Made by LocalIndex.begin() and used by one request on one thread. Each part is worked out the first time a search
    needs it, so a search that does not need a part (no phrase boost, no vector half) never pays for it."""

    def __init__(self, index, terms, qcode, qvec, question=None):
        self.index, self.terms, self.qcode, self.qvec, self.question = index, terms, qcode, qvec, question
        self._keywords = None
        self._phrases = _UNSET
        self._base_rows = None       # the biggest set of chunks whose distances were worked out, ascending
        self._base_distance = None

    def keyword_scores(self):
        """BM25 scores of every chunk for the question's words (read only: do not change the array)."""
        if self._keywords is None:
            self._keywords = self.index.keyword_scores(self.terms)
        return self._keywords

    def phrases(self):
        """The question's neighbouring word pairs, as question_phrases returns them."""
        if self._phrases is _UNSET:
            self._phrases = self.index.question_phrases(self.question)
        return self._phrases

    def distance_for(self, rows, compute):
        """Hamming distance of the question's code to each of `rows` (ascending), the same numbers `compute()` returns.

        The first set asked for is worked out with `compute` and kept. A later set that lies inside it is read from
        it. Any other set is worked out with `compute`."""
        base = self._base_rows
        if base is None:
            self._base_rows, self._base_distance = rows, compute()
            return self._base_distance
        if len(rows) and len(base):
            where = np.minimum(np.searchsorted(base, rows), len(base) - 1)
            if np.array_equal(base[where], rows):
                return self._base_distance[where]
        return compute()


class LocalIndex:
    """An immutable snapshot. Built once from rows, then only read, so any number of searches can use it at once."""

    def __init__(self, rows, keep_text=True, text_skip_domains=()):
        usable = []
        skipped = 0
        width = 0
        for r in rows:
            vec, tid, tcnt = r.get("vec") or b"", r.get("tid") or b"", r.get("tcnt") or b""
            if not vec or len(tid) % 8 or len(tid) // 8 != len(tcnt):
                skipped += 1
                continue
            width = width or len(vec)
            if len(vec) != width:
                skipped += 1
                continue
            usable.append(r)
        if skipped:
            log.warning("Local index: %d row(s) were unusable (missing or inconsistent vector or word data) and were left out", skipped)
        self.skipped = skipped
        n = len(usable)
        self.n = n
        self.ids = ChunkIds.compact(r["id"] for r in usable) or [r["id"] for r in usable]
        self.titles = share_strings(r["title"] for r in usable)
        self.urls = share_strings(r["url"] for r in usable)
        self.concepts = share_lists(list(r["concepts"]) for r in usable)
        # Domains whose chunk text stays in the table (ontology index_policy.text_in_memory is false): their rows get None
        # here and the text of the few chunks a search returns is read from the table. Their vectors and words are
        # in the index like any other domain's, so they are searched the same way.
        self.text_skip_domains = frozenset(str(d).lower() for d in text_skip_domains or ())
        skip = self.text_skip_domains
        self.texts = ([None if r["domain"] in skip else (r.get("text") or "") for r in usable]
                      if keep_text else None)

        # domains and concepts become small integers and bits
        self.domain_names = sorted({r["domain"] for r in usable})
        domain_code = {d: i for i, d in enumerate(self.domain_names)}
        self.domain_codes = np.array([domain_code[r["domain"]] for r in usable], dtype=np.int32)
        # Which page each chunk belongs to (www. and non-www. copies are one page) and its number on that page, so an
        # answer can hold a page a limited number of times and never the same chunk of it twice.
        keys = {}
        self.page_codes = np.fromiter((keys.setdefault(page_key(u), len(keys)) for u in self.urls), dtype=np.int32, count=n)
        if isinstance(self.ids, ChunkIds):
            self.chunk_numbers = self.ids.numbers          # the ids read their numbers from it: one array, not two
        else:
            self.chunk_numbers = np.fromiter((chunk_number(i) for i in self.ids), dtype=np.int32, count=n)
        self.distinct_pages = len(keys)
        self.concept_names = sorted({c.lower() for r in usable for c in r["concepts"]})
        concept_bit = {c: i for i, c in enumerate(self.concept_names)}
        self.concept_words = max(1, (len(self.concept_names) + 63) // 64)
        bits = np.zeros((n, self.concept_words), dtype=np.uint64)
        for row, r in enumerate(usable):
            for c in r["concepts"]:
                b = concept_bit[c.lower()]
                bits[row, b // 64] |= np.uint64(1) << np.uint64(b % 64)
        self.concept_bits = bits

        # vectors
        self.code_bytes = width
        self.codes = _words([r["vec"] for r in usable], width) if n else np.zeros((0, 1), dtype=np.uint64)

        # The vectors that re-rank the shortlist the codes pick, held smaller than they are stored (see rescore_params).
        # All or nothing: a mix of rows with and without vectors would rank some chunks on a different scale from the rest.
        self.rvec, self.rnorm, self.vec_dims = None, None, 0
        self.rescore_dims, self.rescore_bits = 0, 0
        dims = len(usable[0].get("v8") or b"") if n else 0
        self.rows_without_vectors = n - sum(1 for r in usable if dims and len(r.get("v8") or b"") == dims)
        if n and dims and not self.rows_without_vectors and settings.local_rescore:
            builder = RescoreBuilder(n, dims)
            for r in usable:
                builder.add(r["v8"])
            self.rvec, self.rnorm = builder.finish()
            self.vec_dims, self.rescore_dims, self.rescore_bits = dims, builder.dims, builder.bits

        # keyword postings, as a column-compressed matrix: for each word, the chunks that contain it and their weights
        arrays = [np.frombuffer(r["tid"], dtype="<u8") for r in usable]
        counts = [np.frombuffer(r["tcnt"], dtype=np.uint8) for r in usable]
        lengths = np.array([len(a) for a in arrays], dtype=np.int64)
        if n and lengths.sum():
            # Built with in-place arithmetic and each large array dropped as soon as it is not needed, because this is
            # where an instance's memory peaks while the index is built.
            all_hashes = np.concatenate(arrays)
            all_counts = np.concatenate(counts)
            del arrays, counts
            all_docs = np.repeat(np.arange(n, dtype=np.int32), lengths)
            self.vocab, inverse = np.unique(all_hashes, return_inverse=True)
            del all_hashes
            cols = inverse.astype(np.int32)
            del inverse
            df = np.bincount(cols, minlength=len(self.vocab))
            doc_len = np.bincount(all_docs, weights=all_counts, minlength=n)
            avg_len = float(doc_len.mean()) or 1.0
            idf = np.log(1.0 + (n - df + 0.5) / (df + 0.5)).astype(np.float32)
            doc_norm = (BM25_K1 * (1.0 - BM25_B + BM25_B * doc_len / avg_len)).astype(np.float32)
            tf = all_counts.astype(np.float32)
            del all_counts
            weights = tf * np.float32(BM25_K1 + 1.0)
            tf += doc_norm[all_docs]
            weights /= tf
            del tf
            weights *= idf[cols]
            max_df = settings.local_posting_max_df
            if max_df > 0:
                # Words found in more than this share of the chunks barely move a BM25 score and are the biggest
                # postings lists; they get none. Document lengths above were worked out from every word.
                keep = (df <= max(1, int(max_df * n)))[cols]
                if not keep.all():
                    all_docs, weights, cols = all_docs[keep], weights[keep], cols[keep]
                    df = np.bincount(cols, minlength=len(self.vocab))
                del keep
            order = np.argsort(cols, kind="stable")
            del cols
            self.post_docs = pack_docs(all_docs[order])
            del all_docs
            self.post_weights = weights[order].astype(np.dtype(settings.local_posting_weight_dtype), copy=False)
            del weights, order
            self.post_ptr = np.concatenate([[0], np.cumsum(df)]).astype(np.int64)
        else:
            self.vocab = np.zeros(0, dtype=np.uint64)
            self.post_docs = np.zeros((0, POSTING_DOC_BYTES), dtype=np.uint8)
            self.post_weights = np.zeros(0, dtype=np.dtype(settings.local_posting_weight_dtype))
            self.post_ptr = np.zeros(1, dtype=np.int64)

        # Which rows pass a given set of domains and concepts. The same sets come back all the time (the ontology picks
        # them), and a snapshot never changes, so each answer is kept for the life of the snapshot. Bounded.
        self._rows_cache = {}

        self._finish_lookups()

    def _finish_lookups(self):
        """The lookups for reading pages and single chunks, derived from the ids and urls."""
        self._rows_cache = {}
        if isinstance(self.ids, ChunkIds):
            # from the page codes and numbers directly: no string is made for any chunk
            ids = self.ids
            order = np.lexsort((np.arange(len(ids)), ids.numbers, ids.id_page))
            sorted_pages = ids.id_page[order]
            starts = np.concatenate(([0], np.flatnonzero(np.diff(sorted_pages)) + 1)) if len(order) else np.zeros(0, dtype=np.int64)
            ends = np.concatenate((starts[1:], [len(order)])) if len(order) else starts
            by_code = {int(sorted_pages[a]): order[a:z].tolist() for a, z in zip(starts, ends)}
            self.pages = {page: by_code[code] for code, page in enumerate(ids.page_ids) if code in by_code}
            self.by_id = IdIndex(self.pages, self.chunk_numbers)
        else:
            self.by_id = {cid: i for i, cid in enumerate(self.ids)}
            pages = {}
            for i, cid in enumerate(self.ids):
                page_id, number = split_chunk_id(cid)
                pages.setdefault(page_id, []).append((number, i))
            self.pages = {p: [i for _, i in sorted(items)] for p, items in pages.items()}
        by_url = {}
        for page_rows in self.pages.values():
            for i in page_rows:
                by_url.setdefault(self.urls[i], []).append(i)
        self.by_url = by_url

    # -- sizes -----------------------------------------------------------------------------------------------
    def memory_bytes(self):
        arrays = (self.codes, self.concept_bits, self.domain_codes, self.vocab, self.post_docs, self.post_weights, self.post_ptr)
        total = sum(a.nbytes for a in arrays)
        total += (self.rvec.nbytes + self.rnorm.nbytes) if self.rvec is not None else 0
        texts = self.texts
        if texts is None:
            text_bytes = 0
        elif hasattr(texts, "nbytes"):
            text_bytes = texts.nbytes()   # a restored snapshot holds its text as bytes: nothing is decoded to count it
        else:
            text_bytes = sum(len(s) * 2 for s in texts if s)
        ids_chars = self.ids.total_chars() if isinstance(self.ids, ChunkIds) else sum(len(s) for s in self.ids)
        total += text_bytes + ids_chars + sum(len(s) for s in self.urls)
        total += sum(len(s) for s in self.titles)
        return total

    def memory_breakdown(self):
        """Where this index's memory goes, in MB: each numpy array by name, the chunk text, and the Python objects
        (strings, dicts, lists) that memory_bytes() does not see. For diagnosing a process that is larger than the index."""
        mb = lambda b: round(b / 1e6, 2)
        arrays = {}
        for name in ("codes", "concept_bits", "domain_codes", "page_codes", "chunk_numbers", "vocab", "post_docs", "post_weights", "post_ptr", "rvec", "rnorm"):
            a = getattr(self, name, None)
            if a is not None and hasattr(a, "nbytes"):
                arrays[name] = mb(a.nbytes)
        texts = self.texts
        text_mb = 0 if texts is None else (mb(texts.nbytes()) if hasattr(texts, "nbytes") else mb(sum(sys.getsizeof(s) for s in texts if s)))

        def strings(seq):
            seen, total = set(), 0
            for s in seq:
                if id(s) not in seen:
                    seen.add(id(s))
                    total += sys.getsizeof(s)
            return total + sys.getsizeof(seq)

        def lists_total(values):
            return sum(sys.getsizeof(v) for v in values)

        def unique_lists_total(values):
            """Each distinct list object once: chunks share their concept lists, so counting one per chunk overstates it."""
            return sum(sys.getsizeof(v) for v in {id(v): v for v in values}.values())

        ids_mb = mb(self.ids.memory_bytes()) if isinstance(self.ids, ChunkIds) else mb(strings(self.ids))
        objects = {
            "ids": ids_mb, "urls": mb(strings(self.urls)), "titles": mb(strings(self.titles)),
            "concepts": mb(sys.getsizeof(self.concepts) + unique_lists_total(self.concepts) + sum(sys.getsizeof(t) for t in {id(t): t for c in {id(c): c for c in self.concepts}.values() for t in c}.values())),
            "by_id": mb(sys.getsizeof(self.by_id)),
            "pages": mb(sys.getsizeof(self.pages) + lists_total(self.pages.values())),
            "by_url": mb(sys.getsizeof(self.by_url) + lists_total(self.by_url.values())),
        }
        return {"arrays_mb": arrays, "arrays_total_mb": round(sum(arrays.values()), 1), "text_mb": text_mb,
                "python_objects_mb": objects, "python_objects_total_mb": round(sum(objects.values()), 1)}

    # -- filtering -------------------------------------------------------------------------------------------
    def _mask(self, domains, concepts):
        wanted = [self.domain_names.index(d) for d in {str(x).lower() for x in domains or []} if d in self.domain_names]
        if not wanted:
            return np.zeros(self.n, dtype=bool)
        mask = np.isin(self.domain_codes, np.array(wanted, dtype=np.int32))
        query = np.zeros(self.concept_words, dtype=np.uint64)
        known = 0
        for c in {str(x).lower() for x in concepts or []}:
            if c in self.concept_names:
                b = self.concept_names.index(c)
                query[b // 64] |= np.uint64(1) << np.uint64(b % 64)
                known += 1
        if not known:
            return np.zeros(self.n, dtype=bool)
        return mask & ((self.concept_bits & query) != 0).any(axis=1)

    ROWS_CACHE_MAX = 64

    def _rows(self, domains, concepts):
        """The positions of the chunks that pass the filters, as int32 (kept per snapshot)."""
        key = (frozenset(str(d).lower() for d in domains or []), frozenset(str(c).lower() for c in concepts or []))
        rows = self._rows_cache.get(key)
        if rows is None:
            rows = np.flatnonzero(self._mask(domains, concepts)).astype(np.int32)
            if len(self._rows_cache) < self.ROWS_CACHE_MAX:
                self._rows_cache[key] = rows
        return rows

    # -- the two halves ----------------------------------------------------------------------------------------
    @staticmethod
    def _top(values, count, largest):
        """Positions of the count best values, best first. Equal values are taken in position order, so the answer
        never depends on how the partition happened to fall."""
        n = len(values)
        if n == 0:
            return np.zeros(0, dtype=np.int64)
        key = -values if largest else values
        if n <= count:
            chosen = np.arange(n)
        else:
            edge = np.partition(key, count - 1)[count - 1]
            better = np.flatnonzero(key < edge)
            tied = np.flatnonzero(key == edge)[: count - len(better)]
            chosen = np.concatenate([better, tied])
        return chosen[np.lexsort((chosen, key[chosen]))]

    def keyword_scores(self, terms):
        """BM25 score of every chunk for these word hashes (a chunk matches when it has any of them)."""
        scores = np.zeros(self.n, dtype=np.float32)
        if len(terms) and len(self.vocab):
            pos = np.searchsorted(self.vocab, terms)
            inside = pos < len(self.vocab)
            pos, wanted = pos[inside], terms[inside]
            for p in pos[self.vocab[pos] == wanted]:
                a, z = self.post_ptr[p], self.post_ptr[p + 1]
                scores[unpack_docs(self.post_docs[a:z])] += self.post_weights[a:z]
        return scores

    def _query_vector(self, qvec):
        """(the question's vector cut to the dimensions the index rescores on, its length)."""
        q = np.frombuffer(qvec, dtype=np.int8)[:self.rescore_dims].astype(np.float32)
        return q, float(np.sqrt((q * q).sum())) or 1.0

    def _similarity(self, rows, q, norm):
        """Cosine similarity of the question to each of `rows` on the rescoring vectors."""
        return (unpack_rescore(self.rvec[rows], self.rescore_dims, self.rescore_bits) @ q) / (self.rnorm[rows] * norm)

    def vector_ranking(self, rows, qcode, qvec, count, pool=None, distance=None):
        """The `count` best of `rows` for a question, best first, as row numbers.

        The 1-bit codes pick a shortlist of `pool` chunks (all of them when fewer pass the filters); the shortlist is
        then ranked by cosine similarity on the rescoring vectors. Without a question vector, or without vectors in the
        index, the codes alone rank (Hamming distance, which has many ties and ranks close neighbours poorly).

        `distance`, when given, is QueryWork.distance_for: it supplies the Hamming distances of `rows` (reusing what an
        earlier search for the same question already worked out) and is called with a function that works them out."""
        pool = pool or settings.local_rescore_pool
        query = _words([qcode[: self.code_bytes].ljust(self.code_bytes, b"\0")], self.code_bytes)[0]

        def hamming(chosen):
            compute = lambda: _popcount_rows(self.codes[chosen] ^ query)
            return distance(chosen, compute) if distance is not None else compute()

        if qvec is not None and self.rvec is not None and len(qvec) == self.vec_dims:
            if len(rows) > max(pool, count):
                shortlist = rows[self._top(hamming(rows), max(pool, count), False)]
            else:
                shortlist = rows
            q, norm = self._query_vector(qvec)
            similarity = self._similarity(shortlist, q, norm)
            return [int(shortlist[i]) for i in self._top(similarity, count, True)]
        return [int(rows[pos]) for pos in self._top(hamming(rows), count, False)]

    def concept_coverage(self, rows, concept_weights):
        """For each of `rows`, the share of the weighted concepts it is tagged with.

        The question's own concepts give a share from 0 to 1. A key that starts with RELATED_PREFIX is a concept the
        ontology relates to the question: its weight is added to the share as it stands when the chunk carries the
        concept (positive lifts the chunk, negative lowers it), so it never changes what the question's own concepts
        are worth. Without any concept of the question's own there is nothing to measure against, and every share is 0."""
        total = sum(w for c, w in concept_weights.items() if w > 0 and not str(c).startswith(RELATED_PREFIX))
        cover = np.zeros(len(rows), dtype=np.float64)
        if total <= 0 or not len(rows):
            return cover
        related = np.zeros(len(rows), dtype=np.float64)
        bits = self.concept_bits[rows]
        for concept, weight in concept_weights.items():
            c = str(concept).lower()
            is_related = c.startswith(RELATED_PREFIX)
            if is_related:
                c = c[len(RELATED_PREFIX):]
            if (not is_related and weight <= 0) or not weight or c not in self.concept_names:
                continue
            b = self.concept_names.index(c)
            carried = ((bits[:, b // 64] >> np.uint64(b % 64)) & np.uint64(1)).astype(np.float64)
            if is_related:
                related += weight * carried
            else:
                cover += weight * carried
        return cover / total + related

    def term_idf(self, word):
        """(idf, chunks that have the word) for one lower-case word."""
        df = 0
        if len(self.vocab):
            h = np.uint64(term_hash(word))
            p = int(np.searchsorted(self.vocab, h))
            if p < len(self.vocab) and self.vocab[p] == h:
                df = int(self.post_ptr[p + 1] - self.post_ptr[p])
        return float(np.log(1.0 + (self.n - df + 0.5) / (df + 0.5))), df

    def question_phrases(self, question):
        """[(phrase, weight), ...]: for each two content words that follow each other in the question (function words
        between them allowed, at most PHRASE_SPAN words apart), the question's own wording from the first to the second:
        "reach out to a professional" gives "reach out" and "out to a professional". Function words are never an end of
        a phrase, so "how do" and "do i" are not looked for. A phrase weighs what the commoner of its two content words
        weighs. Phrases with a word no chunk has are left out: nothing can hold them."""
        words = tokens(question, False)
        content = [i for i, w in enumerate(words) if w not in FUNCTION_WORDS and (len(w) > 1 or w.isdigit())]
        seen, out = set(), []
        for i, j in zip(content, content[1:]):
            phrase = " ".join(words[i:j + 1])
            if words[i] == words[j] or j - i > PHRASE_SPAN or phrase in seen:
                continue
            seen.add(phrase)
            (ia, da), (ib, db) = self.term_idf(words[i]), self.term_idf(words[j])
            if da and db:
                out.append((phrase, min(ia, ib)))
        return out

    def phrase_share(self, row, phrases):
        """The weighted share (0 to 1) of the question's word pairs that this chunk's title or text holds side by side."""
        total = sum(w for _, w in phrases)
        if total <= 0 or self.texts is None or self.texts[row] is None:
            return 0.0  # no text in memory for this chunk, so no phrase bonus (see text_skip_domains)
        hay = (self.titles[row] + " \n " + self.texts[row]).lower()
        found = sum(w for phrase, w in phrases if phrase in hay or phrase.replace(" ", "-") in hay)
        return found / total

    def search(self, terms, qcode, domains, concepts, candidates=50, limit=5, qvec=None, text_candidates=None,
               concept_weights=None, concept_boost=0.0, max_per_page=0, question=None, phrase_boost=0.0, phrase_pool=100,
               unique_pages=False):
        """(hits, matching) where hits is [(row, score), ...] best first and matching counts the chunks that passed
        the filters. qcode may be None, which leaves out the vector half (keyword only). qvec is the question's 8-bit
        vector; with it (and vectors in the index) the vector half is re-ranked by cosine similarity. `candidates` is how
        many vector results enter the rank fusion, `text_candidates` (default the same) how many keyword results do.

        Two things go beyond that fusion, both off by default here. concept_weights ({concept: weight}, the concepts the
        question itself named) with concept_boost adds to each candidate concept_boost * (share of those concepts the
        chunk is tagged with) on the scale of a first place in one list. max_per_page prefers at most that many chunks of
        one page (further chunks of a page are used only when too few pages matched to fill the answer), and never
        returns the same chunk of a page twice (the www. and non-www. copies of a page are one page). question (its text)
        with phrase_boost adds, for the best phrase_pool candidates, phrase_boost * (share of the question's neighbouring
        word pairs the chunk holds side by side), on the same scale."""
        rows, ordered, _ = self._rank(terms, qcode, domains, concepts, candidates, qvec, text_candidates,
                                      concept_weights, concept_boost, question, phrase_boost, phrase_pool)
        return self._pick(ordered, limit, max_per_page, unique_pages), int(len(rows))

    def _rank(self, terms, qcode, domains, concepts, candidates, qvec, text_candidates, concept_weights, concept_boost,
              question=None, phrase_boost=0.0, phrase_pool=100, work=None):
        """(rows that pass the filters, [(row, score), ...] every candidate best first, parts) where parts holds each
        candidate's 0-based place in the keyword list and the vector list, its share of the question's concepts and
        its share of the question's word pairs."""
        parts = {"keyword": {}, "vector": {}, "share": {}, "phrase": {}, "phrases": []}
        if not self.n:
            return np.zeros(0, dtype=np.int64), [], parts
        rows = self._rows(domains, concepts)
        if not len(rows):
            return rows, [], parts
        fused = {}
        clock = time.perf_counter()
        scores = (work.keyword_scores() if work is not None else self.keyword_scores(terms))[rows]
        hit = np.flatnonzero(scores > 0)
        for rank, pos in enumerate(self._top(scores[hit], text_candidates or candidates, True)):
            row = int(rows[hit[pos]])
            parts["keyword"][row] = rank
            fused[row] = fused.get(row, 0.0) + 1.0 / (RRF_K + rank + 1)
        clock = _lap("keyword", clock)
        if qcode is not None and self.code_bytes:
            ranked = self.vector_ranking(rows, qcode, qvec, candidates, distance=work.distance_for if work is not None else None)
            for rank, row in enumerate(ranked):
                parts["vector"][row] = rank
                fused[row] = fused.get(row, 0.0) + 1.0 / (RRF_K + rank + 1)
            clock = _lap("vector", clock)
        if concept_weights and concept_boost > 0 and fused:
            cand = np.fromiter(fused.keys(), dtype=np.int64, count=len(fused))
            for row, share in zip(cand.tolist(), self.concept_coverage(cand, concept_weights).tolist()):
                if share:
                    parts["share"][row] = share
                    fused[row] += concept_boost * share / (RRF_K + 1)
            clock = _lap("concept", clock)
        if question and phrase_boost > 0 and fused and self.texts is not None:
            phrases = work.phrases() if work is not None else self.question_phrases(question)
            parts["phrases"] = phrases
            if phrases:
                best = sorted(fused.items(), key=lambda kv: (-kv[1], kv[0]))[:max(1, int(phrase_pool))]
                for row, _ in best:
                    share = self.phrase_share(row, phrases)
                    if share:
                        parts["phrase"][row] = share
                        fused[row] += phrase_boost * share / (RRF_K + 1)
            clock = _lap("phrase", clock)
        ordered = sorted(fused.items(), key=lambda kv: (-kv[1], kv[0]))
        _lap("sort", clock)
        return rows, ordered, parts

    def _pick(self, ordered, limit, max_per_page, unique=False):
        """The answer from the ranked candidates: the best `limit`, preferring at most max_per_page chunks of a page.
        With unique, each page appears once, as its best chunk, and the answer is shorter than `limit` when fewer pages
        match (the www. and bare copies of an address are one page)."""
        if unique:
            kept, seen = [], set()
            for row, score in ordered:
                page = int(self.page_codes[row])
                if page in seen:
                    continue
                seen.add(page)
                kept.append((row, score))
                if len(kept) >= limit:
                    break
            return kept
        if max_per_page <= 0:
            return ordered[:limit]
        kept, spare, per_page, seen = [], [], {}, set()
        for row, score in ordered:
            page = int(self.page_codes[row])
            chunk = (page, int(self.chunk_numbers[row]))
            if chunk in seen:
                continue                      # the same chunk of the same page (its www. copy): never twice
            seen.add(chunk)
            if per_page.get(page, 0) >= max_per_page:
                if len(spare) < limit:
                    spare.append((row, score))
                continue
            per_page[page] = per_page.get(page, 0) + 1
            kept.append((row, score))
            if len(kept) >= limit:
                break
        if len(kept) < limit:
            # Too few pages matched to fill the answer: give the remaining places to further chunks of the same pages,
            # so the limit only ever trades a repeat for another page, never for an empty place.
            kept = sorted(kept + spare[: limit - len(kept)], key=lambda kv: (-kv[1], kv[0]))
        return kept

    def begin(self, terms, qcode, qvec, question=None):
        """The workspace several searches for one question share (see QueryWork)."""
        return QueryWork(self, terms, qcode, qvec, question)

    def search_many(self, work, jobs):
        """Several searches for one question in one pass: what they have in common is worked out once.

        Each job is a dict of what differs between the searches: domains, concepts, candidates, limit and, optionally,
        text_candidates, concept_weights, concept_boost, max_per_page, phrase_boost, phrase_pool and unique_pages (the
        arguments of search()). Returns one entry per job, in order: exactly what search() returns for it, (hits,
        matching), or the exception that job raised, so one failing job does not stop the others.

        Shared: the keyword scores of every chunk, the question's word pairs, and the Hamming distances of the codes
        (worked out once for the biggest set of chunks and read from there for the smaller sets inside it)."""
        sizes = [len(self._rows(job["domains"], job["concepts"])) if self.n else 0 for job in jobs]
        out = [None] * len(jobs)
        for i in sorted(range(len(jobs)), key=lambda k: (-sizes[k], k)):   # the biggest set first: it is the base for the rest
            job = jobs[i]
            try:
                rows, ordered, _ = self._rank(
                    work.terms, work.qcode, job["domains"], job["concepts"], job["candidates"], work.qvec,
                    job.get("text_candidates"), job.get("concept_weights"), job.get("concept_boost", 0.0),
                    work.question, job.get("phrase_boost", 0.0), job.get("phrase_pool", 100), work=work)
                out[i] = (self._pick(ordered, job["limit"], job.get("max_per_page", 0), job.get("unique_pages", False)),
                          int(len(rows)))
            except Exception as exc:
                out[i] = exc
        return out

    def _vector_closeness(self, rows, qcode, qvec, block=4096):
        """How close every one of `rows` is to the question (higher is closer): cosine on the rescoring vectors when the
        index has them, else minus the Hamming distance of the codes. Worked out a block at a time to stay small."""
        if qvec is not None and self.rvec is not None and len(qvec) == self.vec_dims:
            q, norm = self._query_vector(qvec)
            out = np.empty(len(rows), dtype=np.float32)
            for start in range(0, len(rows), block):
                part = rows[start:start + block]
                out[start:start + block] = self._similarity(part, q, norm)
            return out
        query = _words([qcode[: self.code_bytes].ljust(self.code_bytes, b"\0")], self.code_bytes)[0]
        return -_popcount_rows(self.codes[rows] ^ query).astype(np.float32)

    def explain(self, terms, qcode, domains, concepts, expect, candidates=50, limit=5, qvec=None, text_candidates=None,
                concept_weights=None, concept_boost=0.0, max_per_page=0, max_chunks=6, question=None, phrase_boost=0.0,
                phrase_pool=100, unique_pages=False):
        """Why a search ranks as it does, and where the page it should have found stands.

        expect is a list of pieces of URL. Returns the answer with each result's place in the keyword list and the vector
        list and its concept share, and for the expected page: how many of its chunks are in the index, how many pass
        the filters (with the tags and domain of some that do not), and for its best chunks their place among all
        candidates, in the keyword list and in the vector list, counted over every chunk that passes the filters, not
        only the ones that entered the fusion."""
        rows, ordered, parts = self._rank(terms, qcode, domains, concepts, candidates, qvec, text_candidates,
                                          concept_weights, concept_boost, question, phrase_boost, phrase_pool)
        by_chunk = {row: i for i, (row, _) in enumerate(ordered)}     # place among all candidate chunks
        if unique_pages:
            # Places among pages, as in the answer: only a page's best chunk has one, the page's other chunks sit behind it.
            position, page_place = {}, {}
            for row, _ in ordered:
                page = int(self.page_codes[row])
                if page not in page_place:
                    page_place[page] = len(page_place)
                    position[row] = page_place[page]
        else:
            position = dict(by_chunk)
            page_place = {}
        phrases = parts["phrases"] or (self.question_phrases(question) if question and self.texts is not None else [])
        score = dict(ordered)
        share_all = {}

        def describe(row, deep=None):
            row = int(row)
            if row not in share_all and concept_weights:
                share_all[row] = float(self.concept_coverage(np.array([row]), concept_weights)[0])
            out = {"chunk": self.ids[row], "title": self.titles[row], "url": self.urls[row],
                   "domain": self.domain_names[self.domain_codes[row]], "tags": list(self.concepts[row]),
                   "position": position[row] + 1 if row in position else None,
                   "page_position": (page_place[int(self.page_codes[row])] + 1 if int(self.page_codes[row]) in page_place else None)
                   if unique_pages else (position[row] + 1 if row in position else None),
                   "score": round(score[row], 6) if row in score else None,
                   "keyword_rank": parts["keyword"][row] + 1 if row in parts["keyword"] else None,
                   "vector_rank": parts["vector"][row] + 1 if row in parts["vector"] else None,
                   "concept_share": round(share_all.get(row, 0.0), 3),
                   # the share of the question's word pairs the chunk holds; "counted" says whether it earned the bonus
                   "phrase_share": round(self.phrase_share(row, phrases), 3) if phrases else 0.0,
                   "phrase_counted": row in parts["phrase"]}
            if deep:
                out.update(deep.get(row, {}))
            return out

        answer = [describe(row) for row, _ in self._pick(ordered, limit, max_per_page, unique_pages)]
        pieces = [str(e).lower() for e in (expect or []) if str(e).strip()]
        wanted = [i for i, url in enumerate(self.urls) if any(p in url.lower() for p in pieces)] if pieces else []
        passing = set(int(r) for r in rows.tolist())
        inside = [i for i in wanted if i in passing]
        outside = [i for i in wanted if i not in passing]
        deep = {}
        if inside and len(rows):
            # Places over every chunk that passes the filters, so a chunk that missed the fusion still shows how far off it is.
            where = {int(r): pos for pos, r in enumerate(rows.tolist())}
            kscores = self.keyword_scores(terms)[rows]
            korder = np.argsort(-kscores, kind="stable")
            kplace = np.empty(len(rows), dtype=np.int64)
            kplace[korder] = np.arange(len(rows))
            vplace = None
            if qcode is not None and self.code_bytes:
                closeness = self._vector_closeness(rows, qcode, qvec)
                vorder = np.argsort(-closeness, kind="stable")
                vplace = {int(rows[p]): i for i, p in enumerate(vorder.tolist())}
            for i in inside:
                pos = where[i]
                deep[i] = {"keyword_rank_all": int(kplace[pos]) + 1 if kscores[pos] > 0 else None,
                           "vector_rank_all": vplace[i] + 1 if vplace is not None and i in vplace else None}
        inside.sort(key=lambda i: (by_chunk.get(i, 10 ** 9), deep.get(i, {}).get("vector_rank_all") or 10 ** 9))
        chunks_inside, pages_in_index = len(inside), len({int(self.page_codes[i]) for i in wanted})
        pages_inside = len({int(self.page_codes[i]) for i in inside})
        others = {}
        if unique_pages:
            # Each expected page once, as its best chunk, with how many more chunks of it there are.
            best_of, count_of = {}, {}
            for i in inside:
                page = int(self.page_codes[i])
                count_of[page] = count_of.get(page, 0) + 1
                best_of.setdefault(page, i)
            inside = list(best_of.values())
            others = {best_of[page]: count_of[page] - 1 for page in best_of}
        want_domains = {str(d).lower() for d in domains or []}
        want_concepts = {str(c).lower() for c in concepts or []}

        def why_not(row):
            domain = self.domain_names[self.domain_codes[row]]
            tags = list(self.concepts[row])
            reasons = []
            if domain not in want_domains:
                reasons.append("its domain is not one the ontology chose for this question")
            if not want_concepts & {t.lower() for t in tags}:
                reasons.append("it carries none of the question's concepts")
            return {"chunk": self.ids[row], "url": self.urls[row], "domain": domain, "tags": tags, "why": "; ".join(reasons)}

        return {
            "passing_filters": int(len(rows)), "candidates": len(ordered), "answer": answer,
            "phrases": [{"phrase": p, "weight": round(w, 2)} for p, w in sorted(phrases, key=lambda pw: -pw[1])],
            "expected": {"pieces": pieces, "chunks_in_index": len(wanted), "chunks_passing_filters": chunks_inside,
                         "pages_in_index": pages_in_index, "pages_passing_filters": pages_inside,
                         "best": [{**describe(i, deep), "other_chunks": others.get(i, 0)} for i in inside[:max_chunks]],
                         "filtered_out": [why_not(i) for i in outside[:max_chunks]]},
        }

    # -- reading pages -----------------------------------------------------------------------------------------
    def row_dict(self, i):
        return {"id": self.ids[i], "title": self.titles[i], "url": self.urls[i],
                "domain": self.domain_names[self.domain_codes[i]], "concepts": list(self.concepts[i])}


# ---------------------------------------------------------------------------------------------------------------
# Table Storage
# ---------------------------------------------------------------------------------------------------------------

class LocalIndexStore:
    """Reads and writes the chunk table and the version row. Takes table clients so tests can pass fakes."""

    def __init__(self, chunks=None, meta=None, connection_string=None, table_name=None):
        if chunks is None:
            from azure.core.exceptions import ResourceExistsError
            from azure.data.tables import TableServiceClient
            service = TableServiceClient.from_connection_string(connection_string or settings.local_index_connection)
            name = table_name or settings.local_index_table
            chunks = service.get_table_client(name)
            meta = service.get_table_client(name + "meta")
            for table in (chunks, meta):
                try:
                    table.create_table()
                except ResourceExistsError:
                    pass  # any other failure (credentials, network) must show, not surface later as a missing table
        self.chunks = chunks
        self.meta = meta

    # -- writing ---------------------------------------------------------------------------------------------
    def upsert_entities(self, entities, workers=4):
        """Write rows, one transaction per page (a transaction holds up to 100 rows of one partition)."""
        by_page = {}
        for e in entities:
            by_page.setdefault(e["PartitionKey"], []).append(e)
        jobs = []
        for page_rows in by_page.values():
            for start in range(0, len(page_rows), 100):
                jobs.append(page_rows[start:start + 100])
        if not jobs:
            return 0
        if workers > 1 and len(jobs) > 1:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=min(workers, len(jobs))) as pool:
                list(pool.map(self._write_group, jobs))
        else:
            for job in jobs:
                self._write_group(job)
        return len(entities)

    @staticmethod
    def _replace():
        try:
            from azure.data.tables import UpdateMode
            return UpdateMode.REPLACE
        except Exception:
            return "replace"

    def _write_group(self, group):
        mode = self._replace()
        try:
            self.chunks.submit_transaction([("upsert", e, {"mode": mode}) for e in group])
        except Exception:
            log.debug("Batch write failed; writing the rows one at a time", exc_info=True)
            for e in group:
                self.chunks.upsert_entity(e, mode=mode)

    def delete_ids(self, ids):
        """Delete chunks by id. An id that is not there is not an error."""
        by_page = {}
        for chunk_id in ids:
            try:
                page_id, number = split_chunk_id(chunk_id)
            except ValueError:
                continue
            by_page.setdefault(page_id, []).append(str(number).zfill(6))
        removed = 0
        for page_id, row_keys in by_page.items():
            for start in range(0, len(row_keys), 100):
                group = row_keys[start:start + 100]
                try:
                    self.chunks.submit_transaction([("delete", {"PartitionKey": page_id, "RowKey": rk}) for rk in group])
                except Exception:
                    for rk in group:
                        try:
                            self.chunks.delete_entity(page_id, rk)
                        except Exception:
                            pass  # not there
                removed += len(group)
        return removed

    def page_ids(self, page_id):
        """The ids of every stored chunk of one page."""
        rows = self.chunks.query_entities(f"PartitionKey eq '{page_id}'", select=["id", "RowKey"])
        return [str(r.get("id") or f"{page_id}-{int(r['RowKey'])}") for r in rows]

    def existing_ids(self, ids):
        """Which of these chunk ids are in the table (one keys-only query per page)."""
        by_page = {}
        for chunk_id in ids:
            try:
                page_id, number = split_chunk_id(chunk_id)
            except ValueError:
                continue
            by_page.setdefault(page_id, set()).add(str(number).zfill(6))
        found = set()
        for page_id, wanted in by_page.items():
            rows = self.chunks.query_entities(f"PartitionKey eq '{page_id}'", select=["RowKey"])
            for row in rows:
                if row["RowKey"] in wanted:
                    found.add(f"{page_id}-{int(row['RowKey'])}")
        return found

    def counts_by_domain(self):
        """{domain: chunks} for everything the table holds, in one keys-and-domains scan (no text)."""
        counts = {}
        for entity in self.chunks.list_entities(select=["domain"], results_per_page=1000):
            domain = str(entity.get("domain") or "").lower()
            counts[domain] = counts.get(domain, 0) + 1
        return counts

    def count(self, domain=None):
        """How many chunks the table holds (for one domain, when given). Reads keys and domains only, no text."""
        want = str(domain).strip().lower() if domain else None
        total = 0
        for entity in self.chunks.list_entities(select=["domain"], results_per_page=1000):
            if want is None or str(entity.get("domain") or "").lower() == want:
                total += 1
        return total

    def get_text(self, chunk_id):
        page_id, number = split_chunk_id(chunk_id)
        try:
            entity = self.chunks.get_entity(page_id, str(number).zfill(6), select=["text"])
        except Exception:
            return None
        return entity.get("text")

    # -- the version row -----------------------------------------------------------------------------------------
    def bump_version(self):
        token = uuid.uuid4().hex
        self.meta.upsert_entity({"PartitionKey": META_PARTITION, "RowKey": META_ROW, "token": token,
                                 "updated": datetime.now(timezone.utc).isoformat()}, mode=self._replace())
        return token

    def get_version(self):
        try:
            return self.meta.get_entity(META_PARTITION, META_ROW).get("token")
        except Exception:
            return None

    # -- reading everything ----------------------------------------------------------------------------------
    def scan(self, keep_text=True, text_skip_domains=()):
        """Every row, as the table returns it. With keep_text the rows carry their text, except those of
        text_skip_domains: the table is read twice, once for the other domains with the text column and once for these
        without it, so their text never crosses the wire at all."""
        select = ["id", "title", "url", "domain", "concepts", "vec", "tid", "tcnt"] + (["v8"] if settings.local_rescore else [])
        skip = sorted({str(d).lower() for d in text_skip_domains or () if d})
        yield from self.scan_columns(select, keep_text, skip, bool(keep_text and skip))

    def scan_columns(self, select, with_text, text_skip=(), split=False):
        """Rows with only the `select` columns (and text when with_text). With split, the table is read as two queries,
        the domains outside text_skip first (carrying the text) and then those inside, which is the order scan() uses; the
        lean index build reads the table twice and needs both reads in one order."""
        select = list(select)
        skip = sorted({str(d).lower() for d in text_skip or () if d})
        if not split or not skip:
            yield from self.chunks.list_entities(select=select + (["text"] if with_text else []), results_per_page=1000)
            return
        params = {f"d{i}": d for i, d in enumerate(skip)}
        others = " and ".join(f"domain ne @d{i}" for i in range(len(skip)))
        these = " or ".join(f"domain eq @d{i}" for i in range(len(skip)))
        yield from self.chunks.query_entities(query_filter=others, select=select + (["text"] if with_text else []),
                                              parameters=params, results_per_page=1000)
        yield from self.chunks.query_entities(query_filter=these, select=select, parameters=params,
                                              results_per_page=1000)


# ---------------------------------------------------------------------------------------------------------------
# Loading, refreshing and counting
# ---------------------------------------------------------------------------------------------------------------

def release_memory():
    """After a rebuild, hand freed memory back to the operating system (Python keeps it otherwise)."""
    gc.collect()
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass  # not Linux, or no glibc: nothing to do


def process_memory_detail(trim=False):
    """Where the process's resident memory sits (Linux): anonymous (heap, arrays) against file-backed (libraries, mapped
    files), the peak, and the thread count. With trim=True it hands freed heap back first and reports before and after,
    which shows how much of the process is memory Python and malloc were holding but not using."""
    def read():
        out = {}
        try:
            with open("/proc/self/smaps_rollup", encoding="utf-8") as handle:
                for line in handle:
                    key = line.split(":")[0]
                    if key in ("Rss", "Pss", "Anonymous", "Shared_Clean", "Private_Clean", "Private_Dirty", "Swap"):
                        out[key.lower() + "_mb"] = round(int(line.split()[1]) / 1024)
            with open("/proc/self/status", encoding="utf-8") as handle:
                for line in handle:
                    if line.startswith("VmHWM:"):
                        out["peak_rss_mb"] = round(int(line.split()[1]) / 1024)
                    elif line.startswith("Threads:"):
                        out["threads"] = int(line.split()[1])
        except Exception:
            pass
        return out
    detail = read()
    if trim:
        release_memory()
        after = read()
        detail["after_trim"] = after
        if "rss_mb" in detail and "rss_mb" in after:
            detail["trim_freed_mb"] = detail["rss_mb"] - after["rss_mb"]
    return detail


def process_memory_mb():
    """The process's resident memory, from /proc (Linux), or None."""
    try:
        with open("/proc/self/status", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024)
    except Exception:
        return None
    return None


class LocalIndexManager:
    """Owns the index this instance searches. The first search waits for the load; later ones never do."""

    FAILURE_COOLDOWN_SECONDS = 15.0

    def __init__(self, store=None, text_skip_provider=None, snapshot_store=None):
        self._store = store
        self._snapshots = snapshot_store        # services.index_snapshot.SnapshotStore; resolved from settings when None
        self._snapshots_resolved = snapshot_store is not None
        self._snapshot_lock = threading.Lock()  # one snapshot upload at a time on this instance
        self._text_skip_provider = text_skip_provider  # () -> domains whose text stays in the table; default: the ontology
        self._ontology = None
        self._text_skip = frozenset()
        self._index = None
        self._contents = None
        self._version = None
        self._loaded_at = float("-inf")
        self._last_check = float("-inf")
        self._failed_at = 0.0
        self._load_lock = threading.Lock()
        self._first_load_start = threading.Lock()   # guards starting the background first load (fail-fast mode)
        self._first_load_thread = None
        self._checking = threading.Lock()
        self._reload_not_before = None   # monotonic time before which a changed table does not trigger a reload (jitter)
        self._skip_logged = None         # the last "reload skipped" message, so it is logged once, not every poll
        self.on_swap = None  # called after a rebuilt index replaces the old one (the search service clears its answers)
        self.stats = {"loads": 0, "load_seconds": None, "build_seconds": None, "last_error": None, "searches": 0,
                      "embed_ms_total": 0.0, "search_ms_total": 0.0, "keyword_only": 0, "rescored": 0,
                      "source": None, "snapshot_seconds": None, "snapshot_skipped": None, "snapshot_error": None,
                      "snapshot_published": None}
        self._stats_lock = threading.Lock()

    @property
    def enabled(self):
        return self._store is not None or bool(settings.local_index_connection)

    def store(self):
        if self._store is None:
            self._store = LocalIndexStore()
        return self._store

    def _current_text_skip(self, fallback=None):
        """Domains whose chunk text is not held in memory: those the ontology marks index_policy.text_in_memory = false.
        When the ontology cannot be read, the set this instance already uses stays in force; on the first load that is
        `fallback` (the set a snapshot was built with) when given, otherwise none."""
        if not settings.local_index_text_in_memory:
            return frozenset()  # no text in memory for anyone
        try:
            provider = self._text_skip_provider
            if provider is None:
                if not settings.ontology_api_url:
                    return self._text_skip
                self._ontology = self._ontology or OntologyClient()
                provider = self._ontology.text_cold_domains
            return frozenset(str(d).lower() for d in provider())
        except Exception as exc:
            kept = self._text_skip or frozenset(fallback or ())
            log.warning("Local index: could not read which domains keep their text out of memory (%s); keeping %s",
                        exc, sorted(kept) or "all text in memory")
            return kept

    # -- using the index -----------------------------------------------------------------------------------------
    def current(self):
        index = self._index
        if index is None:
            if settings.local_index_fail_fast:
                # Only an instance that holds the index answers searches. A request never loads it itself, however early
                # it arrives (it could reach here before the preload thread has taken the load lock): it makes sure the
                # load is running in the background and is refused at once, so it can be tried again on another instance.
                self._start_first_load()
                if self._failed_at and time.monotonic() - self._failed_at < self.FAILURE_COOLDOWN_SECONDS:
                    raise LocalIndexUnavailable(self.stats["last_error"] or "the local index could not be loaded")
                raise LocalIndexLoading("the local index is still loading on this instance")
            self._load_first()
            index = self._index
            if index is None:
                raise LocalIndexUnavailable(self.stats["last_error"] or "the local index is not loaded")
        else:
            self._maybe_refresh()
        return index

    def load_first(self):
        """Load the index now and wait for it, if this instance does not hold one. Used by the preload thread."""
        if self._index is None:
            self._load_first()

    def _start_first_load(self):
        """Start the first load on a background thread unless it is already running, or has just failed (then the cooldown
        applies, as for a waiting search). Never waits for the load."""
        with self._first_load_start:
            if self._index is not None or self._load_lock.locked():
                return
            thread = self._first_load_thread
            if thread is not None and thread.is_alive():
                return
            if self._failed_at and time.monotonic() - self._failed_at < self.FAILURE_COOLDOWN_SECONDS:
                return
            self._first_load_thread = threading.Thread(target=self._first_load_in_background, name="local-index-first-load",
                                                       daemon=True)
            self._first_load_thread.start()

    def _first_load_in_background(self):
        try:
            self._load_first()
        except Exception:
            pass   # _load_first has recorded and logged the failure; searches report it

    def _load_first(self):
        with self._load_lock:
            if self._index is not None:
                return
            if time.monotonic() - self._failed_at < self.FAILURE_COOLDOWN_SECONDS and self._failed_at:
                raise LocalIndexUnavailable(self.stats["last_error"] or "the local index could not be loaded")
            log.info("Local index load started, process %s MB", process_memory_mb())
            try:
                self._reload_locked(allow_scan=not settings.local_index_snapshot_only)
            except Exception as exc:
                self._failed_at = time.monotonic()
                self.stats["last_error"] = f"{type(exc).__name__}: {exc}"[:300]
                log.warning("Local index could not be loaded: %s", self.stats["last_error"])
                raise LocalIndexUnavailable(self.stats["last_error"]) from exc

    def _drop_index(self):
        """Free the index this instance holds, so a reload does not hold two at once. Searches meanwhile wait for the
        load lock, or fail fast (LOCAL_INDEX_FAIL_FAST)."""
        self._index, self._version = None, None
        release_memory()

    def _reload_locked(self, use_snapshot=True, publish=None, allow_scan=True, drop_old=False):
        """Build the index and swap it in. From the prebuilt snapshot when one is current, else from the table.
        publish: None saves a snapshot after a table build when INDEX_SNAPSHOT_AUTOBUILD is on (in the background);
        True saves one now and waits (the snapshot route).
        allow_scan=False refuses a table scan (raises LocalIndexReloadSkipped when no current snapshot can be read), because
        a scan peaks far above a small instance's memory. drop_old frees the old index just before a snapshot load."""
        began = time.perf_counter()
        store = self.store()
        version = store.get_version()  # read first: a write during the scan then shows up as a newer token
        keep_text = settings.local_index_text_in_memory
        index, skip, source, rows = None, None, "table", None
        read_done = {}
        if use_snapshot:
            loaded = self._load_from_snapshot(version, keep_text, drop_old=drop_old)
            if loaded:
                index, skip = loaded
                source = "snapshot"
        if index is None and not allow_scan:
            reason = self.stats.get("snapshot_error") or self.stats.get("snapshot_skipped") or "no snapshot"
            raise LocalIndexReloadSkipped(f"no current snapshot to load ({reason}); build one with tools/build_snapshot.py "
                                          "or POST /api/index/snapshot")
        if index is None and settings.local_index_lean_build:
            skip = self._current_text_skip()
            if drop_old:
                self._drop_index()     # a lean build is sized for one index in memory, not two
            from services.lean_index import build_lean
            index = build_lean(store, keep_text, skip)
            read_done["t"] = time.perf_counter()
        elif index is None:
            skip = self._current_text_skip()
            rows = (row_from_entity(e) for e in store.scan(keep_text, skip))

            def counting():
                for r in rows:
                    yield r
                read_done["t"] = time.perf_counter()

            index = LocalIndex(counting(), keep_text=keep_text, text_skip_domains=skip)
        if not index.n:
            raise LocalIndexUnavailable("the local index table is empty; run the backfill first")
        now = time.perf_counter()
        self._index, self._version, self._loaded_at = index, version, time.monotonic()
        self._text_skip = skip
        if self.on_swap:
            try:
                self.on_swap()
            except Exception:
                log.warning("on_swap callback failed", exc_info=True)
        del rows
        release_memory()
        self.stats["loads"] += 1
        self.stats["source"] = source
        self.stats["load_seconds"] = round(now - began, 2)
        self.stats["build_seconds"] = round(now - read_done.get("t", began), 2) if source == "table" else None
        self.stats["last_error"] = None
        log.info("Local index loaded from the %s: %d chunks, %d pages, %.1f MB, %.1f s, process %s MB", source, index.n,
                 len(index.pages), index.memory_bytes() / 1e6, now - began, process_memory_mb())
        if source == "table" and version and (publish or (publish is None and settings.index_snapshot_autobuild)):
            if publish:
                self._publish_snapshot(index, version, skip, force=True)
            else:
                threading.Thread(target=self._publish_snapshot, args=(index, version, skip),
                                 name="index-snapshot-publish", daemon=True).start()

    # -- the prebuilt snapshot -----------------------------------------------------------------------------------
    def _snapshot_store(self):
        if not settings.index_snapshot_enabled:
            return None
        if not self._snapshots_resolved:
            self._snapshots_resolved = True
            try:
                from services.index_snapshot import SnapshotStore
                self._snapshots = SnapshotStore.from_settings()
            except Exception:
                log.warning("Index snapshots are unavailable", exc_info=True)
                self._snapshots = None
        return self._snapshots

    def _load_from_snapshot(self, version, keep_text, drop_old=False):
        """(index, text_skip) from the current snapshot, or None when there is none or it cannot stand in for a scan.
        Never raises: whatever goes wrong, the caller scans the table."""
        snaps = self._snapshot_store()
        if snaps is None:
            return None
        from services import index_snapshot
        began = time.perf_counter()
        try:
            manifest = snaps.read_manifest()
            if manifest is None:
                self.stats["snapshot_skipped"] = "no snapshot has been published yet"
                return None
            skip = self._current_text_skip(fallback=frozenset(manifest.get("text_skip") or ()))
            usable, why = index_snapshot.compatible(manifest, version=version, keep_text=keep_text, text_skip=skip,
                                                    rescore=settings.local_rescore)
            if not usable:
                self.stats["snapshot_skipped"] = why
                log.info("Index snapshot not used: %s", why)
                return None
            if drop_old:
                self._drop_index()
            index = snaps.load(manifest, LocalIndex, keep_text=keep_text, text_skip=skip, rescore=settings.local_rescore)
        except Exception as exc:
            self.stats["snapshot_error"] = f"{type(exc).__name__}: {exc}"[:300]
            log.warning("Index snapshot could not be used, scanning the table instead: %s", self.stats["snapshot_error"])
            return None
        self.stats["snapshot_skipped"] = None
        self.stats["snapshot_error"] = None
        self.stats["snapshot_seconds"] = round(time.perf_counter() - began, 2)
        return index, skip

    def _publish_snapshot(self, index, version, skip, force=False):
        """Save this instance's freshly built index as the snapshot the other instances read. Never raises."""
        snaps = self._snapshot_store()
        if snaps is None:
            return None
        began = time.perf_counter()
        with self._snapshot_lock:
            try:
                manifest = snaps.publish(index, version, skip, force=force)
            except Exception as exc:
                self.stats["snapshot_error"] = f"{type(exc).__name__}: {exc}"[:300]
                log.warning("Index snapshot could not be saved: %s", self.stats["snapshot_error"])
                return None
        if manifest:
            self.stats["snapshot_published"] = {"version": manifest["version"], "at": manifest["built_at"],
                                                "seconds": round(time.perf_counter() - began, 1)}
            log.info("Index snapshot saved: %d chunks, %.1f s", manifest["scalars"]["n"], time.perf_counter() - began)
        return manifest

    def snapshot_status(self):
        """What this instance did with snapshots, and what the container holds now."""
        out = dict(self.describe()["snapshot"])
        snaps = self._snapshot_store()
        out["configured"] = snaps is not None
        if snaps is not None:
            try:
                m = snaps.read_manifest()
                out["current"] = None if m is None else {
                    "version": m["version"], "build": m["build"], "built_at": m["built_at"], "chunks": m["scalars"]["n"],
                    "megabytes": round(sum(a["bytes"] for a in m["arrays"].values()) / 1e6, 1),
                    "text_not_in_memory_domains": m["text_skip"], "has_rescoring_vectors": m["has_rvec"], "rescore_bits": m["scalars"].get("rescore_bits"), "rescore_dims": m["scalars"].get("rescore_dims"),
                    "matches_table": m["version"] == self.store().get_version()}
            except Exception as exc:
                out["current_error"] = f"{type(exc).__name__}: {exc}"[:300]
        return out

    def reload(self, use_snapshot=True, publish=None):
        """Rebuild now, on this instance, and wait for it. Used by the reload route and the preload.
        use_snapshot=False reads the table even when a snapshot is current; publish=True then saves a new snapshot."""
        with self._load_lock:
            self._reload_locked(use_snapshot=use_snapshot, publish=publish, drop_old=settings.local_index_drop_before_reload)

    def _maybe_refresh(self):
        now = time.monotonic()
        if now - self._last_check < settings.local_index_poll_seconds or not self._checking.acquire(blocking=False):
            return
        self._last_check = now

        def work():
            try:
                token = self.store().get_version()
                skip = self._current_text_skip()  # an ontology change to which domains keep their text out reloads too
                due = now - self._loaded_at >= settings.local_index_min_reload_seconds
                changed = bool(token and token != self._version) or skip != self._text_skip
                if not changed:
                    self._reload_not_before = None
                    return
                # Wait a random while after first seeing a change, so instances that see it together do not reload together.
                jitter = settings.local_index_reload_jitter_seconds
                if jitter and self._reload_not_before is None:
                    self._reload_not_before = now + random.uniform(0, jitter)
                    log.info("Index changed; this instance reloads in about %.0f s", self._reload_not_before - now)
                if self._reload_not_before is not None and now < self._reload_not_before:
                    return
                if due and self._load_lock.acquire(blocking=False):
                    try:
                        snapshot_only = settings.local_index_snapshot_only
                        self._reload_locked(allow_scan=not snapshot_only,
                                            drop_old=settings.local_index_drop_before_reload)
                        self._reload_not_before = None
                    finally:
                        self._load_lock.release()
            except LocalIndexReloadSkipped as exc:
                self.stats["last_error"] = str(exc)[:300]
                if self._skip_logged != str(exc):
                    self._skip_logged = str(exc)
                    log.info("Index reload skipped; the earlier index stays in use: %s", exc)
            except Exception as exc:
                self.stats["last_error"] = f"{type(exc).__name__}: {exc}"[:300]
                log.warning("Local index refresh failed; the earlier index stays in use: %s", self.stats["last_error"])
            finally:
                self._checking.release()

        threading.Thread(target=work, name="local-index-refresh", daemon=True).start()

    # -- numbers for /health -----------------------------------------------------------------------------------
    def record_search(self, embed_ms, search_ms, keyword_only=False, rescored=False):
        with self._stats_lock:
            self.stats["searches"] += 1
            if rescored:
                self.stats["rescored"] += 1
            self.stats["embed_ms_total"] += embed_ms
            self.stats["search_ms_total"] += search_ms
            if keyword_only:
                self.stats["keyword_only"] += 1

    def contents(self, top_tags=30):
        """What the loaded index holds, for /health: chunks and pages per domain, chunks per ontology tag and the untagged
        chunks. Read from this instance's in-memory index only (it never loads or scans the table), and kept until the
        index is replaced, so a health poll costs nothing after the first."""
        index = self._index
        if index is None:
            return None
        cached = self._contents
        if cached is not None and cached[0] is index and cached[1] == top_tags:
            return cached[2]
        tags, untagged = {}, 0
        for concepts in index.concepts:
            if not concepts:
                untagged += 1
            for c in concepts:
                tags[c] = tags.get(c, 0) + 1
        domains = []
        for code, name in enumerate(index.domain_names):
            mask = index.domain_codes == code
            domains.append({"domain": name, "chunks": int(mask.sum()),
                            "pages": int(len(set(index.page_codes[mask].tolist())))})
        domains.sort(key=lambda d: (-d["chunks"], d["domain"]))
        ranked = sorted(tags.items(), key=lambda kv: (-kv[1], kv[0]))
        out = {
            "chunks": int(index.n),
            "pages": len(index.pages),
            "untagged_chunks": untagged,
            "tag_count": len(tags),
            "tags": [{"tag": k, "chunks": v} for k, v in ranked[:max(1, int(top_tags))]],
            "domains": domains,
        }
        self._contents = (index, top_tags, out)
        return out

    def describe(self):
        index = self._index
        s = self.stats
        n = max(1, s["searches"])
        return {
            "enabled": self.enabled,
            "loaded": index is not None,
            "chunks": index.n if index else 0,
            "pages": len(index.pages) if index else 0,
            "skipped_rows": index.skipped if index else 0,
            "memory_mb": round(index.memory_bytes() / 1e6, 1) if index else 0,
            "process_memory_mb": process_memory_mb(),
            "process": process_memory_detail(),
            "text_in_memory": settings.local_index_text_in_memory,
            "text_not_in_memory_domains": sorted(self._text_skip),
            "load_source": s["source"],
            "snapshot": {"enabled": bool(settings.index_snapshot_enabled), "load_seconds": s["snapshot_seconds"],
                         "not_used_because": s["snapshot_skipped"], "error": s["snapshot_error"],
                         "published": s["snapshot_published"]},
            "version": self._version,
            "age_seconds": round(time.monotonic() - self._loaded_at) if index else None,
            "loads": s["loads"],
            "load_seconds": s["load_seconds"],
            "build_seconds": s["build_seconds"],
            "searches": s["searches"],
            "avg_embed_ms": round(s["embed_ms_total"] / n, 1) if s["searches"] else None,
            "avg_search_ms": round(s["search_ms_total"] / n, 2) if s["searches"] else None,
            "keyword_only_searches": s["keyword_only"],
            "rescoring": {
                "enabled": settings.local_rescore,
                "active": bool(index is not None and index.rvec is not None),
                "rows_without_vectors": index.rows_without_vectors if index else None,
                "pool": settings.local_rescore_pool,
                "bits": index.rescore_bits if index is not None and index.rvec is not None else None,
                "dims": index.rescore_dims if index is not None and index.rvec is not None else None,
                "rescored_searches": s["rescored"],
            },
            "last_error": s["last_error"],
        }
