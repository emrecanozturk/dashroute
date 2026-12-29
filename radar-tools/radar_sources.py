"""Resmî açık veri kaynakları (DECISIONS #87): `radar_build.py` OpenStreetMap kümesine bunları ekler.

Her kaynak anahtarsız indirilir ve ortak satıra çevrilir:
    {"key": kaynak içinde kalıcı ad, "a": lat, "o": lon, "s": km/sa ya da None, "red": yalnız kırmızı ışık,
     "to": [yazılı gidiş yönleri, derece], "cc": ülke}
Koşullar: lisans ticari kullanıma ve değiştirmeye izin verir, koordinat vardır, veri canlı tutulur, kamera SABİTTİR
(gezici denetim noktaları alınmaz). Lisans türü açıkça yazmayan resmî kaynaklar (Güney Kore, İspanya DGT, Kolombiya ANSV)
kullanıcı kararıyla eklendi, `license` alanında "terms not stated" yazar (DECISIONS #88).
İndirilemeyen kaynak son iyi kopyasıyla sürer; bir kaynağın bozulması kümeyi durdurmaz.
"""

import csv
import hashlib
import html
import io
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import zipfile

USER_AGENT = "DashRoute-radar-build/1.0"
MPH = 1.609344
# Son iyi kopya bundan eskiyse artık kullanılmaz (sökülmüş kameralar sonsuza dek uyarmasın).
MAX_STALE_DAYS = 120


def download(url, encoding=None, timeout=90):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read(60_000_000)
    return data.decode(encoding) if encoding else data


COMPASS = {"N": 0, "NE": 45, "E": 90, "SE": 135, "S": 180, "SW": 225, "W": 270, "NW": 315}


def bound(text):
    """"… Northbound", "N/B", "sw/b", "EB Arapahoe" → gidiş yönleri."""
    found = []
    for word in re.findall(r"\b(north|south|east|west)\s?-?bound\b", text, re.I):
        found.append(COMPASS[word[0].upper()])
    for word in re.findall(r"\b([NS]?[EW]|[NS])/B\b", text, re.I):
        found.append(COMPASS[word.upper()])
    for word in re.findall(r"\b([NSEW])B\b", text):
        found.append(COMPASS[word])
    return sorted(set(found))


def row(key, lat, lon, cc, speed=None, red=False, to=()):
    return {"key": str(key), "a": float(lat), "o": float(lon), "cc": cc, "s": speed, "red": bool(red), "to": list(to)}


# --- Tayvan: Ulusal Polis, 測速執法設置點 ---
HAN = {"北": 0, "東北": 45, "东北": 45, "東": 90, "東南": 135, "南": 180, "西南": 225, "西": 270, "西北": 315}
HAN_DIR = "(東北|東南|西南|西北|東|西|南|北)"


def taiwan_direction(text):
    text = re.sub(r"\s", "", text or "")
    if re.search(r"南北(雙)?向|北南雙向", text):
        return [0, 180]
    if re.search(r"東西(雙)?向", text):
        return [90, 270]
    if "雙向" in text:
        return []
    if "南下" in text:
        return [180]
    if "北上" in text:
        return [0]
    match = re.search(HAN_DIR + "[向往至]" + HAN_DIR, text)
    if match:
        return [HAN[match.group(2)]]
    match = re.match("往" + HAN_DIR + "(?![\u4e00-\u9fff])", text) or re.match(HAN_DIR + "向", text)
    return [HAN[match.group(1)]] if match else []


def taiwan():
    text = download("https://opdadm.moi.gov.tw/api/v1/no-auth/resource/api/dataset/EA5E6FCD-B82D-43B7-A5CF-E9893253187E/"
                    "resource/53562259-4EAF-4BF9-B757-ED2F41BE993C/download", "utf-8-sig")
    for item in csv.DictReader(io.StringIO(text)):
        try:
            lat, lon = float(item["Latitude"]), float(item["Longitude"])
        except ValueError:
            continue  # ikinci satır Çince başlık
        limit = re.sub(r"\D", "", item["limit"] or "")
        yield row(f"{lat:.5f},{lon:.5f},{item['direct']}", lat, lon, "TW", int(limit) if limit else None, to=taiwan_direction(item["direct"]))


def hong_kong():
    archive = zipfile.ZipFile(io.BytesIO(download("https://www.td.gov.hk/datagovhk_td/locations-of-sec/resources/locations_of_sec.kmz")))
    name = next(name for name in archive.namelist() if name.endswith(".kml"))
    for mark in re.findall(r"<Placemark.*?</Placemark>", archive.read(name).decode("utf-8"), re.S):
        point = re.search(r"<coordinates>\s*([\d.-]+),([\d.-]+)", mark)
        ident = re.search(r"<th>SEC_ID</th>\s*<td>(\d+)", mark)
        title = re.search(r"<th>SITE_DESC_ENG</th>\s*<td>(.*?)</td>", mark, re.S)
        if point and ident:
            yield row(ident.group(1), point.group(2), point.group(1), "HK", to=bound(html.unescape(title.group(1)) if title else ""))


def australian_capital():
    text = download("https://www.data.act.gov.au/resource/426s-vdu4.csv?$limit=5000", "utf-8-sig")
    for item in csv.DictReader(io.StringIO(text)):
        kind = item["camera_type"].upper()
        if kind and "MOBILE" not in kind and not item["decommissioned_camera_date"] and item["latitude"]:
            yield row(f"{item['camera_location_code']},{item['latitude']},{item['longitude']}", item["latitude"], item["longitude"], "AU")


def singapore():
    for index, dataset in enumerate(("d_983804de2bc016f53e44031d85d1ec8a", "d_6e33866de96454529f98b5d99d21a5db")):
        if index:
            time.sleep(5)
        answer = json.loads(download(f"https://api-open.data.gov.sg/v1/public/api/datasets/{dataset}/poll-download"))
        text = download(answer["data"]["url"], "utf-8-sig")
        if text.lstrip().startswith("{"):
            for item in json.loads(text)["features"]:
                lon, lat = item["geometry"]["coordinates"][:2]
                yield row(f"{lat:.5f},{lon:.5f}", lat, lon, "SG")
        else:
            for item in csv.DictReader(io.StringIO(text)):
                yield row(item["location"], item["location_latitude"], item["location_longitude"], "SG")


def quebec():
    data = json.loads(download("https://ws.mapserver.transports.gouv.qc.ca/swtq?service=wfs&version=2.0.0&request=getfeature"
                               "&typename=ms:radars_photos&outfile=RadarPhoto&srsname=EPSG:4326&outputformat=geojson"))
    ways = {"nord": 0, "est": 90, "sud": 180, "ouest": 270}
    for item in data["features"]:
        about = item["properties"]
        kind = about["typeAppareil"].lower()
        if "mobile" in kind or about.get("dateFinService"):
            continue
        lon, lat = item["geometry"]["coordinates"][:2]
        to = [ways[word] for word in re.findall(r"en direction (nord|est|sud|ouest)\b", about["description"], re.I)]
        yield row(f"{lat:.5f},{lon:.5f},{kind}", lat, lon, "CA", red="fixe" not in kind, to=to)


def buenos_aires():
    text = download("https://cdn.buenosaires.gob.ar/datosabiertos/datasets/transporte-y-obras-publicas/camaras-fijas-control-vehicular/"
                    "camaras-fijas-de-control-vehicular.csv", "utf-8-sig")
    for item in csv.DictReader(io.StringIO(text), delimiter=";"):
        if item["tipo_de_fiscalizador"].startswith("Cinem") and item["latitud"]:
            yield row(item["id_equipo"] or item["latitud"], item["latitud"].replace(",", "."), item["longitud"].replace(",", "."), "AR")


def washington():
    data = json.loads(download("https://maps2.dcgis.dc.gov/dcgis/rest/services/DCGIS_DATA/Public_Safety_WebMercator/MapServer/43/query"
                               "?where=1%3D1&outFields=*&outSR=4326&f=json"))
    for item in data["features"]:
        about = item["attributes"]
        if about["ENFORCEMENT_TYPE"] not in ("Speed", "Red Light") or about["CAMERA_STATUS"] != "Live" or about["DEVICE_MOBILITY"] == "Portable":
            continue
        speed = about["SPEED_LIMIT"]
        yield row(about["ENFORCEMENT_SPACE_CODE"] or about["GLOBALID"], about["CAMERA_LATITUDE"], about["CAMERA_LONGITUDE"], "US",
                  round(speed * MPH, 1) if speed else None, red=about["ENFORCEMENT_TYPE"] == "Red Light", to=bound(about["LOCATION_DESCRIPTION"] or ""))


def edmonton():
    for item in json.loads(download("https://data.edmonton.ca/resource/7fnd-72gr.json?$limit=5000")):
        speed = re.match(r"\d+", item.get("posted_speed") or "")
        yield row(item["site_id"], item["latitude"], item["longitude"], "CA", int(speed.group()) if speed else None,
                  red=True, to=bound(item.get("travel_direction") or ""))


def calgary():
    for item in json.loads(download("https://data.calgary.ca/resource/dv2f-necx.json?$limit=5000")):
        lon, lat = item["point"]["coordinates"]
        yield row(item["description"], lat, lon, "CA", to=bound(item["description"]))


def toronto():
    text = download("https://ckan0.cf.opendata.inter.prod-toronto.ca/dataset/9fcff3e1-3737-43cf-b410-05acd615e27b/resource/"
                    "5b44dd7e-fa54-4e6b-a637-6bfbff90eeb4/download/red-light-cameras-data-4326.csv", "utf-8-sig")
    for item in csv.DictReader(io.StringIO(text)):
        for lon, lat in json.loads(item["geometry"])["coordinates"][:1]:
            yield row(item["ID"], lat, lon, "CA", red=True)


def boulder():
    data = json.loads(download("https://services.arcgis.com/ePKBjXrBZ2vEEgWd/arcgis/rest/services/Red_Light_Cameras_PUBLIC_VIEW/"
                               "FeatureServer/0/query?where=1%3D1&outFields=*&outSR=4326&f=json"))
    for item in data["features"]:
        yield row(item["attributes"]["Location"], item["geometry"]["y"], item["geometry"]["x"], "US", red=True, to=bound(item["attributes"]["Location"]))


# --- Avrupa ---

def poland():
    """GITD CANARD; yarı yılda bir yeni dosya. Koridorlar OSM'den gelir (orada daha çok ve yön sırası belli)."""
    listing = json.loads(download("https://api.dane.gov.pl/1.4/datasets/4364/resources?per_page=50&sort=-created"))
    link = next(item["attributes"]["csv_file_url"] or item["attributes"]["file_url"] for item in listing["data"]
                if "lokalizacji" in item["attributes"]["title"] and item["attributes"]["format"] == "csv")
    data = download(link)
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1250")
    lines = csv.reader(io.StringIO(text), delimiter=";")
    header = next(lines)
    lat = next(i for i, name in enumerate(header) if name.startswith("Szeroko") and "pocz" in name)
    for cells in lines:
        kind = cells[0].lower()
        if kind.startswith("odcinkow") or "kolej" in kind or len(cells) <= lat + 1:
            continue
        try:
            a, o = float(cells[lat].replace(",", ".")), float(cells[lat + 1].replace(",", "."))
        except ValueError:
            continue
        if 48.9 <= a <= 54.9 and 14 <= o <= 24.2:  # kaynakta bozuk koordinat var
            yield row(f"{cells[10]},{a:.5f},{o:.5f}", a, o, "PL", red=kind.startswith("czerwone"))


def norway():
    url = "https://nvdbapiles.atlas.vegvesen.no/vegobjekter/api/v4/vegobjekter/162?inkluder=geometri&srid=4326&antall=1000"
    for _ in range(10):
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "X-Client": "radar-build", "Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=90) as response:
            page = json.load(response)
        for item in page["objekter"]:
            # srid=4326: önce enlem.
            point = re.match(r"POINT(?: Z)? ?\(([\d.]+) ([\d.]+)", item.get("geometri", {}).get("wkt", ""))
            if point:
                yield row(item["id"], point.group(1), point.group(2), "NO")
        if page["metadata"]["returnert"] < 1000:
            return
        # Yanıttaki sonraki sayfa adresinde servis yolu eksik; yalnız `start` alınır.
        url = re.sub(r"&start=[^&]*", "", url) + "&start=" + page["metadata"]["neste"]["start"]


def ukraine():
    package = json.loads(download("https://data.gov.ua/api/3/action/package_show?id=b7b6349c-d109-45e7-af37-b73310f73cf5"))["result"]
    files = [item for item in package["resources"] if (item.get("format") or "").upper() == "CSV"]
    newest = max(files, key=lambda item: item.get("last_modified") or item.get("created") or "")
    for item in csv.DictReader(io.StringIO(download(newest["url"], "utf-8-sig"))):
        # Bazı satırlarda enlem ile boylam aynı hücrede: "47.00, 31.99".
        spot = re.findall(r"\d+\.\d+", f"{item['lat']} {item['lon']}")
        if item["isSpeedRecognition"] == "TRUE" and len(spot) >= 2 and 44 <= float(spot[0]) <= 52.5 and 22 <= float(spot[1]) <= 40.3:
            yield row(f"{spot[0]},{spot[1]}", spot[0], spot[1], "UA")


def madrid():
    text = download("https://datos.madrid.es/dataset/300049-0-radares-fijos-moviles/resource/300049-1-radares-fijos-moviles-csv/"
                    "download/300049-1-radares-fijos-moviles-csv.csv", "utf-8-sig")
    for item in csv.DictReader(io.StringIO(text), delimiter=";"):
        speed = re.match(r"\d+", item.get("Velocidad límite") or "")
        if (item.get("Tipo") or "").strip().lower() == "fijo" and speed:
            yield row(f"{item['Latitud']},{item['Longitud']}", item["Latitud"], item["Longitud"], "ES", int(speed.group()))


def lisbon():
    data = json.loads(download("https://services.arcgis.com/1dSrzEWVQn5kHHyK/arcgis/rest/services/MOB_RadaresPaineis/FeatureServer/0/"
                               "query?outFields=*&where=1%3D1&f=geojson"))
    for item in data["features"]:
        lon, lat = item["geometry"]["coordinates"][:2]
        yield row(item["properties"]["GlobalID"], lat, lon, "PT")


def france():
    """İçişleri Bakanlığı, sabit radar listesi; yılda bir iki kez yeni dosya."""
    about = json.loads(download("https://www.data.gouv.fr/api/1/datasets/liste-des-radars-fixes-en-france/"))
    files = [item for item in about["resources"] if item["format"] == "csv" and "liste-des-radars-fixes" in item["url"].rsplit("/", 1)[1]]
    data = download(max(files, key=lambda item: item["last_modified"])["url"])
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252")
    for item in csv.DictReader(io.StringIO(text), delimiter=";"):
        item = {(key or "").strip(): (value or "").strip() if isinstance(value, str) else "" for key, value in item.items()}
        kind = item["Type de radar"]
        if kind == "ETPN" or not item["Latitude"] or not item["Longitude"]:  # hemzemin geçit
            continue
        speed = re.match(r"\d+", item["VMA"])
        yield row(item["Numéro de radar"], item["Latitude"].replace(",", "."), item["Longitude"].replace(",", "."), "FR",
                  int(speed.group()) if speed else None, red=kind == "ETFR")


def spain():
    text = download("https://nap.dgt.es/datex2/dgt/PredefinedLocationsPublication/radares/content.xml", "utf-8")
    for part in text.split("<_0:predefinedLocation id=")[1:]:
        ident = re.match(r'"GUID_CABINACINEMOMETRO_(\d+)"', part)
        lat, lon = re.search(r"<_0:latitude>([\d.-]+)", part), re.search(r"<_0:longitude>([\d.-]+)", part)
        if ident and lat and lon:
            yield row(ident.group(1), lat.group(1), lon.group(1), "ES")


def utm(x, y, zone):
    """UTM (GRS80, kuzey yarıküre) → enlem, boylam."""
    a, f, k0 = 6378137.0, 1 / 298.257222101, 0.9996
    e2 = f * (2 - f)
    e1 = (1 - math.sqrt(1 - e2)) / (1 + math.sqrt(1 - e2))
    mu = y / k0 / (a * (1 - e2 / 4 - 3 * e2 ** 2 / 64 - 5 * e2 ** 3 / 256))
    p = mu + (1.5 * e1 - 27 * e1 ** 3 / 32) * math.sin(2 * mu) + (21 * e1 ** 2 / 16) * math.sin(4 * mu) + (151 * e1 ** 3 / 96) * math.sin(6 * mu)
    ep = e2 / (1 - e2)
    c, t = ep * math.cos(p) ** 2, math.tan(p) ** 2
    n = a / math.sqrt(1 - e2 * math.sin(p) ** 2)
    r = a * (1 - e2) / (1 - e2 * math.sin(p) ** 2) ** 1.5
    d = (x - 500000) / (n * k0)
    lat = p - n * math.tan(p) / r * (d ** 2 / 2 - (5 + 3 * t + 10 * c - 4 * c ** 2 - 9 * ep) * d ** 4 / 24)
    lon = (d - (1 + 2 * t + c) * d ** 3 / 6) / math.cos(p)
    return math.degrees(lat), math.degrees(lon) + zone * 6 - 183


def catalonia():
    text = download("https://transit.gencat.cat/web/.content/documents/seguretat_viaria/radars.txt", "latin-1")
    for line in text.splitlines():
        match = re.match(r"(\S+)\s+([\d,]+)\s+(\d+)\s+([\d,]+)\s+([\d,]+)\s*$", line)
        if match:
            lat, lon = utm(float(match.group(4).replace(",", ".")), float(match.group(5).replace(",", ".")), 31)
            if 40.4 <= lat <= 43 and 0 <= lon <= 3.5:
                yield row(f"{match.group(1)},{match.group(2)},{lat:.4f}", lat, lon, "ES", int(match.group(3)))


def estonia():
    data = json.loads(download("https://tarktee.transpordiamet.ee/tarktee/rest/services/speed_cameras/MapServer/0/query"
                               "?where=1%3D1&outFields=*&outSR=4326&f=geojson"))
    for item in data["features"]:
        lon, lat = item["geometry"]["coordinates"][:2]
        about = item["properties"]
        yield row(f"{about['site_name']},{about['km']:.1f}", lat, lon, "EE", about["speed_limit"] or None)


def korea():
    """Polis standart verisi. Tür 1 hız, 2 sinyal; ötekiler (şerit, park…) alınmaz. Kodlar açıklamadaki sıradan çıkarıldı.
    Sınırı yazan sinyal kamerası hızı da ölçer. Sınır 0 = bilinmiyor."""
    columns = ("LATITUDE", "LONGITUDE", "REGLT_SE", "LMTT_VE", "MNLSS_REGLT_CAMERA_MANAGE_NO")
    for page in range(1, 12):
        query = [("publicDataPk", "15028200"), ("totalCount", "44933"), ("svcTableNm", "tn_pubr_public_unmanned_traffic_camera_svc"),
                 ("perPage", "10000"), ("page", str(page))] + [("colNmList", name) for name in columns]
        rows = json.loads(download("https://www.data.go.kr/download/standard.json?" + urllib.parse.urlencode(query), timeout=180))
        for item in rows:
            kinds = {int(value) for value in re.findall(r"\d+", item.get("REGLT_SE") or "")}
            if not kinds & {1, 2}:
                continue
            try:
                lat, lon = float(item["LATITUDE"]), float(item["LONGITUDE"])
            except (TypeError, ValueError, KeyError):
                continue
            if 33 <= lat <= 38.7 and 124.5 <= lon <= 132:
                speed = re.match(r"\d+", item.get("LMTT_VE") or "")
                speed = int(speed.group()) if speed and 20 <= int(speed.group()) <= 120 else None
                yield row(f"{item.get('MNLSS_REGLT_CAMERA_MANAGE_NO')},{lat:.5f},{lon:.5f}", lat, lon, "KR", speed, red=1 not in kinds and speed is None)
        if len(rows) < 10000:
            return
        time.sleep(3)


def colombia():
    for offset in range(0, 10000, 2000):
        page = json.loads(download("https://services3.arcgis.com/PpJ89hvCx3B7cBIO/arcgis/rest/services/FotodeteccionANSV/FeatureServer/34/"
                                   f"query?where=1%3D1&outFields=*&outSR=4326&f=json&resultOffset={offset}&resultRecordCount=2000"))
        for item in page["features"]:
            about, spot = item["attributes"], item.get("geometry")
            if not spot or "NO" in (about["Estado_operación"] or "").upper().split():
                continue
            speed = re.search(r"\d+", str(about["Velocidad"] or ""))
            codes = about["Infracciones"] or ""
            # C29: hız; D04: kırmızı ışık. Yalnız belge denetimi yapan cihaz alınmaz.
            if "C29" in codes or "D04" in codes or "D4" in codes:
                yield row(about["Código_unico"] or about["OBJECTID"], spot["y"], spot["x"], "CO",
                          int(speed.group()) if speed and 20 <= int(speed.group()) <= 120 else None, red="C29" not in codes)
        if len(page["features"]) < 2000:
            return


def chicago():
    for dataset, red in (("4i42-qv3h", False), ("thvf-6diy", True)):
        for item in json.loads(download(f"https://data.cityofchicago.org/resource/{dataset}.json?$limit=5000")):
            to = sorted({value for key in ("first_approach", "second_approach", "third_approach") for value in bound(item.get(key) or "")})
            yield row(item.get("location_id") or item["intersection"], item["latitude"], item["longitude"], "US", red=red, to=to)


def new_south_wales():
    base = "https://opendata.transport.nsw.gov.au/data/dataset/fb34bd89-443a-448c-a4a5-7c8caab70c44/resource/"
    for path in ("bcf2f6f4-ecfb-40e1-a807-0d5eb5f51507/download/fixed-speed-cameras_1.csv",
                 "debd70a9-f9f4-471c-81ae-c84098576ea6/download/red-light-speed-cameras_1.csv"):
        for item in csv.DictReader(io.StringIO(download(base + path, "utf-8-sig"))):
            for index in (1, 2, 3):
                lat, lon = item.get(f"Lat({index})"), item.get(f"Long({index})")
                if lat and lon:
                    yield row(f"{lat},{lon}", lat, lon, "AU")


# id, görünen ad (lisansın istediği atıf), lisans, sayfa, ülkeler, en az beklenen satır, indirici
SOURCES = [
    ("pl-gitd", "Główny Inspektorat Transportu Drogowego (CANARD)", "CC0 1.0", "https://dane.gov.pl/pl/dataset/4364", ["PL"], 350, poland),
    ("no-nvdb", "Inneholder data under Norsk lisens for offentlige data (NLOD) tilgjengeliggjort av Statens vegvesen", "NLOD 2.0", "https://data.norge.no/nlod/no/2.0", ["NO"], 300, norway),
    ("ua-npu", "Національна поліція України · data.gov.ua", "CC BY", "https://data.gov.ua/dataset/b7b6349c-d109-45e7-af37-b73310f73cf5", ["UA"], 250, ukraine),
    ("es-madrid", "Ayuntamiento de Madrid · Radares fijos y móviles", "CC BY 4.0", "https://datos.madrid.es/dataset/300049-0-radares-fijos-moviles", ["ES"], 15, madrid),
    ("pt-lisboa", "Câmara Municipal de Lisboa · Localização de radares", "CC0 1.0", "https://dados.gov.pt/datasets/localizacao-de-radares", ["PT"], 12, lisbon),
    ("tw-npa", "內政部警政署 測速執法設置點", "政府資料開放授權條款-第1版 (OGDL 1.0)", "https://data.gov.tw/dataset/7320", ["TW"], 1000, taiwan),
    ("hk-td", "Transport Department, HKSAR · Locations of Speed Enforcement Cameras (DATA.GOV.HK)", "DATA.GOV.HK Terms", "https://data.gov.hk/en/terms-and-conditions", ["HK"], 80, hong_kong),
    ("au-act", "ACT Government · Traffic camera locations", "CC BY 4.0", "https://www.data.act.gov.au/d/426s-vdu4", ["AU"], 10, australian_capital),
    ("sg-spf", "Contains information from Speed Camera locations, Singapore Police Force and Land Transport Authority", "Singapore Open Data Licence v1.0", "https://data.gov.sg/open-data-licence", ["SG"], 50, singapore),
    ("ca-qc", "Ministère des Transports et de la Mobilité durable du Québec · Radar photo", "CC BY 4.0", "https://www.donneesquebec.ca/recherche/dataset/radar-photo", ["CA"], 15, quebec),
    ("ca-edmonton", "Contains information licensed under the Open Government Licence – City of Edmonton", "OGL – Edmonton", "https://data.edmonton.ca/stories/s/Open-Government-Licence-Edmonton/msh8-if28/", ["CA"], 30, edmonton),
    ("ca-calgary", "Contains information licensed under the Open Government Licence – City of Calgary", "OGL – Calgary", "https://data.calgary.ca/d/Open-Data-Terms/u45n-7awa", ["CA"], 30, calgary),
    ("ca-toronto", "Contains information licensed under the Open Government Licence – Toronto", "OGL – Toronto", "https://open.toronto.ca/open-data-licence/", ["CA"], 150, toronto),
    ("us-dc", "District Department of Transportation · Automated Safety Cameras", "CC BY 4.0", "https://opendata.dc.gov", ["US"], 120, washington),
    ("fr-interieur", "Ministère de l'Intérieur · Liste des radars fixes en France", "Licence Ouverte 2.0", "https://www.data.gouv.fr/datasets/liste-des-radars-fixes-en-france/", ["FR"], 1500, france),
    ("es-dgt", "Dirección General de Tráfico · Radares fijos", "terms not stated", "https://nap.dgt.es/en/dataset/radares-fijos-dgt", ["ES"], 400, spain),
    ("es-catalunya", "Generalitat de Catalunya. Servei Català de Trànsit", "Llicència oberta d'ús d'informació - Catalunya", "https://analisi.transparenciacatalunya.cat/d/re3y-fftf", ["ES"], 120, catalonia),
    ("ee-tarktee", "Transpordiamet · TarkTee", "CC BY-SA 3.0", "https://andmed.eesti.ee", ["EE"], 40, estonia),
    ("kr-police", "경찰청 · 전국무인교통단속카메라표준데이터 (공공데이터포털)", "terms not stated", "https://www.data.go.kr/data/15028200/standard.do", ["KR"], 10000, korea),
    ("co-ansv", "Agencia Nacional de Seguridad Vial · Fotodetección", "terms not stated", "https://www.arcgis.com/home/item.html?id=22b6c9ec23ff4ce9b1608050264d040a", ["CO"], 400, colombia),
    ("us-chicago", "City of Chicago · data modified for use from its original source, www.cityofchicago.org", "City of Chicago Data Terms of Use", "https://www.chicago.gov/city/en/narr/foia/data_disclaimer.html", ["US"], 300, chicago),
    ("au-nsw", "Transport for NSW · NSW Speed Cameras", "CC BY", "https://opendata.transport.nsw.gov.au/dataset/nsw-speed-cameras", ["AU"], 200, new_south_wales),
    ("us-boulder", "City of Boulder · Red Light Cameras", "CC0 1.0", "https://bouldercolorado.gov/services/open-data", ["US"], 5, boulder),
    ("ar-caba", "GCBA, Secretaría de Transporte · Cámaras fijas de control vehicular", "CC BY 2.5 AR", "https://data.buenosaires.gob.ar/dataset/camaras-fijas-control-vehicular", ["AR"], 70, buenos_aires),
]


def stable_id(source, key):
    """OSM kimlikleriyle (< 2^40) çakışmayan, üretimler arasında değişmeyen kimlik; JSON'da tam sayı kalır (< 2^53)."""
    digest = hashlib.sha256(f"{source}:{key}".encode()).digest()
    return (1 << 52) + (int.from_bytes(digest[:8], "big") & ((1 << 52) - 1))


def valid(item):
    return -90 <= item["a"] <= 90 and -180 <= item["o"] <= 180 and (abs(item["a"]) > 0.01 or abs(item["o"]) > 0.01) and (
        item["s"] is None or 5 <= item["s"] <= 200)


def load(source, cache, days):
    """(satırlar, durum). Yeni kopya yoksa ya da beklenenden çok küçükse son iyi kopya; o da eskiyse boş."""
    ident, _, _, _, _, minimum, loader = source
    os.makedirs(cache, exist_ok=True)
    path = os.path.join(cache, f"{ident}.json")
    age = (time.time() - os.path.getmtime(path)) / 86400 if os.path.exists(path) else None
    if age is not None and age < days:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle), "önbellek"
    try:
        rows = [item for item in loader() if valid(item)]
        if len(rows) < minimum:
            raise ValueError(f"yalnız {len(rows)} satır (en az {minimum} beklenir)")
        with open(path + ".tmp", "w", encoding="utf-8") as handle:
            json.dump(rows, handle, ensure_ascii=False, separators=(",", ":"))
        os.replace(path + ".tmp", path)
        return rows, "yeni"
    except Exception as error:  # noqa: BLE001 — dış kaynak: hangi hata olursa olsun küme üretimi sürer
        print(f"  {ident}: alınamadı ({type(error).__name__}: {error})", file=sys.stderr)
        if age is not None and age < MAX_STALE_DAYS:
            with open(path, encoding="utf-8") as handle:
                return json.load(handle), f"eski kopya ({age:.0f} gün)"
        return [], "yok"
