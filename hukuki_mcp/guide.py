"""Expose the research guide as an MCP tool, resource, and prompt."""

from pathlib import Path

from . import __version__


def read_guide():
    from . import __version__
    from .source_policy import disabled_sources

    closed = ", ".join(disabled_sources())
    return (
        "MVE sürümü: "
        + __version__
        + (". Bu sunucuda kapalı kurumlar: " + closed if closed else ". Bu sunucuda kapalı kurum yok")
        + ". Etkin liste için kaynak_durumu kullanın; kapalı kuruma arama/getirme çağrısı yapmayın.\n\n"
        + (
            Path(__file__)
            .with_name("guides")
            .joinpath("research.md")
            .read_text(encoding="utf-8")
        )
    )


def register_guide(app):
    app.instructions = (
        "Türk hukuku araştırması için önce legal_research_guide aracını veya hukuki://research-guide kaynağını okuyun. "
        "ictihat_ara otomatik modda yerel arşiv ve canlı güncellik kontrolünü birlikte yapar. "
        "freshness.status ve partial alanlarını dikkate alın. Eski kararlar otomatik geçersiz değildir; "
        "yeni tarih görüş değişikliğini kanıtlamaz. Sonuç künyesinden hukuki gerekçe uydurmayın; metni okuyun. "
        "Kurum kararları için kurum_karari_ara ve kaynak_durumu; mevzuat için mevzuat_ara kullanın. "
        "Yanıtları MVE araç çıktısına dayandırın; web araması yalnız kullanıcı açıkça isterse (kapsam dışı veya güncellik sınırında web önerip sorun); bulunamayanı açıkça belirtin."
    )

    @app.tool(
        annotations={"readOnlyHint": True, "openWorldHint": True},
        description=f"Hukuki MCP {__version__} araştırma rehberi. İlk hukuki araştırmada okuyun; aynı sürümü tekrar almaya gerek yok. Yerel/canlı güncellik, kurumlar, mevzuat, gerçek araç parametreleri ve alıntılama iş akışı.",
    )
    def legal_research_guide() -> dict:
        return {
            "version": __version__,
            "source_guide_version": "2026-12-13",
            "text": read_guide(),
        }

    @app.resource("hukuki://research-guide", mime_type="text/markdown")
    def research_guide_resource() -> str:
        return read_guide()

    @app.prompt(
        description="Yerel arşiv ve canlı kaynaklarla kaynakları doğrulanabilir hukuki araştırma."
    )
    def hukuki_arastirma_rehberi() -> str:
        return read_guide()
