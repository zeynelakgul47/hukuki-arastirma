"""Reuse the existing source clients. No model API is required for keyword search."""

import asyncio
import json
import re
import time as clock
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

from .bedesten_quota import mark_live
from .index import now
from .query import compile_query, court_matches, turkey_day

COURTS = {
    "yargitay": ["YARGITAYKARARI"],
    "danistay": ["DANISTAYKARAR"],
    "emsal": ["YERELHUKUK", "ISTINAFHUKUK"],
    "kyb": ["KYB"],
}


def date_boundary(value, *, end=False):
    if not value:
        return None
    local = datetime.combine(
        date.fromisoformat(value),
        time.max if end else time.min,
        tzinfo=ZoneInfo("Europe/Istanbul"),
    )
    return (
        local.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    )


def decode(result):
    value = result.structured_content
    if value is None:
        blocks = [c.text for c in result.content if hasattr(c, "text")]
        value = "\n".join(blocks)
    if isinstance(value, dict) and set(value) == {"result"}:
        value = value["result"]
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return {"text": value}
    return value


_SITES = (
    "bedesten", "emsal", "anayasa", "uyusmazlik", "rekabet", "sayistay",
    "gib", "btk", "kvkk", "bddk", "kdk", "sigorta_tahkim",
)


class UnsupportedFilterError(ValueError):
    """Araç şemasında olmayan filtre/parametre verildi (kurum yanıtında anlamlı hata kodu: ``code``)."""

    code = "desteklenmeyen_filtre"


def site_of(tool_name: str) -> str:
    """Upstream site a vendor tool talks to (one request at a time per site)."""
    return next((site for site in _SITES if site in tool_name), tool_name)


class Upstream:
    def __init__(self, app, cache):
        self.app = app
        self.cache = cache
        self.states = {}
        # One lock per upstream site: polite to each site, but a slow AYM or
        # Rekabet call no longer blocks an unrelated Bedesten search.
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, site: str) -> asyncio.Lock:
        return self._locks.setdefault(site, asyncio.Lock())

    async def call(self, name, args):
        tool = (await self.app.get_tools())[name]
        unknown = set(args) - set(tool.parameters.get("properties", {}))
        if unknown:
            raise UnsupportedFilterError(
                "Desteklenmeyen filtreler: " + ", ".join(sorted(unknown))
                + ". Bu kurum için geçerli filtreleri kaynak_durumu çıktısındaki search_parameters/get_parameters'tan alın."
            )
        # Eksik zorunlu / izinli değerler dışındaki filtre açıkça söylenir; yoksa vendor'un girdi doğrulama hatası
        # "kurum yanıtı işlenemedi" gibi yanıltıcı görünür (örn. Sayıştay decision_type, 25.10.2026).
        properties = tool.parameters.get("properties", {})
        problems = []
        for field in tool.parameters.get("required", []):
            if field not in args:
                choices = properties.get(field, {}).get("enum")
                problems.append(f"{field} zorunlu" + (f" ({' | '.join(map(str, choices))})" if choices else ""))
        for field, value in args.items():
            choices = properties.get(field, {}).get("enum")
            if choices and value is not None and value not in choices:
                problems.append(f"{field}={value!r} geçersiz ({' | '.join(map(str, choices))})")
        if problems:
            raise UnsupportedFilterError("Filtre hatası: " + "; ".join(problems) + ".")
        try:
            if args.get("yalniz_yerel") is True:
                # Ağsız yerel indeks okuması (Sigorta kaynak=yerel): site kilidi ağ isteklerini sıraya koymak içindir;
                # sürmekte olan ilk indeksleme bu okumayı 2 dakika bekletmesin.
                value = decode(await asyncio.wait_for(tool.run(args), timeout=120))
            else:
                site = site_of(name)
                if site == "bedesten":
                    mark_live()
                async with self._lock(site):
                    try:
                        value = decode(await asyncio.wait_for(tool.run(args), timeout=120))
                    finally:
                        if site == "bedesten":
                            mark_live()
            error = (
                value.get("error_message") or value.get("error")
                if isinstance(value, dict)
                else None
            )
            self.states[name] = {
                "checked_at": now(),
                "ok": not bool(error),
                "error": str(error)[:200] if error else None,
                # Kurum hata kodu (örn. bddk_tls_chain_error) kaynak_durumu'nda ayrıca görünsün.
                "error_code": str(value["error"])[:60] if error and isinstance(value, dict) and value.get("error") else None,
            }
            return value
        except Exception as exc:
            self.states[name] = {
                "checked_at": now(),
                "ok": False,
                "error": type(exc).__name__,
            }
            raise

    async def search(self, query, **args):
        from bedesten_mcp_module.enums import get_full_birim_adi
        from bedesten_mcp_module.models import BedestenSearchData, BedestenSearchRequest
        from mcp_server_main import bedesten_client_instance

        sources = args["sources"]
        hits = []
        details = {}
        has_more = False
        errors = []
        size = min(args["limit"], 10)
        deadline = clock.monotonic() + 150

        async def bounded(operation, site="bedesten"):
            # Include queue waiting in the budget, and preserve already completed sources.
            async with asyncio.timeout(
                min(110, max(0.01, deadline - clock.monotonic()))
            ):
                async with self._lock(site):
                    if site != "bedesten":
                        return await operation()
                    mark_live()  # arka plan senkronu kotayı canlı aramaya bıraksın
                    try:
                        return await operation()
                    finally:
                        mark_live()  # uzun (429 beklemeli) istek bittikten sonra da tazele

        ctypes = [c for s in sources for c in COURTS.get(s, [])]
        if ctypes:
            try:
                # Docket parts are supplied to the upstream AND checked after retrieval.
                # This also protects against an upstream silently ignoring a filter.
                extra = {}
                for name, value in [
                    ("esasNo", args["esas_no"]),
                    ("kararNo", args["karar_no"]),
                ]:
                    if value:
                        bits = value.split("/")
                        if len(bits) != 2 or not all(x.isdigit() for x in bits):
                            raise ValueError("Künye YIL/SIRA biçiminde olmalı.")
                        extra[name + "Yil"] = int(bits[0])
                        extra[name + "Sira"] = int(bits[1])
                changed: list = []
                phrase = compile_query(query, local=False, changed=changed)
                data = BedestenSearchData(
                    pageSize=size,
                    pageNumber=args["page"],
                    itemTypeList=ctypes,
                    phrase=phrase,
                    birimAdi="ALL",
                    kararTarihiStart=date_boundary(args["start"]),
                    kararTarihiEnd=date_boundary(args["end"], end=True),
                    sortFields=["KARAR_TARIHI"]
                    if args["order"] == "tarih" or not query
                    else [],
                    sortDirection="desc",
                    **extra,
                )
                if args["court"]:
                    data.birimAdi = args["court"]
                request = BedestenSearchRequest(data=data)
                # Preserve the established limiter, headers and error handling.
                response = await bounded(
                    lambda: bedesten_client_instance.search_documents(request)
                )
                if response.data is None:
                    meta = response.metadata or {}
                    rejected = "VALIDATION" in str(meta.get("FMC", "")).upper()
                    err = RuntimeError(
                        "Bedesten sorguyu reddetti: " + str(meta.get("FMTE", ""))[:200]
                        if rejected
                        else "Bedesten boş veri/hata yanıtı verdi."
                    )
                    err.code = "bedesten_query_rejected" if rejected else "bedesten_empty_response"
                    raise err
                dropped = 0
                for d in response.data.emsalKararList:
                    r = d.model_dump()
                    day = turkey_day(r["kararTarihi"], r.get("kararTarihiStr"))  # UTC günü değil, Türkiye günü
                    if (args["esas_no"] and r.get("esasNo") != args["esas_no"]) or (
                        args["karar_no"] and r.get("kararNo") != args["karar_no"]
                    ):
                        dropped += 1
                        continue
                    if (args["start"] and day < args["start"]) or (
                        args["end"] and day > args["end"]
                    ):
                        dropped += 1
                        continue
                    if args["court"] and not court_matches(
                        d.birimAdi, get_full_birim_adi(args["court"])
                    ):
                        dropped += 1
                        continue
                    src = next(
                        (s for s, types in COURTS.items() if d.itemType.name in types),
                        "emsal",
                    )
                    did = str(d.documentId)
                    await asyncio.to_thread(self.cache.put_ictihat, did, "", metadata=r)
                    hits.append(
                        {
                            "id": f"{src}:{did}",
                            "document_id": did,
                            "source": src,
                            "court": d.birimAdi,
                            "esas_no": d.esasNo,
                            "karar_no": d.kararNo,
                            "karar_tarihi": day,
                            "origin": "canli",
                            "checked_at": now(),
                            "source_url": f"https://mevzuat.adalet.gov.tr/ictihat/{did}",
                            "snippet": None,
                            "note": "Künye sonucu; ilgili pasaj için ictihat_getir kullanın.",
                        }
                    )
                details["bedesten"] = {
                    "reported_total": response.data.total,
                    "postfilter_removed": dropped,
                }
                if phrase:
                    details["bedesten"]["phrase_sent"] = phrase
                if changed:
                    details["bedesten"]["query_normalized"] = True
                    details["bedesten"]["note"] = (
                        "Bedesten yalnız harf/rakam kabul ettiği için canlı sorguda "
                        "noktalama boşluğa çevrildi."
                    )
                if dropped:
                    errors.append("upstream_filter_mismatch")
                has_more = response.data.total > args["page"] * size
                self.states["bedesten"] = {"checked_at": now(), "ok": True}
            except Exception as exc:  # noqa: BLE001 - isolate and report source/process failures
                code = getattr(exc, "code", None) or type(exc).__name__
                errors.append(code)
                details["bedesten"] = {"error": code}
                if code != type(exc).__name__ or isinstance(exc, ValueError):
                    details["bedesten"]["message"] = str(exc)
                self.states["bedesten"] = {
                    "checked_at": now(),
                    "ok": False,
                    "error": code,
                }
        for src in [s for s in sources if s.startswith("aym_")]:
            try:
                from anayasa_mcp_module.api_client import (
                    build_document_url,
                    strip_html_text,
                )
                from mcp_server_main import (
                    anayasa_unified_client_instance as anayasa_unified_client,
                )

                # KBB currently exposes only free text and pagination. Do not pass
                # unsupported boolean syntax and pretend it was respected.
                if re.search(r"\b(?:AND|OR|NOT)\b|[()+*~]", query) or re.search(
                    r"(?:^|\s)-", query
                ):
                    raise ValueError(
                        "AYM canlı araması düz kelimeler kabul eder; karmaşık ifade için yerel aramayı kullanın."
                    )
                client = (
                    anayasa_unified_client.norm_client
                    if src == "aym_norm"
                    else anayasa_unified_client.bireysel_client
                )
                kind = "NormDenetimi" if src == "aym_norm" else "BireyselBasvuru"
                q = query or args["esas_no"] or args["karar_no"]
                value = await bounded(
                    lambda client=client, kind=kind, q=q: client.api.search(
                        kind, query=q, page=args["page"], size=size
                    ),
                    "anayasa",
                )
                dropped = 0
                for r in value.get("data", []):
                    rawday = r.get("kararTarihi") or ""
                    day = rawday[:10]
                    for fmt in ("%d/%m/%Y", "%d.%m.%Y"):
                        try:
                            day = (
                                datetime.strptime(  # noqa: DTZ007 - only a calendar date is extracted
                                    rawday[:10], fmt
                                )
                                .date()
                                .isoformat()
                            )
                            break
                        except ValueError:
                            pass
                    esas = r.get("basvuruNo") if src == "aym_bb" else r.get("esasNo")
                    karar = r.get("kararNo") if src == "aym_norm" else None
                    court = r.get("kararVerenBirimLabel") or "Anayasa Mahkemesi"
                    if (
                        (args["esas_no"] and esas != args["esas_no"])
                        or (args["karar_no"] and karar != args["karar_no"])
                        or (args["start"] and day < args["start"])
                        or (args["end"] and day > args["end"])
                        or (args["court"] and not court_matches(court, args["court"]))
                    ):
                        dropped += 1
                        continue
                    did = r.get("id")
                    if not did:
                        continue
                    hits.append(
                        {
                            "id": f"{src}:{did}",
                            "document_id": did,
                            "source": src,
                            "court": court,
                            "esas_no": esas,
                            "basvuru_no": esas if src == "aym_bb" else None,
                            "karar_no": karar,
                            "karar_tarihi": day,
                            "source_url": build_document_url(kind, did),
                            "origin": "canli",
                            "checked_at": now(),
                            "summary": strip_html_text(r.get("kararKonusu")),
                            "snippet": None,
                        }
                    )
                filtered = any(
                    args[k] for k in ("start", "end", "court", "esas_no", "karar_no")
                )
                details[src] = {
                    "reported_total": value.get("total"),
                    "postfilter_removed": dropped,
                    "filter_scope": "Yalnız alınan sayfa üzerinde tarih ve künye kontrolü.",
                    "newest_guaranteed": False,
                    "note": "AYM servisi tarih sıralama parametresi sunmuyor; en yeni kararların eksiksiz listesi garanti edilmez.",
                }
                if filtered or args["order"] == "tarih":
                    errors.append(src + "_limited_filter_or_sort")
                has_more = (
                    has_more or int(value.get("total") or 0) > args["page"] * size
                )
                self.states[src] = {"checked_at": now(), "ok": True}
            except Exception as exc:  # noqa: BLE001 - isolate and report source/process failures
                errors.append(src + "_" + type(exc).__name__)
                details[src] = {"error": type(exc).__name__}
                self.states[src] = {
                    "checked_at": now(),
                    "ok": False,
                    "error": type(exc).__name__,
                }
        return {
            "results": hits,
            "sources": details,
            "has_more": has_more,
            "partial": bool(errors),
            "page_size": size,
            **({"error": ",".join(errors)} if errors else {}),
        }
