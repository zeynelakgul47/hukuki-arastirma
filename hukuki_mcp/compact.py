"""Keep what the model reads small without changing what it learns.

Measured on 0.4.3: every tool result was sent twice (structuredContent and the
same JSON as text), 15 listed tools duplicated MVE's own tools, and result
items carried internal ranking numbers and empty fields. This middleware only
touches the protocol boundary; tools still call each other with full results,
and no decision text, docket, date, freshness/partial flag or warning is
removed.
"""

from __future__ import annotations

import json
import re
from typing import Any

from fastmcp.exceptions import NotFoundError, ToolError
from fastmcp.server.middleware import Middleware
from fastmcp.tools.tool import ToolResult
from mcp.types import TextContent

from .errors_tr import explain

# Vendor tools that MVE's own tools already cover (they stay registered and are
# used internally by ictihat_ara/getir, aym_ictihat_ara, kurum_karari_*, and
# kaynak_durumu(kurum=...) still publishes their real parameter schemas).
HIDDEN_TOOLS = frozenset(
    {
        "search_bedesten_unified",
        "get_bedesten_document_markdown",
        "search_anayasa_unified",
        "get_anayasa_document_unified",
        "search_uyusmazlik_decisions",
        "get_uyusmazlik_document_markdown_from_url",
        "search_rekabet_kurumu_decisions",
        "get_rekabet_kurumu_document",
        "search_sayistay_unified",
        "get_sayistay_document_unified",
        "search_gib_ozelge",
        "get_gib_ozelge_document_markdown",
        "search_btk_decisions",
        "get_btk_document_markdown",
        "search_kvkk_kurul_decisions",
        "get_kvkk_kurul_document_markdown",
        "search_bddk_kurul_decisions",
        "get_bddk_kurul_document_markdown",
        "search_kdk_kararlari",
        "get_kdk_karari_markdown",
        "search_sigorta_tahkim_kurul_decisions",
        "get_sigorta_tahkim_kurul_document_markdown",
        # Always answers "not configured"; kaynak_durumu reports semantic status.
        "semantik_ictihat_ara",
        # Yalnız önbellek dökümü (iç kullanım): ictihat_ara/arsiv_ara/ictihat_getir yeterli. (HMGS aracı eklendiği için görünür sayı 19.)
        "ictihat_cache_liste",
        # Vendor anlamsal arama (dış gömme servisi anahtarı tanımlıysa kaydolur): MVE yolunu atlar.
        "search_bedesten_semantic",
    }
)

# Görünür kalan vendor Emsal araçlarının İngilizce/boş şema açıklamaları kısa Türkçe ile değiştirilir
# (vendor dosyası değişmez; yalnız istemciye giden liste).
_EMSAL_PARAMS = {
    "keyword": "Aranacak kelime",
    "selected_bam_civil_court": "BAM hukuk mahkemesi adı",
    "selected_civil_court": "Hukuk mahkemesi adı",
    "selected_regional_civil_chambers": "Bölge adliye hukuk daireleri",
    "case_year_esas": "Esas yılı",
    "case_start_seq_esas": "Esas sıra başlangıç",
    "case_end_seq_esas": "Esas sıra bitiş",
    "decision_year_karar": "Karar yılı",
    "decision_start_seq_karar": "Karar sıra başlangıç",
    "decision_end_seq_karar": "Karar sıra bitiş",
    "start_date": "Karar tarihi alt sınır GG.AA.YYYY",
    "end_date": "Karar tarihi üst sınır GG.AA.YYYY",
    "sort_criteria": "Sıralama ölçütü (1: esas no)",
    "sort_direction": "asc veya desc",
    "page_number": "Sayfa",
    "id": "Emsal karar kimliği (arama sonucundan)",
}
_TOOL_OVERRIDES = {
    "search_emsal_detailed_decisions": "UYAP Emsal (alt derece/istinaf) karar arama; genel arama için ictihat_ara tercih edilir.",
    "get_emsal_document_markdown": "UYAP Emsal karar metnini Markdown olarak getirir (id arama sonucundan).",
}


def _shorten_tool(tool):
    """Yalnız istemciye giden kopya: gereksiz ek açıklamaları (destructive/idempotent) çıkarır; Emsal şemasını Türkçeleştirir."""
    update = {}
    if tool.annotations is not None:
        update["annotations"] = tool.annotations.model_copy(
            update={"destructiveHint": None, "idempotentHint": None}
        )
    if tool.name in _TOOL_OVERRIDES:
        update["description"] = _TOOL_OVERRIDES[tool.name]
        params = json.loads(json.dumps(tool.parameters))
        for name, prop in params.get("properties", {}).items():
            if name in _EMSAL_PARAMS:
                prop["description"] = _EMSAL_PARAMS[name]
        update["parameters"] = params
    return tool.model_copy(update=update) if update else tool


# Ranking internals: results are already ordered when they reach the model.
_INTERNAL_KEYS = frozenset({"score", "fusion_score"})


def compact(value: Any) -> Any:
    """Drop None/"" fields and ranking internals; keep False, 0 and empty lists.

    Empty lists stay because "results": [] is information ("nothing found").
    """
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if item is None or item == "" or key in _INTERNAL_KEYS:
                continue
            out[key] = compact(item)
        identity, document_id = out.get("id"), out.get("document_id")
        if isinstance(identity, str) and isinstance(document_id, str) and identity.endswith(
            ":" + document_id
        ):
            out.pop("document_id")  # "yargitay:123" already carries it
        if out.get("origins") == [out.get("origin")]:
            out.pop("origins")
        return out
    if isinstance(value, list):
        return [compact(item) for item in value]
    return value


# Zayıf modeller sık yanlış ad kullanıyor (query/phrase, id/documentId) ya da listeyi metin veriyor; her hata bir
# tur ve token kaybı. Yalnız tek anlamlı düzeltme yapılır (araçta o gruptan tek parametre varsa) ve yanıtta bildirilir.
_ALIAS_GROUPS = (
    frozenset({"query", "phrase", "keyword", "keywords", "kelimeler", "sorgu", "q", "aranacak_ifade", "anahtar_kelime"}),
    frozenset({"documentId", "document_id", "documentid", "doc_id", "id", "karar_id", "decision_id"}),
)
_NO_ALIAS_TOOLS = frozenset({"hmgs_calis", "kurum_karari_getir"})
_EMSAL_TOOLS = frozenset({"ictihat_ara", "arsiv_ara", "aym_ictihat_ara", "ictihat_getir"})
_BOOLEAN_WORD =re.compile(r"(?<!\S)(?:AND|OR|NOT)(?!\S)")


def _repair_arguments(arguments: dict, properties: dict) -> tuple[dict, list[str]]:
    """Bilinmeyen eşanlamlı parametreyi aracın gerçek adına taşır; liste beklenen yerde metni listeye çevirir."""
    args, notes = dict(arguments), []
    for group in _ALIAS_GROUPS:
        targets = [name for name in properties if name in group]
        strays = [name for name in args if name not in properties and name in group]
        if len(targets) == 1 and len(strays) == 1 and targets[0] not in args:
            args[targets[0]] = args.pop(strays[0])
            notes.append(f"{strays[0]} → {targets[0]}")
    for name, value in list(args.items()):
        if isinstance(value, str) and value.strip() and properties.get(name, {}).get("type") == "array":
            if value.strip().startswith("["):  # metin olarak gönderilmiş JSON liste
                try:
                    parsed = json.loads(value)
                except ValueError:
                    parsed = None
                if isinstance(parsed, list) and parsed and all(isinstance(x, str) for x in parsed):
                    args[name] = parsed
                    notes.append(f"{name}: metin → liste {parsed}")
                continue  # çözülemeyen köşeli parantezli metin olduğu gibi kalır: doğrulama hatası döner
            if name == "kelimeler" and ('"' in value or _BOOLEAN_WORD.search(value)):
                continue  # "kira AND tespit" bölünürse AND aranan kelime olur: tahmin edilmez, hata döner
            if "," in value:
                items = [part.strip() for part in value.split(",") if part.strip()]
            elif name == "kelimeler":  # arsiv_ara: kelimelerin hepsi geçmeli
                items = value.split()
            else:
                items = [value.strip()]
            args[name] = items
            notes.append(f"{name}: metin → liste {items}")
    return args, notes


class ValidationError(ToolError):
    """Parametre/model doğrulama hatası (Türkçe mesajlı); sınıf adı özgün pydantic hatasıyla aynı tutulur."""


class CompactResponses(Middleware):
    @staticmethod
    async def _explain(context, exc):
        arguments = getattr(context.message, "arguments", None)
        tool_name = context.message.name
        valid = None
        if type(exc).__name__ == "ValidationError":
            try:
                tools = await context.fastmcp_context.fastmcp.get_tools()
                valid = sorted(tools[tool_name].parameters.get("properties", {}))
            except Exception:  # noqa: BLE001 - parametre listesi yalnız ek bilgi
                valid = None
        return explain(exc, tool_name, arguments, valid)

    async def on_list_tools(self, context, call_next):
        tools = await call_next(context)
        # Without an output schema, clients accept the single text copy below.
        return [
            _shorten_tool(tool).model_copy(update={"output_schema": None})
            for tool in tools
            if tool.name not in HIDDEN_TOOLS
        ]

    async def on_call_tool(self, context, call_next):
        if context.message.name in HIDDEN_TOOLS:
            raise NotFoundError(f"Unknown tool: {context.message.name}")
        repairs: list[str] = []
        arguments = getattr(context.message, "arguments", None)
        if isinstance(arguments, dict) and arguments and context.message.name not in _NO_ALIAS_TOOLS:
            try:
                tools = await context.fastmcp_context.fastmcp.get_tools()
                properties = tools[context.message.name].parameters.get("properties", {})
            except Exception:  # noqa: BLE001 - düzeltme yalnız kolaylık; olmazsa normal doğrulama hatası döner
                properties = {}
            if properties:
                fixed, repairs = _repair_arguments(arguments, properties)
                if repairs:
                    context = context.copy(message=context.message.model_copy(update={"arguments": fixed}))
        try:
            result: ToolResult = await call_next(context)
        except NotFoundError:
            raise
        except Exception as exc:  # noqa: BLE001 - yalnız mesaj çevrilir; hata yine hata olarak iletilir
            try:
                message = await self._explain(context, exc)
                if message is not None and repairs:
                    message += " (Önce yapılan parametre düzeltmesi: " + "; ".join(repairs) + ".)"
            except Exception:  # noqa: BLE001 - çeviri hatası özgün hatayı gizlemesin
                message = None
            if message is None:
                raise
            if type(exc).__name__ == "ValidationError":
                raise ValidationError(message) from exc  # kullanım kaydındaki "error:ValidationError" adı korunur
            raise ToolError(message) from exc
        payload = result.structured_content
        if payload is None:
            return ToolResult(content=result.content, meta=result.meta)
        if set(payload) == {"result"}:
            payload = payload["result"]
        if repairs and isinstance(payload, dict):
            payload = {**payload, "parametre_duzeltme": repairs}  # model bir dahakine doğru adı kullansın
        if context.message.name in _EMSAL_TOOLS and isinstance(payload, dict):
            from .emsal import annotate

            payload = annotate(payload)
        text = json.dumps(compact(payload), ensure_ascii=False, separators=(",", ":"))
        return ToolResult(content=[TextContent(type="text", text=text)], meta=result.meta)
