from __future__ import annotations

import io
import json
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from ._native import JssError, RjssClient

try:
    from pypdf import PdfReader as _PdfReader  # type: ignore
except ImportError:
    try:
        from PyPDF2 import PdfReader as _PdfReader  # type: ignore
    except ImportError:
        _PdfReader = None  # type: ignore

DEFAULT_PRINT_FORMAT = "Standard"
DEFAULT_MAX_RANGE = 1000
DEFAULT_DELAY_MS = 300
DEFAULT_FILENAME_TEMPLATE = "{name}"
MAX_FILENAME_LEN = 200
PDF_MAGIC = b"%PDF-"
NAME_CACHE_FILE = ".spjss_names.json"
INDEX_FILE = "index.json"  # <--- File router baru


@dataclass
class DownloadResult:
    name: str
    ok: bool
    path: Path | None = None
    error: str | None = None
    bytes: int = 0
    skipped: bool = False
    customer: str | None = None
    perjanjian: str | None = None
    extraction_failed: bool = False

    @property
    def failed(self) -> bool:
        return not self.ok and not self.skipped

    def __str__(self) -> str:
        if self.ok and self.skipped:
            return f"{self.name}: skip (sudah ada)"
        if self.ok:
            kb = self.bytes / 1024.0
            tag = " ".join(x for x in (self.perjanjian, self.customer) if x)
            tag = f" [{tag}]" if tag else ""
            return f"{self.name}: ok ({kb:.1f} KB){tag}"
        return f"{self.name}: gagal ({self.error})"


def _split_id(value: str) -> tuple[str, int]:
    value = value.strip()
    i = 0
    while i < len(value) and not value[i].isdigit():
        i += 1
    prefix = value[:i]
    digits = value[i:]
    if not prefix:
        raise ValueError(f"ID harus punya prefix huruf: {value!r}")
    if not digits:
        raise ValueError(f"ID harus punya angka di akhir: {value!r}")
    if not digits.isdigit():
        raise ValueError(f"angka tidak valid di ID: {value!r}")
    return prefix, int(digits)


def expand_range(
    start: str,
    end: str,
    max_items: int = DEFAULT_MAX_RANGE,
) -> list[str]:
    start = start.strip().upper()
    end = end.strip().upper()
    if not start:
        raise ValueError("Start ID wajib diisi.")
    if not end:
        raise ValueError("End ID wajib diisi.")
    p1, n1 = _split_id(start)
    p2, n2 = _split_id(end)
    if p1 != p2:
        raise ValueError(f"prefix Start dan End harus sama: {p1!r} vs {p2!r}")
    if n1 > n2:
        raise ValueError(f"Start ({n1}) lebih besar dari End ({n2}). Tukar posisinya.")
    count = n2 - n1 + 1
    if max_items > 0 and count > max_items:
        raise ValueError(
            f"rentang terlalu besar: {count} dokumen (maksimum {max_items} per batch)"
        )
    width = max(len(str(n1)), len(str(n2)))
    return [f"{p1}{n:0{width}d}" for n in range(n1, n2 + 1)]


_FORBIDDEN_CHARS = set('<>:"/\\|?*')
_CONTROL_CHARS = {chr(i) for i in range(0x20)} | {chr(0x7F)}


def _safe_filename(name: str) -> str:
    cleaned: list[str] = []
    for ch in name:
        if ch in _FORBIDDEN_CHARS or ch in _CONTROL_CHARS:
            cleaned.append("_")
        else:
            cleaned.append(ch)
    stem = "".join(cleaned).strip().rstrip(".")
    if not stem:
        raise ValueError(f"nama dokumen tidak valid: {name!r}")
    upper = stem.upper()
    reserved = {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
    if upper in reserved:
        stem = f"_{stem}"
    if len(stem) > MAX_FILENAME_LEN:
        stem = stem[:MAX_FILENAME_LEN]
    return stem


_STRING_FORMATTER = __import__("string").Formatter()

_EXTRACTABLE_FIELDS = ("customer", "perjanjian")


def _template_fields(template: str) -> set[str]:
    used: set[str] = set()
    if not template:
        return used
    try:
        for _, field_name, _, _ in _STRING_FORMATTER.parse(template):
            if field_name in _EXTRACTABLE_FIELDS:
                used.add(field_name)
    except Exception:
        pass
    return used


def _render_filename(
    template: str,
    name: str,
    customer: str | None = None,
    perjanjian: str | None = None,
) -> str:
    tmpl = (template or "").strip() or DEFAULT_FILENAME_TEMPLATE
    values = {
        "name": name,
        "customer": customer or "",
        "perjanjian": perjanjian or "",
    }
    try:
        out = tmpl.format(**values)
    except (KeyError, IndexError, ValueError) as e:
        raise ValueError(f"template nama file tidak valid: {tmpl!r} ({e})")
    return re.sub(r"\s+", " ", out).strip()


_DEFAULT_CUSTOMER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"Bapak\s*/\s*Ibu\s+"
        r"([A-Z][A-Za-z\s\.'\-]{1,80}?)"
        r"(?=\s*(?:Jl\.|JL\.|Perihal|PERIHAL|Alamat|ALAMAT|$))",
        re.MULTILINE,
    ),
    re.compile(
        r"Bapak\s*/\s*Ibu\s+([^\n\r]{1,80})",
        re.IGNORECASE,
    ),
)

_PERJANJIAN_RE = re.compile(
    r"perjanjian\s+(?:nomor|no\.?|number)?\s*[:=]?\s*"
    r"([A-Za-z0-9][A-Za-z0-9._\-/]*)",
    re.IGNORECASE,
)


def _extract_pdf_text(pdf_bytes: bytes) -> str | None:
    if _PdfReader is None:
        return None
    try:
        reader = _PdfReader(io.BytesIO(pdf_bytes))
    except Exception:
        return None
    parts: list[str] = []
    try:
        for page in reader.pages:
            try:
                parts.append(page.extract_text() or "")
            except Exception:
                parts.append("")
    except Exception:
        return None
    return "\n".join(parts)


def _extract_fields(
    pdf_bytes: bytes,
    custom_pattern: str | None = None,
) -> dict[str, str | None]:
    out: dict[str, str | None] = {"customer": None, "perjanjian": None}
    text = _extract_pdf_text(pdf_bytes)
    if not text:
        return out

    if custom_pattern:
        try:
            rx = re.compile(custom_pattern, re.MULTILINE | re.IGNORECASE)
            m = rx.search(text)
            if m:
                captured = m.group(1) if m.groups() else m.group(0)
                cleaned = captured.strip().strip(".,;:")
                if cleaned:
                    out["customer"] = cleaned
        except re.error:
            pass
    if not out["customer"]:
        for rx in _DEFAULT_CUSTOMER_PATTERNS:
            m = rx.search(text)
            if m:
                cleaned = re.sub(r"\s+", " ", m.group(1).strip().strip(".,;:"))
                if cleaned:
                    out["customer"] = cleaned
                    break

    m = _PERJANJIAN_RE.search(text)
    if m:
        out["perjanjian"] = m.group(1).strip().strip(".,;:")

    return out


# ── Cache & Index helpers ───────────────────────────────────────────

def _load_name_cache(out_dir: Path) -> dict[str, dict]:
    p = out_dir / NAME_CACHE_FILE
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text("utf-8"))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    cache: dict[str, dict] = {}
    for k, v in data.items():
        if isinstance(v, str):
            cache[str(k)] = {"customer": v, "perjanjian": None}
        elif isinstance(v, dict):
            cache[str(k)] = {
                "customer": v.get("customer"),
                "perjanjian": v.get("perjanjian"),
            }
    return cache


def _save_name_cache(out_dir: Path, cache: dict[str, dict]) -> None:
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        p = out_dir / NAME_CACHE_FILE
        p.write_text(
            json.dumps(cache, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception:
        pass


def _load_index(out_dir: Path) -> dict[str, str]:
    p = out_dir / INDEX_FILE
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text("utf-8"))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items()}


def _save_index(out_dir: Path, index: dict[str, str]) -> None:
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        p = out_dir / INDEX_FILE
        p.write_text(
            json.dumps(index, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception:
        pass


# ── Core download logic ─────────────────────────────────────────────

def _looks_like_pdf(data: bytes) -> bool:
    return len(data) >= len(PDF_MAGIC) and data.startswith(PDF_MAGIC)


def _error_snippet(data: bytes, limit: int = 120) -> str:
    if not data:
        return "(kosong)"
    chunk = data[:limit]
    try:
        text = chunk.decode("utf-8", errors="replace")
    except Exception:
        return repr(chunk)
    text = text.replace("\r", " ").replace("\n", " ").strip()
    if len(data) > limit:
        text += "..."
    return text


def download_one(
    client: RjssClient,
    doctype: str,
    name: str,
    fmt: str,
    out_dir: Path,
    no_letterhead: bool = False,
    overwrite: bool = False,
    filename_template: str = DEFAULT_FILENAME_TEMPLATE,
    customer_regex: str | None = None,
    perjanjian_regex: str | None = None,
    build_index: bool = True,
    index: dict[str, str] | None = None,
) -> DownloadResult:
    if not doctype or not doctype.strip():
        raise ValueError("doctype tidak boleh kosong")
    if not name or not name.strip():
        raise ValueError("name tidak boleh kosong")

    out_dir = Path(out_dir)
    fmt_effective = fmt.strip() if fmt else DEFAULT_PRINT_FORMAT
    
    # Jika build_index aktif, paksa ekstraksi perjanjian
    fields = _template_fields(filename_template)
    if build_index:
        fields.add("perjanjian")

    def _record_index(perjanjian: str | None, dest: Path) -> None:
        if build_index and perjanjian and index is not None:
            index[perjanjian] = str(dest)
            _save_index(out_dir, index)

    # ── tanpa field ekstraksi: cukup ID, cek skip tanpa download ──
    if not fields:
        try:
            stem = _safe_filename(_render_filename(filename_template, name))
        except ValueError as e:
            return DownloadResult(name=name, ok=False, error=str(e))
        dest = out_dir / f"{stem}.pdf"
        if dest.is_file() and not overwrite:
            try:
                size = dest.stat().st_size
            except OSError:
                size = 0
            return DownloadResult(
                name=name, ok=True, path=dest, bytes=size,
                error="skip (sudah ada)", skipped=True,
            )

    # ── coba cache dulu ──
    cache: dict[str, dict] = {}
    if fields:
        cache = _load_name_cache(out_dir)
        entry = cache.get(name)
        if entry and all(entry.get(f) for f in fields):
            try:
                stem = _safe_filename(_render_filename(
                    filename_template, name,
                    customer=entry.get("customer"),
                    perjanjian=entry.get("perjanjian"),
                ))
                dest = out_dir / f"{stem}.pdf"
                if dest.is_file() and not overwrite:
                    try:
                        size = dest.stat().st_size
                    except OSError:
                        size = 0
                    _record_index(entry.get("perjanjian"), dest)
                    return DownloadResult(
                        name=name, ok=True, path=dest, bytes=size,
                        error="skip (sudah ada)", skipped=True,
                        customer=entry.get("customer"),
                        perjanjian=entry.get("perjanjian"),
                    )
            except ValueError:
                pass

    # ── download PDF ──
    try:
        data = client.download_pdf_kartu_piutang(
            doctype, name, fmt_effective, no_letterhead
        )
    except JssError as e:
        return DownloadResult(name=name, ok=False, error=f"{e}")
    except Exception as e:
        return DownloadResult(name=name, ok=False, error=f"unexpected: {e!r}")

    if not data:
        return DownloadResult(name=name, ok=False, error="response kosong")
    if not _looks_like_pdf(data):
        return DownloadResult(
            name=name, ok=False,
            error=f"bukan PDF (server mengembalikan): {_error_snippet(data)}",
        )

    customer: str | None = None
    perjanjian: str | None = None
    extraction_failed = False
    if fields:
        extracted = _extract_fields(data, customer_regex)
        customer = extracted["customer"]
        if perjanjian_regex:
            try:
                rx = re.compile(perjanjian_regex, re.IGNORECASE)
                text = _extract_pdf_text(data) or ""
                m = rx.search(text)
                if m:
                    perjanjian = (m.group(1) if m.groups() else m.group(0)).strip()
            except re.error:
                pass
        if not perjanjian:
            perjanjian = extracted["perjanjian"]
        missing = [f for f in fields if not extracted.get(f)]
        if missing:
            if _PdfReader is None:
                return DownloadResult(
                    name=name, ok=False,
                    error=(
                        "template '{customer}'/'{perjanjian}' butuh modul "
                        "'pypdf' (install: pip install pypdf)"
                    ),
                )
            extraction_failed = True

    try:
        stem = _safe_filename(_render_filename(
            filename_template, name, customer=customer, perjanjian=perjanjian
        ))
    except ValueError as e:
        return DownloadResult(
            name=name, ok=False, error=str(e),
            customer=customer, perjanjian=perjanjian,
        )

    dest = out_dir / f"{stem}.pdf"
    if dest.is_file() and not overwrite:
        try:
            size = dest.stat().st_size
        except OSError:
            size = 0
        if fields and not extraction_failed:
            cache[name] = {"customer": customer, "perjanjian": perjanjian}
            _save_name_cache(out_dir, cache)
        _record_index(perjanjian, dest)
        return DownloadResult(
            name=name, ok=True, path=dest, bytes=size,
            error="skip (sudah ada)", skipped=True,
            customer=customer, perjanjian=perjanjian,
        )

    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return DownloadResult(
            name=name, ok=False, error=f"gagal buat folder {out_dir}: {e}",
        )

    tmp = dest.with_suffix(dest.suffix + ".part")
    try:
        tmp.write_bytes(data)
    except OSError as e:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return DownloadResult(name=name, ok=False, error=f"gagal tulis {dest.name}: {e}")
    try:
        tmp.replace(dest)
    except OSError as e:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return DownloadResult(name=name, ok=False, error=f"gagal pindahkan file: {e}")

    if fields and not extraction_failed:
        cache[name] = {"customer": customer, "perjanjian": perjanjian}
        _save_name_cache(out_dir, cache)

    _record_index(perjanjian, dest)

    return DownloadResult(
        name=name, ok=True, path=dest, bytes=len(data),
        customer=customer, perjanjian=perjanjian,
        extraction_failed=extraction_failed,
    )


@dataclass
class BatchSummary:
    total: int = 0
    ok: int = 0
    failed: int = 0
    skipped: int = 0
    aborted: bool = False
    results: list[DownloadResult] = field(default_factory=list)

    @property
    def downloaded(self) -> int:
        return self.ok - self.skipped


def download_range(
    client: RjssClient,
    doctype: str,
    names: Iterable[str],
    fmt: str,
    out_dir: Path,
    delay_ms: int = DEFAULT_DELAY_MS,
    no_letterhead: bool = False,
    overwrite: bool = False,
    filename_template: str = DEFAULT_FILENAME_TEMPLATE,
    customer_regex: str | None = None,
    perjanjian_regex: str | None = None,
    build_index: bool = True,
    on_progress: Callable[[int, int, DownloadResult], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> BatchSummary:
    names_list = list(names)
    total = len(names_list)
    summary = BatchSummary(total=total)
    if delay_ms < 0:
        delay_ms = 0

    index: dict[str, str] = {}
    if build_index:
        index = _load_index(out_dir)

    for i, name in enumerate(names_list, 1):
        if should_stop and should_stop():
            summary.aborted = True
            break
        result = download_one(
            client=client,
            doctype=doctype,
            name=name,
            fmt=fmt,
            out_dir=out_dir,
            no_letterhead=no_letterhead,
            overwrite=overwrite,
            filename_template=filename_template,
            customer_regex=customer_regex,
            perjanjian_regex=perjanjian_regex,
            build_index=build_index,
            index=index,
        )
        summary.results.append(result)
        if result.ok and result.skipped:
            summary.skipped += 1
            summary.ok += 1
        elif result.ok:
            summary.ok += 1
        else:
            summary.failed += 1
        if on_progress:
            try:
                on_progress(i, total, result)
            except Exception:
                pass
        if delay_ms > 0 and i < total:
            if should_stop and should_stop():
                summary.aborted = True
                break
            time.sleep(delay_ms / 1000.0)
    return summary