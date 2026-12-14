"""Agent part: fax images. Kroll stores script images / inbound fax attachments in several formats (TIFF, PDF, JPEG,
zlib/gzip blobs); this finds them and turns every page into a compressed JPEG for the cloud (fax_page_urls, max 8 pages)."""
from __future__ import annotations
import base64
import gzip
import io
import logging
import logging.handlers
import zlib
from typing import Any, Dict, List, Optional


# ---------------------------------------------------------------------------
# Fax image reader (Kroll ScriptImage / ScriptImageContent -> compressed JPEG)
# ---------------------------------------------------------------------------

img_log = logging.getLogger("pharmflow.images")

IMAGE_TABLE_CANDIDATES = [
    ("dbo.RxScriptImage", "Id", "ImageData"),
    ("dbo.RxScriptImage", "ID", "ImageData"),
    ("dbo.ScriptImage", "Id", "ImageData"),
    ("dbo.ScriptImage", "ID", "Data"),
    ("dbo.PendingRxImage", "Id", "ImageData"),
    ("dbo.Image", "Id", "ImageData"),
]


def _pdf_first_page(raw: bytes):
    """Kroll sometimes stores the fax as a PDF blob. Needs `pip install pypdfium2` (optional)."""
    try:
        import pypdfium2 as pdfium  # type: ignore
    except ImportError:
        img_log.warning("Script image is a PDF; install pypdfium2 (pip install pypdfium2) to read it")
        return None
    try:
        pdf = pdfium.PdfDocument(raw)
        return pdf[0].render(scale=2.2).to_pil()
    except Exception as exc:
        img_log.warning("PDF render failed: %s", exc)
        return None


def _try_pil_jpeg(raw: bytes, max_side: int = 1600, quality: int = 72) -> Optional[bytes]:
    try:
        from PIL import Image  # type: ignore
    except ImportError:
        return None
    try:
        if raw[:4] == b"%PDF":
            img = _pdf_first_page(raw)
            if img is None:
                return None
        else:
            img = Image.open(io.BytesIO(raw))  # multi-page TIFF: first page
        img = img.convert("RGB")
        w, h = img.size
        scale = min(1.0, max_side / max(w, h))
        if scale < 1.0:
            img = img.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=quality, optimize=True)
        return out.getvalue()
    except Exception as exc:
        img_log.warning("PIL compress failed: %s", exc)
        return None


FAX_MAX_PAGES = 8                 # pages of one inbound fax sent to the cloud (OCR + review screen)
FAX_PAGES_B64_BUDGET = 3_400_000  # all pages together must fit one Vercel request (4.5 MB limit)


def _page_images(raw: bytes) -> List[Any]:
    """Every page of one fax file as PIL images: multi-page TIFF frames, PDF pages, else the one picture."""
    from PIL import Image, ImageSequence  # type: ignore
    if raw[:4] == b"%PDF":
        try:
            import pypdfium2 as pdfium  # type: ignore
        except ImportError:
            first = _pdf_first_page(raw)
            return [first] if first is not None else []
        pdf = pdfium.PdfDocument(raw)
        return [pdf[i].render(scale=2.2).to_pil() for i in range(min(len(pdf), FAX_MAX_PAGES))]
    img = Image.open(io.BytesIO(raw))
    pages = []
    for frame in ImageSequence.Iterator(img):
        pages.append(frame.copy())
        if len(pages) >= FAX_MAX_PAGES:
            break
    return pages


def _jpeg_data_url(img: Any, max_side: int, quality: int) -> str:
    from PIL import Image  # type: ignore
    img = img.convert("RGB")
    w, h = img.size
    scale = min(1.0, max_side / max(w, h))
    if scale < 1.0:
        img = img.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=quality, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode("ascii")


def fax_page_urls(raws: List[bytes]) -> List[str]:
    """All pages of a fax (every attachment, every page in it) as JPEG data URLs, in order, small enough for one request.
    Falls back to the first page only when PIL is missing."""
    pages: List[Any] = []
    try:
        for raw in raws:
            pages.extend(_page_images(raw))
    except ImportError:
        first = bytes_to_data_url(raws[0]) if raws else None
        return [first] if first else []
    except Exception as exc:  # noqa: BLE001
        img_log.warning("Could not split the fax into pages (%s): sending the first page only", exc)
        first = bytes_to_data_url(raws[0]) if raws else None
        return [first] if first else []
    pages = pages[:FAX_MAX_PAGES]
    urls: List[str] = []
    for max_side, quality in ((1600, 72), (1300, 60), (1100, 50)):
        urls = [_jpeg_data_url(p, max_side, quality) for p in pages]
        if sum(len(u) for u in urls) <= FAX_PAGES_B64_BUDGET:
            return urls
    kept: List[str] = []
    total = 0
    for u in urls:                                       # still too big: as many pages as fit, in order
        if total + len(u) > FAX_PAGES_B64_BUDGET:
            break
        kept.append(u)
        total += len(u)
    img_log.warning("Fax has %d pages; only the first %d fit in one upload", len(urls), len(kept))
    return kept


def bytes_to_data_url(raw: bytes, max_b64_chars: int = 2_800_000) -> Optional[str]:
    if not raw:
        return None
    jpeg = _try_pil_jpeg(raw)
    if jpeg is None:
        if raw[:3] == b"\xff\xd8\xff":
            jpeg = raw
        else:
            img_log.warning("No PIL and not JPEG — cannot attach ScriptImage (%d bytes)", len(raw))
            return None
    b64 = base64.b64encode(jpeg).decode("ascii")
    if len(b64) > max_b64_chars:
        jpeg2 = _try_pil_jpeg(raw, max_side=1200, quality=55)
        if jpeg2:
            b64 = base64.b64encode(jpeg2).decode("ascii")
        if len(b64) > max_b64_chars:
            img_log.warning("ScriptImage still too large after compress (%d b64 chars) — skip", len(b64))
            return None
    return f"data:image/jpeg;base64,{b64}"


_AUTO: Dict[str, Any] = {"hit": None, "warned": False}
_MAGIC = (b"\xff\xd8\xff", b"\x89PNG", b"II*\x00", b"MM\x00*", b"%PDF", b"GIF8")
_GOOD = ("image", "scan", "script", "fax")
_OK = ("doc", "pic", "attach", "rx")
_BAD = ("sign", "logo", "photo", "audit", "log", "thumb", "icon", "label", "avatar")


def _q(name: str) -> str:
    return "[" + str(name).replace("]", "]]") + "]"


def _score(*names: str) -> int:
    text = " ".join(names).lower()
    return 3 * sum(k in text for k in _GOOD) + sum(k in text for k in _OK) - 4 * sum(k in text for k in _BAD)


def _looks_like_image(blob: bytes) -> bool:
    return len(blob) >= 200 and any(blob.startswith(m) for m in _MAGIC)


def binary_candidates(conn):
    """[(score, table, data_col, [id cols])] for every base table with a binary column, best first."""
    cur = conn.cursor()
    try:
        cur.execute("SELECT c.TABLE_SCHEMA, c.TABLE_NAME, c.COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS c "
                    "JOIN INFORMATION_SCHEMA.TABLES t ON t.TABLE_SCHEMA = c.TABLE_SCHEMA AND t.TABLE_NAME = c.TABLE_NAME "
                    "AND t.TABLE_TYPE = 'BASE TABLE' WHERE c.DATA_TYPE IN ('varbinary', 'binary', 'image')")
        bins = cur.fetchall()
        out = []
        for schema, table, col in bins:
            cur.execute("SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ? "
                        "ORDER BY ORDINAL_POSITION", (schema, table))
            cols = [r[0] for r in cur.fetchall()]
            upper = {c.upper(): c for c in cols}
            ids = [upper[k] for k in ("ID", f"{table}ID".upper(), "SCRIPTIMAGEID", "IMAGEID", "DOCUMENTID", "DOCID") if k in upper]
            if cols and cols[0] not in ids:
                ids.append(cols[0])
            out.append((_score(table, col), f"{schema}.{table}", col, ids[:3]))
        out.sort(key=lambda x: (-x[0], x[1]))
        return out
    finally:
        cur.close()


def _probe(conn, table: str, id_col: str, data_col: str, image_id: Any) -> Optional[bytes]:
    schema, _, name = table.partition(".")
    cur = conn.cursor()
    try:
        cur.execute(f"SELECT TOP 1 {_q(data_col)} FROM {_q(schema)}.{_q(name)} WITH (NOLOCK) WHERE {_q(id_col)} = ?", (image_id,))
        row = cur.fetchone()
        if not row or row[0] is None:
            return None
        blob = bytes(row[0].tobytes() if isinstance(row[0], memoryview) else row[0])
        return blob if _looks_like_image(blob) else None
    except Exception:
        return None
    finally:
        cur.close()


def auto_find(conn, image_id: Any):
    """Find the table holding this ScriptImageId. Only returns a result when exactly ONE plausible table
    (name mentions image/scan/script/fax) has it: a wrong guess would attach another patient's image."""
    hits = []
    for score, table, data_col, ids in binary_candidates(conn):
        if score < 3:
            continue
        for id_col in ids:
            blob = _probe(conn, table, id_col, data_col, image_id)
            if blob:
                hits.append((table, id_col, data_col, blob))
                break
    if len(hits) == 1:
        return hits[0]
    if hits and not _AUTO["warned"]:
        _AUTO["warned"] = True
        img_log.warning("Several tables hold ScriptImageId=%s (%s): set image_table/image_id/image_data in [Schema]. "
                    "Run: python flow.py --find-images", image_id, ", ".join(h[0] for h in hits))
    return None


def native_check(conn, image_ids):
    """Test Kroll's own image path (ScriptImage -> ScriptImageContent) and print columns / errors."""
    print("Kroll native image path (what the agent really uses):")
    cur = conn.cursor()
    try:
        for t in ("ScriptImage", "ScriptImageContent"):
            cur.execute("SELECT COLUMN_NAME, DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME = ? "
                        "ORDER BY ORDINAL_POSITION", (t,))
            cols = [f"{a} ({b})" for a, b in cur.fetchall()]
            print(f"  dbo.{t}: " + (", ".join(cols) if cols else "TABLE NOT FOUND"))
        for image_id in image_ids:
            try:
                cur.execute("SELECT TOP 1 c.Content, c.ContentCompressionType FROM dbo.ScriptImage s WITH (NOLOCK) "
                            "JOIN dbo.ScriptImageContent c WITH (NOLOCK) ON c.ID = s.ScriptImageContentId WHERE s.Id = ?",
                            (image_id,))
                row = cur.fetchone()
            except Exception as exc:
                print(f"  ScriptImageId {image_id}: QUERY FAILED -> {exc}")
                continue
            if not row or row[0] is None:
                print(f"  ScriptImageId {image_id}: no row / empty content")
                continue
            out = _decode_content(bytes(row[0]), row[1])
            kind = ("JPEG" if out[:3] == b"\xff\xd8\xff" else "PNG" if out[:4] == b"\x89PNG" else
                    "TIFF" if out[:2] in (b"II", b"MM") else "PDF" if out[:4] == b"%PDF" else "UNKNOWN")
            print(f"  ScriptImageId {image_id}: OK  {len(out):,} bytes, {kind} (compression={row[1]})")
    finally:
        cur.close()
    print()


def find_image_source(conn, image_ids):
    """Diagnostic for `flow.py --find-images`: test real ids against every binary column and report."""
    native_check(conn, image_ids)
    print("\nBinary columns in this database (best match first):")
    cands = binary_candidates(conn)
    for score, table, col, ids in cands:
        print(f"  score {score:>2}  {table}.{col}   id columns tried: {', '.join(ids)}")
    print()
    found = False
    for image_id in image_ids:
        for score, table, data_col, ids in cands:
            for id_col in ids:
                blob = _probe(conn, table, id_col, data_col, image_id)
                if blob:
                    kind = "JPEG" if blob[:3] == b"\xff\xd8\xff" else "PNG" if blob[:4] == b"\x89PNG" else \
                        "TIFF" if blob[:2] in (b"II", b"MM") else "PDF" if blob[:4] == b"%PDF" else "image"
                    print(f"  ScriptImageId {image_id}: FOUND in {table}  id={id_col}  data={data_col}  ({len(blob):,} bytes, {kind}, score {score})")
                    found = True
                    break
    if found:
        print("\nPut the best match in config.ini under [Schema]:\n  image_table = <table>\n  image_id = <id>\n  image_data = <data>")
    else:
        print("  None of the ids matched an image. The fax may be stored under a different key; send me the list above.")


def _decode_content(blob: bytes, compression: Any = None) -> bytes:
    """ScriptImageContent.Content may be compressed (ContentCompressionType). Sniff the real format."""
    if blob[:4] in _MAGIC or blob[:3] == b"\xff\xd8\xff":
        return blob
    for fn in (zlib.decompress, gzip.decompress, lambda b: zlib.decompress(b, -15), lambda b: zlib.decompress(b[4:])):
        try:
            out = fn(blob)
            if out[:4] in _MAGIC or out[:3] == b"\xff\xd8\xff":
                return out
        except Exception:
            continue
    img_log.warning("ScriptImageContent not recognised (compression=%s, first bytes=%s)", compression, blob[:8].hex())
    return blob


def _kroll_native(conn, image_id: Any) -> Optional[bytes]:
    """Kroll layout: PendingNewRx.ScriptImageId -> dbo.ScriptImage.Id -> ScriptImageContentId -> dbo.ScriptImageContent."""
    queries = (
        "SELECT TOP 1 c.Content, c.ContentCompressionType FROM dbo.ScriptImage s WITH (NOLOCK) "
        "JOIN dbo.ScriptImageContent c WITH (NOLOCK) ON c.ID = s.ScriptImageContentId WHERE s.Id = ?",
        "SELECT TOP 1 Content, ContentCompressionType FROM dbo.ScriptImageContent WITH (NOLOCK) WHERE ID = ?",
    )
    for sql in queries:
        try:
            cur = conn.cursor()
            try:
                cur.execute(sql, (image_id,))
                row = cur.fetchone()
            finally:
                cur.close()
        except Exception as exc:
            img_log.debug("Kroll native image query failed: %s", exc)
            continue
        if row and row[0] is not None:
            blob = bytes(row[0])
            if len(blob) >= 32:
                out = _decode_content(blob, row[1])
                img_log.info("Loaded script image id=%s from dbo.ScriptImageContent (%d bytes, compression=%s)",
                         image_id, len(out), row[1])
                return out
    return None


def fetch_image_bytes(conn, image_id: Any, schema: Dict[str, str]) -> Optional[bytes]:
    if image_id is None or image_id == "" or image_id == 0:
        return None
    if not (schema.get("image_table") or "").strip():
        native = _kroll_native(conn, image_id)
        if native:
            return native
    table = (schema.get("image_table") or "").strip()
    id_col = (schema.get("image_id") or "Id").strip()
    data_col = (schema.get("image_data") or "ImageData").strip()
    candidates = []
    if table:
        candidates.append((table, id_col, data_col))
    elif _AUTO["hit"]:
        candidates.append(_AUTO["hit"])
    candidates.extend(IMAGE_TABLE_CANDIDATES)
    cur = conn.cursor()
    for tbl, ic, dc in candidates:
        sql = f"SELECT TOP 1 {dc} FROM {tbl} WITH (NOLOCK) WHERE {ic} = ?"
        try:
            cur.execute(sql, (image_id,))
            row = cur.fetchone()
            if not row or row[0] is None:
                continue
            blob = row[0]
            if isinstance(blob, memoryview):
                blob = blob.tobytes()
            elif not isinstance(blob, (bytes, bytearray)):
                blob = bytes(blob)
            if len(blob) < 32:
                continue
            img_log.info("Loaded script image id=%s from %s (%d bytes)", image_id, tbl, len(blob))
            return bytes(blob)
        except Exception as exc:
            img_log.debug("Image probe %s failed: %s", tbl, exc)
            continue
    if not table and not _AUTO["hit"]:
        found = auto_find(conn, image_id)
        if found:
            _AUTO["hit"] = found[:3]
            img_log.info("Auto-detected the fax image table: %s (id=%s, data=%s). Put these in [Schema] "
                     "(image_table / image_id / image_data) to make it permanent.", *found[:3])
            return found[3]
    img_log.info("No script image bytes for id=%s (table missing or empty)", image_id)
    return None


def attach_page_image(row: Dict[str, Any], conn, schema: Dict[str, str]) -> Dict[str, Any]:
    image_id = row.get("ScriptImageId") or row.get("script_image_id")
    raw = fetch_image_bytes(conn, image_id, schema)
    if not raw:
        return row
    url = bytes_to_data_url(raw)
    if not url:
        return row
    out = dict(row)
    out["page_image_data_url"] = url
    out["script_image_id"] = image_id
    return out
