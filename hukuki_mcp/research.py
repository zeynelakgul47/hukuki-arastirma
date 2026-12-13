"""Source routing, independent of the MCP transport and upstream client."""

import asyncio
import sqlite3
import time
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from .query import compile_query, court_identity, court_matches


def validate(query, sources, start, end, order, page, limit):
    compile_query(query)
    for name, value in (("start", start), ("end", end)):
        try:
            bad = bool(value) and date.fromisoformat(value).isoformat() != value
        except ValueError:
            bad = True
        if bad:
            raise ValueError(f"{name} tarihi YYYY-MM-DD biçiminde olmalı (örn. 2023-12-31); girilen: {value!r}.")
    if start and end and start > end:
        raise ValueError("Başlangıç tarihi bitişten sonra olamaz.")
    if order not in ("alaka", "tarih"):
        raise ValueError("Sıralama alaka veya tarih olmalı.")
    if not 1 <= page <= 100 or not 1 <= limit <= 50:
        raise ValueError("Sayfa 1–100, kaynak başına sonuç 1–50 olmalı.")
    if not sources or not set(sources) <= {
        "yargitay",
        "danistay",
        "emsal",
        "aym_bb",
        "aym_norm",
        "kyb",
    }:
        raise ValueError("Geçersiz kaynak listesi.")


def merge(local, live, order, second_origin="canli"):
    merged = {}
    for origin, hits in [("yerel", local), (second_origin, live)]:
        for rank, raw in enumerate(hits, 1):
            r = dict(raw)
            key = r.get("id")
            if not key:
                continue
            if key not in merged:
                r["origins"] = list(
                    dict.fromkeys(
                        [*r.get("origins", []), r.get("origin", origin), origin]
                    )
                )
                r["fusion_score"] = 1 / (60 + rank)
                merged[key] = r
            else:
                old = merged[key]
                old["origins"] = list(dict.fromkeys([*old["origins"], origin]))
                old["fusion_score"] += 1 / (60 + rank)
                if r.get("source_url"):
                    old["source_url"] = r["source_url"]
                if r.get("checked_at"):
                    old["checked_at"] = r["checked_at"]
    return sorted(
        merged.values(),
        key=(lambda r: (r.get("karar_tarihi") or "", r["id"]))
        if order == "tarih"
        else (lambda r: r["fusion_score"]),
        reverse=True,
    )


def docket_status(results, esas_no, karar_no, partial, page=1, has_more=False):
    """Esas+karar no ile künye doğrulama özeti: eslesti / birden_cok_aday / bulunamadi (yalnız taranan kaynaklarda).
    Yalnız 1. sayfadan ve tam listeden kesin hüküm verilir; kesik listede tek eşleşme 'eslesti_liste_eksik' olur."""
    def norm(value):
        return "".join(str(value or "").split())

    if page != 1:
        return {"durum": "hesaplanmadi", "not": "Künye durumu yalnız page=1 aramasında hesaplanır."}

    matches = {}
    for r in results:
        if norm(r.get("esas_no")) == norm(esas_no) and norm(r.get("karar_no")) == norm(karar_no):
            # Aynı karar yerel+canlı veya Yargıtay+Emsal kopyası olabilir: daire+tarih ile tekilleştirilir.
            matches.setdefault((court_identity(r.get("court")), r.get("karar_tarihi") or ""), []).append(r["id"])
    if len(matches) == 1:
        (court, day), ids = next(iter(matches.items()))
        if has_more:
            return {
                "durum": "eslesti_liste_eksik",
                "ids": ids,
                "not": "Bir eşleşme var ama sonuç listesi kesik (has_more): aynı numara başka dairede de olabilir. "
                "limit'i artırın veya court filtresi verin.",
            }
        return {
            "durum": "eslesti",
            "ids": ids,
            "not": "Yalnız künye (esas/karar no) eşleşmesidir; daireyi, tarihi ve kararın hukuki içeriğini metinden doğrulayın.",
        }
    if matches:
        return {
            "durum": "birden_cok_aday",
            "adaylar": [{"court": c, "karar_tarihi": d, "ids": ids} for (c, d), ids in matches.items()],
            "not": "Aynı esas/karar no birden çok daire veya mahkemede var; court filtresiyle daraltın.",
        }
    return {
        "durum": "bulunamadi_eksik_arama" if partial else "bulunamadi",
        "not": "Künye taranan kaynaklarda (yerel arşiv + canlı) bulunamadı. Bu, kararın uydurma olduğunu kanıtlamaz: "
        "numara yazımını (YIL/SIRA), daireyi ve kaynak seçimini (yargitay/danistay/emsal/aym) kontrol edin"
        + ("; arama eksik tamamlandı (errors/partial)." if partial else "."),
    }


def clean_rows(rows):
    """Sonuç başına yinelenen not/zaman damgası/kaynak alanlarını çıkarır (anlam üst düzeyde bir kez kalır)."""
    return [
        {
            k: v
            for k, v in r.items()
            if k not in ("note", "checked_at")
            and not (k == "source" and str(r.get("id", "")).startswith(f"{v}:"))
        }
        for r in rows
    ]


class Research:
    def __init__(self, index, live_search, relax=None, failed_lookup=None):
        self.index = index
        self.live_search = live_search
        self.failed_lookup = failed_lookup  # (esas_no, karar_no) -> [{source,court,esas_no,karar_no,karar_tarihi}] (tools_v2 bağlar)
        self.relax = relax  # async (items, kaynak=, args=, live_args=, deadline=) -> dict | None (tools_v2.register bağlar)

    async def search(
        self,
        query="",
        *,
        kaynak="otomatik",
        guncellik="standart",
        sources=None,
        court="",
        esas_no="",
        karar_no="",
        start="",
        end="",
        order="alaka",
        page=1,
        limit=10,
        alternatif_sorgular=None,
        _relax=True,
    ):
        deadline = time.monotonic() + 110
        sources = ["yargitay", "danistay", "emsal"] if sources is None else sources
        # "2025/ 572" gibi yazımlar: arşiv tam eşitlik arar, Bedesten boşluğu reddeder.
        esas_no, karar_no = "".join(str(esas_no or "").split()), "".join(str(karar_no or "").split())
        validate(query, sources, start, end, order, page, limit)
        alternatives = alternatif_sorgular or []
        if len(alternatives) > 2 or any(not q.strip() for q in alternatives):
            raise ValueError("En çok iki boş olmayan alternatif sorgu verin.")
        for q in alternatives:
            compile_query(q)
        if kaynak not in (
            "otomatik",
            "yerel",
            "canli",
            "birlesik",
        ) or guncellik not in ("standart", "en_yeni"):
            raise ValueError("Geçersiz kaynak/güncellik tercihi.")
        if not any((query.strip(), court, esas_no, karar_no, start, end)):
            raise ValueError("En az bir arama ölçütü gerekli.")
        if guncellik == "en_yeni":
            if kaynak == "yerel":
                raise ValueError(
                    "Yalnız yerel arama ile en yeni canlı karar talebi çelişiyor."
                )
            if kaynak == "otomatik":
                kaynak = "canli"
            order = "tarih"
        local = {"results": []}
        live = {"results": []}
        used = []
        args = {
            "sources": sources,
            "court": court,
            "esas_no": esas_no,
            "karar_no": karar_no,
            "start": start,
            "end": end,
            "order": order,
            "page": page,
            "limit": limit,
        }
        if kaynak in ("otomatik", "yerel", "birlesik"):
            supported = [s for s in sources if s != "kyb"]
            if supported:
                try:
                    local = await asyncio.to_thread(
                        self.index.search, query, **{**args, "sources": supported}
                    )
                except (OSError, RuntimeError, sqlite3.Error) as exc:
                    local = {"results": [], "error": type(exc).__name__}
            else:
                local = {"results": [], "error": "source_not_in_archive"}
            used.append("yerel")
            if "kyb" in sources:
                local["unsupported_sources"] = ["kyb"]
        # A full archive result page does not establish currentness.
        need_live = kaynak in ("canli", "birlesik", "otomatik")
        live_args = {**args, "order": "tarih"} if kaynak == "otomatik" else args
        if need_live:
            used.append("canli")
            try:
                live = await asyncio.wait_for(
                    self.live_search(query, **live_args),
                    min(85, max(0.01, deadline - time.monotonic())),
                )
            except Exception as exc:  # noqa: BLE001 - isolate and report source/process failures
                live = {
                    "results": [],
                    "error": type(exc).__name__,
                    "message": "Canlı arama başarısız. Yerel sonuçlar ayrıca değerlendirilmelidir.",
                }
        result = merge(local.get("results", []), live.get("results", []), order)
        # Sonuç başına yinelenen not/zaman damgası/kaynak: birleştirmeden sonra (eski checked_at yenilenmiş olur) çıkarılır.
        # Not anlamı üst düzeyde bir kez kalır; freshness.checked_at ve live_details.checked_at korunur.
        result_notes = sorted({r["note"] for r in result if isinstance(r.get("note"), str) and r["note"]})
        result = clean_rows(result)
        errors = {
            k: v.get("error")
            for k, v in [("yerel", local), ("canli", live)]
            if v.get("error")
        }
        incomplete = "yerel" in used and not local.get("coverage", {}).get(
            "complete", False
        )

        def valid_day(value):
            try:
                return bool(
                    value
                    and date.fromisoformat(value)
                    <= datetime.now(ZoneInfo("Europe/Istanbul")).date()
                )
            except (ValueError, TypeError):
                return False

        dates = [
            r["karar_tarihi"]
            for r in local.get("results", [])
            if valid_day(r.get("karar_tarihi"))
        ]
        latest_by_source = {}
        for r in local.get("results", []):
            if valid_day(r.get("karar_tarihi")) and r.get("id"):
                src = r.get("source", r["id"].split(":")[0])
                latest_by_source[src] = max(
                    latest_by_source.get(src, ""), r["karar_tarihi"]
                )
        newer = [
            r["id"]
            for r in live.get("results", [])
            if r.get("id")
            and valid_day(r.get("karar_tarihi"))
            and r.get("karar_tarihi", "")
            > latest_by_source.get(r.get("source", r["id"].split(":")[0]), "")
        ]
        output = {
            "results": result,
            "searched": used,
            "sort": order,
            "partial": bool(errors)
            or bool(live.get("partial"))
            or incomplete
            or bool(local.get("unsupported_sources")),
            "errors": errors,
            "local_coverage": local.get("coverage"),
            "live_details": {k: v for k, v in live.items() if k != "results"},
            "page": page,
            "limit_per_source": limit,
            "has_more": bool(local.get("has_more") or live.get("has_more")),
            "pagination": "Her sayfa kaynakların aynı numaralı sayfalarının birleşimidir; kesin birleşik toplam hesaplanmaz.",
            "query_used": query,
            **({"result_note": " ".join(result_notes)} if result_notes else {}),
            "freshness": {
                "attempted": need_live,
                "status": "not_requested"
                if not need_live
                else "incomplete"
                if live.get("error") or live.get("partial")
                else "checked",
                "checked_at": datetime.now(UTC).isoformat() if need_live else None,
                "query": query if need_live else None,
                "live_order": live_args["order"] if need_live else None,
                "date_bounds": {"start": start, "end": end},
                "local_result_dates": {
                    "oldest": min(dates) if dates else None,
                    "newest": max(dates) if dates else None,
                },
                "latest_local_result_by_source": latest_by_source,
                "newer_live_ids": newer,
                "note": "Tarihler yalnız bulunan sonuçlara aittir. Yeni karar görüş değişikliği demek değildir; gerekçeleri okuyarak karşılaştırın. Sonuç yokluğu yeni içtihat bulunmadığını kanıtlamaz. Künye filtresi varsa kontrol aynı künyeyle sınırlıdır; konu kontrolü için ayrı anahtar kelime sorgusu gerekir.",
            },
            "note": "Eski ilgili kararlar korunur. Otomatik mod canlıda aynı sorguyu tarih sıralı kontrol eder. Açık tarih sınırları değiştirilmez. Rehber: legal_research_guide.",
        }
        base_note = output["note"]
        if not result:
            # Boş liste sessiz kalmasın; yokluk kanıtı da değildir (partial/hata varsa arama eksik tamamlanmıştır).
            output["note"] = (
                "Sonuç bulunamadı"
                + (" (arama eksik tamamlandı: errors/partial alanlarına bakın)" if output["partial"] else "")
                + ". Bu, ilgili karar olmadığını kanıtlamaz; daha kısa/farklı terimler deneyin veya filtreleri gevşetin. "
                + output["note"]
            )
        # Transparent, user/agent supplied alternatives; no hidden broadening.
        output["query_attempts"] = [{"query": query, "results": len(result)}]
        if not result and not errors and not output["partial"]:
            for alternative in alternatives:
                try:
                    retried = await asyncio.wait_for(
                        self.search(
                            alternative, kaynak=kaynak, guncellik=guncellik, _relax=False, **args
                        ),
                        max(0.01, deadline - time.monotonic()),
                    )
                except TimeoutError:
                    output["partial"] = True
                    output["errors"]["alternatives"] = "time_budget_exceeded"
                    output["query_attempts"].append(
                        {"query": alternative, "error": "timeout"}
                    )
                    break
                output["query_attempts"].append(
                    {"query": alternative, "results": len(retried["results"])}
                )
                if retried["results"] or retried["partial"]:
                    return {
                        **retried,
                        "original_query": query,
                        "query_attempts": output["query_attempts"],
                    }
        if (not result and _relax and self.relax and page == 1 and not esas_no and not karar_no
                and not output["errors"] and not live.get("partial")):
            # Açık alternatifler de boşsa: sıfır sonuçta otomatik, açıkça işaretli gevşetme (yerel → canlı). Yalnız saf AND sorguları.
            from .gevsetme import query_items

            items = query_items(query)
            got = await self.relax(items, kaynak=kaynak, args=args, live_args=live_args, deadline=deadline) if items else None
            if got:
                output["query_attempts"].extend(got.get("attempts", []))
                if got.get("results"):
                    output.update(
                        results=got["results"],
                        relaxed=True,
                        relaxation=got["relaxation"],
                        original_query=query,
                        query_used=got["relaxation"]["query"],
                        warnings=got["warnings"],
                        has_more=False,
                        note=base_note,
                    )
                if got.get("partial"):
                    output["partial"] = True
                    output["errors"]["gevsetme"] = got.get("error", "gevsetme_eksik")
                    output["warnings"] = [*output.get("warnings", []), *got.get("partial_warnings", [])]
                    if not output["results"]:  # not, gevşetmeden önce kuruldu: eksik tamamlandığını da söylesin
                        output["note"] = (
                            "Sonuç bulunamadı (arama eksik tamamlandı: errors/partial alanlarına bakın). Bu, ilgili karar "
                            "olmadığını kanıtlamaz; daha kısa/farklı terimler deneyin veya filtreleri gevşetin. " + base_note
                        )
        if esas_no and karar_no:
            # Alternatif sorgu zaman aşımı partial'ı değiştirebilir: durum en son hesaplanır.
            status = docket_status(result, esas_no, karar_no, output["partial"], page, output["has_more"])
            if status["durum"] in ("bulunamadi", "bulunamadi_eksik_arama") and self.failed_lookup:
                try:
                    failed = await asyncio.to_thread(self.failed_lookup, esas_no, karar_no)
                except Exception:  # noqa: BLE001 - yardımcı bilgi; arama sonucu bozulmasın
                    failed = []
                # Kullanıcının court/kaynak/tarih filtreleri dışındaki kayıtlar "metni yok" kanıtı sayılmaz.
                wanted = set(sources or [])
                failed = [
                    r for r in failed
                    if (not wanted or r["source"] in wanted)
                    and (not court or court_matches(r["court"], court))
                    and (not start or (r["karar_tarihi"] or "") >= start[:10])
                    and (not end or (r["karar_tarihi"] or "") <= end[:10])
                ]
                if failed:
                    status = {
                        "durum": "kaynakta_var_metin_yok",
                        "metni_alinamayan": [
                            {k: row[k] for k in ("court", "esas_no", "karar_no", "karar_tarihi")} for row in failed
                        ],
                        "not": "Karar kaynakta (Bedesten) listeleniyor ama metni alınamıyor; bu nedenle aramada görünmez. "
                        "Karar uydurma sayılmaz; metni kaynaktan (UYAP/Bedesten) doğrudan temin edin.",
                    }
            elif status["durum"] in ("eslesti", "eslesti_liste_eksik", "birden_cok_aday") and self.failed_lookup:
                # Canlı Bedesten listesinden gelen satırın metni hiç alınamamış olabilir (arşivde yok): satır işaretlenir,
                # `durum` değişmez (künye gerçekten eşleşti).
                try:
                    failed = await asyncio.to_thread(self.failed_lookup, esas_no, karar_no)
                except Exception:  # noqa: BLE001 - yardımcı bilgi; arama sonucu bozulmasın
                    failed = []
                keys = {(court_identity(f["court"]), f["karar_tarihi"] or "") for f in failed}
                marked = 0
                for row in output.get("results", []):
                    if (court_identity(row.get("court")), row.get("karar_tarihi") or "") in keys and \
                            "".join(str(row.get("esas_no") or "").split()) == "".join(esas_no.split()):
                        row["metin_alinamiyor"] = True
                        marked += 1
                if marked:
                    output["warnings"] = [
                        *output.get("warnings", []),
                        "metin_alinamiyor: işaretli karar kaynakta (Bedesten) listeleniyor ama metni alınamıyor; ictihat_getir "
                        "boş döner. Künye doğrudur, metni kaynaktan (UYAP/Bedesten) doğrudan temin edin.",
                    ]
            output["kunye_durumu"] = status
        return output
