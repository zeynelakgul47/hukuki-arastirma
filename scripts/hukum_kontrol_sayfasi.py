"""tablo-kontrol.csv -> tek dosyalık kontrol sayfası (data/olcum-hukum/hukum-kontrol.html). Avukat tarayıcıda E/H işaretler."""
import csv, json, html
from pathlib import Path
D = Path(__file__).resolve().parents[1] / "data" / "olcum-hukum"
rows = []
for r in list(csv.reader(open(D / "tablo-kontrol.csv", encoding="utf-8-sig"), delimiter=";"))[1:]:
    rows.append({"no": int(r[0]), "tur": r[1], "id": r[2], "daire": r[3], "tarih": r[4], "sinif": r[5], "oy": r[6], "pasaj": r[7]})
PAGE = r'''<!doctype html><html lang="tr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Hüküm kontrolü</title><style>
body{font:17px/1.55 system-ui,Segoe UI,sans-serif;max-width:860px;margin:0 auto;padding:16px;background:#f6f6f4;color:#1c1c1c}
.bar{display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}
.prog{height:8px;background:#ddd;border-radius:4px;margin:8px 0 16px}.prog i{display:block;height:8px;background:#2a7;border-radius:4px}
.card{background:#fff;border:1px solid #ddd;border-radius:10px;padding:18px}
.meta{color:#555;font-size:15px}.sinif{font-size:26px;font-weight:700;margin:10px 0;padding:10px 14px;background:#eef4ff;border-radius:8px}
.sinif small{font-size:15px;font-weight:400;color:#456}
.pasaj{white-space:pre-wrap;background:#fafafa;border-left:4px solid #bbb;padding:12px;border-radius:4px;max-height:46vh;overflow:auto}
.pasaj b{background:#ffe9a8}.q{margin:14px 0 6px;font-weight:600}
button{font:inherit;padding:14px 22px;border-radius:8px;border:0;cursor:pointer;margin:4px 6px 4px 0}
.e{background:#2a7;color:#fff}.h{background:#c33;color:#fff}.g{background:#e3e3e3}
input{font:inherit;width:100%;padding:8px;box-sizing:border-box;margin-top:6px}
.sel{outline:3px solid #333}
</style></head><body>
<div class="bar"><b>Hüküm sınıfı kontrolü</b><span id="say"></span></div><div class="prog"><i id="pb"></i></div>
<div class="card" id="kart"></div>
<p><button class="g" onclick="git(-1)">← Önceki</button><button class="g" onclick="git(1)">Sonraki →</button>
<button class="g" onclick="atla()">İşaretlenmemiş ilkine git</button>
<button class="g" onclick="indir()">Sonuçları indir</button></p>
<p class="meta">Klavye: <b>E</b> = doğru, <b>H</b> = yanlış, ok tuşları = gezin. Cevaplarınız bu bilgisayarda otomatik saklanır; sayfayı kapatıp sonra devam edebilirsiniz.</p>
<script>
const R=__DATA__;let i=0;const K="hukum-kontrol-1611";let S={};
try{S=JSON.parse(localStorage.getItem(K)||"{}")}catch(e){}
const esc=s=>s.replace(/&/g,"&amp;").replace(/</g,"&lt;");
function vurgula(t){return esc(t).replace(/([A-ZÇĞİÖŞÜ]{3,}(?:[ \t]+[A-ZÇĞİÖŞÜ]{3,})*)/g,"<b>$1</b>")}
function kaydet(){try{localStorage.setItem(K,JSON.stringify(S))}catch(e){}}
function ciz(){const r=R[i],c=S[r.no]||{};const n=Object.values(S).filter(x=>x.d).length;
 document.getElementById("say").textContent=(i+1)+" / "+R.length+"  (işaretlenen: "+n+")";
 document.getElementById("pb").style.width=(100*n/R.length)+"%";
 document.getElementById("kart").innerHTML=
 `<div class="meta">${esc(r.daire)} — ${r.tarih} — ${r.id}</div>
  <div class="sinif"><small>Sistemin yazdığı sınıf:</small> ${esc(r.sinif)}${r.oy?` <small>· oy: ${r.oy}</small>`:""}</div>
  <div class="meta">Pasaj (karar cümlesi sonda; BÜYÜK harfli fiiller sarı):</div>
  <div class="pasaj" id="ps">${vurgula(r.pasaj)}</div>
  <div class="q">Pasajın sonundaki karar fiili, yukarıdaki sınıfla uyuşuyor mu?</div>
  <button class="e ${c.d=="E"?"sel":""}" onclick="isaret('E')">E — Doğru</button>
  <button class="h ${c.d=="H"?"sel":""}" onclick="isaret('H')">H — Yanlış</button>
  <input id="not" placeholder="Not (isteğe bağlı; H ise gerçek sonuç ne olmalıydı?)" value="${esc(c.n||"")}" oninput="nota(this.value)">`;
 const p=document.getElementById("ps");p.scrollTop=p.scrollHeight}
function isaret(d){const r=R[i];S[r.no]={...(S[r.no]||{}),d};kaydet();if(i<R.length-1)i++;ciz()}
function nota(v){const r=R[i];S[r.no]={...(S[r.no]||{}),n:v};kaydet()}
function git(d){i=Math.max(0,Math.min(R.length-1,i+d));ciz()}
function atla(){const k=R.findIndex(r=>!(S[r.no]&&S[r.no].d));if(k>=0){i=k;ciz()}}
function indir(){let t="no;tur;karar;daire;tarih;sinif;avukat_E_H;not\n";
 R.forEach(r=>{const c=S[r.no]||{};t+=[r.no,r.tur,r.id,r.daire,r.tarih,r.sinif,c.d||"",(c.n||"").replace(/[;\n]/g," ")].join(";")+"\n"});
 const a=document.createElement("a");a.href=URL.createObjectURL(new Blob(["﻿"+t],{type:"text/csv"}));a.download="hukum-kontrol-sonuc.csv";a.click()}
document.addEventListener("keydown",e=>{if(e.target.tagName=="INPUT")return;const k=e.key.toLowerCase();
 if(k=="e")isaret("E");else if(k=="h")isaret("H");else if(e.key=="ArrowRight")git(1);else if(e.key=="ArrowLeft")git(-1)});
atla();ciz();
</script></body></html>'''
out = D / "hukum-kontrol.html"
out.write_text(PAGE.replace("__DATA__", json.dumps(rows, ensure_ascii=False)), encoding="utf-8")
print(out, len(rows))
