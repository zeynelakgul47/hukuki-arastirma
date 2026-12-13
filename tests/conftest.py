import os

# Tests import the real server; keep them from writing usage rows into data/.
os.environ.setdefault("MVE_USAGE_LOG", "off")

# Senkron testleri gerçek veri dizinindeki canlı-öncelik işaretini beklemesin.
os.environ.setdefault("MVE_LIVE_PRIORITY_S", "0")

# Gündüz kota payı (bedesten_quota.day_spacing_s) testleri gerçek saatle 6 sn bekletmesin.
os.environ.setdefault("MVE_SYNC_DAY_SPACING_S", "0")
