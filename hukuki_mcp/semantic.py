"""Anlamsal (vektör) arama dizini: salt-okunur, mmap, nesil değişimli; ağ isteği göndermez.

Dizin (`<veri>/semantic/`):
  manifest.json  model, revizyon, önek, boyut, ölçek, segmentler, kapsam sınırı — EN SON yazılır (tmp+rename)
  scale.npy      768 float32 (int8 → gerçek değer: değer * scale)
  courts.json / sources.json   daire ve kaynak sözlükleri (dizin → ad)
  segments/<ad>/ head.npy (N,256 int8: vektörün ilk 256 boyutu) tail.npy (N,512 int8: kalanı) date.npy (yyyymmdd int32, 0=geçersiz)
                 source.npy (u8) court.npy (u16) text_len.npy (int32) id.npy (docs.id; U dizisi)

Arama: süzgeç maskesi (kaynak/tarih/daire) → kaba tarama: yalnız `head` (embeddinggemma Matryoshka: ilk 256 boyut anlamlı) ile
tüm satırlar → en iyi %5 (en az 2000, en çok 400 bin) aday → aday için `tail` ile tam 768-boyut puanı.
Gerçek soru vektörleriyle ölçüm (scripts/semantic_recall.py, N=120k): %5 adayla kesin ilk-10 %100, ilk-50 %99,3 yakalanır
(%1'de %98,7/%95,9; işaret-bit Hamming %1'de ~%90/%86 idi). N büyüdükçe yeniden ölçülür. Süzgeçli satır sayısı ≤ DIRECT_LIMIT ise kaba tarama atlanır, hepsi tam puanlanır.
Anahtar `docs.id`'dir (rowid değil); satır doğrulaması (kaynak/tarih/daire/text_len) çağıran katmanda yapılır.
"""

from __future__ import annotations

import base64
import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .query import court_matches

DIM = 768
HEAD = 256
DIRECT_LIMIT = 400_000
CAND_FRACTION = 0.05
CAND_MIN = 2000
CAND_MAX = 400_000
CHUNK = 131_072
BLOCK = 20_000


class SemanticError(RuntimeError):
    """Dizin yüklenemedi / uyumsuz (sessiz yanlış sonuç yerine açıkça kapanır)."""


def verify_encoder(encoder, manifest: dict, minimum: float = 0.99) -> str | None:
    """Sunucu sorgu kodlayıcısı (ONNX fp32) manifestteki dizüstü (bf16) örnek sorgu vektörleriyle uyumlu mu?
    Uyumsuzsa hata kodu döner (sessizce yanlış sıralama yerine anlamsal kapanır); `probe` yoksa denetlenemez → None."""
    for probe in manifest.get("probe") or []:
        reference = np.frombuffer(base64.b64decode(probe["vec"]), dtype=np.float32)
        if reference.shape != (DIM,) or float(encoder.encode(probe["text"]) @ (reference / np.linalg.norm(reference))) < minimum:
            return "semantic_model_mismatch"
    return None


@dataclass
class Segment:
    name: str
    rows: int
    head: np.ndarray
    tail: np.ndarray
    date: np.ndarray
    source: np.ndarray
    court: np.ndarray
    text_len: np.ndarray
    ids: np.ndarray


@dataclass
class State:
    manifest: dict
    segments: list[Segment]
    scale: np.ndarray
    courts: list[str]
    sources: list[str]


def date_bounds(start: str, end: str) -> tuple[int, int]:
    low = int(start.replace("-", "")) if start else 1  # alt sınır ≥1: geçersiz tarih (0) hep dışarıda kalır
    high = int(end.replace("-", "")) if end else 99_999_999
    return low, high


def _top(scores: np.ndarray, k: int) -> np.ndarray:
    """En büyük k skorun konumları (sırasız)."""
    if k >= len(scores):
        return np.arange(len(scores))
    return np.argpartition(scores, len(scores) - k)[len(scores) - k:]


class SemanticIndex:
    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
        self._lock = threading.Lock()
        self._state: State | None = None
        self._signature: tuple | None = None
        self.error: str | None = None

    # ---------- yükleme ----------
    @property
    def manifest_path(self) -> Path:
        return self.directory / "manifest.json"

    def _load(self) -> State:
        manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        if manifest.get("dim") != DIM or manifest.get("quant") != "int8-per-dim-scale" or manifest.get("layout") != "head256-tail512":
            raise SemanticError("semantic_manifest_mismatch")
        scale = np.load(self.directory / "scale.npy")
        if scale.shape != (DIM,):
            raise SemanticError("semantic_scale_mismatch")
        courts = json.loads((self.directory / "courts.json").read_text(encoding="utf-8"))
        sources = json.loads((self.directory / "sources.json").read_text(encoding="utf-8"))
        segments = []
        for item in manifest["segments"]:
            base = self.directory / "segments" / item["name"]
            arrays = {key: np.load(base / f"{key}.npy", mmap_mode="r")
                      for key in ("head", "tail", "date", "source", "court", "text_len", "id")}
            rows = len(arrays["id"])
            if (rows != item["rows"] or arrays["head"].shape != (rows, HEAD)
                    or arrays["tail"].shape != (rows, DIM - HEAD)
                    or any(len(arrays[key]) != rows for key in ("date", "source", "court", "text_len"))):
                raise SemanticError(f"semantic_segment_mismatch:{item['name']}")
            segments.append(Segment(item["name"], rows, arrays["head"], arrays["tail"], arrays["date"],
                                    arrays["source"], arrays["court"], arrays["text_len"], arrays["id"]))
        return State(manifest, segments, scale, courts, sources)

    def state(self) -> State | None:
        """Güncel durum; manifest değiştiyse yeni nesil kurulur, sürmekte olan sorgular eskisini kullanır."""
        try:
            stat = self.manifest_path.stat()
        except OSError:
            self._state, self._signature, self.error = None, None, None
            return None
        signature = (stat.st_mtime_ns, stat.st_size)
        if signature == self._signature:
            return self._state
        with self._lock:
            if signature == self._signature:
                return self._state
            try:
                self._state, self.error = self._load(), None
            except (SemanticError, OSError, ValueError, KeyError) as exc:
                self._state, self.error = None, f"{type(exc).__name__}:{exc}"
            self._signature = signature
            return self._state

    def status(self) -> dict:
        state = self.state()
        if state is None:
            return {"ready": False, "indexed": 0, **({"error": self.error} if self.error else {})}
        m = state.manifest
        return {
            "ready": True,
            "indexed": sum(s.rows for s in state.segments),
            "model": m["model"],
            "revision": m.get("revision"),
            "generation": m.get("generation"),
            "coverage_from": m.get("frontier_date"),  # karar_tarihi ≥ bu gün ana kapsam (yyyymmdd)
            "newest": m.get("newest_date"),
            "snapshot_at": m.get("snapshot_at"),  # dizüstü vektör anlık görüntüsünün zamanı (sonradan arşive girenler kapsam dışı)
            "complete": bool(m.get("complete")),
            "extra_documents": m.get("extra_documents", 0),  # kapsam sınırından bağımsız eklenen (yeni gelen) kararlar
            "truncation": m.get("truncation"),
        }

    # ---------- arama ----------
    @staticmethod
    def _mask(state: State, seg: Segment, sources, court_ids, low, high):
        mask = None
        if sources is not None:
            allowed = [i for i, name in enumerate(state.sources) if name in sources]
            mask = np.isin(seg.source, allowed)
        if low is not None:
            part = (seg.date >= low) & (seg.date <= high)
            mask = part if mask is None else mask & part
        if court_ids is not None:
            part = np.isin(seg.court, court_ids)
            mask = part if mask is None else mask & part
        return mask

    def search(self, query_vector: np.ndarray, *, sources=None, court: str = "", start: str = "", end: str = "",
               top: int = 50, timeout: float | None = None) -> list[dict]:
        """query_vector: normalize float32 (768). Dönüş: [{id, score, text_len, date, source}] puana göre azalan.
        timeout (sn) aşılırsa SemanticError('semantic_timeout') (tarama yarıda kesilir, kısmi sonuç sunulmaz)."""
        deadline = time.monotonic() + timeout if timeout else None

        def check() -> None:
            if deadline is not None and time.monotonic() > deadline:
                raise SemanticError("semantic_timeout")

        state = self.state()
        if state is None:
            raise SemanticError("semantic_not_ready")
        qs = (np.asarray(query_vector, dtype=np.float32) * state.scale).astype(np.float32)  # int8 · (scale*q) = gerçek benzerlik
        q_head, q_tail = qs[:HEAD], qs[HEAD:]
        court_ids = None
        if court:
            court_ids = [i for i, name in enumerate(state.courts) if court_matches(name, court)]
        low, high = date_bounds(start, end) if (start or end) else (None, None)
        src = set(sources) if sources else None
        masks = [self._mask(state, seg, src, court_ids, low, high) for seg in state.segments]
        total = sum(seg.rows if m is None else int(m.sum()) for seg, m in zip(state.segments, masks))
        if total == 0:
            return []
        scored: list[tuple[float, int, int]] = []  # (puan, segment, satır)
        if total <= DIRECT_LIMIT:  # dar süzgeç: kaba tarama gereksiz, hepsi tam puanlanır
            for si, (seg, m) in enumerate(zip(state.segments, masks)):
                for lo in range(0, seg.rows, BLOCK):
                    check()
                    hi = min(lo + BLOCK, seg.rows)
                    rows = np.arange(lo, hi) if m is None else np.nonzero(m[lo:hi])[0] + lo
                    if len(rows) == 0:
                        continue
                    sc = (np.asarray(seg.head[rows], dtype=np.float32) @ q_head
                          + np.asarray(seg.tail[rows], dtype=np.float32) @ q_tail)
                    pick = _top(sc, top)
                    scored.extend((float(sc[p]), si, int(rows[p])) for p in pick)
        else:
            k = min(max(int(total * CAND_FRACTION), CAND_MIN), CAND_MAX)
            pool_score, pool_ref = [], []
            for si, (seg, m) in enumerate(zip(state.segments, masks)):
                for lo in range(0, seg.rows, CHUNK):
                    check()
                    hi = min(lo + CHUNK, seg.rows)
                    sc = np.asarray(seg.head[lo:hi], dtype=np.float32) @ q_head
                    if m is not None:
                        sc = np.where(m[lo:hi], sc, np.float32(-np.inf))
                    pick = _top(sc, k)
                    pick = pick[np.isfinite(sc[pick])]
                    pool_score.append(sc[pick])
                    pool_ref.append(np.stack([np.full(len(pick), si), pick + lo], axis=1).astype(np.int32))
            head_score, ref = np.concatenate(pool_score), np.concatenate(pool_ref)
            best = _top(head_score, k)
            head_score, ref = head_score[best], ref[best]
            order = np.lexsort((ref[:, 1], ref[:, 0]))  # segment, satır sırası: mmap'te ardışık okuma
            head_score, ref = head_score[order], ref[order]
            for si in np.unique(ref[:, 0]):
                seg = state.segments[int(si)]
                sel = np.nonzero(ref[:, 0] == si)[0]
                for lo in range(0, len(sel), BLOCK):
                    check()
                    part = sel[lo:lo + BLOCK]
                    rows = ref[part, 1]
                    sc = head_score[part] + np.asarray(seg.tail[rows], dtype=np.float32) @ q_tail
                    scored.extend((float(s), int(si), int(r)) for s, r in zip(sc, rows))
        scored.sort(key=lambda t: -t[0])
        hits = []
        for score, si, row in scored[:top]:
            seg = state.segments[si]
            hits.append({"id": str(seg.ids[row]), "score": score, "text_len": int(seg.text_len[row]),
                         "date": int(seg.date[row]),
                         "source": state.sources[int(seg.source[row])] if int(seg.source[row]) < len(state.sources) else "?"})
        return hits


class QueryEncoder:
    """Sorgu cümlesini vektöre çevirir (ONNX fp32, CPU, tembel yükleme). Model dizini `embed_archive.py upload --model` ile gelir."""

    def __init__(self, model_dir: Path, prefix: str, threads: int = 2) -> None:
        self.model_dir, self.prefix, self.threads = Path(model_dir), prefix, threads
        self._session = self._tokenizer = None
        self._lock = threading.Lock()

    def _ensure(self) -> None:
        if self._session is not None:
            return
        with self._lock:
            if self._session is not None:
                return
            import onnxruntime as ort
            from tokenizers import Tokenizer

            model = self.model_dir / "model.onnx"
            if not model.exists() or not (self.model_dir / "tokenizer.json").exists():
                raise SemanticError("semantic_model_missing")
            options = ort.SessionOptions()
            options.intra_op_num_threads = self.threads
            tokenizer = Tokenizer.from_file(str(self.model_dir / "tokenizer.json"))
            tokenizer.enable_truncation(max_length=512)
            self._tokenizer = tokenizer
            self._session = ort.InferenceSession(str(model), options, providers=["CPUExecutionProvider"])

    def encode(self, text: str) -> np.ndarray:
        self._ensure()
        enc = self._tokenizer.encode(self.prefix + text)
        wanted = {i.name for i in self._session.get_inputs()}
        feed = {k: v for k, v in {"input_ids": np.array([enc.ids], dtype=np.int64),
                                  "attention_mask": np.array([enc.attention_mask], dtype=np.int64)}.items() if k in wanted}
        names = [o.name for o in self._session.get_outputs()]
        outputs = dict(zip(names, self._session.run(None, feed)))
        vector = np.asarray(outputs["sentence_embedding"][0], dtype=np.float32)
        return vector / np.linalg.norm(vector)
