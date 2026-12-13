# Hukuki Araştırma (MVE)

[English](README.en.md) · [Katkı rehberi](CONTRIBUTING.md) · [MIT Lisansı](LICENSE)

MVE, Türk mevzuatını ve yargı kararlarını MCP istemcilerinden aramak ve kaynak metinlerini incelemek için açık kaynak bir Python sunucusudur. Arama sonucu ile kararın kaynağını, künyesini ve ilgili pasajı birlikte değerlendirmeyi kolaylaştırır.

- **Mevzuat ve içtihat** — Bedesten ve kurum bağlayıcıları üzerinden arama, belge okuma ve maddeye inme.
- **Yerel arama** — SQLite FTS5 ile kelime, ifade ve künye araması. Uygun yerel dizin sağlandığında anlamsal ve karma arama.
- **Kaynak doğrulama** — Karar içinde alıntı arama, esas ve karar numarası denetimi, güncellik ve kısmi kapsam uyarıları.

## Beş dakikada deneyin

[uv](https://docs.astral.sh/uv/getting-started/installation/) ile Python 3.12 ortamını kurun. Bu komutlar PowerShell ve Bash üzerinde çalışır.

```sh
git clone https://github.com/zeynelakgul47/hukuki-arastirma.git
cd hukuki-arastirma
uv sync --locked --python 3.12 --extra dev
uv run --no-sync python scripts/demo_mcp.py
```

Demo geçici bir dizine kurgusal bir belge ekler, sunucuyu STDIO üzerinden açar, 19 aracı listeler ve yerel aramada belgeyi bulur. Bağımlılıklar kurulduktan sonra ağ, API anahtarı veya karar arşivi gerekmez.

## Codex’e bağlayın

Yerel Codex CLI, masaüstü uygulaması ve IDE eklentisi STDIO üzerinden bu sunucuyu çalıştırabilir. Aşağıdaki `/tam/yol/hukuki-arastirma` değerini klonunuzun tam yoluyla değiştirin. Windows’ta `C:/Projeler/hukuki-arastirma` biçimini kullanabilirsiniz.

```sh
codex mcp add hukuki-arastirma -- uv --directory "/tam/yol/hukuki-arastirma" run --no-sync python -m hukuki_mcp
codex mcp list
```

Codex’te önce `legal_research_guide` aracını okutabilirsiniz. Canlı kaynağı denemek için “`mevzuat_ara` ile Türk Borçlar Kanunu’nu bul ve kaynak bilgisini göster” diye sorun. Bu arama Bedesten’e bağlanır. Bağlantı ayarları için [Codex MCP belgelerine](https://developers.openai.com/codex/mcp) bakın.

## Veri ve kapsam

Projenin bakımında kullanılan ayrı yerel arşiv yaklaşık **11 milyon karar** içerir. Depo uygulama kodunu ve küçük test örneklerini içerir. Karar arşivi, hazırlanmış SQLite ve anlamsal dizinler ile özel sunucu verileri yerel kurulumda saklanır.

Kendi uyumlu Parquet arşiviniz varsa konumunu `HUKUKI_ARSIV_DIR`, çıktı dizinini `HUKUKI_DATA_DIR` ile belirleyin. Beklenen kayıt alanlarının bir örneği [arşiv testinde](tests/test_archive.py), ortam ayarları [.env.example](.env.example) dosyasındadır. `uv run --no-sync hukuki indeks` yerel dizini oluşturur. `uv run --no-sync hukuki durum --json` dizin kapsamını gösterir.

Canlı aramalar sorgu terimlerini seçilen kaynağa iletir. Karar aramasını yerel tutmak için `ictihat_ara` aracında `kaynak="yerel"` kullanın veya `arsiv_ara` ile doğrudan yerel dizini sorgulayın. Canlı servisler eksik ya da gecikmeli sonuç verebilir. Bir karara veya maddeye atıf yapmadan önce kaynak metni, tarih ve kapsam uyarılarını inceleyin.

## Geliştirme

```sh
uv run --no-sync python -m pytest -q -p no:cacheprovider
```

Sunucu ve araçlar [hukuki_mcp/](hukuki_mcp/) altında, bağlayıcılar [vendor/](vendor/), testler [tests/](tests/) altındadır. Hata ve özellik önerileri [GitHub Issues](https://github.com/zeynelakgul47/hukuki-arastirma/issues) üzerinden alınır.

Kod MIT lisanslıdır. Said Sürücü’nün `yargi-mcp` ve `mevzuat-mcp` bileşenlerine ait lisans ve atıflar [NOTICE](NOTICE) dosyasında ve [vendor/](vendor/) altında yer alır.
