# Katkı rehberi / Contributing

## Türkçe

- Hata bildirirken araç adını, anonim bir örnek çağrıyı, beklenen ve gözlenen sonucu yazın. Kişisel veri, ofis arşivi, erişim anahtarı ya da özel günlük eklemeyin.
- Değişiklikleri ayrı bir dalda yapın. PR açıklamasında hangi davranışın değiştiğini ve nasıl doğruladığınızı belirtin.
- Python 3.12 ve `uv sync --locked --python 3.12 --extra dev` ile ortamı kurun. `uv run --no-sync python -m pytest -q -p no:cacheprovider` ile testleri, `uv run --no-sync python scripts/demo_mcp.py` ile MCP bağlantısını doğrulayın.
- Bağlayıcı testlerinde küçük test verileri veya sahte yanıtlar kullanın. Karar künyelerini, kaynak ve kapsam uyarılarını koruyun.

## English

- Include the tool name, an anonymized example, and the expected and observed results in bug reports. Keep private records, credentials, and private logs out of issues and pull requests.
- Open a branch for each change. Explain the behavior and verification in the pull request.
- Use Python 3.12 and `uv sync --locked --python 3.12 --extra dev`. Run `uv run --no-sync python -m pytest -q -p no:cacheprovider` and `uv run --no-sync python scripts/demo_mcp.py` before review.
- Test connectors with small fixtures or mocked responses. Preserve case identifiers, source metadata, and coverage warnings.
