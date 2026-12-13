"""Bounded live checks: one search and at most one document per source."""

import asyncio
import json
import os

from hukuki_mcp.config import DATA
from hukuki_mcp.server import CACHE, app
from hukuki_mcp.source_policy import disabled_sources
from hukuki_mcp.tools_v2 import INSTITUTIONS
from hukuki_mcp.upstream import Upstream

OUT = DATA / "live-checks.json"
report = {}


def save(name, value):
    report[name] = value
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(name, value.get("status"), value.get("count"), flush=True)


def text_length(value):
    if not isinstance(value, dict):
        return 0
    return max(
        [
            len(v)
            for k, v in value.items()
            if k in ("markdown_content", "markdown_chunk", "content", "text")
            and isinstance(v, str)
        ]
        + [text_length(v) for v in value.values() if isinstance(v, dict)]
        + [0]
    )


async def main():
    tools = await app.get_tools()
    live = Upstream(app, CACHE)
    for src in ["yargitay", "danistay", "emsal", "aym_bb", "aym_norm"]:
        try:
            args = {
                "query": "ıslah" if src in ("yargitay", "emsal") else "mülkiyet",
                "kaynak": "canli",
                "sources": [src],
                "limit": 2,
            }
            value = (await tools["ictihat_ara"].run(args)).structured_content
            hits = value.get("results", [])
            info = {
                "status": "ok"
                if hits and not value.get("errors")
                else "error_or_empty",
                "count": len(hits),
                "details": value.get("live_details"),
            }
            if hits:
                doc = (
                    await tools["ictihat_getir"].run(
                        {"documentId": hits[0]["id"], "kaynak": "canli"}
                    )
                ).structured_content
                info["get"] = {
                    "characters": text_length(doc),
                    "error": doc.get("error"),
                    "id": hits[0]["id"],
                }
            save(src, info)
        except Exception as exc:  # noqa: BLE001 - isolate and report source/process failures
            save(
                src,
                {
                    "status": "error",
                    "error": type(exc).__name__,
                    "message": str(exc)[:250],
                },
            )
    for src, (search, key, get) in INSTITUTIONS.items():
        if src in disabled_sources():
            save(src, {"status": "disabled", "reason": disabled_sources()[src]})
            continue
        args = {
            key: {
                "gib": "katma değer",
                "kvkk": "kamera",
                "bddk": "kredi",
                "kdk": "belediye",
                "sigorta_tahkim": "kasko",
                "uyusmazlik": "görev",
            }.get(src, "")
        }
        if src == "sayistay":
            args.update(decision_type="genel_kurul", length=2)
        for sizekey in ("pageSize", "length"):
            if sizekey in tools[search].parameters["properties"]:
                args[sizekey] = 2
        try:
            value = await live.call(search, args)
            rows = value.get("decisions", value.get("results", value.get("ozelgeler", [])))
            info = {
                "status": "ok" if rows else "empty_unverified",
                "count": len(rows),
                "keys": list(value),
            }
            if value.get("error") or value.get("error_message"):
                info["status"] = "error"
                info["reason"] = str(value.get("error") or value.get("error_message"))[
                    :250
                ]
            if rows:
                r = rows[0]
                info["row_keys"] = list(r)
                mapping = {
                    "gib": ("ozelge_id", "id"),
                    "rekabet": ("karar_id", "karar_id"),
                    "kvkk": ("url", "url"),
                    "bddk": ("id", "id"),
                    "btk": ("pdf_url", "pdf_url"),
                    "kdk": ("basvuru_no", "basvuru_no"),
                    "sigorta_tahkim": ("karar_no", "karar_no"),
                    "uyusmazlik": ("document_url", "document_url"),
                    "sayistay": ("decision_id", "id"),
                }
                param, field = mapping[src]
                if r.get(field):
                    params = {param: r[field] if src == "gib" else str(r[field])}
                    if src == "sayistay":
                        params["decision_type"] = "genel_kurul"
                    if src == "kdk" and r.get("karar_no"):
                        params["karar_no"] = str(r["karar_no"])
                    doc = (
                        await tools["kurum_karari_getir"].run(
                            {"kurum": src, "parametreler": params, "yenile": True}
                        )
                    ).structured_content
                    info["get"] = {
                        "characters": text_length(doc.get("data", {})),
                        "error": doc.get("error"),
                    }
                    if doc.get("error"):
                        info["status"] = "search_ok_get_failed"
                else:
                    info["get"] = {"error": "no_document_identifier"}
            save(src, info)
        except Exception as exc:  # noqa: BLE001 - isolate and report source/process failures
            save(
                src,
                {
                    "status": "error",
                    "error": type(exc).__name__,
                    "message": str(exc)[:250],
                },
            )
    try:
        value = (
            await tools["mevzuat_ara"].run({"mevzuat_no": "6098", "page_size": 2})
        ).structured_content
        docs = value.get("documents", [])
        info = {"status": "ok" if docs else "error_or_empty", "count": len(docs)}
        if docs:
            doc = (
                await tools["mevzuat_getir"].run(
                    {"mevzuat_id": str(docs[0]["mevzuat_id"])}
                )
            ).structured_content
            info["get"] = {
                "characters": text_length(doc),
                "error": doc.get("error_message"),
            }
        save("mevzuat", info)
    except Exception as exc:  # noqa: BLE001 - isolate and report source/process failures
        save("mevzuat", {"status": "error", "error": type(exc).__name__})


if __name__ == "__main__":
    asyncio.run(main())
