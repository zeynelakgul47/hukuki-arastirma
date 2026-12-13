"""`ictihat_ara` sıfır sonuç gevşetmesi (0.4.33): saf AND sorgusu → öğeler; önce yerel arşiv (ek toleransı + kelime azaltma,
Bedesten isteği yok), hâlâ boşsa canlı (en çok `MAX_LIVE` Bedesten isteği). Sonuçlar hep açıkça işaretlidir
(`relaxed`, `relaxation`, `warnings`, satırlarda `ek_toleransi`/`kelime_azaltma`); sessiz genişletme yoktur."""

import re

from .query import tr_lower

MAX_LIVE = 2  # canlıda en çok bu kadar ek Bedesten isteği
MIN_LIVE_BUDGET_S = 20  # kalan süre bundan azsa canlı deneme yapılmaz
MIN_LOCAL_BUDGET_S = 35  # yerel gevşetme (ilk sorgu + tolerans + kelime azaltma) en çok ~30-40 sn sürebilir; kalan süre azsa atlanır

_TOKENS = re.compile(r'[+-]?"[^"\n]*"|[()]|[^\s()"]+')


def query_items(query: str) -> list[str] | None:
    """Saf VE sorgusunun öğeleri (tırnaklı öbek = 1 öğe, çıplak kelime = 1 öğe). OR/NOT/parantez/`-` varsa None
    (anlamı belirsiz sorgular gevşetilmez). Yalnız noktalama olan tokenlar atılır; büyük/küçük harf farkıyla tekrarlar birleşir."""
    if not query or not query.strip():
        return None
    items, seen = [], set()
    for token in _TOKENS.findall(query):
        if token in ("(", ")", "OR", "NOT") or token.startswith("-"):
            return None
        if token == "AND":
            continue
        text = " ".join(token.removeprefix("+").strip('"').split())
        if not re.search(r"[^\W_]", text):
            continue
        key = tr_lower(text)
        if key not in seen:
            seen.add(key)
            items.append(text)
    return items or None


def items_to_query(items) -> str:
    """Öğeleri sorgu metnine geri çevirir: çok sözcüklü öğe tırnaklı."""
    return " ".join(f'"{i}"' if " " in i else i for i in items)


def _unquoted(items) -> str:
    return " ".join(word for item in items for word in item.split())


def _live_candidates(items, counts):
    """Canlı denemeler (08.11 deneyi, 10 sıfır sorgu): öbek tırnaklarını kaldırmak 10/10 sonuç verdi; en yaygın öğeyi çıkarmak
    3/10, tek tek çıkarmak 4/16. Sıra: (1) tırnaksız, (2) tırnaksız + en yaygın öğe çıkarılmış (≥3 öğe; geride ≥2 kalır)."""
    candidates = []
    phrases = any(" " in item for item in items)
    if phrases:
        candidates.append(("tirnaksiz", _unquoted(items), []))
    if len(items) >= 3 and counts:
        absent = [i for i in items if counts.get(i) == 0]
        drop = absent[0] if absent and len(absent) < len(items) else max(items, key=lambda i: counts.get(i) or 0)
        kept = [i for i in items if i != drop]
        candidates.append(("tirnaksiz_ve_kelime_azaltma" if phrases else "kelime_azaltma", _unquoted(kept), [drop]))
    return candidates


async def run(items, *, kaynak, local, live, counts, time_left):
    """Sıfır sonuç gevşetmesi. `local(items)` → `_arsiv_kelime` sonucu; `live(query)` → temizlenmiş canlı sonuç; `counts(items)` →
    {öğe: arşiv eşleşme sayısı} | None; `time_left()` → kalan saniye. Döner: None (denenecek bir şey yok) ya da
    {results?, relaxation?, warnings?, attempts, partial?, partial_warnings?}."""
    attempts, partial_warnings = [], []
    original = items_to_query(items)
    if kaynak in ("otomatik", "yerel", "birlesik") and time_left() < MIN_LOCAL_BUDGET_S:
        partial_warnings.append("Yerel gevşetme için süre bütçesi yetmedi; sonuç yokluğu kesin değildir.")
    elif kaynak in ("otomatik", "yerel", "birlesik"):
        try:
            found = await local(items)
        except Exception as exc:  # noqa: BLE001 - yerel arama hatası sessiz kalmasın
            found = {"results": [], "error": type(exc).__name__}
        rows = found.get("results", [])
        attempts.append({"query": original, "asama": "yerel", "results": len(rows),
                         **({"cikarilan": found["dropped_terms"]} if found.get("dropped_terms") else {}),
                         **({"error": found["error"]} if found.get("error") else {})})
        if found.get("error") or found.get("partial"):
            partial_warnings.append("Yerel arşivde gevşetilmiş arama tamamlanamadı; sonuç yokluğu kesin değildir.")
        if rows:
            dropped = found.get("dropped_terms") or []
            # kelime_azaltma yalnız çıkarılan kelimeyi içermeyebilen satırlara: ek toleransıyla gelenler tüm kelimeleri içerir
            rows = [{**r, **({"kelime_azaltma": True} if dropped and not r.get("ek_toleransi") else {})} for r in rows]
            return {
                "results": rows,
                "attempts": attempts,
                "relaxation": {
                    "asama": "yerel", "query": original, "dropped_terms": dropped,
                    "ek_toleransi_kelimeler": found.get("ek_toleransi_kelimeler") or {},
                    "has_more": bool(found.get("has_more")),
                },
                "warnings": [
                    "Tam sorguyla (yerel arşiv + canlı) sonuç yoktu; yerel arşivde gevşetilmiş arama sonuçları gösteriliyor "
                    "(ek farkları ve/veya çıkarılan kelimeler). " + " ".join(found.get("warnings", [])),
                    "Bu sonuçlar sorgudaki her kelimeyi/öbeği içermeyebilir; uygunluğu karar metninden doğrulayın.",
                    *(["Daha fazla sonuç olabilir; devamı için relaxation.query ile ayrıca arayın (gevşetme yalnız 1. sayfada çalışır)."]
                      if found.get("has_more") else []),
                ],
                **({"partial": True, "partial_warnings": partial_warnings} if partial_warnings else {}),
            }
    if kaynak in ("otomatik", "canli", "birlesik"):
        counted = await counts(items) if counts and len(items) >= 3 else None  # yalnız ≥3 öğede kullanılır
        candidates = [c for c in _live_candidates(items, counted) if c[1] != original][:MAX_LIVE]
        for name, query, dropped in candidates:
            if time_left() < MIN_LIVE_BUDGET_S:
                partial_warnings.append("Canlı gevşetme için süre bütçesi yetmedi; sonuç yokluğu kesin değildir.")
                break
            found = await live(query)
            rows = found.get("results", [])
            attempts.append({"query": query, "asama": "canli", "results": len(rows),
                             **({"cikarilan": dropped} if dropped else {}),
                             **({"error": found["error"]} if found.get("error") else {})})
            if found.get("error"):
                partial_warnings.append(f"Canlı gevşetilmiş arama {found['error']} verdi; daha fazla deneme yapılmadı.")
                break
            if rows:
                unquoted = name.startswith("tirnaksiz")
                dropped_text = ", ".join(f"'{d}'" for d in dropped) + " çıkarıldı"
                lead = ("öbek tırnakları kaldırıldı" if not dropped else
                        "öbek tırnakları kaldırıldı ve " + dropped_text if unquoted else dropped_text)
                return {
                    "results": [{**r, "gevsetme": name} for r in rows],
                    "attempts": attempts,
                    "relaxation": {"asama": "canli", "query": query, "dropped_terms": dropped, "tirnaksiz": unquoted,
                                   "has_more": bool(found.get("has_more"))},
                    "warnings": [
                        f"Tam sorguyla sonuç yoktu; {lead}, canlı kaynakta '{query}' arandı. Sonuçlardaki kelimeler "
                        "bitişik/öbek olarak geçmeyebilir" + (" ve çıkarılan kelimeyi içermeyebilir" if dropped else "")
                        + "; uygunluğu karar metninden doğrulayın.",
                        *(["Daha fazla sonuç olabilir; devamı için relaxation.query ile ayrıca arayın (gevşetme yalnız 1. sayfada çalışır)."]
                          if found.get("has_more") else []),
                    ],
                    **({"partial": True, "partial_warnings": partial_warnings} if partial_warnings else {}),
                }
    if not attempts and not partial_warnings:
        return None
    return {"attempts": attempts, **({"partial": True, "partial_warnings": partial_warnings} if partial_warnings else {})}
