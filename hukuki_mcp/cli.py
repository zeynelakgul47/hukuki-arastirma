"""Local administration commands. MCP stdout is reserved for the protocol."""

import argparse
import json
import sys

from .config import ROOT
from .index import ArchiveIndex


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description="Kişisel hukuk MCP yönetimi")
    sub = p.add_subparsers(dest="command", required=True)
    idx = sub.add_parser("indeks", help="Arşivi indeksle; kesildiyse devam et")
    idx.add_argument("--batch-size", type=int, default=2000)
    idx.add_argument("--max-batches", type=int)
    sub.add_parser("durum").add_argument("--json", action="store_true")
    search = sub.add_parser("ara")
    search.add_argument("query")
    search.add_argument(
        "--source", choices=["yargitay", "danistay", "emsal", "aym_bb", "aym_norm"]
    )
    search.add_argument("--limit", type=int, default=5)
    sub.add_parser("baglanti")
    sub.add_parser("http")
    sub.add_parser("mcp")
    args = p.parse_args()
    try:
        if args.command == "indeks":
            result = ArchiveIndex().build(
                batch_size=args.batch_size,
                max_batches=args.max_batches,
                progress=lambda s: print(s, flush=True),
            )
        elif args.command == "durum":
            result = ArchiveIndex().status()
            if not args.json:
                total = result.get("expected", 0)
                done = result.get("indexed", 0)
                from . import __version__
                print(f"MVE {__version__}")
                print(
                    f"Arşiv: {done:,} / {total:,} kayıt (%{100 * done / total:.1f})"
                    if total
                    else "Arşiv indeksi henüz hazırlanmadı."
                )
                print(
                    "İndeks tamamlandı."
                    if result.get("complete")
                    else "İndeks henüz tamamlanmadı. INDEKS-DEVAM.cmd kaldığı yerden sürdürür."
                )
                print(
                    "Arama türü: tam metin, öbek ve künye. Anlamsal indeks henüz kurulmadı."
                )
                print("Codex bağlantı adı: MVE")
                print("HTTP: http://127.0.0.1:8765/mcp (BASLAT.cmd ile başlatılır)")
                return
        elif args.command == "ara":
            result = ArchiveIndex().search(
                args.query,
                sources=[args.source] if args.source else None,
                limit=args.limit,
            )
        elif args.command == "baglanti":
            result = {
                "mcpServers": {
                    "MVE": {
                        "command": str(ROOT / ".venv" / "Scripts" / "python.exe")
                        if sys.platform == "win32"
                        else str(ROOT / ".venv" / "bin" / "python"),
                        "args": ["-m", "hukuki_mcp"],
                        "cwd": str(ROOT),
                    }
                },
                "http": "http://127.0.0.1:8765/mcp",
                "note": "Stdio yapılandırması yerel MCP destekleyen istemciler içindir. Web sohbetlerinden localhost erişilemez; tünel ayrıca kurulur.",
            }
        elif args.command == "http":
            from .asgi import run_http

            run_http()
            return
        else:
            from .server import main as server_main

            server_main()
            return
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except KeyboardInterrupt:
        print(
            "\nDurduruldu. İndeksleme son tamamlanan işlemden devam edebilir.",
            file=sys.stderr,
        )
        raise SystemExit(130)
    except Exception as exc:  # noqa: BLE001 - isolate and report source/process failures
        print(f"HATA: {exc}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
