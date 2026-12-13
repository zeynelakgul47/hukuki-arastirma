"""MVE token ölçümü (salt okunur): istemcinin gerçekte gördüğü araç listesi, rehber ve tipik yanıtların boyutu.

Çalıştırma (hukuki-arastirma klasöründen):
    .venv\\Scripts\\python.exe -X utf8 scripts\\token_olcum.py [--agsiz]

Claude'un belirteç sayacı yerelde yok: karakter -> token oranı 2,7-3,5 aralığıyla verilir (tek sayı uydurulmaz).
Yanıtlar uygulamanın kendi MCP istemcisiyle (aracı katmanı dahil) alınır, yani istemcinin gördüğü biçimdir.
Ağ yalnız mevzuat çağrılarında (en çok 4 istek) kullanılır; --agsiz ile hiç ağ kullanılmaz.
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections import defaultdict
from pathlib import Path

from fastmcp import Client

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from hukuki_mcp.server import app  # noqa: E402

OUT = ROOT / "data" / "denetim" / "token-olcum-20261108.json"
RATIO_LOW, RATIO_HIGH = 2.7, 3.5  # karakter/token
QUERIES = [
    "kira tespit davası hakkaniyet indirimi",
    "haksız fesih kıdem tazminatı",
    "ihtiyati haciz teminat",
    "tapu iptal tescil muvazaa",
    "vergi ziyaı cezası",
]


def compact(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def tokens(chars: int) -> dict:
    return {"karakter": chars, "token_alt": round(chars / RATIO_HIGH), "token_ust": round(chars / RATIO_LOW)}


def is_empty(value) -> bool:
    return value is None or value == "" or value == [] or value == {}


def field_shares(payload) -> dict[str, int]:
    """Üst düzey alan başına karakter; `data` gibi tek kapsayıcıysa bir seviye içine inilir."""
    if not isinstance(payload, dict):
        return {"_toplam": len(compact(payload))}
    shares = {k: len(compact(v)) for k, v in payload.items()}
    if len(shares) <= 4 and isinstance(payload.get("data"), dict):
        for k, v in payload["data"].items():
            shares[f"data.{k}"] = len(compact(v))
        shares.pop("data", None)
    return dict(sorted(shares.items(), key=lambda kv: -kv[1]))


def empty_field_chars(payload, path="") -> tuple[int, list[str]]:
    total, names = 0, []
    if isinstance(payload, dict):
        for k, v in payload.items():
            if is_empty(v):
                total += len(compact(k)) + 1 + len(compact(v))
                names.append(f"{path}{k}")
            else:
                t, n = empty_field_chars(v, f"{path}{k}.")
                total, names = total + t, names + n
    elif isinstance(payload, list):
        for item in payload:
            t, n = empty_field_chars(item, path)
            total, names = total + t, names + n
    return total, names


def long_strings(payload, found: list[str]) -> None:
    if isinstance(payload, dict):
        for v in payload.values():
            long_strings(v, found)
    elif isinstance(payload, list):
        for v in payload:
            long_strings(v, found)
    elif isinstance(payload, str) and len(payload) >= 80:
        found.append(payload)


def first_value(obj, names: tuple[str, ...]):
    if isinstance(obj, dict):
        for n in names:
            if obj.get(n):
                return obj[n]
        for v in obj.values():
            r = first_value(v, names)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = first_value(v, names)
            if r:
                return r
    return None


async def main(network: bool) -> None:
    report: dict = {"oran": {"karakter_basina_token_alt": 1 / RATIO_HIGH, "karakter_basina_token_ust": 1 / RATIO_LOW}}
    responses: list[tuple[str, dict, int, int]] = []  # ad, payload, metin_karakter, yapisal_karakter

    async with Client(app) as client:
        # --- 1) her turda gönderilen sabit yük ---------------------------------------------------------
        tools = await client.list_tools()
        per_tool = []
        for t in tools:
            d = t.model_dump(mode="json", exclude_none=True)
            parts = {
                "ad": len(compact(d.get("name", ""))),
                "aciklama": len(compact(d.get("description", ""))),
                "girdi_semasi": len(compact(d.get("inputSchema", {}))),
                "cikti_semasi": len(compact(d.get("outputSchema", {}))) if d.get("outputSchema") else 0,
                "diger": len(compact({k: v for k, v in d.items() if k not in ("name", "description", "inputSchema", "outputSchema")})),
            }
            per_tool.append({"arac": t.name, **parts, "toplam": sum(parts.values())})
        per_tool.sort(key=lambda r: -r["toplam"])
        tools_total = sum(r["toplam"] for r in per_tool)
        init = client.initialize_result
        instructions = getattr(init, "instructions", None) or ""
        guide = ""
        try:
            guide_res = await client.call_tool("legal_research_guide", {})
            guide = (guide_res.data or {}).get("text", "") if isinstance(guide_res.data, dict) else ""
            guide_wire = sum(len(getattr(c, "text", "")) for c in guide_res.content)
        except Exception as exc:  # noqa: BLE001
            guide_wire = 0
            report["rehber_hata"] = type(exc).__name__
        prompts_chars = 0
        for p in await client.list_prompts():
            got = await client.get_prompt(p.name, {})
            prompts_chars += sum(len(getattr(m.content, "text", "")) for m in got.messages)
        report["sabit_yuk"] = {
            "arac_sayisi": len(tools),
            "araclar_toplam": tokens(tools_total),
            "sunucu_instructions": tokens(len(instructions)),
            "rehber_metni": tokens(len(guide)),
            "rehber_arac_yaniti_tel": tokens(guide_wire),
            "prompt_metinleri": tokens(prompts_chars),
            "en_agir_5_arac": per_tool[:5],
            "tum_araclar": per_tool,
        }

        # --- 2) tipik yanıtlar -------------------------------------------------------------------------
        async def call(name: str, args: dict, label: str):
            try:
                res = await client.call_tool(name, args, raise_on_error=False)
            except Exception as exc:  # noqa: BLE001
                report.setdefault("hatalar", []).append(f"{label}: {type(exc).__name__}")
                return None
            wire_text = sum(len(getattr(c, "text", "")) for c in res.content)
            structured = len(compact(res.structured_content)) if res.structured_content else 0
            payload = None
            for c in res.content:  # modelin gördüğü metin: JSON ise ayrıştırılır
                try:
                    payload = json.loads(getattr(c, "text", ""))
                    break
                except ValueError:
                    continue
            if payload is None:
                payload = res.structured_content or {}
            if not isinstance(payload, dict):
                payload = {"_liste": payload}
            responses.append((label, payload, wire_text, structured))
            return payload

        first_ids: list = []
        for q in QUERIES:
            p = await call("ictihat_ara", {"query": q, "kaynak": "yerel"}, f"ictihat_ara[{q[:22]}]")
            if p:
                doc_id = first_value(p, ("documentId", "document_id", "id"))
                if doc_id:
                    first_ids.append((q, doc_id))
        if first_ids:
            q, doc_id = first_ids[0]
            await call("ictihat_getir", {"documentId": str(doc_id), "kaynak": "yerel"}, "ictihat_getir[sayfa1]")
            word = q.split()[0]
            await call("ictihat_icinde_ara", {"documentId": str(doc_id), "query": word}, "ictihat_icinde_ara")
        await call("kaynak_durumu", {}, "kaynak_durumu")
        if network:
            ara = await call("mevzuat_ara", {"mevzuat_no": "6098", "mevzuat_tur": "KANUN"}, "mevzuat_ara[6098]")
            mid = first_value(ara or {}, ("mevzuat_id", "mevzuatId", "id"))
            if mid:
                await call("mevzuat_outline", {"mevzuat_id": str(mid)}, "mevzuat_outline[ilk sayfa]")
                dar = await call("mevzuat_outline", {"mevzuat_id": str(mid), "madde_no": "344"}, "mevzuat_outline[madde 344]")
                await call("mevzuat_icinde_ara", {"mevzuat_id": str(mid), "keyword": "kira bedeli"}, "mevzuat_icinde_ara")
                madde_id = first_value(dar or {}, ("madde_id", "maddeId"))
                if madde_id:
                    await call("mevzuat_madde_getir", {"madde_id": str(madde_id)}, "mevzuat_madde_getir[344]")

    # --- 3) yanıt analizi ------------------------------------------------------------------------------
    rows, seen = [], defaultdict(lambda: {"yanit": set(), "uzunluk": 0})
    for label, payload, wire_text, structured in responses:
        empties, names = empty_field_chars(payload)
        shares = field_shares(payload)
        strings: list[str] = []
        long_strings(payload, strings)
        for s in set(strings):
            seen[s]["yanit"].add(label)
            seen[s]["uzunluk"] = len(s)
        rows.append(
            {
                "yanit": label,
                "modele_giden_metin": tokens(wire_text),
                "yapisal_kopya_karakter": structured,
                "en_buyuk_alanlar": dict(list(shares.items())[:6]),
                "bos_alan_karakter": empties,
                "bos_alanlar": sorted(set(names))[:15],
            }
        )
    repeated = sorted(
        (
            {"uzunluk": v["uzunluk"], "kac_yanitta": len(v["yanit"]), "kayip_karakter": v["uzunluk"] * (len(v["yanit"]) - 1), "baslangic": s[:90]}
            for s, v in seen.items()
            if len(v["yanit"]) > 1
        ),
        key=lambda r: -r["kayip_karakter"],
    )
    report["yanitlar"] = rows
    report["tekrarlanan_sabit_metinler"] = repeated[:12]
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")

    sy = report["sabit_yuk"]
    print(f"Araç sayısı {sy['arac_sayisi']}")
    for key in ("araclar_toplam", "sunucu_instructions", "rehber_metni", "rehber_arac_yaniti_tel", "prompt_metinleri"):
        v = sy[key]
        print(f"{key:24s} {v['karakter']:>7} kar  ~{v['token_alt']}-{v['token_ust']} token")
    print("En ağır araçlar (karakter):", [(r["arac"], r["toplam"]) for r in sy["en_agir_5_arac"]])
    print()
    for r in rows:
        m = r["modele_giden_metin"]
        print(f"{r['yanit']:34s} metin {m['karakter']:>7} kar (~{m['token_alt']}-{m['token_ust']} tok)  yapısal kopya {r['yapisal_kopya_karakter']:>7}  boş alan {r['bos_alan_karakter']:>5}")
    print("\nEn çok tekrarlanan sabit metinler:")
    for r in repeated[:6]:
        print(f"  {r['uzunluk']} kar x {r['kac_yanitta']} yanıt: {r['baslangic']}")
    if report.get("hatalar"):
        print("Hatalar:", report["hatalar"])
    print(f"\nKayıt: {OUT}")


if __name__ == "__main__":
    asyncio.run(main(network="--agsiz" not in sys.argv))
