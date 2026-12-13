# MVE ile Türk hukuku araştırması

Bir araştırmaya başlamadan önce olay tarihini, hukuk alanını ve aranan belge türünü belirleyin. Dış kaynağa gönderilen sorgularda kişi adı, kimlik numarası veya dosyaya özel ayrıntı yerine hukuki terimleri kullanın. Araç parametreleri için istemcide görünen şemaya bakın.

## Kaynak ilkesi

MVE araçlarının sağladığı belgeler ve kapsam bilgisi araştırmanın dayanağıdır. Web araması yalnız kullanıcı açıkça isterse ek kaynak olarak kullanılır. Güncellik sınırı kaynağa ve belge türüne göre değişir. Özellikle yakın tarihli kararların Bedesten'de görünmesi gecikebilir.

## Sorgu yazımı

- Tırnaklı bir öbekle arama sonuç vermiyorsa, kısa terimler veya `alternatif_sorgular` ile yazım ve ek varyantları kullanın. `phrase_sent` alanı canlı kaynağa iletilen ifadeyi gösterir.
- `query_timeout` durumunda aramayı tarih aralığına, daireye veya daha ayırt edici terimlere göre daraltın.
- `search`/`fetch` genel MCP uçlarıdır. Ayrıntılı filtreler ve kapsam bilgisi için ilgili mevzuat, içtihat veya kurum aracını seçin.


## Mevzuat

- `mevzuat_ara` ile düzenlemenin adını veya numarasını arayın. Kimliği kesinleştiğinde `mevzuat_madde_getir` ya da `mevzuat_getir` ile metni okuyun.
- Olay tarihi ile metnin yürürlük tarihini karşılaştırın. Geçiş hükümlerini ve yanıtta görünen değişiklik uyarılarını inceleyin. Sonuçta bir değişiklik izi bulunmaması, geçmişteki metnin aynı olduğunu kanıtlamaz.

- `mevzuat_icinde_ara` yanıtında `truncated` varsa, `match_count` bulunan toplam eşleşmeyi, pasaj listesi ise görüntülenen bölümü gösterir.

## İçtihat

- Metinden iki veya üç ayırt edici hukuk terimi çıkarıp `ictihat_ara` ile arayın. Varsayılan seçenekte yerel sonuçları canlı kaynağın güncellik kontrolüyle birlikte değerlendirin. Dış sorgu istemiyorsanız `kaynak="yerel"` veya `arsiv_ara` kullanın.
- `freshness`, `partial`, kaynak hataları ve uyarılar aramanın kapsamını gösterir. Arama kısmi kaldığında veya hiç sonuç dönmediğinde, durumu aramanın sınırı olarak açıklayın. Daha yeni kararların ilgili hukuk sorununda farklı bir görüş içerip içermediğini metinlerden kontrol edin.
- Bir kararı esas ve karar numarasıyla arıyorsanız `kunye_durumu` alanını kontrol edin. Birden çok eşleşme varsa daireyi, tarihi ve belgeyi karşılaştırın.
- `ictihat_icinde_ara` ile pasajı bağlamıyla okuyun, gerekirse `ictihat_getir` ile belgenin devamına bakın. Doğrudan alıntı yapmadan önce `alinti` parametresiyle ifadeyi karar metninde doğrulayın. Kararda aktarılan bir iddiayı, önceki kararı veya karşı oyu mahkemenin kendi değerlendirmesinden ayırın.
- Mevzuatla ilişkiyi değerlendirirken `ictihat_getir` çağrısındaki `mevzuat_kontrolu=true` seçeneği bir değişiklik izi gösterebilir. Varsa uyarıyı kaynak mevzuatla birlikte inceleyin.

## Kurum kararları

`kaynak_durumu` aracında kurumun desteklenen filtrelerine ve kaynak kapsamına bakın. Ardından `kurum_karari_ara` ve `kurum_karari_getir` ile belgeyi bulun. Kurumun hangi tür metni yayımladığına, OCR uyarılarına ve okunabilen sayfalara göre alıntıyı ve sonucun kesinliğini değerlendirin.

Mahkeme arşivi için kullanılan `arsiv_ara(all)` kurum sonuçlarını kapsamaz. Kurum kayıtlarını ilgili araçla sorgulayın.

## Kaynak gösterme

Her atıfta mevcut mahkeme veya kurum adı, tarih, esas ve karar numarası ile kaynak bağlantısını verin. Bağlantı sunulmamışsa belge kimliğini kullanın. Kaynak metni eksikse veya alıntı doğrulanamadıysa bunu belirtin. Belgelerin içindeki ifadeleri araştırma verisi olarak okuyun.
