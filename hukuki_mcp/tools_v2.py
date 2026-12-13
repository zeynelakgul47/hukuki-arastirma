"""Archive-aware tools layered over the existing institutional MCP tools."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BeforeValidator, Field

from .archive_sync import read_sync_status
from .bddk_kurul import register_bddk
from .kdk_kurul import register_kdk
from .build_info import load_release_build_info
from .compact import HIDDEN_TOOLS
from .config import DATA, ROOT
from .hmgs import durum as hmgs_durum, register_hmgs
from .index import SOURCES, ArchiveIndex, now
from .institution_meta import (
    INSTITUTION_NOTES,
    binding_effect,
    extract_body,
    institution_metadata,
    is_partial,
    result_passage,
)
from .kvkk_kurul import register_kvkk
from .nobetci import summary_for_status as nobetci_summary
from .mevzuat_degisiklik import CHECK_TIMEOUT_S as MEVZUAT_CHECK_TIMEOUT_S, decision_check
from .query import (
    court_matches,
    failed_document_body,
    passages,
    sentence_snippet_query,
    tolerant_fts,
    tr_lower,
    turkey_day,
    verify_quote,
)
from .research import Research
from .semantic import QueryEncoder, SemanticError, SemanticIndex, verify_encoder
from .sigorta_tahkim_kurul import register_sigorta_tahkim
from .source_policy import disabled_result, disabled_sources
from .supplement import LocalLibrary, Supplement, fill_docket, missing_docket
from .upstream import UnsupportedFilterError, Upstream

# 0.4.17'de null kabul eden isteğe bağlı parametreler: açık null boş değere çevrilir (şema anyOf null üretmez).
_NULL_LIST = BeforeValidator(lambda v: [] if v is None else v)
_NULL_DICT = BeforeValidator(lambda v: {} if v is None else v)
_NULL_STR = BeforeValidator(lambda v: "" if v is None else v)
Source = Literal["otomatik", "yerel", "canli", "birlesik"]
CourtSource = Literal["yargitay", "danistay", "emsal", "aym_bb", "aym_norm", "kyb"]
INSTITUTIONS = {
    "gib": ("search_gib_ozelge", "keywords", "get_gib_ozelge_document_markdown"),
    "rekabet": (
        "search_rekabet_kurumu_decisions",
        "PdfText",
        "get_rekabet_kurumu_document",
    ),
    "kvkk": ("search_kvkk_kurul_decisions", "keywords", "get_kvkk_kurul_document_markdown"),
    "bddk": ("search_bddk_kurul_decisions", "keywords", "get_bddk_kurul_document_markdown"),
    "btk": ("search_btk_decisions", "keywords", "get_btk_document_markdown"),
    "kdk": ("search_kdk_kararlari", "keywords", "get_kdk_karari_markdown"),
    "sigorta_tahkim": (
        "search_sigorta_tahkim_kurul_decisions",
        "keywords",
        "get_sigorta_tahkim_kurul_document_markdown",
    ),
    "sayistay": (
        "search_sayistay_unified",
        "karar_tamami",
        "get_sayistay_document_unified",
    ),
    "uyusmazlik": (
        "search_uyusmazlik_decisions",
        "icerik",
        "get_uyusmazlik_document_markdown_from_url",
    ),
}
# Aramayı zaten yerel indeksten yapan kurumlar: kurum_karari_ara yerel sonuçları ayrıca eklemez (çifte sonuç olmaz),
# kurum_karari_getir metni ikinci kez önbelleğe/yerel indekse yazmaz.
LOCAL_INDEX_INSTITUTIONS = frozenset({"sigorta_tahkim"})
# 30.10.2026: KİK kaynağı kaldırıldı (eski EKAP kapandı; ekapv2 insan doğrulaması ister, aşılmaz, başka resmî/açık kaynak yok).
RETIRED_INSTITUTIONS = {
    "kik": "KİK (Kamu İhale Kurulu) kararları bu sistemde yoktur: resmî kaynak (ekapv2.kik.gov.tr) insan doğrulaması "
    "istediği için otomatik erişim yapılamaz. Kararlara https://ekapv2.kik.gov.tr/sorgulamalar/kurul-kararlari "
    "adresinden elle bakın.",
}
# Yalnız belirli kurumlara özgü kaynak notları (diğer kurumların yanıtı değişmez); tanım institution_meta'da.
INSTITUTION_NOTE_FIELDS = {k: {"source_note": v} for k, v in INSTITUTION_NOTES.items()}


def _local_index_flags(supplement):
    """Sigorta Tahkim yerel indeksinin eksiklerini (ağsız) ``incomplete`` + not olarak bildirir."""
    from .sigorta_tahkim_kurul import local_index_status

    try:
        status = local_index_status(supplement)
    except (sqlite3.Error, OSError, ValueError):
        return {"incomplete": True, "note": "Yerel Sigorta Tahkim indeksi okunamadı; sonuçlar eksik olabilir."}
    out, notes = {}, []
    if not status["latest_issue"] or status["missing_issues"]:
        out["incomplete"] = True
        out["missing_issues"] = status["missing_issues"]
        notes.append("Yerel indeks tamam değil; sonuçlar yalnız indekslenmiş sayıları kapsar (canlı arama indeksi tamamlar).")
    bad = sorted({*status["failed_issues"], *status["partial_text_issues"]})
    if bad:
        out["incomplete"] = True
        out["failed_issues"] = status["failed_issues"]
        out["partial_text_issues"] = status["partial_text_issues"]
        notes.append("Bazı sayıların taranmış sayfaları okunamadı: " + ", ".join(map(str, bad)) + ".")
    if notes:
        out["note"] = " ".join(notes)
    return out


def _friendly_error(exc):
    """Opak sınıf adı yerine okunur hata metni (kurum araması istisnası)."""
    name = type(exc).__name__
    errors = getattr(exc, "errors", None)
    if name == "ValidationError" and callable(errors):
        try:
            fields = sorted({".".join(str(p) for p in e.get("loc", ())) for e in errors()})
        except Exception:  # noqa: BLE001
            fields = []
        return (
            "Kurum yanıtı beklenen biçimde işlenemedi (alan doğrulama hatası"
            + (": " + ", ".join(fields[:8]) if fields else "")
            + "). Kaynak site bazı alanları boş/beklenmedik döndürmüş olabilir; sorguyu daraltıp yeniden deneyin."
        )
    text = " ".join(str(exc).split())[:300]
    if isinstance(exc, UnsupportedFilterError):
        return text  # Türkçe, filtre adlarını içerir
    return f"{name}: {text}" if text else name


def _institution_note(kurum):
    note = INSTITUTION_NOTES.get(kurum)
    return {"source_note": note} if note else {}


def _binding_field(kurum):
    binding = binding_effect(kurum)
    return {"baglayicilik": binding} if binding else {}


def _institution_extras(kurum, full):
    """Kural tabanlı ek alanlar: baglayicilik (sabit açıklama) ve sonuc (karar metninden hüküm pasajı).
    ``full`` sayfalama öncesi yanıttır; karar metni değişmez, alanlar yanına eklenir."""
    out = {}
    binding = binding_effect(kurum, full)
    if binding:
        out["baglayicilik"] = binding
    result = result_passage(kurum, full)
    if result["sonuc"]:
        out["sonuc"] = result["sonuc"]
    if result["sonuc_notu"]:
        out["sonuc_notu"] = result["sonuc_notu"]
    return out


def chunk(body, page, page_size):
    total = max(1, (len(body) + page_size - 1) // page_size)
    if page > total:
        raise ValueError(f"Belge {total} sayfa; istenen sayfa yok.")
    start = (page - 1) * page_size
    return {
        "text": body[start : start + page_size],
        "start": start,
        "end": min(start + page_size, len(body)),
        "page": page,
        "total_pages": total,
        "total_characters": len(body),
        "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
        "has_more": page < total,
    }


def paginate_or_error(identity, body, page, page_size):
    """Sayfa taşmasında istisna yerine hata dict'i döndürür."""
    try:
        return chunk(body, page, page_size), None
    except ValueError as exc:
        return None, {
            "id": identity,
            "error": "page_not_found",
            "message": str(exc),
            "text": None,
        }


_EXACT_DOCKET_LIMIT = 50
# Kelime araması 0 sonuç verince birer kelime çıkararak en çok bu kadar yeniden deneme, toplam bu süre içinde.
_RELAX_ATTEMPTS = 3
_RELAX_BUDGET_S = 30  # ilk AND sorgusunun başından sayılır (sayım dahil)
_RELAX_SKIP_AFTER_S = 10  # ilk AND bu kadar sürdüyse gevşetme yapılmaz (yanıt istemci zaman aşımını aşmasın)
_TOLERANS_BUDGET_S = 15  # ilk sorgudan itibaren toleranslı aramanın son anı (gevşetme için 15 sn kalır)
_TOLERANS_ESIK = 10  # birebir (ek farksız) sonuç bu sayıdan azsa ek toleranslı arama eklenir (limit küçükse limit)
_DOCKET_PLACEHOLDERS = {"", "-", "0"}  # yer tutucu künye: birleştirmede eksik sayılır


def _karma_merge(kelime_rows, anlamsal_rows):
    """İki yöntemin ortak bulduğu kararlar önce (anlamsal sırasıyla), sonra 2 anlamsal : 1 kelime sırayla.
    21.10.2026 kör puanlı 30 soruda ilk-10 uygunluk: RRF k=60 0,69 → bu düzen 0,73; ilk sıra uygun 0,80 → 0,83.
    Kelime listesi kısa/boşsa anlamsal sıra korunur; her yöntemin kendi sırası bozulmaz."""
    kelime_ids = {r["id"] for r in kelime_rows}
    anlamsal_ids = {r["id"] for r in anlamsal_rows}
    kelime_by_id = {r["id"]: r for r in kelime_rows}
    merged = [{**r, "eslesme": ["kelime", "anlamsal"],
               **{k: True for k in ("ek_toleransi", "kelime_azaltma") if kelime_by_id[r["id"]].get(k)}}
              for r in anlamsal_rows if r["id"] in kelime_ids]
    sem = [{**r, "eslesme": ["anlamsal"]} for r in anlamsal_rows if r["id"] not in kelime_ids]
    # Kelime desteği ölçüldüyse (karma): anlamsal sonuçlar metninde geçen anahtar terim sayısına göre gruplanır (çok → az; grup içinde
    # anlamsal sıra korunur). Hiçbir anahtar terimi içermeyenler 2:1 düzenine katılmaz: kelime sonuçları bittikten sonra en sona
    # eklenir ve `kelime_yok` ile işaretlenir (kelime araması terimleri içeren kararları bulmuşken onların önüne geçmesin).
    # Hiçbiri silinmez.
    tail = []
    if any("kelime_destegi" in r for r in sem):
        sem = sorted(sem, key=lambda r: -r.get("kelime_destegi", 0))
        tail = [{**r, "kelime_yok": True} for r in sem if not r.get("kelime_destegi", 0)]
        sem = [r for r in sem if r.get("kelime_destegi", 0)]
    kw = [{**r, "eslesme": ["kelime"]} for r in kelime_rows if r["id"] not in anlamsal_ids]
    while sem or kw:
        merged.extend(sem[:2])
        merged.extend(kw[:1])
        del sem[:2], kw[:1]
    return merged + tail


def _collapse_same_docket(rows):
    """Bedesten aynı kararı iki document_id ile yayımlayabiliyor (25.10.2026: senkronla gelen 115 bin kararda 107 çift).
    Aynı kaynak+daire+esas+karar+tarih ilk satırda birleşir; öteki kimlikler `ayni_kunye_ids` alanında kalır.
    Künyesi eksik satır birleştirilmez (farklı kararları yanlışlıkla gizlememek için)."""
    out, first = [], {}
    for row in rows:
        key = tuple(str(row.get(k) or "").strip() for k in ("source", "court", "esas_no", "karar_no", "karar_tarihi"))
        if any(part in _DOCKET_PLACEHOLDERS for part in key):
            out.append(row)
            continue
        if key in first:
            kept = first[key]
            same = kept.setdefault("ayni_kunye_ids", [])
            for other in (row["id"], *row.get("ayni_kunye_ids", [])):
                if other != kept["id"] and other not in same:
                    same.append(other)
            if "eslesme" in row:  # karmada iki kimlik iki yöntemden gelmiş olabilir: ikisini de göster
                kept["eslesme"] = list(dict.fromkeys([*kept.get("eslesme", []), *row["eslesme"]]))
                if "kelime" in kept["eslesme"]:
                    kept.pop("kelime_yok", None)
            continue
        first[key] = row = {**row, **({"ayni_kunye_ids": list(row["ayni_kunye_ids"])} if "ayni_kunye_ids" in row else {})}
        out.append(row)
    return out


def _keep_rows_with_words(index, rows, words):
    """Az sayıdaki tam eşleşen satırdan, metninde tüm kelimeleri (tr_lower alt dizgi) içerenleri bırakır."""
    from .query import tr_lower

    def fold(value):
        # FTS (unicode61) "KIRA" ile "kira"yı aynı sayar; tr_lower ise "kıra" yapar: iki tarafı da ı→i katla.
        return tr_lower(value).replace("ı", "i")

    wanted = [fold(w.strip()) for w in words]
    kept = []
    for row in rows:
        doc = index.get(row["id"]) or {}
        text = fold(str(doc.get("text") or ""))
        if all(w in text for w in wanted):
            kept.append(row)
    return kept


_DOCKET_RE = re.compile(r"^(?:([EK])\s*\.?\s*)?(\d{4})\s*/\s*(\d{1,7})$", re.IGNORECASE)


def _docket_pattern(kelimeler):
    """Kelimelerden biri tam ``YYYY/N`` (E./K. önekli) kalıbıysa ``(sütun|None, "YYYY/N", diğer kelimeler)``."""
    for i, word in enumerate(kelimeler):
        match = _DOCKET_RE.match(word.strip())
        if match:
            kind = {"E": "esas_no", "K": "karar_no"}.get((match.group(1) or "").upper())
            return kind, f"{match.group(2)}/{int(match.group(3))}", [k for j, k in enumerate(kelimeler) if j != i]
    return None, "", list(kelimeler)


_PAGING_KEYS = frozenset({"page", "page_number", "page_size", "ek"})


def _identity_parameters(row):
    """Yerel kurum kaydının ``get_parameters``'ından sayfalama dışı kimlik alanları (``str`` değerli), yoksa ``None``.

    BDDK kayıtları ``url`` ile de alınmış olabilir: adres, kimliğe (``id``; Detay sayfalılarda ``d`` önekli) çevrilir.
    Boş/iç içe/anlaşılamayan değerde ``None`` döner (eleme yapılmaz).
    """
    params = row.get("get_parameters")
    if not isinstance(params, dict):
        return None
    ident = {}
    for key, value in params.items():
        if key in _PAGING_KEYS:
            continue
        if not isinstance(value, (str, int)) or isinstance(value, bool) or not str(value).strip():
            return None
        ident[str(key)] = str(value).strip()
    if row.get("source") == "bddk" and ("url" in ident or "id" in ident):
        from .bddk_kurul import normalize_target

        try:
            _, wanted = normalize_target(ident.get("url", ""), ident.get("id", ""))
        except ValueError:
            return None
        if set(ident) - {"url", "id"}:
            return None
        ident = {"id": wanted}
    return ident or None


def _without_live_duplicates(local_results, live_value):
    """Canlı sonuç LİSTESİNDE zaten bulunan kayıtları yerel sonuçlardan çıkarır.

    Kurum yerel kayıtlarının kimliği hep ``<kurum>:cache:<özet>`` olduğundan kimlik/``document_id`` eşleşmesi yoktur.
    İki güvenli yol: (1) benzersiz belge URL'si (``url``/``*_url``) eşleşmesi; (2) yerel kaydın ``get_parameters``
    kimlik alanlarının TÜMÜ, aynı adlı alanlarla bir canlı öğede birebir eşitse (BDDK ``url``/``id`` önceden
    kimliğe çevrilir; Detay sayfalı ``d`` önekli kimlikler PDF adresiyle değil kimlikle eşleşir). Belirsizlikte
    (eksik alan, tek alan eşleşmesi) elenmez: farklı bir kararı gizlemektense tekrar bırakılır.
    Üst düzey sayılar/URL'ler dışarıda kalır; birden çok kayıtta ortak sayfa URL'si (KİK FORM_URL, BDDK liste vb.)
    kimlik sayılmaz.
    """
    if not local_results or not isinstance(live_value, dict):
        return local_results
    urls, live_items = [], []
    for items in live_value.values():
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            flat = {
                str(key): str(value).strip()
                for key, value in item.items()
                if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value).strip()
            }
            live_items.append(flat)
            urls.extend(v for k, v in flat.items() if k.lower().endswith("url"))
    # Paylaşılan URL: canlı öğelerde veya yerel kayıtlarda birden çok kez geçen URL kimlik değildir.
    live_urls = {u for u in urls if urls.count(u) == 1}
    local_urls = [r.get("source_url") for r in local_results if r.get("source_url")]

    def duplicate(row):
        url = row.get("source_url")
        if url and url in live_urls and local_urls.count(url) == 1:
            return True
        ident = _identity_parameters(row)
        if ident:
            return any(all(item.get(k) == v for k, v in ident.items()) for item in live_items)
        return False

    return [row for row in local_results if not duplicate(row)]


def _dedupe_local(rows):
    """Aynı belge önbellekte iki parametre biçimiyle (örn. KVKK icerik_id ve url) iki kez saklanmış olabilir.
    Yalnız belge URL'si VE künye (karar_no ya da başlık) birlikte aynıysa ilki tutulur; ortak sayfa URL'li
    farklı kayıtlar (KİK FORM_URL gibi) künyeleri farklı olduğundan birleşmez."""
    seen, out = set(), []
    for row in rows:
        url = row.get("source_url")
        label = row.get("karar_no") or row.get("baslik")
        key = (url, label) if isinstance(url, str) and url and isinstance(label, str) and label.strip() else None
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        out.append(row)
    return out


def _nonempty_equal(left, right):
    return isinstance(left, str) and bool(left.strip()) and left == right


def _reports_error(value):
    return isinstance(value, dict) and bool(
        value.get("error") or value.get("error_message")
    )


def _trim_aym_response(value, body):
    """Return a presentation copy; never mutate the upstream payload."""
    document_data = value.get("document_data") if isinstance(value, dict) else None
    if (
        not isinstance(value, dict)
        or _reports_error(value)
        or _reports_error(document_data)
        or not isinstance(body, str)
        or not body.strip()
    ):
        return value
    result = dict(value)
    if _nonempty_equal(result.get("markdown_chunk"), body):
        result.pop("markdown_chunk")
    document_data = result.get("document_data")
    if (
        isinstance(document_data, dict)
        and not _reports_error(document_data)
        and _nonempty_equal(
            document_data.get("markdown_chunk"), body
        )
    ):
        document_copy = dict(document_data)
        document_copy.pop("markdown_chunk")
        result["document_data"] = document_copy
    return result


# Bedesten ham künyesindeki yinelenen/yanıltıcı alanlar: esas/karar yıl-sıra ayrıştırmaları (esasNo/kararNo zaten
# var), itemType ve UTC "kararTarihi" (gece yarısı yerel tarih UTC'ye çevrildiği için bir gün geri kayar).
_BEDESTEN_REDUNDANT_META = ("esasNoYil", "esasNoSira", "kararNoYil", "kararNoSira", "itemType", "kararTarihi")


def _local_karar_tarihi(value):
    """Bedesten UTC zaman damgasından (örn. 2015-02-11T22:00:00Z) Türkiye yerel takvim gününü ``GG.AA.YYYY`` verir."""
    day = turkey_day(str(value), "", unparsable="none")  # zaman dilimsiz damga UTC sayılır
    if day is None:
        return None
    return f"{day[8:10]}.{day[5:7]}.{day[:4]}"


def _trim_bedesten_metadata(metadata, markdown):
    """Dış kopyada yalnız tam-metin yinelemesini ve gereksiz/yanıltıcı künye alanlarını çıkarır."""
    if not isinstance(metadata, dict) or _reports_error(metadata):
        return metadata
    result = dict(metadata)
    if _nonempty_equal(result.get("markdown_content"), markdown):
        result.pop("markdown_content")
    if not result.get("kararTarihiStr") and result.get("kararTarihi"):
        day = _local_karar_tarihi(result["kararTarihi"])  # doğru yerel tarih yoksa UTC'den çevrilir
        if day:
            result["kararTarihiStr"] = day
    for key in _BEDESTEN_REDUNDANT_META:
        # Tarih alanı yalnız yerine geçecek dolu bir kararTarihiStr varsa silinir; çözülemediyse olduğu gibi kalır.
        if key == "kararTarihi" and not result.get("kararTarihiStr"):
            continue
        result.pop(key, None)
    return result


def _trim_sayistay_payload(value):
    """Keep Sayıştay's top-level canonical text without mutating its payload."""
    if not isinstance(value, dict) or _reports_error(value):
        return value
    body = value.get("markdown_content")
    document_data = value.get("document_data")
    if (
        not isinstance(document_data, dict)
        or _reports_error(document_data)
        or not _nonempty_equal(
            document_data.get("markdown_content"), body
        )
    ):
        return value
    result = dict(value)
    document_copy = dict(document_data)
    document_copy.pop("markdown_content")
    result["document_data"] = document_copy
    return result


_SAYISTAY_PAGE = 20000  # Genel Kurul kararları 50-60 bin karakter olabiliyor


def _page_sayistay(value, page):
    """Sayıştay belgesini 20 bin karakterlik sayfalara böler (yerel kayıt ve önbellek tam metni tutar)."""
    if not isinstance(value, dict) or _reports_error(value) or not isinstance(value.get("markdown_content"), str):
        return value
    body = value["markdown_content"]
    total = max(1, -(-len(body) // _SAYISTAY_PAGE))
    if page > total:
        return {"error": "page_not_found", "error_message": f"Belge {total} sayfa; istenen sayfa yok.",
                "total_pages": total, "decision_id": value.get("decision_id"), "source_url": value.get("source_url")}
    if total == 1:
        return value  # kısa belge olduğu gibi
    start = (page - 1) * _SAYISTAY_PAGE
    return {**value, "markdown_content": body[start:start + _SAYISTAY_PAGE], "page_number": page,
            "total_pages": total, "has_more": page < total, "total_characters": len(body)}


def _is_page_error(value):
    return isinstance(value, dict) and value.get("error") == "page_not_found"


_BTK_DATE = r"(\d{1,2})[./](\d{1,2})[./]((?:19|20)\d{2})"
_BTK_LABELED_DATE = re.compile(r"karar\s+tarihi\s*:\s*" + _BTK_DATE)
_BTK_HEADER_DATE = re.compile(r":\s*" + _BTK_DATE)
_BTK_HEADER_NUMBER = re.compile(r":\s*((?:19|20)\d{2})/[a-zçğıöşü]")


def _btk_pdf_date(value):
    """BTK PDF başlığındaki "Karar Tarihi" (ilk sayfa); liste tarihi sitede yanlış girilmiş olabiliyor.
    Etiket ile değer çoğu PDF'te ayrı sütunda: etiketli eşleşme yoksa ilk ":" tarihi alınır, ama başlıkta başka
    tarih etiketi (Toplantı Tarihi) varsa ya da yılı karar numarasının yılını tutmuyorsa tarih verilmez, uyarı verilir."""
    chunk = value.get("markdown_chunk") if isinstance(value, dict) else None
    if not isinstance(chunk, str) or value.get("current_page", 1) != 1 or value.get("pdf_karar_tarihi"):
        return value
    from .query import tr_lower

    head = tr_lower(chunk[:800])
    if "karar tarihi" not in head:
        return value
    match = _BTK_LABELED_DATE.search(head)
    if not match and "toplantı tarihi" in head:
        return {**value, "pdf_karar_tarihi_uyarisi": "PDF başlığında birden çok tarih etiketi var; karar tarihini PDF'ten okuyun."}
    match = match or _BTK_HEADER_DATE.search(head)
    if not match:
        return value
    day, month, year = (int(x) for x in match.groups())
    try:
        found = datetime(year, month, day).date().isoformat()
    except ValueError:
        return value
    number = _BTK_HEADER_NUMBER.search(head)
    if number and number.group(1) != str(year):
        return {**value, "pdf_karar_tarihi_uyarisi": (
            f"PDF başlığındaki tarih ({found}) karar numarasının yılını ({number.group(1)}) tutmuyor; "
            "karar tarihini PDF'ten okuyun."
        )}
    return {**value, "pdf_karar_tarihi": found}


def _btk_date_warnings(value):
    """Karar numarasındaki yıl liste tarihiyle uyuşmuyorsa karara uyarı ekler (tarih değiştirilmez)."""
    if not isinstance(value, dict) or not isinstance(value.get("decisions"), list):
        return value
    out = []
    for item in value["decisions"]:
        number, date = (item.get("decision_no") or "", item.get("decision_date") or "") if isinstance(item, dict) else ("", "")
        if re.match(r"(?:19|20)\d{2}/", number) and re.match(r"(?:19|20)\d{2}-", date) and number[:4] != date[:4]:
            item = {**item, "tarih_uyarisi": (
                f"Listedeki tarih ({date}) karar numarasının yılıyla ({number[:4]}) uyuşmuyor; "
                "kesin karar tarihi için kararı okuyun (pdf_karar_tarihi)."
            )}
        out.append(item)
    return {**value, "decisions": out}


def _fix_bddk_letters(value):
    """Eski önbellekteki BDDK metinleri: PDF yazı tipi eşlemesinden gelen "Đ" (U+0110) → "İ" (yeni metinler zaten düzeltilir)."""
    if isinstance(value, str):
        return value.replace("Đ", "İ")
    if isinstance(value, dict):
        return {k: _fix_bddk_letters(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_fix_bddk_letters(v) for v in value]
    return value


def register(app, cache, index=None, upstream=None, semantic=None, encoder=None):
    from bedesten_mcp_module.enums import get_full_birim_adi

    archive = index or ArchiveIndex()
    # Anlamsal dizin ve sorgu kodlayıcı tembel çalışır: dizin yoksa `ready: False` (kelime araması etkilenmez).
    semantic = semantic or SemanticIndex(Path(os.getenv("MVE_SEMANTIC_DIR", str(DATA / "semantic"))))
    encoder = encoder or QueryEncoder(
        Path(os.getenv("MVE_SEMANTIC_MODEL_DIR", str(DATA / "models" / "embeddinggemma"))),
        "task: search result | query: ",
        threads=int(os.getenv("MVE_SEMANTIC_THREADS", "2")),
    )
    supplement = Supplement(cache.db_path.with_name("canli-ek-index.sqlite"))
    index = LocalLibrary(archive, supplement)
    live = upstream or Upstream(app, cache)
    build_info = load_release_build_info(ROOT / "release-manifest.json")

    async def save_extra(*args):
        try:
            await asyncio.to_thread(supplement.put, *args)
        except (sqlite3.Error, OSError) as exc:
            return "incremental_index_" + type(exc).__name__
        return None

    async def live_search(query, **args):
        result = await live.search(query, **args)
        cache_errors = []
        for hit in result.get("results", []):
            warning = await save_extra(hit["id"], hit)
            if warning:
                cache_errors.append(warning)
                break
        if cache_errors:
            result["cache_warnings"] = cache_errors
        # Zaman damgası yanıtta bir kez (live_details.checked_at); sonuç başına tekrar eden alanlar
        # birleştirmeden SONRA Research.search içinde temizlenir (yerel canlı-ek kopyalar dahil).
        hits = result.get("results") or []
        checked = next((h["checked_at"] for h in hits if h.get("checked_at")), None)
        if checked:
            result["checked_at"] = checked
        return result

    from .archive_sync import failed_documents

    research = Research(
        index, live_search,
        failed_lookup=lambda esas, karar: failed_documents(DATA / "archive-sync.sqlite", esas, karar),
    )
    from .guide import register_guide

    register_guide(app)
    register_kvkk(app, cache=cache)
    register_bddk(app, cache=cache)
    register_kdk(app, cache=cache)
    register_hmgs(app)
    register_sigorta_tahkim(app, cache=cache, supplement=supplement)

    async def remember_court(src, did, body, meta):
        inferred = src or {
            "YARGITAYKARARI": "yargitay",
            "DANISTAYKARAR": "danistay",
            "KYB": "kyb",
            "YERELHUKUK": "emsal",
            "ISTINAFHUKUK": "emsal",
        }.get(meta.get("court_type"))
        if not inferred:
            return
        rawdate = meta.get("karar_tarihi") or ""
        day = None
        for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y"):
            try:
                day = datetime.strptime(rawdate[:10], fmt).date().isoformat()  # noqa: DTZ007 - calendar date only
                break
            except ValueError:
                continue
        payload = {
            "source": inferred,
            "document_id": did,
            "court": meta.get("birim_adi"),
            "esas_no": meta.get("esas_no"),
            "karar_no": meta.get("karar_no"),
            "karar_tarihi": day,
            "fetched_at": meta.get("fetched_at"),
            "source_url": meta.get("metadata", {}).get("source_url"),
            "partial_document": False,
        }
        if missing_docket(payload):
            # Canlı belge yanıtı künye taşımaz: künyesiz kayıt daire/esas/tarih filtreli yerel aramada görünmez olur.
            try:
                row = await asyncio.to_thread(archive.get, f"{inferred}:{did}")
            except (sqlite3.Error, ValueError, OSError):
                row = None
            payload = fill_docket(payload, row, body, inferred)
        return await save_extra(f"{inferred}:{did}", payload, body)

    from fastmcp.exceptions import NotFoundError

    blocked = disabled_sources()
    hidden_tools = {
        tool
        for name in blocked
        for tool in (INSTITUTIONS[name][0], INSTITUTIONS[name][2])
    }
    # The vendor health aggregate probes disabled institutions too.
    hidden_tools.add("check_government_servers_health")
    for name in (
        "ictihat_ara",
        "ictihat_getir",
        "aym_ictihat_ara",
        "arsiv_ara",
        "semantik_ictihat_ara",
        "search",
        "fetch",
        # Yeni EKAP API'si (ekapv2) insan doğrulaması ister; vendor KİK araçları kullanılmaz.
        "search_kik_v2_decisions",
        "get_kik_v2_document_markdown",
        # Vendor KVKK araçları ücretli arama servisine (Brave) bağlıdır; resmi site istemcisi kullanılır.
        "search_kvkk_decisions",
        "get_kvkk_document_markdown",
        # Vendor BDDK araçları ücretli arama servisine (Tavily) bağlıdır; resmi site istemcisi kullanılır.
        "search_bddk_decisions",
        "get_bddk_document_markdown",
        # Vendor Sigorta Tahkim araçları ücretli arama servisine (Tavily) bağlıdır; yerel dergi indeksi kullanılır.
        "search_sigorta_tahkim_decisions",
        "get_sigorta_tahkim_document_markdown",
        "search_within_sigorta_tahkim_issue",
        # Anlamsal arama: yalnız OPENROUTER/ORCAROUTER/EMBEDDING_PROVIDER tanımlıysa vendor tarafından eklenir;
        # MVE'nin freshness/partial yolunu atlar ve sorguyu dış servise gönderir.
        "search_bedesten_semantic",
        *hidden_tools,
    ):
        try:
            app.remove_tool(name)
        except NotFoundError:
            pass

    @app.tool(
        annotations={"readOnlyHint": True, "openWorldHint": True},
        description="Yerel arşiv + canlı mahkeme arama. Otomatik mod yerel sonuç yeterli olsa da aynı sorguyu canlıda tarih sıralı kontrol eder; freshness alanını okuyun. kaynak=yerel ağ yapmaz. Tarih sınırları ve eski ilgili kararlar korunur. Kısa hukuki terimler kullanın; boşluk AND, tırnak öbek, AND/OR/NOT; tırnaklı ifadede ek/yazım farkı (İİK'nun/İİK'nın) için alternatif_sorgular. Saf VE sorguda (OR/NOT/parantez yok) hiç sonuç yoksa 1. sayfada otomatik gevşetilir (yerel ek toleransı/kelime azaltma, sonra canlıda tırnaksız sorgu): relaxed, relaxation, warnings ve satır işaretleri (ek_toleransi, kelime_azaltma, gevsetme) bildirir. AYM canlıda düz kelimeler. esas_no+karar_no birlikte verilince kunye_durumu (eslesti/birden_cok_aday/bulunamadi) döner. legal_research_guide iş akışını açıklar; alıntı için ictihat_icinde_ara (alinti=doğrulama)/ictihat_getir.",
    )
    async def ictihat_ara(
        query: str = Field("", description="Kısa hukuki terimler"),
        kaynak: Source = "otomatik",
        guncellik: Literal["standart", "en_yeni"] = "standart",
        sources: Annotated[list[CourtSource], _NULL_LIST, Field(description="Boş = yargitay, danistay, emsal")] = [],
        court: str = Field("", description="Daire adı veya H9, HGK gibi kod"),
        esas_no: str = "",
        karar_no: str = "",
        start: str = Field("", description="Karar tarihi alt sınır YYYY-MM-DD"),
        end: str = Field("", description="Üst sınır YYYY-MM-DD"),
        order: Literal["alaka", "tarih"] = "alaka",
        page: int = Field(1, ge=1, le=100),
        limit: int = Field(10, ge=1, le=10),
        alternatif_sorgular: Annotated[
            list[str],
            _NULL_LIST,
            Field(
                max_length=2,
                description="Sonuç yoksa sırayla denenecek en çok iki kısa sorgu; filtreler değişmez.",
            ),
        ] = [],
    ) -> dict:
        return await research.search(
            query,
            kaynak=kaynak,
            guncellik=guncellik,
            sources=sources or None,
            court=get_full_birim_adi(court),
            esas_no=esas_no,
            karar_no=karar_no,
            start=start,
            end=end,
            order=order,
            page=page,
            limit=limit,
            alternatif_sorgular=alternatif_sorgular or None,
        )

    async def _arsiv_gevset(words, limit, page, common, empty, deadline) -> dict:
        """Tüm kelimelerle (AND) hiç sonuç yoksa kelime çıkararak en çok _RELAX_ATTEMPTS kez yeniden dener; geride
        her zaman en az 2 kelime kalır. Arşivde hiç geçmeyen kelimeler önce (birlikte) çıkarılır; yoksa birer birer,
        en yaygın kelimeden başlanarak (nadir kelime çoğu zaman sorgunun ayırt edici hukuki terimidir).
        Bulunan sonuçlar çıkarılan kelimeyi içermeyebilir: yanıtta açıkça bildirilir. Sayfalar aynı seçimle tutarlıdır."""
        try:
            counts = await asyncio.to_thread(archive.term_counts, words, deadline=deadline)
        except sqlite3.Error:
            counts = None
        if counts is None:  # sayım süre aşımı/arıza: sessiz kalma
            return {**empty, "partial": True,
                    "warnings": ["Kelime azaltarak yeniden arama zaman aşımı/arıza nedeniyle yapılamadı."]}
        absent = [w for w in words if counts[w] == 0]
        plans = [absent] if absent else [[w] for w in sorted(words, key=lambda w: -counts[w])]
        attempts: list[dict] = [{"kelimeler": words, "results": 0}]
        errors = False
        for dropped in plans[:_RELAX_ATTEMPTS]:
            kept = [w for w in words if w not in dropped]
            if len(kept) < 2 or time.monotonic() > deadline:
                break
            query = " AND ".join('"' + k + '"' for k in kept)
            try:
                found = await asyncio.to_thread(
                    index.search, query, limit=limit, page=page, deadline=deadline, **common
                )
                if not found.get("results") and not found.get("error") and page > 1:
                    # Bu seçim 1. sayfada sonuç verdiyse sonuçlar bitmiştir: başka seçime geçip sayfaları karıştırma.
                    first = await asyncio.to_thread(
                        index.search, query, limit=1, page=1, deadline=deadline, **common
                    )
                    if first.get("results"):
                        return {**found, "relaxed": True, "dropped_terms": dropped, "query_attempts": attempts,
                                "note": "Bu sorgunun sonuçları önceki sayfalarda bitti."}
                    if first.get("error"):
                        found = first
            except (ValueError, sqlite3.Error) as exc:
                found = {"results": [], "error": type(exc).__name__}
            hits = len(found.get("results", []))
            attempts.append({"kelimeler": kept, "cikarilan": dropped, "results": hits,
                             **({"error": found["error"]} if found.get("error") else {})})
            if found.get("error"):
                errors = True
                if page > 1:  # 1. sayfa hangi seçimle gösterildi bilinmiyor: başka seçime geçip karıştırma
                    break
                continue
            if hits:
                names = ", ".join(f"'{d}'" for d in dropped)
                warnings = [f"Tüm kelimelerle (AND) sonuç yok; {names} çıkarılarak arandı. Bu sonuçlar {names} "
                            "kelimesini içermeyebilir; uygunluğu metinden doğrulayın."]
                extra = {}
                if errors:  # daha dar bir deneme sonuçsuz değil, yarım kaldı
                    warnings.append("Daha az kelime çıkaran önceki deneme zaman aşımı/arıza nedeniyle tamamlanamadı; "
                                    "o sorgunun sonuçsuz olduğu kesin değildir.")
                    extra["partial"] = True
                return {**found, "relaxed": True, "dropped_terms": dropped, "query_attempts": attempts,
                        "warnings": warnings, **extra}
        result = {**empty, "query_attempts": attempts}
        if errors or time.monotonic() > deadline:
            result.update(partial=True, warnings=["Kelime azaltarak yeniden arama tamamlanamadı (zaman aşımı/arıza); "
                                                  "sonuç yokluğu kesin değildir."])
        return result

    async def _arsiv_tolerans(kelimeler, result, limit, common, started) -> dict:
        """Birebir (ek farksız) sonuç azsa, kelimeleri kök-önekle (örn. "icra mahkemesi" → "icra mahke"*) genişletip
        EK sonuç getirir. Birebir sonuçlar aynen önde kalır; yeni gelenler arkaya eklenir ve `ek_toleransi: true` taşır.
        Yalnız 1. sayfa. Hata/süre aşımı sessiz kalmaz (partial + uyarı)."""
        plan = tolerant_fts(kelimeler)
        if plan is None:
            return result
        fts, shown, snippet = plan
        deadline = started + _TOLERANS_BUDGET_S  # gevşetme bütçesini (started+_RELAX_BUDGET_S) yemesin
        try:
            found = await asyncio.to_thread(
                index.search, snippet, limit=limit, page=1, deadline=deadline, fts_override=fts, **common
            )
        except (ValueError, sqlite3.Error) as exc:
            found = {"results": [], "error": type(exc).__name__}
        if found.get("error"):
            return {**result, "partial": True,
                    "warnings": [*result.get("warnings", []),
                                 "Ek farklarını (çekim/iyelik ekleri) kapsayan genişletilmiş arama tamamlanamadı "
                                 f"({found['error']}); birebir sonuçlar gösteriliyor, ek biçimleri içeren kararlar eksik olabilir."]}
        seen = {r["id"] for r in result.get("results", [])}
        extra = [{**r, "ek_toleransi": True} for r in found.get("results", []) if r["id"] not in seen]
        if not extra:
            return result
        merged = [*result.get("results", []), *extra]
        truncated = len(merged) > limit or bool(found.get("has_more"))
        warnings = [*result.get("warnings", []),
                    "Birebir eşleşme az olduğu için ek farkları da arandı (" + ", ".join(
                        f"'{k}' → '{v}'" for k, v in shown.items() if "*" in v) +
                    f"); {len(extra)} sonuç `ek_toleransi` ile işaretli ve birebir sonuçların ardındadır. "
                    "Kelimenin farklı çekimli biçimini içerir; uygunluğu metinden doğrulayın."]
        if truncated:
            warnings.append("Genişletilmiş aramanın sonuçları sınırlandı (yalnız ilk sayfa); daha fazlası için "
                            "daire/tarih ile daraltın veya kelimeleri değiştirin.")
        return {**result, "results": merged[:limit], "ek_toleransi_kelimeler": shown, "warnings": warnings,
                **({"ek_toleransi_has_more": True} if truncated else {})}

    async def _arsiv_kelime(kelimeler, daire, source, limit, page, start, end, common=None) -> dict:
        if not kelimeler or any(not k.strip() or '"' in k for k in kelimeler):
            raise ValueError("Boş veya tırnak içeren kelime kullanmayın.")
        # Açık "YYYY/N" (E./K. önekli olabilir) esas/karar no kalıbı: FTS sıralaması hedefi öne çıkarmaz;
        # tam eşleşme (mevcut esas_no/karar_no indeksi, tarama yok) önce getirilir, FTS sonuçları arkadan gelir.
        docket_kind, docket_no, rest = _docket_pattern(kelimeler)
        common = common or dict(  # `common`: ictihat_ara gevşetmesi (kaynak listesi/daire adı hazır gelir)
            sources=None if source == "all" else [source],
            court=get_full_birim_adi(daire),
            start=start,
            end=end,
        )
        # Tam eşleşme HER ZAMAN FTS'siz (docs_docket indeksi; kalan kelimeler Python'da süzülür): FTS JOIN'i
        # 51 GB arşivde on saniyeler sürer. Yalnız 1. sayfada; FTS sayfası kesilmeden arkasına eklenir.
        exact: list = []
        scanned_more = False  # docs_docket taraması 50 satırda kesildiyse (daha fazla tam eşleşme var)
        if docket_no and page == 1:
            for column in ("esas_no", "karar_no") if docket_kind is None else (docket_kind,):
                try:
                    found = await asyncio.to_thread(
                        index.search, "", limit=_EXACT_DOCKET_LIMIT, page=1, **common, **{column: docket_no}
                    )
                except (ValueError, sqlite3.Error):
                    continue
                if found.get("error"):
                    continue
                scanned_more = scanned_more or bool(found.get("has_more"))
                known = {e["id"] for e in exact}
                exact.extend(r for r in found.get("results", []) if r["id"] not in known)
            if rest and exact:
                exact = await asyncio.to_thread(_keep_rows_with_words, index, exact, rest)
        exact_more = len(exact) > limit or scanned_more
        exact = exact[:limit]  # yanıt şişmesin: en çok `limit` tam eşleşme; fazlası bildirilir
        started = time.monotonic()
        try:
            result = await asyncio.to_thread(
                index.search,
                " AND ".join('"' + k + '"' for k in kelimeler),
                limit=limit,
                page=page,
                **common,
            )
        except (ValueError, sqlite3.Error) as exc:
            if not exact:
                raise
            result = {"results": [], "error": type(exc).__name__}  # tam eşleşmeler yine de sunulur (partial)
        if exact:
            seen = {r["id"] for r in exact}
            fts_rows = [r for r in result.get("results", []) if r["id"] not in seen]
            result = {
                **result,
                "results": exact + fts_rows,
                "docket_exact_matches": len(exact),
                **(
                    {"docket_exact_truncated": True,
                     "docket_exact_note": "Bu esas/karar no için çok sayıda kayıt var (en çok ilk 50 tam eşleşme tarandı); daire/start/end ile daraltın."}
                    if exact_more else {}
                ),
                **({"partial": True} if result.get("error") else {}),  # FTS kısmı hata verdi; tam eşleşmeler yine de sunulur
            }
        else:
            words = list({tr_lower(k.strip()): k.strip() for k in kelimeler}.values())
            first_secs = time.monotonic() - started
            exact_empty = not result.get("results")
            if (not docket_no and page == 1 and not result.get("error") and first_secs <= _RELAX_SKIP_AFTER_S
                    and len(result.get("results", [])) < min(_TOLERANS_ESIK, limit)):
                result = await _arsiv_tolerans(kelimeler, result, limit, common, started)
            # Tolerans, kelime azaltma gevşetmesinin yerini ALMAZ: birebir sonuç yoksa toleranslı sonuçlar (tüm kelimeleri
            # içerir) önde, gevşetme sonuçları arkada birleşir; eskiden görünen sonuç tolerans yüzünden kaybolmaz.
            tolerant = result if exact_empty and result.get("results") else None
            if not docket_no and len(words) > 2 and exact_empty and not result.get("error"):
                if first_secs > _RELAX_SKIP_AFTER_S:
                    result = {**result, "warnings": [*result.get("warnings", []),
                                                     "Tüm kelimelerle arama uzun sürdüğü için kelime azaltarak yeniden "
                                                     "denenmedi; daha az kelime veya daire/tarih ile daraltın."]}
                else:
                    clean = {k: v for k, v in result.items() if k != "warnings"}  # uyarılar aşağıda bir kez eklenir
                    relaxed = await _arsiv_gevset(words, limit, page, common,
                                                  {**clean, "results": []} if tolerant else clean,
                                                  started + _RELAX_BUDGET_S)
                    carried = result.get("warnings", [])
                    if tolerant is None:  # tolerans hata verdiyse (partial + uyarı) o uyarı gevşetmede kaybolmasın
                        result = {**relaxed, **({"partial": True} if result.get("partial") else {}),
                                  **({"warnings": [*relaxed.get("warnings", []), *carried]} if carried else {})}
                    else:
                        keep = {k: tolerant[k] for k in ("ek_toleransi_kelimeler", "ek_toleransi_has_more") if k in tolerant}
                        warnings = [*relaxed.get("warnings", []), *carried]
                        if relaxed.get("results"):
                            seen = {r["id"] for r in tolerant["results"]}
                            result = {**relaxed, **keep, "warnings": warnings,
                                      "results": [*tolerant["results"],
                                                  *({**r, "kelime_azaltma": True} for r in relaxed["results"]
                                                    if r["id"] not in seen)]}
                        else:
                            result = {**tolerant, "query_attempts": relaxed.get("query_attempts"), "warnings": warnings,
                                      **({"partial": True} if relaxed.get("partial") else {})}
        rows = _collapse_same_docket(result.get("results", []))
        if len(rows) != len(result.get("results", [])):
            result = {**result, "results": rows}
            if exact:
                exact_ids = {r["id"] for r in exact}
                result["docket_exact_matches"] = sum(r["id"] in exact_ids for r in rows)
        if not result.get("results") and not (result.get("relaxed") and page > 1):
            old = result.get("note")
            tip = "kelimeleri değiştirin" if result.get("query_attempts") else "daha az/kısa kelime deneyin"
            result = {
                **result,
                "note": "Sonuç bulunamadı (yalnız yerel arşiv/önbellek arandı). Bu, ilgili karar olmadığını kanıtlamaz; "
                f"{tip} veya ictihat_ara ile canlı kaynağı da arayın."
                + (f" {old}" if isinstance(old, str) and old else ""),
            }
        return result

    async def _ictihat_gevsetme(items, *, kaynak, args, live_args, deadline):
        """`ictihat_ara` sıfır sonuç gevşetmesi (hukuki_mcp/gevsetme.py): yerel = `_arsiv_kelime` (ek toleransı + kelime azaltma),
        canlı = tırnaksız sorgu / en yaygın öğe çıkarılmış sorgu (en çok 2 Bedesten isteği)."""
        from . import gevsetme
        from .research import clean_rows

        archive_sources = [x for x in args["sources"] if x in SOURCES]
        common = dict(sources=archive_sources, court=args["court"], start=args["start"], end=args["end"],
                      order=args["order"])  # sıralama özgün isteğe uyar (çıktıdaki `sort` doğru kalır)

        async def local(found_items):
            if not archive_sources:  # arşivde olmayan kaynaklar (örn. yalnız kyb): tüm arşive genişleme yok
                return {"results": [], "partial": True}
            return await _arsiv_kelime(found_items, "", "all", args["limit"], 1, args["start"], args["end"], common=common)

        async def live_try(query):
            try:
                found = await asyncio.wait_for(
                    live_search(query, **{**live_args, "order": args["order"]}),  # geniş sorguda en alakalı (özgün sıralama)
                    min(60, max(0.01, deadline - time.monotonic())),
                )
            except Exception as exc:  # noqa: BLE001 - kaynak/süreç hatası bildirilir
                return {"results": [], "error": type(exc).__name__}
            if found.get("error"):
                return {"results": [], "error": found["error"]}
            return {"results": clean_rows(found.get("results", [])), "has_more": bool(found.get("has_more"))}

        async def counts(found_items):
            try:
                return await asyncio.to_thread(archive.term_counts, found_items, deadline=deadline)
            except sqlite3.Error:
                return None

        return await gevsetme.run(items, kaynak=kaynak, local=local, live=live_try, counts=counts,
                                  time_left=lambda: deadline - time.monotonic())

    research.relax = _ictihat_gevsetme

    semantic_lock = threading.BoundedSemaphore(1)  # tarama iş parçacığı bitene kadar tutulur (iptal edilse bile tek tarama)
    semantic_timeout = float(os.getenv("MVE_SEMANTIC_TIMEOUT", "25"))
    encoder_check: dict = {"key": None, "error": None}

    def _semantic_work(query_text, sources, court, start, end, top):
        """İş parçacığında: kilit → (model/önek denetimi) → sorgu vektörü → tarama. Kilit iş bitince bırakılır."""
        if not semantic_lock.acquire(timeout=10):
            raise SemanticError("semantic_busy")
        try:
            state = semantic.state()
            if state is None:
                raise SemanticError("semantic_not_ready")
            manifest = state.manifest
            encoder.prefix = manifest.get("q_prefix") or encoder.prefix
            key = (manifest.get("generation"), manifest.get("revision"))
            if encoder_check["key"] != key:  # nesil başına bir kez: sunucu ONNX kodlayıcı ≈ dizüstü bf16 mi
                encoder_check.update(key=key, error=verify_encoder(encoder, manifest))
            if encoder_check["error"]:
                raise SemanticError(encoder_check["error"])
            vector = encoder.encode(query_text)
            return semantic.search(vector, sources=sources, court=court, start=start, end=end, top=top,
                                   timeout=semantic_timeout)
        finally:
            semantic_lock.release()

    async def _semantic_hits(query_text, source, daire, start, end, want=50, terms=()) -> dict:
        """Anlamsal ilk `want` karar (docs satırına bağlanmış, gerçek satırda süzgeçleri yeniden doğrulanmış).
        Beklenmedik hata dahil hiçbir anlamsal arıza çağıranı düşürmez: `error` ile döner (karma kelime sonuçlarını korur)."""
        court = get_full_birim_adi(daire)
        try:
            raw = await asyncio.to_thread(
                _semantic_work, query_text, None if source == "all" else [source], court, start, end, want + 30
            )
            # Soru cümlesi doğal dildir ("?", tırnak, parantez içerebilir): parça konumu için yalnız sözcükleri ver.
            rows = await asyncio.to_thread(archive.get_many, [h["id"] for h in raw],
                                           sentence_snippet_query(query_text), terms)
        except SemanticError as exc:
            return {"rows": [], "error": str(exc), "stale": 0}
        except Exception as exc:  # noqa: BLE001 - ONNX/numpy/sqlite arızası kelime sonuçlarını düşürmesin
            logging.getLogger(__name__).exception("anlamsal arama başarısız")
            return {"rows": [], "error": "semantic_failed:" + type(exc).__name__, "stale": 0}
        kept, stale, seen = [], 0, set()
        for hit in raw:
            row = rows.get(hit["id"])
            # Gerçek satırda yeniden doğrula: silinmiş/değişmiş (bayat) vektör ya da süzgeç dışı kayıt sonuca girmez.
            if row is None or (row.get("text_len") or 0) != hit["text_len"]:
                stale += 1
                continue
            if source != "all" and row["source"] != source:
                continue
            if (start and (row.get("karar_tarihi") or "") < start) or (end and (row.get("karar_tarihi") or "9") > end):
                continue
            if court and not court_matches(row.get("court"), court):
                continue
            if row["id"] in seen:
                continue
            seen.add(row["id"])
            kept.append(row)
        return {"rows": kept[:want], "stale": stale}

    def _semantic_block(info, start) -> dict:
        status = semantic.status()
        frontier = status.get("coverage_from")
        iso = f"{str(frontier)[:4]}-{str(frontier)[4:6]}-{str(frontier)[6:]}" if frontier else None
        snapshot = (status.get("snapshot_at") or "")[:10] or None
        block = {
            "model": status.get("model"),
            "coverage_from": iso,
            "snapshot_at": snapshot,
            "extra_documents": status.get("extra_documents"),
            "truncation": status.get("truncation"),
            "stale_skipped": info.get("stale") or None,
            "note": "Anlamsal benzerlik hukuki isabet değildir; karar metnini okuyarak doğrulayın. Anlamsal sonuç yokluğu, "
            "ilgili karar olmadığını kanıtlamaz.",
        }
        parts = []
        if iso:
            parts.append(f"Anlamsal kapsam karar_tarihi ≥ {iso}.")
        if snapshot:
            # Senkron her gün (eski tarihli de olabilen) karar ekler: anlamsal tarama bu kararları hiç görmez → kısmi.
            block["partial"] = True
            parts.append(f"Dizin {snapshot} anlık görüntüsüdür; sonradan arşive giren kararlar yalnız kelime aramasıyla bulunur.")
        if iso and (not start or start < iso):
            block["partial"] = True
            parts.append(f"{iso} öncesi kararlar anlamsal aramada taranmaz (yalnız kelime araması).")
        if parts:
            block["coverage_note"] = " ".join(parts)
        return block

    @app.tool(
        annotations={"readOnlyHint": True, "openWorldHint": True},
        description="Yerel arşivde arama; ağ isteği göndermez. kelimeler = kelime/öbek (AND). soru = olayı/hukuki sorunu kendi "
        "cümlenizle anlatın (anlamsal arama; eş anlamlı/yeniden ifade bulur); en iyi sonuç için soru ile birlikte 2-4 kelimeler verin. "
        "yontem: otomatik (soru varsa karma), kelime, "
        "anlamsal, karma. Sonuçta eslesme alanı hangi yöntemin getirdiğini söyler; anlamsal kapsam semantic bloğundadır. "
        "Anlamsal/karmada sayfa×limit ≤ 50. Kelime aramasında birebir sonuç azsa ek farkları da aranır (ek_toleransi ile işaretli).",
    )
    async def arsiv_ara(
        kelimeler: list[str] = [],
        daire: str = "",
        source: Literal[
            "all", "yargitay", "danistay", "emsal", "aym_bb", "aym_norm"
        ] = "all",
        limit: int = Field(10, ge=1, le=50),
        page: int = Field(1, ge=1, le=100),
        start: str = "",
        end: str = "",
        soru: str = "",
        yontem: Literal["otomatik", "kelime", "anlamsal", "karma"] = "otomatik",
    ) -> dict:
        soru = soru.strip()
        ready = semantic.status().get("ready", False)
        mode = yontem
        if mode == "otomatik":
            mode = ("karma" if kelimeler else "anlamsal") if (soru and ready) else "kelime"
        if mode == "kelime":
            if not kelimeler and soru:
                return {"results": [], "error": "kelimeler_gerekli" if ready else "semantic_not_ready",
                        "message": "yontem=kelime için kelimeler verin; soru için yontem=otomatik/anlamsal/karma kullanın."
                        if ready else "Anlamsal indeks hazır değil; kelimeler ile arayın.",
                        "alternative": "kelimeler"}
            result = await _arsiv_kelime(kelimeler, daire, source, limit, page, start, end)
            if soru and not ready:
                note = "Anlamsal indeks hazır değil; yalnız kelime araması yapıldı."
                result = {**result, "semantic": {"ready": False, "note": note},
                          "warnings": [*result.get("warnings", []), note]}
            return result
        query_text = soru or " ".join(kelimeler)
        if not query_text.strip():
            raise ValueError("soru veya kelimeler gerekli.")
        if not ready:
            return {"results": [], "error": "semantic_not_ready", "alternative": "yontem=kelime",
                    "semantic": semantic.status()}
        if page * limit > 50:
            raise ValueError("Anlamsal/karma aramada sayfa × limit en çok 50 olabilir.")
        for value in (start, end):
            if value and datetime.strptime(value, "%Y-%m-%d").date().isoformat() != value:
                raise ValueError("Tarih YYYY-MM-DD biçiminde olmalı.")
        if mode == "karma" and not kelimeler:
            mode = "anlamsal"
        # Kelime desteği: künye olmayan ve her sözcüğü ≥3 harf olan terimler (kısa kök başka sözcüklerin içinde de bulunur).
        support_terms = [k for k in kelimeler if k.strip() and not _DOCKET_RE.match(k.strip())
                         and all(len(w) >= 3 for w in k.split())] if mode == "karma" else []
        sem_task = asyncio.create_task(_semantic_hits(query_text, source, daire, start, end, terms=support_terms))
        if mode == "anlamsal":
            info = await sem_task
            rows = _collapse_same_docket([{**r, "eslesme": ["anlamsal"]} for r in info["rows"]])
            block = _semantic_block(info, start)
            result = {
                "results": rows[(page - 1) * limit: page * limit], "has_more": len(rows) > page * limit,
                "result_cap": 50, "page": page, "searched": True, "yontem": "anlamsal", "sort": "anlamsal",
                "semantic": block,
            }
            warnings = []
            if info.get("error"):
                result["error"] = info["error"]
                warnings.append(f"Anlamsal arama {info['error']} verdi; sonuç yok sayılmamalı, kelime aramasını deneyin.")
            if block.get("partial"):
                warnings.append(block["coverage_note"])
            if warnings:
                result.update(partial=True, warnings=warnings)
            return result
        try:
            kw = await _arsiv_kelime(kelimeler, daire, source, 50, 1, start, end)
        except sqlite3.Error as exc:  # kelime tarafı çöktü: anlamsal sonuçlar yine sunulur (partial + uyarı)
            kw = {"results": [], "error": type(exc).__name__}
        except Exception:
            sem_task.cancel()
            raise
        info = await sem_task
        exact_n = kw.get("docket_exact_matches", 0)
        kw_rows, exact = kw.get("results", []), kw.get("results", [])[:exact_n]
        seen = {r["id"] for r in exact}
        fts_rows = [r for r in kw_rows[exact_n:] if r["id"] not in seen]
        sem_rows = [r for r in info["rows"] if r["id"] not in seen]
        final = [{**r, "eslesme": ["kunye"]} for r in exact] + _karma_merge(fts_rows, sem_rows)  # künye hep önde
        final = _collapse_same_docket(final)
        for row in final:
            row.pop("kelime_destegi", None)
        hidden = max(0, len(final) - 50)  # sayfa × limit en çok 50: sonrası bu çağrıda görünmez
        result = {
            "results": final[(page - 1) * limit: min(page * limit, 50)],
            "has_more": page * limit < min(len(final), 50),
            "result_cap": 50, "page": page, "searched": True, "yontem": "karma", "sort": "karma",
            "query_used": kw.get("query_used"), "coverage": kw.get("coverage"),
            "semantic": _semantic_block(info, start),
        }
        for key in ("docket_exact_matches", "docket_exact_truncated", "docket_exact_note", "relaxed",
                    "dropped_terms", "query_attempts", "ek_toleransi_kelimeler", "ek_toleransi_has_more"):
            if key in kw:
                result[key] = kw[key]
        warnings = list(kw.get("warnings", []))
        if kw.get("error"):
            warnings.append(f"Kelime araması {kw['error']} verdi; yalnız anlamsal sonuçlar ve varsa tam künye eşleşmeleri gösterildi.")
        if info.get("error"):
            warnings.append(f"Anlamsal arama {info['error']} verdi; yalnız kelime sonuçları gösterildi.")
        if kw.get("has_more"):
            warnings.append("Kelime tarafında ilk 50'den fazla sonuç var; daha fazlası için daire/tarih/ek kelimeyle daraltın.")
        if hidden:
            result["result_cap_reached"] = True
            warnings.append(f"Karma listede {hidden} sonuç daha var ama en çok 50 sonuç gösterilir; kelime sonuçlarının tamamı için "
                            "yontem=kelime kullanın ya da daire/tarih ile daraltın.")
        if warnings:
            result.update(partial=True, warnings=warnings)
        return result

    @app.tool(
        annotations={"readOnlyHint": True, "openWorldHint": True},
        description="Arama sonucundaki id ile gerçek karar metni. kaynak=yerel ağ isteği yapmaz; canli kaynaktan yeniden alır. Varsayılan arşiv/önbellek önce. Uzun metinler sayfalıdır; has_more varsa devamını alın. AYM canlı sayfaları 5000 karakterdir. mevzuat_kontrolu=true: kararın atıf yaptığı en çok 5 maddede karar tarihinden SONRA değişiklik/AYM iptali izi var mı (yalnız uyarı; canlı mevzuat isteği yapar, kaynak=yerel ile kullanılamaz).",
    )
    async def ictihat_getir(
        documentId: str,
        kaynak: Literal["otomatik", "yerel", "canli"] = "otomatik",
        page: int = Field(1, ge=1),
        page_size: int = Field(12000, ge=1000, le=20000),
        mevzuat_kontrolu: bool = Field(False, description="true = atıf yapılan maddelerde karar sonrası değişiklik izi uyarısı"),
    ) -> dict:
        result = await _ictihat_getir(documentId, kaynak, page, page_size)
        if mevzuat_kontrolu:
            if kaynak == "yerel":
                result["mevzuat_kontrolu"] = {"durum": "kontrol_edilemedi", "neden": "kaynak_yerel",
                                              "not": "Mevzuat kontrolü canlı mevzuat isteği gerektirir."}
            elif result.get("error") or "mevzuat_atif" not in result:
                result["mevzuat_kontrolu"] = {
                    "durum": "kontrol_edilemedi", "neden": "atif_listesi_yok",
                    "not": "Atıf listesi yalnız yerel arşiv kayıtlarında var; metindeki maddeleri mevzuat araçlarıyla denetleyin.",
                }
            else:
                try:
                    result["mevzuat_kontrolu"] = await asyncio.wait_for(
                        decision_check(_internal_tool_call, result.get("mevzuat_atif"), result.get("karar_tarihi"),
                                       result.get("text") or ""),
                        MEVZUAT_CHECK_TIMEOUT_S,
                    )
                except TimeoutError:
                    # Karar metni yine döner; kısmen okunan maddeler süreç içi önbellekte kalır.
                    result["mevzuat_kontrolu"] = {
                        "durum": "kontrol_edilemedi", "neden": "zaman_asimi", "partial": True,
                        "not": "Mevzuat kaynağı yavaş yanıt verdi; biraz sonra yeniden deneyin.",
                    }
        return result

    async def _internal_tool_call(name: str, args: dict) -> dict:
        tools = await app.get_tools()
        if name not in tools:
            raise RuntimeError(f"{name} yok")
        return (await tools[name].run(args)).structured_content or {}

    async def _ictihat_getir(documentId: str, kaynak: str, page: int, page_size: int) -> dict:
        identity = documentId.strip()
        if not identity:
            raise ValueError("Belge kimliği boş olamaz.")
        if kaynak != "canli":
            row = await asyncio.to_thread(index.get, identity)
            if row and not failed_document_body(row.get("text")):
                body = row.pop("text")
                page_result, page_error = paginate_or_error(
                    identity, body, page, page_size
                )
                if page_error:
                    return {**row, **page_error, "checked_live": False}
                return {**row, **page_result, "checked_live": False}
        src, did = identity.split(":", 1) if ":" in identity else ("", identity)
        if src.startswith("aym_"):
            if kaynak == "yerel":
                return {"id": identity, "error": "not_in_local_archive", "text": None}
            if src not in ("aym_bb", "aym_norm"):
                raise ValueError("Bilinmeyen AYM kaynağı.")
            from uuid import UUID

            UUID(did)
            from anayasa_mcp_module.api_client import build_document_url

            url = build_document_url(
                "BireyselBasvuru" if src == "aym_bb" else "NormDenetimi", did
            )
            value = await live.call(
                "get_anayasa_document_unified",
                {"document_url": url, "page_number": page},
            )
            body = value.get("markdown_chunk") or ""
            if body and not value.get("error") and not value.get("error_message"):
                complete = value.get("total_pages") == 1
                sid = identity if complete else identity + f"#page={page}"
                saved = await asyncio.to_thread(supplement.get, identity, include_empty=True) or {}
                await asyncio.to_thread(
                    supplement.put,
                    sid,
                    {
                        **{k: v for k, v in saved.items() if k != "text"},
                        "source": src,
                        "document_id": did,
                        "canonical_id": identity,
                        "source_url": url,
                        "partial_document": not complete,
                        "source_page": page,
                    },
                    body,
                )
            return {
                **_trim_aym_response(value, body),
                "id": identity,
                "origin": "canli",
                "checked_at": now(),
                "text": body,
                "has_more": value.get("current_page", 1) < value.get("total_pages", 0),
                "error": None if body else "empty_or_failed_document",
                "page_size": 5000,
            }
        if src and src not in ("yargitay", "danistay", "emsal", "kyb"):
            raise ValueError("Bilinmeyen kaynak kimliği.")
        if not did.isdigit():
            raise ValueError(
                "Bedesten kimliği sayısal; arama sonucundaki id değerini kullanın."
            )
        hit = await asyncio.to_thread(cache.get_ictihat, did) if kaynak != "canli" else None
        if hit and not failed_document_body(hit["markdown"]):
            await remember_court(src, did, hit["markdown"], hit)
            page_result, page_error = paginate_or_error(
                identity, hit["markdown"], page, page_size
            )
            if page_error:
                return {**page_error, "origin": "onbellek", "checked_live": False}
            return {
                "id": identity,
                **page_result,
                "origin": "onbellek",
                "fetched_at": hit["fetched_at"],
                "metadata": _trim_bedesten_metadata(
                    hit["metadata"], hit["markdown"]
                ),
                "checked_live": False,
            }
        if kaynak == "yerel":
            return {"id": identity, "error": "not_in_local_archive", "text": None}
        value = await live.call("get_bedesten_document_markdown", {"documentId": did})
        body = value.get("markdown_content") or ""
        if failed_document_body(body):
            return {
                "id": identity,
                "error": "empty_or_failed_document",
                "text": None,
                "origin": "canli",
            }
        await asyncio.to_thread(cache.put_ictihat, did, body, metadata=value)
        meta = await asyncio.to_thread(cache.get_ictihat, did) or {}
        await remember_court(src, did, body, meta)
        page_result, page_error = paginate_or_error(identity, body, page, page_size)
        if page_error:
            return {**page_error, "origin": "canli", "checked_live": True}
        return {
            "id": identity,
            **page_result,
            "source_url": value.get("source_url"),
            "origin": "canli",
            "checked_at": now(),
            "checked_live": True,
        }

    @app.tool(
        annotations={"readOnlyHint": True, "openWorldHint": True},
        description="AYM norm denetimi/bireysel başvuru kararlarında arşiv ve canlı arama. BB için esas_no başvuru numarasıdır; kolaylık için basvuru_no da verilebilir. Canlı tarih/sıralama sınırlamaları sonuçta belirtilir.",
    )
    async def aym_ictihat_ara(
        decision_type: Literal["norm_denetimi", "bireysel_basvuru"],
        keywords: list[str],
        kaynak: Source = "otomatik",
        start: str = "",
        end: str = "",
        esas_no: str = "",
        karar_no: str = "",
        basvuru_no: str = "",
        page_to_fetch: int = Field(1, ge=1, le=100),
        results_per_page: int = Field(10, ge=1, le=10),
    ) -> dict:
        if basvuru_no.strip():
            if decision_type != "bireysel_basvuru":
                raise ValueError(
                    "basvuru_no yalnız bireysel_basvuru ile kullanılır."
                )
            if esas_no.strip() and esas_no.strip() != basvuru_no.strip():
                raise ValueError(
                    "basvuru_no ve esas_no birlikte ve farklı verilemez."
                )
            if karar_no.strip():
                raise ValueError(
                    "Bireysel başvuruda karar_no kullanılmaz; basvuru_no verin."
                )
            esas_no = basvuru_no.strip()
        return await research.search(
            " ".join(k for k in (keywords or []) if k.strip()),
            kaynak=kaynak,
            sources=["aym_norm" if decision_type == "norm_denetimi" else "aym_bb"],
            start=start.strip(),
            end=end.strip(),
            esas_no=esas_no.strip(),
            karar_no=karar_no.strip(),
            page=page_to_fetch,
            limit=results_per_page,
        )

    @app.tool(
        annotations={"readOnlyHint": True, "openWorldHint": True},
        description="Etkin kurumlarda canlı arama ve önceden alınmış yerel metinler. kaynak=yerel ağ yapmaz. Etkin kurumlar ve gerçek filtreler kaynak_durumu ile öğrenilir; kapatılmış kaynaklar çağrılmaz.",
    )
    async def kurum_karari_ara(
        kurum: str,
        query: Annotated[str, _NULL_STR],
        filtreler: Annotated[dict, _NULL_DICT, Field(description="Kuruma özgü filtreler (kaynak_durumu kurum=...); boş = yok")] = {},
        kaynak: Source = "otomatik",
    ) -> dict:
        if kurum in RETIRED_INSTITUTIONS:
            raise ValueError(RETIRED_INSTITUTIONS[kurum])
        if kurum not in INSTITUTIONS:
            raise ValueError("Bilinmeyen kurum.")
        if kurum in blocked:
            return disabled_result(kurum)
        if kaynak == "yerel":
            if filtreler:
                raise ValueError(
                    "Yerel kurum araması yalnız query kabul eder; canlı filtreleri yerelde uygulanamaz."
                )
            result = await asyncio.to_thread(supplement.search, query, sources=[kurum])
            result = {**result, "results": _dedupe_local(result.get("results", []))}
            if kurum in LOCAL_INDEX_INSTITUTIONS:
                # Yerel indeks eksik/okunamayan sayı içeriyorsa sessiz kalınmaz (ağsız durum okuması).
                result = {**result, **await asyncio.to_thread(_local_index_flags, supplement)}
            return {**result, **_institution_note(kurum), **_binding_field(kurum)}
        tool, key, _get = INSTITUTIONS[kurum]
        args = dict(filtreler or {})
        if kurum == "sayistay" and args.get("decision_type") == "daire":
            key = "web_karar_metni"
        if kurum == "sayistay" and args.get("decision_type") == "temyiz_kurulu":
            key = "temyiz_karar"
        if key in args:
            raise ValueError("Arama ifadesini yalnız query alanında verin.")
        args[key] = query
        local_results, local_error = [], None
        if (
            kaynak in ("otomatik", "birlesik")
            and query.strip()
            and not filtreler
            and kurum not in LOCAL_INDEX_INSTITUTIONS  # arama aracı zaten yerel indeksten çalışır
        ):
            try:
                local_results = (
                    await asyncio.to_thread(supplement.search, query, sources=[kurum])
                )["results"]
            except (ValueError, sqlite3.Error, OSError) as exc:
                local_error = type(exc).__name__
        try:
            value = await live.call(tool, args)
        except Exception as exc:  # noqa: BLE001 - preserve independent local results
            code = getattr(exc, "code", None)  # HTTPError.code gibi sayısal olabilir: yalnız metin kodu alınır
            value = {
                "error": code if isinstance(code, str) and code else type(exc).__name__,
                "error_message": _friendly_error(exc),
            }
        error = (
            value.get("error") or value.get("error_message")
            if isinstance(value, dict)
            else None
        )
        return {
            "kurum": kurum,
            # KVKK/BDDK liste önbelleğinden (24 sa) gelen sonuç canlı kontrol sayılmaz.
            "origin": "onbellek" if isinstance(value, dict) and value.get("from_cache") is True else "canli",
            "checked_at": now(),
            "data": _btk_date_warnings(value) if kurum == "btk" else value,
            **_institution_note(kurum),
            **_binding_field(kurum),
            **(
                {"note": "Bu ölçütlerle BTK Kurul kararı bulunamadı (kaynak: btk.gov.tr); filtreleri gevşetin veya kelimeyi kısaltın."}
                if kurum == "btk" and not error and isinstance(value, dict) and value.get("decisions") == []
                else {}
            ),
            "error": error,
            **({"error_message": value["error_message"]} if isinstance(value, dict) and value.get("error") and value.get("error_message") else {}),
            "local_results": _without_live_duplicates(_dedupe_local(local_results), value),
            "local_error": local_error,
            "partial": bool(
                error
                or local_error
                or (isinstance(value, dict) and value.get("incomplete"))  # örn. Sigorta Tahkim indeksi yarım
            ),
        }

    @app.tool(
        annotations={"readOnlyHint": True, "openWorldHint": True},
        description="Kurum belgesini kaynak_durumu get_parameters şemasına uygun parametrelerle getirir. Örneğin GİB için ozelge_id. Başarılı metinler yerelde saklanır; yenile=true canlı kontrol eder. Sayfalı kaynaklarda page_number parametresini artırın. Yanıtta baglayicilik (kuruma göre sabit açıklama) ve son sayfada sonuc (otomatik ayıklanan hüküm pasajı; tam metinle doğrulayın, sonuc_notu nedenini söyler) bulunur.",
    )
    async def kurum_karari_getir(
        kurum: str,
        parametreler: dict,
        yenile: bool = False,
        kaynak: Literal["otomatik", "yerel", "canli"] = "otomatik",
    ) -> dict:
        if kurum in RETIRED_INSTITUTIONS:
            raise ValueError(RETIRED_INSTITUTIONS[kurum])
        if kurum not in INSTITUTIONS:
            raise ValueError("Bilinmeyen kurum.")
        if kurum in blocked:
            return disabled_result(kurum)
        if kaynak == "yerel" and yenile:
            raise ValueError("Yerel getirme ile canlı yenileme birlikte seçilemez.")
        get = INSTITUTIONS[kurum][2]
        local_index = kurum in LOCAL_INDEX_INSTITUTIONS
        if local_index:
            # Metin zaten yerel indekste: ikinci kopya (önbellek/yerel indeks) yazılmaz; getirme aracı yerel okur.
            args = dict(parametreler)
            if kaynak == "yerel":
                args["yalniz_yerel"] = True
            value = await live.call(get, args)
            error = value.get("error") or value.get("error_message") if isinstance(value, dict) else None
            return {
                "kurum": kurum,
                "data": value,
                "origin": "yerel_indeks",
                "checked_at": now(),
                "checked_live": False,
                "error": error,
                **(_institution_extras(kurum, value) if not error else {}),
                **(
                    {"note": "Metin yerel indeksten okunur; yenile=true bu kurumda uygulanmaz (canlı yenileme yapılmadı)."}
                    if yenile
                    else {}
                ),
            }
        page = 1
        if kurum == "sayistay":
            # Sayfalama MVE'de yapılır (vendor aracı page_number bilmez); önbellek anahtarı sayfasız, v2 = menüsüz gövde.
            parametreler = dict(parametreler)
            page = parametreler.pop("page_number", 1)
            if not isinstance(page, int) or isinstance(page, bool) or page < 1:
                raise ValueError("page_number 1 veya daha büyük tam sayı olmalı.")
        legacy_key = get + ":" + json.dumps(parametreler, sort_keys=True, ensure_ascii=False)
        key = ("sayistay-v2:" if kurum == "sayistay" else "") + legacy_key
        cached = (
            await asyncio.to_thread(cache.source_document, key) if not yenile and kaynak != "canli" else None
        )
        if not cached and kurum == "sayistay" and kaynak == "yerel":
            # Ağsız okumada eski (menülü) kayıt da sunulur; otomatik/canlı yeni gövdeyi bir kez canlı alır.
            cached = await asyncio.to_thread(cache.source_document, legacy_key)
        if cached:
            stored = (
                _fix_bddk_letters(cached["data"]) if kurum == "bddk"
                else _btk_pdf_date(cached["data"]) if kurum == "btk"
                else cached["data"]
            )
            # Yerel kayıt da düzeltilmiş metinle yazılır (eski BDDK "Đ" kayıtları yerel aramada bulunsun).
            await remember_institution(kurum, parametreler, stored, cached["fetched_at"])
            cached_data = (
                _page_sayistay(_trim_sayistay_payload(stored), page) if kurum == "sayistay" else stored
            )
            return {
                "kurum": kurum,
                **cached,
                "data": cached_data,
                **_institution_note(kurum),
                **({} if _is_page_error(cached_data) else _institution_extras(kurum, stored)),
                "origin": "onbellek",
                "checked_live": False,
                **({"error": "page_not_found"} if _is_page_error(cached_data) else {}),
            }
        if kaynak == "yerel":
            return {
                "kurum": kurum,
                "error": "not_in_local_cache",
                "data": None,
                "checked_live": False,
            }
        value = await live.call(get, parametreler)
        if kurum == "btk":
            value = _btk_pdf_date(value)

        def has_text(v):
            if isinstance(v, dict):
                if v.get("error") or v.get("error_message"):
                    return False
                for k, x in v.items():
                    if (
                        k in ("markdown_content", "markdown_chunk", "content", "text")
                        and isinstance(x, str)
                        and x.strip()
                        and not x.lstrip().upper().startswith(("ERROR", "HATA"))
                    ):
                        return True
                    if isinstance(x, dict) and has_text(x):
                        return True
            return False

        ok = has_text(value)
        if ok:
            await asyncio.to_thread(cache.source_document, key, value)
            await remember_institution(kurum, parametreler, value)
        data = _page_sayistay(_trim_sayistay_payload(value), page) if kurum == "sayistay" else value
        return {
            "kurum": kurum,
            "data": data,
            **_institution_note(kurum),
            **(_institution_extras(kurum, value) if ok and not _is_page_error(data) else {}),
            "origin": "canli",
            "checked_at": now(),
            "checked_live": ok,
            "error": "page_not_found" if _is_page_error(data) else None if ok else "empty_or_failed_document",
        }

    async def remember_institution(kurum, parameters, value, fetched_at=None):
        body = extract_body(value)
        identity = (
            kurum
            + ":cache:"
            + hashlib.sha256(
                json.dumps(parameters, sort_keys=True).encode()
            ).hexdigest()[:24]
        )
        await asyncio.to_thread(
            supplement.put,
            identity,
            {
                # Künye + OCR/özet/eksiklik uyarıları yerel yola da taşınır (metin kopyalanmaz).
                **INSTITUTION_NOTE_FIELDS.get(kurum, {}),  # örn. BTK tarih notu (değerde source_note varsa o geçer)
                **institution_metadata(value),
                "source": kurum,
                "get_parameters": parameters,
                "fetched_at": fetched_at,
                "source_url": value.get("source_url") or value.get("document_url"),
                "partial_document": is_partial(value, parameters),
            },
            body,
            replace_warnings=True,  # yenile=true sonrası eski OCR/eksik/not uyarıları kalmasın
        )

    @app.tool(
        annotations={"readOnlyHint": True, "openWorldHint": True},
        description="Karar içinde ilgili pasajları bulur; gerçek metin, başlangıç/bitiş ve SHA256 döner. Hukuki hüküm üretmez. query kısa olumlu terimler/öbeklerdir; sıralama terim kapsamına göredir. alinti verilirse (8-4000 karakter) o cümlenin kararda geçip geçmediği doğrulanır: birebir / bosluk_farki / buyuk_kucuk_harf_farki / bulunamadi + bağlam; dilekçeye alıntı koymadan önce kullanın. Yerel arşiv ve alınmış kurum sayfaları ağsız aranabilir. Canlı sayfalı belgede yalnız seçilen page taranır; partial_document kontrol edin.",
    )
    async def ictihat_icinde_ara(
        documentId: str,
        query: str = "",
        kaynak: Literal["otomatik", "yerel", "canli"] = "otomatik",
        page: int = Field(1, ge=1),
        limit: int = Field(5, ge=1, le=10),
        alinti: str = Field("", description="Doğrulanacak alıntı metni (8-4000 karakter); boşsa yalnız query pasajları döner."),
    ) -> dict:
        if not query.strip() and not alinti.strip():
            raise ValueError("query veya alinti verin.")
        if alinti.strip() and not 8 <= len(alinti.strip()) <= 4000:
            raise ValueError("Alıntı 8–4000 karakter olmalı.")
        row = (
            await asyncio.to_thread(index.get, documentId)
            if kaynak != "canli"
            else None
        )
        if row:
            body, offset = row["text"], 0
            partial = bool(row.get("partial_document"))
        else:
            tool = (await app.get_tools())["ictihat_getir"]
            row = (
                await tool.run(
                    {
                        "documentId": documentId,
                        "kaynak": kaynak,
                        "page": page,
                        "page_size": 20000,
                    }
                )
            ).structured_content
            if row.get("error"):
                return row
            body, offset = row.get("text") or "", row.get("start", 0)
            partial = (row.get("total_pages") or 1) > 1  # total_pages None olabilir
        hits = passages(body, query, limit=limit) if query.strip() else []
        for hit in hits:
            hit["start"] += offset
            hit["end"] += offset
        check = None
        if alinti.strip():
            check = verify_quote(body, alinti)
            for key in ("start", "end", "baglam_start"):
                if key in check:
                    check[key] += offset
            if check["durum"] == "bulunamadi" and partial:
                check["not"] = ("Taranan metin belgenin tamamı değil (partial_document: sayfalı canlı belgede yalnız bu page, "
                                "yerel kayıtta eksik metin); diğer kısımlar ayrıca denetlenmeli. " + check["not"])
        return {
            "id": documentId,
            "results": hits,
            **({"alinti_dogrulama": check} if check else {}),
            "sha256": hashlib.sha256(body.encode()).hexdigest(),
            "hash_scope": "searched_text",
            "offset_base": offset,
            "partial_document": partial,
            "source_page": row.get("source_page", page),
            "origin": row.get("origin"),
            # Kurum kaynaklı yerel belgelerde kaynak notu/OCR uyarısı kaybolmasın (örn. Sigorta Tahkim dergisi).
            **{
                k: row[k]
                for k in (
                    "source_note", "ocr", "ocr_warning", "pdf_incomplete", "warning", "unreadable_pages",
                    "body_unread_pages",
                )
                if row.get(k)
            },
            "note": "Alıntılar özgün metin dilimleridir. Anlamsal veya hukuki değerlendirme değildir; eşleşme yokluğu konunun belgede bulunmadığını kanıtlamaz."
            + (f" Kurum notu: {row['note']}" if isinstance(row.get("note"), str) and row["note"] else ""),
        }

    @app.tool(
        annotations={"readOnlyHint": True, "openWorldHint": True},
        description="İndeks ilerlemesi, kaynak kapsamı, senkron durumu özeti. ayrinti=true tam tanılama. kurum verilirse kurumun gerçek arama/getirme filtre şemalarını verir. Dış bağlantı testi yapmaz.",
    )
    async def kaynak_durumu(
        kurum: str = "",
        ayrinti: bool = Field(False, description="true = tam tanılama (süreç içi canlı kontroller, kurulum probu, sürüm/senkron ayrıntıları)"),
    ) -> dict:
        tools = await app.get_tools()
        if kurum:
            if kurum in RETIRED_INSTITUTIONS:
                raise ValueError(RETIRED_INSTITUTIONS[kurum])
            if kurum not in INSTITUTIONS:
                raise ValueError("Bilinmeyen kurum.")
            if kurum in blocked:
                return disabled_result(kurum)
            search, _, get = INSTITUTIONS[kurum]
            return {
                "kurum": kurum,
                # Gizli vendor araç adları çağrılamaz; yanıltmasın: kurum_karari_ara/getir kullanılır.
                "search_tool": "iç araç",
                "search_parameters": tools[search].parameters,
                "get_tool": "iç araç",
                "get_parameters": tools[get].parameters,
            }
        from .config import DATA
        from . import __version__

        report = DATA / "live-checks.json"
        try:
            last_probe = json.loads(report.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            last_probe = None
        if isinstance(last_probe, dict):
            # Per source only the verdict; the raw probe payload is diagnostics.
            last_probe = {
                name: (
                    {k: v for k, v in item.items() if k in ("status", "error", "checked_at")}
                    if isinstance(item, dict)
                    else item
                )
                for name, item in last_probe.items()
            }
        archive_status = await asyncio.to_thread(index.status)
        semantic_status = await asyncio.to_thread(semantic.status)
        archive_status["semantic"] = semantic_status
        files = archive_status.pop("files", None) or []
        archive_status["import_files"] = {
            "count": len(files),
            "incomplete": [f["file"] for f in files if not f.get("complete")],
        }
        archive_sync = await asyncio.to_thread(read_sync_status, DATA / "archive-sync.sqlite")
        build = build_info
        live_states = live.states
        if not ayrinti and isinstance(live.states, dict):
            build = {k: v for k, v in build_info.items() if not k.startswith("integrity_")}
            if isinstance(archive_sync, dict) and isinstance(archive_sync.get("sources"), list):
                # gap_sync (kuyruk ilerlemesi) tam kalır; kaynak başına yalnız son gün ve çözülmemiş aday sayısı.
                archive_sync = {
                    **archive_sync,
                    "sources": [
                        {
                            **{
                                k: v
                                for k, v in item.items()
                                if k in ("source", "last_completed_day", "unresolved_candidates", "state_updated_at")
                            },
                            # Takılan senkronu görmek için etkin koşunun durumu ve başlangıcı kalır (not atılır).
                            **(
                                {"active_run": {k: v for k, v in item["active_run"].items() if k in ("status", "started_at")}}
                                if isinstance(item.get("active_run"), dict)
                                else {}
                            ),
                        }
                        for item in archive_sync["sources"]
                    ],
                }
            live_states = {
                "ok_count": sum(1 for v in live.states.values() if isinstance(v, dict) and v.get("ok")),
                "problems": {
                    k: v for k, v in live.states.items() if not (isinstance(v, dict) and v.get("ok"))
                },
            }
            if isinstance(last_probe, dict):
                by_status = {}
                for item in last_probe.values():
                    status_name = str(item.get("status")) if isinstance(item, dict) else "unknown"
                    by_status[status_name] = by_status.get(status_name, 0) + 1
                last_probe = {
                    "by_status": by_status,
                    "problems": {
                        k: v
                        for k, v in last_probe.items()
                        if not (isinstance(v, dict) and v.get("status") in ("ok", "passed"))
                    },
                }
        return {
            "archive": archive_status,
            "build": build,
            "sync": {
                "archive_sync": archive_sync,
                "incremental_index": await asyncio.to_thread(supplement.status),
            },
            "guide": {
                "tool": "legal_research_guide",
                "resource": "hukuki://research-guide",
                "version": __version__,
            },
            "institutions": [name for name in INSTITUTIONS if name not in blocked],
            "disabled_institutions": blocked,
            "hmgs": await asyncio.to_thread(hmgs_durum),
            # Kullanıcının gördüğü araçlar (gizli iç/vendor araçlar sayılmaz).
            "tool_count": sum(1 for name in tools if name not in HIDDEN_TOOLS),
            "live_checks_this_process": live_states,
            # Günlük nöbetçinin son raporu (bilinen doğru cevaplarla kaynak yoklaması; dosya yoksa alan yok).
            **({"nobetci": nobetci} if (nobetci := await asyncio.to_thread(nobetci_summary, DATA)) else {}),
            "last_installation_probe": last_probe,
            "configuration": {"usage_log": os.getenv("MVE_USAGE_LOG", "on").lower() != "off"},
            "semantic": semantic_status,
            "note": "Listede bulunmak canlı servisin şu an çalıştığını garanti etmez."
            + ("" if ayrinti else " Özet görünüm: tam tanılama için ayrinti=true."),
        }

    @app.tool(
        annotations={"readOnlyHint": True, "openWorldHint": True},
        description="İç kullanım (gizli): anlamsal arama arsiv_ara(soru=..., yontem=...) ile yapılır.",
    )
    async def semantik_ictihat_ara(
        query: str, limit: int = Field(10, ge=1, le=50)
    ) -> dict:
        return {
            "results": [],
            "error": "semantic_tool_moved",
            "message": "Anlamsal arama açık ve bu araçla değil arsiv_ara(soru=..., yontem=anlamsal|karma) ile yapılır "
            "(kapsam: kaynak_durumu.semantic).",
            "alternative": "arsiv_ara(soru=..., yontem=anlamsal|karma)",
            "query": query,
        }

    @app.tool(
        annotations={"readOnlyHint": True, "openWorldHint": True},
        description="Genel arama (ChatGPT uyumu). kurum boşsa mahkemeler (yerel+canlı), doluysa kurum araması. Tarih/künye için ictihat_ara; kurum filtreleri için kaynak_durumu.",
    )
    async def search(
        query: Annotated[str, _NULL_STR],
        kaynak: Source = "otomatik",
        sources: Annotated[list[CourtSource], _NULL_LIST, Field(description="Boş = yargitay, danistay, emsal")] = [],
        kurum: str = "",
        filtreler: Annotated[dict, _NULL_DICT, Field(description="Kurum filtreleri; boş = yok")] = {},
    ) -> dict:
        if kurum:
            tool = (await app.get_tools())["kurum_karari_ara"]
            return (
                await tool.run(
                    {
                        "kurum": kurum,
                        "query": query,
                        "filtreler": filtreler,
                        "kaynak": kaynak,
                    }
                )
            ).structured_content
        if filtreler:
            raise ValueError(
                "Mahkeme tarih/künye filtreleri için ictihat_ara kullanın."
            )
        return await research.search(query, kaynak=kaynak, sources=sources or None)

    @app.tool(
        annotations={"readOnlyHint": True, "openWorldHint": True},
        description="Genel getirme (ChatGPT uyumu). id = mahkeme kararı (ictihat_getir); kurum+parametreler = kurum belgesi (kurum_karari_getir). Kimlikleri arama sonucundan alın; uzun metinde page artırın.",
    )
    async def fetch(
        id: Annotated[str, _NULL_STR] = "",
        kurum: str = "",
        parametreler: Annotated[dict, _NULL_DICT, Field(description="Kurum belgesi parametreleri; boş = yok")] = {},
        kaynak: Literal["otomatik", "yerel", "canli"] = "otomatik",
        page: int = Field(1, ge=1),
    ) -> dict:
        tools = await app.get_tools()
        if kurum:
            args = {
                "kurum": kurum,
                "parametreler": parametreler or {},
                "kaynak": kaynak,
            }
            return (await tools["kurum_karari_getir"].run(args)).structured_content
        return (
            await tools["ictihat_getir"].run(
                {"documentId": id, "kaynak": kaynak, "page": page}
            )
        ).structured_content
