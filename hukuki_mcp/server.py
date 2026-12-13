"""One MCP server combining the archive, courts, institutions and legislation."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import sys

from typing import Annotated

from pydantic import BeforeValidator, Field

from .config import CACHE_PATH, DATA, ROOT

sys.path.insert(0, str(ROOT / "vendor" / "yargi-mcp"))
sys.path.insert(0, str(ROOT / "vendor" / "mevzuat-mcp"))
from bedesten_client import BedestenClient
from mcp_server_main import app

from . import __version__
from .cache import IctihatCache
from .sigorta_tahkim_kurul import NO_PDF_TEXT_CACHE

# FastMCP 2.13 exposes read-only properties; change the underlying protocol identity.
app._mcp_server.name = "MVE"
app._mcp_server.version = __version__

CACHE = IctihatCache(CACHE_PATH)
_mevzuat_client = BedestenClient(enable_cache=False)


async def _rg_kontrol(mevzuat_id: str, body: str | None = None) -> dict:
    """Resmî Gazete fihristinde bu mevzuatı değiştiren yeni düzenleme var mı (yerel dosya; ağ isteği yok)."""
    import asyncio

    from .resmi_gazete import check

    try:
        title = await asyncio.to_thread(CACHE.mevzuat_title, mevzuat_id)
        result = await asyncio.to_thread(check, title, body=body)
    except Exception as exc:  # noqa: BLE001 - uyarı katmanı ana yanıtı asla bozmasın
        return {"durum": "hata", "not": f"Resmî Gazete kontrolü yapılamadı ({type(exc).__name__})."}
    if result.get("durum") == "degisiklik_bulunmadi" and not result.get("olasi_torba_kanunlar")             and not result.get("kapsam_uyari"):
        return {"durum": "degisiklik_bulunmadi", "kapsam": result["kapsam"], "not": result["not"]}
    return result


# 0.4.17'de null kabul edilen metin parametreleri: açık null boş dizeye çevrilir (şema anyOf null üretmez).
_NULL_STR = BeforeValidator(lambda v: "" if v is None else v)
_MAX_OUTLINE_DEPTH = 12
_OUTLINE_PAGE_ROWS = 200
_MAX_HIT_WINDOW = 2000  # mevzuat_icinde_ara: tek birleşik pencerenin en çok karakteri


def _text_hash(doc, sha256: str) -> str:
    """Scheme-prefixed text fingerprint.

    PDF legislation (Cumhurbaşkanı Kararları/Genelgeleri) was hashed over
    undecoded bytes before 0.4.6, and OCR text is not byte-identical to a text
    layer; separate schemes turn old values into a baseline migration, never a
    reported change of the law.
    """
    source = getattr(doc, "text_source", None)
    # v2 (0.4.14): sayfa sınıflandırması değişti (gövdesi görüntü olan sayfalar artık OCR'lanır); eski v1 hash'leri
    # "yasa değişti" diye bildirilmez, tek seferlik başlangıç değeri olarak yenilenir.
    scheme = {"ocr": "pdf-ocr-v2:", "pdf_text": "pdf-text-v2:"}.get(source, "plain-v1:")
    return scheme + sha256


# OCR/eksik sayfa alanları hafif modülde: Sigorta/BDDK ön ısıtması sunucuyu içe aktarmadan kullanır.
from .institution_meta import BODY_UNREAD_WARNING, OCR_WARNING, _pdf_fields  # noqa: E402,F401


_TIMEOUT_NOTE = (
    "Kaynak/OCR işlemi zaman aşımına uğradı; PDF/OCR dönüşümü arka planda sürüyor olabilir. "
    "1-2 dakika sonra aynı çağrıyı yineleyin (tamamlanan dönüşüm genellikle önbelleğe yazılır; OCR hata verdiyse ya da OCR kurulu değilse yazılmaz ve yeniden denenir)."
)


def _mevzuat_error(raw):
    """Kaynağın opak "Runtime exception:null" yanıtını anlaşılır Türkçe yapar; özgün metin parantezde kalır."""
    if isinstance(raw, str) and raw.lower().startswith("runtime exception"):
        return (
            "Mevzuat/madde bulunamadı veya kaynak hata verdi: kimliği mevzuat_ara/mevzuat_outline "
            f"sonucundan alın, uydurmayın (kaynak yanıtı: {raw})"
        )
    return raw


class _PdfTextCache:
    """Persist PDF text (incl. OCR) so each PDF is converted only once."""

    def get(self, key):
        if NO_PDF_TEXT_CACHE.get():
            return None
        row = CACHE.source_document(key)
        return row["data"] if row else None

    def put(self, key, value):
        if NO_PDF_TEXT_CACHE.get():  # Sigorta Tahkim: metin zaten yerel indekste; ikinci kopya yazılmaz
            return
        CACHE.source_document(key, value)


import bedesten_client as _bedesten_client_module  # noqa: E402

_bedesten_client_module.PDF_TEXT_CACHE = _PdfTextCache()


def _same_scheme(prev: str | None, current: str) -> bool:
    return bool(prev) and ":" in prev and prev.split(":", 1)[0] == current.split(":", 1)[0]


def _parse_madde_no(value: object) -> dict | None:
    """Parse only explicit, supported source-number forms; never inspect titles."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, str):
        text = value.strip()
    else:
        return None
    if not text:
        return None

    prefixes = (
        ("normal", r"(?:madde\s+)?"),
        ("ek", r"ek\s+(?:madde\s+)?"),
        ("gecici", r"(?:geçici|gecici)\s+(?:madde\s+)?"),
        ("mukerrer", r"(?:mükerrer|mukerrer)\s+(?:madde\s+)?"),
    )
    for kind, prefix in prefixes:
        match = re.fullmatch(
            prefix + r"(?P<number>[0-9]+)(?:/(?P<suffix>[A-Za-z]))?",
            text,
            flags=re.IGNORECASE,
        )
        if match:
            return {
                "kind": kind,
                "number": match.group("number"),
                "suffix": match.group("suffix").upper()
                if match.group("suffix")
                else None,
            }
    return None


def _parse_madde_kind_marker(value: object) -> str | None:
    """Read a source-number grouping label, never a title or description."""
    if not isinstance(value, str):
        return None
    normalized = " ".join(value.strip().casefold().split())
    return {
        "ek madde": "ek",
        "geçici madde": "gecici",
        "gecici madde": "gecici",
        "mükerrer madde": "mukerrer",
        "mukerrer madde": "mukerrer",
    }.get(normalized)


def _outline_scalar(value: object) -> str | int | float | bool | None:
    """Keep source values serializable without fabricating a replacement ID."""
    return value if isinstance(value, (str, int, float, bool)) or value is None else None


def _filtered_madde_outline(nodes, requested: dict) -> dict:
    """Return exact madde_no candidates, preserving ancestry and scan limits."""
    candidates: list[dict] = []
    reasons: set[str] = set()
    counters = {
        "nodes_scanned": 0,
        "unrecognized_source_numbers": 0,
        "invalid_nodes": 0,
        "invalid_children": 0,
        "nodes_without_madde_no": 0,
    }
    has_node_id = False

    def node_dump(node) -> dict | None:
        if hasattr(node, "model_dump"):
            dumped = node.model_dump(by_alias=False)
        elif isinstance(node, dict):
            dumped = node
        else:
            counters["invalid_nodes"] += 1
            reasons.add("invalid_node")
            return None
        if not isinstance(dumped, dict):
            counters["invalid_nodes"] += 1
            reasons.add("invalid_node_payload")
            return None
        return dumped

    def read_node_id(dumped: dict) -> str | None:
        raw_id = dumped.get("madde_id")
        if raw_id is None:
            return None
        if isinstance(raw_id, bool) or not isinstance(raw_id, (str, int)):
            reasons.add("invalid_node_id")
            return None
        node_id = str(raw_id).strip()
        return node_id or None

    def read_children(dumped: dict) -> tuple[list | tuple, bool]:
        if "children" not in dumped or dumped["children"] is None:
            # These are supported empty terminal-branch forms.
            return [], True
        children = dumped["children"]
        if isinstance(children, (list, tuple)):
            return children, True
        counters["invalid_children"] += 1
        reasons.add("invalid_children_type")
        return [], False

    def add_candidate(
        *,
        node_id: str | None,
        raw_no: object,
        title: object,
        depth: int,
        position: int,
        ancestors: list[dict],
        parsed_no: dict,
        type_resolution: str,
        context_uncertain: bool,
        uncertainty_reason: str | None,
    ) -> None:
        if context_uncertain:
            number_matches = (
                parsed_no["number"] == requested["number"]
                and parsed_no["suffix"] == requested["suffix"]
            )
            if not number_matches:
                return
            candidate_kind = "unknown"
            confidence = (
                "numbered_article_descendant"
                if uncertainty_reason == "numbered_article_descendant"
                else "context_uncertain"
            )
            if uncertainty_reason:
                reasons.add(uncertainty_reason)
        else:
            if parsed_no != requested:
                return
            candidate_kind = parsed_no["kind"]
            confidence = "exact_source_number"
        candidates.append(
            {
                "madde_id": node_id,
                "madde_no": _outline_scalar(raw_no),
                "madde_type": candidate_kind,
                "type_resolution": type_resolution,
                "match_confidence": confidence,
                "baslik": title if isinstance(title, str) else None,
                "depth": depth,
                "sira": position,
                "context": [dict(item) for item in ancestors],
            }
        )

    def walk(
        items,
        depth: int,
        ancestors: list[dict],
        unnumbered_group_kind: str | None = None,
        context_uncertain: bool = False,
        uncertainty_reason: str | None = None,
    ) -> None:
        nonlocal has_node_id
        if depth > _MAX_OUTLINE_DEPTH:
            reasons.add("depth_limit")
            return
        if not isinstance(items, (list, tuple)):
            reasons.add("malformed_tree_branch")
            return
        for position, node in enumerate(items, 1):
            counters["nodes_scanned"] += 1
            dumped = node_dump(node)
            if dumped is None:
                continue

            node_id = read_node_id(dumped)
            has_node_id = has_node_id or bool(node_id)
            raw_no = dumped.get("madde_no")
            parsed_no = _parse_madde_no(raw_no)
            kind_marker = _parse_madde_kind_marker(raw_no)
            raw_no_present = raw_no is not None and bool(str(raw_no).strip())
            if raw_no_present and parsed_no is None and kind_marker is None:
                counters["unrecognized_source_numbers"] += 1
                reasons.add("unrecognized_source_number_format")

            title = (
                dumped.get("madde_baslik")
                or dumped.get("title")
                or dumped.get("description")
            )
            children, children_valid = read_children(dumped)

            effective_no = None
            type_resolution = "source"
            effective_context_uncertain = context_uncertain
            if parsed_no is not None:
                effective_no = dict(parsed_no)
                if (
                    parsed_no["kind"] == "normal"
                    and unnumbered_group_kind is not None
                ):
                    effective_no["kind"] = unnumbered_group_kind
                    type_resolution = "unnumbered_type_group_source_number"
                if context_uncertain:
                    type_resolution = uncertainty_reason or "uncertain_ancestor_context"
                add_candidate(
                    node_id=node_id,
                    raw_no=raw_no,
                    title=title,
                    depth=depth,
                    position=position,
                    ancestors=ancestors,
                    parsed_no=effective_no,
                    type_resolution=type_resolution,
                    context_uncertain=effective_context_uncertain,
                    uncertainty_reason=uncertainty_reason,
                )
            elif not raw_no_present:
                if children and node_id is None:
                    # The only supported unnumbered group form is a structural
                    # node without an identity and with a non-empty list/tuple
                    # of children.  An identified, unnumbered node cannot be
                    # distinguished safely from incomplete source metadata.
                    pass
                else:
                    counters["nodes_without_madde_no"] += 1
                    reasons.add(
                        "node_id_without_madde_no"
                        if node_id
                        else "unnumbered_leaf"
                    )
            elif kind_marker is not None and not children:
                counters["nodes_without_madde_no"] += 1
                reasons.add("type_context_without_child")

            next_group_kind = unnumbered_group_kind
            next_context_uncertain = context_uncertain
            next_uncertainty_reason = uncertainty_reason
            if kind_marker is not None:
                # Only an explicit, unnumbered source marker such as
                # "Geçici Madde" may type its direct numeric children.
                # It cannot clear ambiguity inherited from a numbered parent.
                next_group_kind = kind_marker
            elif parsed_no is not None and effective_no is not None:
                # "Geçici Madde 1" and every other parsed number are articles,
                # not type groups.  Numeric descendants may be fıkra/bent-like
                # structure, so preserve them only as uncertain candidates.
                next_group_kind = None
                if children:
                    next_context_uncertain = True
                    next_uncertainty_reason = "numbered_article_descendant"
            elif raw_no_present:
                # The number field is present but unusable. Children cannot safely
                # be classified as normal numbered articles.
                next_group_kind = None
                next_context_uncertain = True
                next_uncertainty_reason = "unrecognized_source_number_format"

            if kind_marker is not None:
                node_role = "unnumbered_type_group"
                context_kind = kind_marker
            elif effective_no is not None:
                node_role = "numbered_article"
                context_kind = effective_no["kind"]
            elif children and node_id is None and not raw_no_present:
                node_role = "structural_group"
                context_kind = unnumbered_group_kind
            else:
                node_role = "unclassified"
                context_kind = None

            if children:
                if depth >= _MAX_OUTLINE_DEPTH:
                    reasons.add("depth_limit")
                    continue
                context_entry = {
                    "madde_id": node_id,
                    "madde_no": _outline_scalar(raw_no),
                    "madde_type_context": context_kind or "unknown",
                    "node_role": node_role,
                    "inherits_uncertainty": context_uncertain,
                    "baslik": title if isinstance(title, str) else None,
                    "depth": depth,
                }
                walk(
                    children,
                    depth + 1,
                    [*ancestors, context_entry],
                    next_group_kind,
                    next_context_uncertain or not children_valid,
                    next_uncertainty_reason,
                )

    walk(nodes, 0, [])
    if not has_node_id and not candidates:
        reasons.add("source_nodes_have_no_ids")
    scan_complete = not reasons
    exact_candidates = [
        row for row in candidates if row["match_confidence"] == "exact_source_number"
    ]
    if not scan_complete:
        match_status = "incomplete_scan"
    elif len(candidates) > 1 or len(exact_candidates) > 1:
        match_status = "ambiguous"
    elif len(candidates) == 1 and not candidates[0]["madde_id"]:
        match_status = "identity_missing"
    elif len(candidates) == 1:
        match_status = "matched"
    else:
        match_status = "not_found"

    return {
        "match_status": match_status,
        "candidates": candidates,
        "candidate_count": len(candidates),
        "scan_complete": scan_complete,
        "scan_reasons": sorted(reasons),
        "scan": {
            **counters,
            "max_depth": _MAX_OUTLINE_DEPTH,
            "depth_counting": "root=0; nodes deeper than max_depth are not examined",
        },
        "note": (
            "Eşleşme yalnızca dönen kaynak ağacına ilişkindir; eşleşmeme, maddenin "
            "hukuken bulunmadığı anlamına gelmez."
        ),
    }


@app.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
    name="mevzuat_ara",
    description=(
        "mevzuat.gov / Bedesten mevzuat araması. Kanun numarası biliyorsan mevzuat_no kullan, uydurma. "
        "phrase düz kelimeler olmalı; bu uçta Boolean operatör desteğine güvenmeyin. Sıralama Resmî Gazete tarihidir."
    ),
)
async def mevzuat_ara(
    phrase: str = Field("", description="İçerikte düz kelimeler"),
    mevzuat_adi: str = Field("", description="Başlıkta arama; kanun numarası yazma"),
    mevzuat_no: Annotated[str, _NULL_STR, Field(description="Örn. 6098, 6698 — emin değilsen boş bırak")] = "",
    mevzuat_tur: Annotated[
        str, _NULL_STR, Field(description="KANUN, KHK, YONETMELIK, TEBLIGLER, MULGA, virgülle birden çok")
    ] = "",
    page: int = Field(1, ge=1),
    page_size: int = Field(20, ge=1, le=20),
) -> dict:
    if not any(str(v or "").strip() for v in (phrase, mevzuat_adi, mevzuat_no, mevzuat_tur)):
        raise ValueError("En az bir arama ölçütü gerekli: phrase, mevzuat_adi, mevzuat_no veya mevzuat_tur.")
    tur_list = None
    if mevzuat_tur:
        tur_list = [t.strip() for t in mevzuat_tur.split(",") if t.strip()]
    content_search = _mevzuat_client.search_documents(
        phrase=phrase,
        mevzuat_adi=mevzuat_adi,
        mevzuat_no=mevzuat_no or None,
        mevzuat_tur_list=tur_list,
        page=page,
        page_size=page_size,
    )
    title_first = []
    if phrase.strip() and not (mevzuat_adi or mevzuat_no) and page == 1:
        # İçerik araması en yeniden sıralı: "Türk Borçlar Kanunu" içinde geçen yönetmelikler kanunun önüne düşüyordu.
        # Adı aranan ifadeyle eşleşen mevzuat ayrıca (paralel) başlıkta aranıp öne alınır (sayfa 1; toplam sayı içerik aramasınındır).
        result, titled = await asyncio.gather(
            content_search,
            _mevzuat_client.search_documents(
                phrase="", mevzuat_adi=phrase.strip().strip('"'), mevzuat_no=None,
                mevzuat_tur_list=tur_list, page=1, page_size=5,
            ),
            return_exceptions=True,
        )
        if isinstance(result, BaseException):
            raise result
        if not isinstance(titled, BaseException) and not result.error_message:
            # İçerik araması başarısızsa başlık sonuçları karıştırılmaz (hata + başlık listesi "sonuç var" sanılmasın).
            title_first = [d.model_dump(by_alias=False) for d in titled.documents]
    else:
        result = await content_search
    docs = [d.model_dump(by_alias=False) for d in result.documents]
    if title_first:
        seen = {str(d.get("mevzuat_id")) for d in title_first}
        docs = title_first + [d for d in docs if str(d.get("mevzuat_id")) not in seen]
    for dumped in docs:
        # The site's own article-end parsing regex; no legal content.
        if isinstance(dumped.get("mevzuat_tur"), dict):
            dumped["mevzuat_tur"].pop("maddeSonuRegex", None)

    def remember_all():
        for dumped in docs:
            CACHE.remember_mevzuat(
                str(dumped.get("mevzuat_id")),
                str(dumped.get("mevzuat_no"))
                if dumped.get("mevzuat_no") is not None
                else None,
                dumped.get("mevzuat_adi"),
                None,
            )

    # Up to 20 SQLite writes: keep them off the event loop.
    await asyncio.to_thread(remember_all)

    def rg_marks():
        # Resmî Gazete fihristi bir kez okunur; yalnız değişiklik bulunan belgelere kısa not eklenir.
        from datetime import datetime, timedelta

        from .resmi_gazete import ISTANBUL, KEEP_DAYS, RgStore, check

        store = RgStore()
        if not store.exists():
            return
        since = (datetime.now(ISTANBUL) - timedelta(days=KEEP_DAYS)).date().isoformat()
        items = store.items_since(since)
        for dumped in docs:
            found = check(dumped.get("mevzuat_adi"), store=store, items=items)
            if found.get("degistiren_duzenlemeler"):
                dumped["resmi_gazete_degisiklik"] = [
                    {k: f[k] for k in ("tarih", "rg_sayi", "baslik")} for f in found["degistiren_duzenlemeler"][:3]
                ]

    try:
        await asyncio.to_thread(rg_marks)
    except Exception:  # noqa: BLE001 - uyarı katmanı arama sonucunu bozmasın
        pass
    return {
        "documents": docs,
        "total_results": result.total_results,
        "error_message": result.error_message,
        "note": (
            "Sonuç bulunamadı; bu, mevzuat olmadığını kanıtlamaz. Daha kısa kelime deneyin veya mevzuat_adi/mevzuat_no ile arayın. "
            if not docs and not result.error_message
            else ""
        )
        + "mevzuat_id sonraki mevzuat_getir çağrısı içindir; id uydurma.",
        **({"title_matches": len(title_first)} if title_first else {}),  # ilk N belge adı ifadeyle eşleşen mevzuattır
    }


@app.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
    name="mevzuat_getir",
    description="Mevzuatı canlı çeker ve sayfalı düz metin verir. has_more varsa sonraki page değerini isteyin. Belge hash değişimi ayrıca bildirilir. resmi_gazete_kontrolu: son 180 günde Resmî Gazete'de bu mevzuatı değiştiren düzenleme varsa uyarı (işlenmiş metne yansımamış olabilir; RG metninden doğrulayın).",
)
async def mevzuat_getir(
    mevzuat_id: str = Field(..., description="mevzuat_ara sonucundaki mevzuat_id"),
    page: int = Field(1, ge=1),
    page_size: int = Field(12000, ge=1000, le=20000),
) -> dict:
    import asyncio

    from bedesten_client import _strip_html

    from .index import now
    from .tools_v2 import chunk

    if not mevzuat_id.strip():
        raise ValueError("mevzuat_id boş olamaz.")
    mevzuat_id = mevzuat_id.strip()
    try:
        doc = await asyncio.wait_for(
            _mevzuat_client.get_document_content(mevzuat_id), 160
        )
    except asyncio.TimeoutError:
        return {
            "mevzuat_id": mevzuat_id,
            "error_message": "upstream_timeout", "note": _TIMEOUT_NOTE,
            "live": False,
        }
    if doc.error_message or not doc.content:
        return {
            "mevzuat_id": mevzuat_id,
            "error_message": _mevzuat_error(doc.error_message) or "empty_document",
            "live": False,
        }
    body = (
        _strip_html(doc.content)
        if "html" in (doc.mime_type or "").lower()
        else doc.content
    )
    if not body.strip():
        return {
            "mevzuat_id": mevzuat_id,
            "error_message": "empty_document",
            "live": False,
        }
    try:
        result = chunk(body, page, page_size)
    except ValueError as exc:
        return {
            "mevzuat_id": mevzuat_id,
            "error_message": str(exc),
            "live": True,
            "text": None,
        }
    current_hash = _text_hash(doc, result["sha256"])
    prev = await asyncio.to_thread(CACHE.remember_mevzuat, mevzuat_id, None, None, current_hash)
    return {
        "mevzuat_id": mevzuat_id,
        **result,
        **_pdf_fields(doc),
        "error_message": None,
        "live": True,
        "checked_at": now(),
        "text_changed_since_last_fetch": _same_scheme(prev, current_hash) and prev != current_hash,
        "hash_baseline_migrated": bool(prev) and not _same_scheme(prev, current_hash),
        "resmi_gazete_kontrolu": await _rg_kontrol(mevzuat_id, body),
    }


@app.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
    name="mevzuat_icinde_ara",
    description="Tek mevzuatın canlı metninde düz ifade araması. Sonuçlar satır/pasajdır (en çok 25); madde numarası çıkarımı yapılmaz. truncated:true ise match_count toplam eşleşmedir: ifadeyi daraltıp yeniden arayın.",
)
async def mevzuat_icinde_ara(
    mevzuat_id: str = Field(...),
    keyword: str = Field(..., description="Aranacak ifade"),
) -> dict:
    if not keyword.strip():
        raise ValueError("Arama ifadesi boş olamaz.")
    if not mevzuat_id.strip():
        raise ValueError("mevzuat_id boş olamaz.")
    import asyncio

    from bedesten_client import _strip_html

    from .query import tr_lower

    mevzuat_id = mevzuat_id.strip()
    try:
        doc = await asyncio.wait_for(
            _mevzuat_client.get_document_content(mevzuat_id), 160
        )
    except asyncio.TimeoutError:
        return {
            "mevzuat_id": mevzuat_id,
            "hits": [],
            "error_message": "upstream_timeout", "note": _TIMEOUT_NOTE,
            "live": False,
        }
    if doc.error_message or not doc.content:
        return {
            "mevzuat_id": mevzuat_id,
            "hits": [],
            "error_message": _mevzuat_error(doc.error_message) or "empty_document",
            "live": False,
        }
    body = (
        _strip_html(doc.content)
        if "html" in (doc.mime_type or "").lower()
        else doc.content
    )
    # live fetch — do not treat cache as current law
    if not body.strip():
        return {
            "mevzuat_id": mevzuat_id,
            "error_message": "empty_document",
            "hits": [],
            "live": False,
        }
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    await asyncio.to_thread(CACHE.remember_mevzuat, mevzuat_id, None, None, _text_hash(doc, digest))
    needle = tr_lower(keyword)
    fold = tr_lower(body)
    hits = []
    pos = 0
    match_count = 0
    truncated = False
    approx = False
    if needle not in fold:
        from .query import tolerant_phrase_pattern

        pattern = tolerant_phrase_pattern(keyword)
        found = [(m.start(), m.end() - m.start()) for m in pattern.finditer(fold)] if pattern else []
        approx = bool(found)
    else:
        found = None
    pending = iter(found) if approx else None
    while True:
        if approx:
            nxt = next(pending, None)
            if nxt is None:
                break
            pos, span = nxt
        else:
            pos = fold.find(needle, pos)
            if pos < 0:
                break
            span = len(keyword)
        match_count += 1
        start = max(0, pos - 180)
        end = min(len(body), pos + span + 400)
        last = hits[-1] if hits else None
        if last and start <= last["end"] and max(last["end"], end) - last["start"] <= _MAX_HIT_WINDOW:
            # Çakışan/bitişik pencere: aynı metni yinelemeden birleştir; eşleşme konumları korunur.
            last["end"] = max(last["end"], end)
            last["text"] = body[last["start"] : last["end"]]
            last["match_starts"].append(pos)
        elif len(hits) >= 25:
            truncated = True  # pencere sınırı doldu: kalan eşleşmeler yalnız sayılır, sessizce kaybolmaz
        else:
            hits.append({"text": body[start:end], "start": start, "end": end, "match_starts": [pos]})
        pos += max(1, span if approx else len(needle))
    return {
        "mevzuat_id": mevzuat_id,
        "keyword": keyword,
        "hits": hits,
        **(
            {
                "yaklasik_eslesme": True,
                "warnings": [
                    "İfade birebir geçmiyor; ek farkına toleranslı (sözcük kökü + ek) eşleşmeler gösterildi. "
                    "Pasajı okuyup doğrulayın; birebir eşleşme yok."
                ],
            }
            if approx
            else {}
        ),
        "error_message": None,
        "live": True,
        "limit": 25,
        "match_count": match_count,
        **({"truncated": True} if truncated else {}),
        **_pdf_fields(doc),
        "resmi_gazete_kontrolu": await _rg_kontrol(mevzuat_id, body),
    }


@app.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
    name="mevzuat_outline",
    description=(
        "Mevzuatın madde ağacını (içindekiler) getirir. Dönen madde_id değeri "
        "mevzuat_madde_getir çağrısı içindir; id uydurma. Maddesiz türlerde "
        "(tebliğ, CB kararı/genelgesi) has_outline=false döner; o durumda "
        "mevzuat_getir ile tam metni alın. madde_no verilirse yalnız kaynakta "
        "gerçek madde numarasıyla tam eşleşen adayları döndürür; belirsiz veya "
        "eksik taramada tekil sonuç iddiası kurmaz. Filtre verilmezse ağaç 200 "
        "satırlık parçalarla döner; has_more/next_baslangic ile devam edin."
    ),
)
async def mevzuat_outline(
    mevzuat_id: str = Field(..., description="mevzuat_ara sonucundaki mevzuat_id"),
    madde_no: Annotated[
        str,
        _NULL_STR,
        Field(description=(
            "İsteğe bağlı tam madde numarası filtresi: ör. 42, Ek Madde 2, "
            "Geçici Madde 1. Başlıkta arama yapmaz; desteklenmeyen biçimi "
            "kesin eşleşme saymaz. Boş = filtre yok."
        )),
    ] = "",
    baslangic: int = Field(
        0, ge=0, description="Filtresiz ağaçta kaçıncı satırdan başlanacağı (önceki yanıttaki next_baslangic)."
    ),
) -> dict:
    import asyncio

    if not mevzuat_id.strip():
        raise ValueError("mevzuat_id boş olamaz.")
    mevzuat_id = mevzuat_id.strip()
    madde_no = madde_no or None  # "" = filtre verilmedi
    requested = _parse_madde_no(madde_no) if madde_no is not None else None
    if madde_no is not None and requested is None:
        return {
            "mevzuat_id": mevzuat_id,
            "requested_madde_no": madde_no,
            "match_status": "unrecognized_filter_format",
            "candidates": [],
            "candidate_count": 0,
            "scan_complete": False,
            "scan_reasons": ["unsupported_filter_format"],
            "scan": {
                "nodes_scanned": 0,
                "unrecognized_source_numbers": 0,
                "max_depth": _MAX_OUTLINE_DEPTH,
            },
            "source_status": "not_queried",
            "live": None,
            "note": "Madde numarası biçimi tanınmadı; kaynak ağacı sorgulanmadı.",
        }
    try:
        nodes, error = await asyncio.wait_for(
            _mevzuat_client.get_article_tree(mevzuat_id), 50
        )
    except asyncio.TimeoutError:
        if madde_no is not None:
            return {
                "mevzuat_id": mevzuat_id,
                "requested_madde_no": madde_no,
                "match_status": "source_timeout",
                "candidates": [],
                "candidate_count": 0,
                "scan_complete": False,
                "scan_reasons": [],
                "source_status": "timeout",
                "error_message": "upstream_timeout", "note": _TIMEOUT_NOTE,
                "live": False,
            }
        return {
            "mevzuat_id": mevzuat_id,
            "outline": [],
            "total": 0,
            "has_outline": False,
            "error_message": "upstream_timeout", "note": _TIMEOUT_NOTE,
            "live": False,
        }
    except Exception as exc:
        if madde_no is None:
            raise
        return {
            "mevzuat_id": mevzuat_id,
            "requested_madde_no": madde_no,
            "match_status": "source_error",
            "candidates": [],
            "candidate_count": 0,
            "scan_complete": False,
            "scan_reasons": [],
            "source_status": "error",
            "error_message": str(exc) or type(exc).__name__,
            "live": False,
        }
    if error:
        if madde_no is not None:
            return {
                "mevzuat_id": mevzuat_id,
                "requested_madde_no": madde_no,
                "match_status": "source_error",
                "candidates": [],
                "candidate_count": 0,
                "scan_complete": False,
                "scan_reasons": [],
                "source_status": "error",
                "error_message": _mevzuat_error(error),
                "live": False,
            }
        return {
            "mevzuat_id": mevzuat_id,
            "outline": [],
            "total": 0,
            "has_outline": False,
            "error_message": _mevzuat_error(error),
            "live": False,
        }

    if madde_no is not None:
        if nodes is None or (
            isinstance(nodes, (list, tuple)) and not nodes
        ):
            return {
                "mevzuat_id": mevzuat_id,
                "requested_madde_no": madde_no,
                "match_status": "source_tree_missing",
                "candidates": [],
                "candidate_count": 0,
                "scan_complete": False,
                "scan_reasons": [],
                "source_status": "empty",
                "live": True,
                "note": "Kaynak madde ağacı boş; bu, maddenin hukuken bulunmadığını göstermez.",
            }
        filtered = _filtered_madde_outline(nodes, requested)
        if filtered["match_status"] == "incomplete_scan" and not filtered["scan"].get(
            "nodes_scanned"
        ):
            filtered["match_status"] = "source_tree_unusable"
        return {
            "mevzuat_id": mevzuat_id,
            "requested_madde_no": madde_no,
            "source_status": "available",
            **filtered,
            "live": True,
            "resmi_gazete_kontrolu": await _rg_kontrol(mevzuat_id),
        }

    flat: list = []

    def walk(items, depth: int):
        if depth > _MAX_OUTLINE_DEPTH or not isinstance(items, list):
            return
        for node in items:
            dumped = (
                node.model_dump(by_alias=False)
                if hasattr(node, "model_dump")
                else dict(node)
                if isinstance(node, dict)
                else {}
            )
            children = dumped.pop("children", []) or []
            if not isinstance(children, list):
                children = []
            madde_id = dumped.get("madde_id")
            flat.append(
                {
                    "madde_id": str(madde_id) if madde_id is not None else None,
                    "madde_no": dumped.get("madde_no"),
                    "baslik": dumped.get("madde_baslik")
                    or dumped.get("title")
                    or dumped.get("description"),
                    "depth": depth,
                }
            )
            if children:
                walk(children, depth + 1)

    walk(list(nodes or []), 0)
    flat = [row for row in flat if row["madde_id"]]
    if not flat:
        return {
            "mevzuat_id": mevzuat_id,
            "outline": [],
            "total": 0,
            "has_outline": False,
            "error_message": None,
            "live": True,
            "note": "Madde ağacı boş; tebliğ/CB kararı/genelgesi gibi maddesiz tür olabilir. Tam metin için mevzuat_getir kullanın.",
        }
    total = len(flat)
    page_rows = flat[baslangic : baslangic + _OUTLINE_PAGE_ROWS]
    result = {
        "mevzuat_id": mevzuat_id,
        "outline": page_rows,
        "total": total,
        "has_outline": True,
        "error_message": None,
        "live": True,
        "has_more": baslangic + len(page_rows) < total,
        "resmi_gazete_kontrolu": await _rg_kontrol(mevzuat_id),
    }
    if result["has_more"] or baslangic:
        # Sessiz kesme yok: ağaç parça parça döner; eksiksiz liste için next_baslangic ile devam edin.
        result["baslangic"] = baslangic
        if result["has_more"]:
            result["partial"] = True
            result["next_baslangic"] = baslangic + len(page_rows)
            result["note"] = (
                f"Madde ağacı {total} satırdan {baslangic + 1}-{baslangic + len(page_rows)} arası döndü; "
                f"devamı için baslangic={result['next_baslangic']} ile çağırın. Belirli bir madde için madde_no verin."
            )
        elif not page_rows:
            result["note"] = f"baslangic ({baslangic}) ağaç satır sayısını ({total}) aşıyor."
    return result


@app.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
    name="mevzuat_madde_getir",
    description=(
        "Tek maddenin metnini getirir. madde_id yalnız mevzuat_outline "
        "sonucundan alınır; uydurma. Uzun maddelerde page artırılır. Resmî Gazete "
        "değişiklik uyarısı (resmi_gazete_kontrolu) mevzuat_outline/mevzuat_getir yanıtındadır."
    ),
)
async def mevzuat_madde_getir(
    madde_id: str = Field(..., description="mevzuat_outline sonucundaki madde_id"),
    page: int = Field(1, ge=1),
    page_size: int = Field(12000, ge=1000, le=20000),
) -> dict:
    import asyncio

    from bedesten_client import _strip_html

    from .index import now
    from .tools_v2 import chunk

    if not madde_id.strip():
        raise ValueError("madde_id boş olamaz.")
    madde_id = madde_id.strip()
    try:
        doc = await asyncio.wait_for(
            _mevzuat_client.get_article_content(madde_id), 160
        )
    except asyncio.TimeoutError:
        return {
            "madde_id": madde_id,
            "error_message": "upstream_timeout", "note": _TIMEOUT_NOTE,
            "live": False,
        }
    if doc.error_message or not doc.content:
        return {
            "madde_id": madde_id,
            "error_message": _mevzuat_error(doc.error_message) or "empty_document",
            "live": False,
        }
    body = (
        _strip_html(doc.content)
        if "html" in (doc.mime_type or "").lower()
        else doc.content
    )
    if not body.strip():
        return {
            "madde_id": madde_id,
            "error_message": "empty_document",
            "live": False,
        }
    try:
        result = chunk(body, page, page_size)
    except ValueError as exc:
        return {
            "madde_id": madde_id,
            "error_message": str(exc),
            "live": True,
            "text": None,
        }
    current_hash = _text_hash(doc, result["sha256"])
    prev = await asyncio.to_thread(CACHE.remember_mevzuat, "madde:" + madde_id, None, None, current_hash)
    return {
        "madde_id": madde_id,
        **result,
        **_pdf_fields(doc),
        "error_message": None,
        "live": True,
        "checked_at": now(),
        "text_changed_since_last_fetch": _same_scheme(prev, current_hash) and prev != current_hash,
        "hash_baseline_migrated": bool(prev) and not _same_scheme(prev, current_hash),
    }


@app.tool(
    annotations={"readOnlyHint": True, "openWorldHint": True},
    name="ictihat_cache_liste",
    description="Canlıdan getirilip önbelleğe alınmış kararların daire/etiket listesi. Büyük arşiv için ictihat_ara veya arsiv_ara kullanın.",
)
async def ictihat_cache_liste(
    birim_adi: str = Field(
        "", description="Örn. '9. Hukuk Dairesi'. Boşsa daire özeti."
    ),
    tag: str = Field("", description="Örn. cikis_kodu, arabuluculuk, hukuki_yarar"),
) -> dict:
    if tag.strip():
        return {"tag": tag.strip(), "rows": await asyncio.to_thread(CACHE.list_by_tag, tag.strip())}
    if birim_adi.strip():
        return {
            "birim_adi": birim_adi.strip(),
            "rows": await asyncio.to_thread(CACHE.list_by_daire, birim_adi.strip()),
        }
    return {"daireler": await asyncio.to_thread(CACHE.daire_ozet)}


from .compact import CompactResponses
from .tools_v2 import register
from .usage import UsageLog

register(app, CACHE)
# Outermost, so hidden-tool attempts and errors are counted too.
if os.getenv("MVE_USAGE_LOG", "on").lower() != "off":
    app.add_middleware(UsageLog(DATA / "tool-usage.sqlite"))
app.add_middleware(CompactResponses())


def get_mcp_app():
    return app


def main():
    app.run(show_banner=False)


if __name__ == "__main__":
    main()
