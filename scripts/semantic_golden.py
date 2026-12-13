"""Altın ölçü seti: 30 gerçekçi soru + elle/kör puanlanmış uygun kararlar (docs.id). Gerileme ölçümü için.

  python -I scripts/semantic_golden.py build    # pilot verisinden tests/fixtures/semantic_golden.json üretir
  python -I scripts/semantic_golden.py eval     # data/semantic-serve dizinine karşı: dizindeki uygun kararların ilk-50/ilk-10 geri çağrısı
(.venv-embed ile; sorgu vektörleri bf16 model yerine ONNX sorgu kodlayıcıyla (sunucudaki yol) üretilir.)
"""

import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
PILOT = ROOT / "data" / "semantic-pilot"
FIXTURE = ROOT / "tests" / "fixtures" / "semantic_golden.json"
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


def build() -> None:
    rows = [json.loads(line) for line in (PILOT / "sample.jsonl").open(encoding="utf-8")]
    questions = json.loads((PILOT / "questions-fair.json").read_text(encoding="utf-8"))
    grades: dict[str, dict[str, int]] = {}
    for path in sorted(PILOT.glob("judged-*.json")):
        for qi, g in json.loads(path.read_text(encoding="utf-8")).items():
            grades.setdefault(qi, {}).update(g)
    items = []
    for qi, soru in enumerate(questions):
        g = grades.get(str(qi), {})
        items.append({"soru": soru,
                      "guclu": sorted(rows[int(i)]["id"] for i, v in g.items() if v == 2),
                      "kismen": sorted(rows[int(i)]["id"] for i, v in g.items() if v == 1)})
    FIXTURE.parent.mkdir(parents=True, exist_ok=True)
    FIXTURE.write_text(json.dumps({"kaynak": "21.10.2026 adil test; puanlayıcı: kör model; 2=tam uygun, 1=kısmen",
                                   "sorular": items}, ensure_ascii=False, indent=1), encoding="utf-8")
    print("yazıldı:", FIXTURE, "| güçlü toplam:", sum(len(x["guclu"]) for x in items))


def evaluate() -> None:
    from hukuki_mcp.semantic import QueryEncoder, SemanticIndex

    index = SemanticIndex(ROOT / "data" / "semantic-serve")
    state = index.state()
    if state is None:
        sys.exit(f"dizin yok/uyumsuz: {index.error}")
    present = set()
    for seg in state.segments:
        present.update(str(x) for x in np.asarray(seg.ids))
    encoder = QueryEncoder(ROOT / "data" / "models" / "embeddinggemma", "task: search result | query: ")
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    hit10 = hit50 = known = 0
    for item in data["sorular"]:
        relevant = {i for i in item["guclu"] if i in present}
        if not relevant:
            continue
        top = [h["id"] for h in index.search(encoder.encode(item["soru"]), top=50)]
        known += len(relevant)
        hit10 += len(relevant & set(top[:10]))
        hit50 += len(relevant & set(top))
    print(f"dizinde bulunan güçlü uygun karar: {known} | ilk-10 geri çağrı {hit10 / max(known, 1):.2f} | ilk-50 {hit50 / max(known, 1):.2f}")


if __name__ == "__main__":
    build() if sys.argv[1] == "build" else evaluate()
