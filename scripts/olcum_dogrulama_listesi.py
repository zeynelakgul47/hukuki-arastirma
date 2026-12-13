"""Kullanıcı doğrulaması için kısa liste: 10 sınırda + 5 "2" + 5 "0" aday (puanlayıcının puanı gizli).

  python -I scripts/olcum_dogrulama_listesi.py
Çıktı: data/olcum-ictihat/DOGRULAMA-LISTESI.md (kullanıcıya), puanlama/dogrulama-anahtar.json (model puanları)
"""

import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
DIR = ROOT / "data" / "olcum-ictihat"
P = DIR / "puanlama"


def main() -> None:
    grades, border, info, cand = {}, set(), {}, {}
    for g in (1, 2, 3):
        for item in json.loads((P / f"grup-{g}.json").read_text(encoding="utf-8")):
            info[item["konu_no"]] = item
            for c in item["adaylar"]:
                cand[(item["konu_no"], str(c["k"]))] = c
        for did, body in json.loads((P / f"puan-grup-{g}.json").read_text(encoding="utf-8")).items():
            for k, p in body["puan"].items():
                grades[(int(did), str(k))] = int(p)
            border.update((int(did), str(k)) for k in body.get("sinirda", []))
    rng = random.Random(8112026)
    pool_border = sorted(border)
    rest2 = sorted(k for k, v in grades.items() if v == 2 and k not in border)
    rest0 = sorted(k for k, v in grades.items() if v == 0 and k not in border)
    pick = rng.sample(pool_border, 10) + rng.sample(rest2, 5) + rng.sample(rest0, 5)
    rng.shuffle(pick)
    lines = ["# Doğrulama listesi (20 aday)", "",
             "Her aday için: **Referans kararın meselesi** ile adayı karşılaştırın ve 0 / 1 / 2 yazın.", "",
             "- **2** = aynı mesele VE aynı yönde sonuç (emsal olarak gösterebilirsiniz)",
             "- **1** = aynı alan/benzer mesele ama farklı yön ya da farklı yönü (kısmen kullanılabilir)",
             "- **0** = alakasız",
             "", "Cevabı şöyle yazmanız yeter: `1:2, 2:0, 3:1 ...` (her numaranın karşısına puanınız).", ""]
    key = {}
    for n, (did, k) in enumerate(pick, 1):
        it, c = info[did], cand[(did, k)]
        text = c["parca"]
        short = text if len(text) <= 750 else text[:450] + " [...] " + text[-300:]
        lines += [f"## {n}", f"**Referans (konu {did}):** {it['hedef_mesele']}  ", f"**Referansın sonucu:** {it['hedef_sonuc']}  ",
                  f"**Aday:** {c['kunye']}", "", f"> {short}", "", "**Puanınız:** ", ""]
        key[str(n)] = {"konu": did, "k": k, "model_puani": grades[(did, k)], "sinirda": (did, k) in border}
    (DIR / "DOGRULAMA-LISTESI.md").write_text("\n".join(lines), encoding="utf-8")
    (P / "dogrulama-anahtar.json").write_text(json.dumps(key, ensure_ascii=False, indent=1), encoding="utf-8")
    print("yazıldı:", len(pick), "aday; sınırda:", sum(v["sinirda"] for v in key.values()))


main()
