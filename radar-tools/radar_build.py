#!/usr/bin/env python3
"""Hız kamerası veri kümesini üretir (DECISIONS #77).

OpenStreetMap'teki sabit hız kameralarını (`highway=speed_camera` düğümleri) ülke ülke Overpass API'den alır ve
uygulamanın indirdiği durağan biçime çevirir:

    build/radar/v1/index.json          {"v":1,"generated":"…","tiles":{"41_29":12,…}}
    build/radar/v1/<enlem>_<boylam>.json   {"v":1,"id":"41_29","cameras":[…],"sections":[…]}
        kamera  {"i":id,"a":lat,"o":lon,"s":km/sa,"k":"r" (kırmızı ışık),"h":[denetlenen gidiş yönleri, derece]}
        koridor {"i":id,"s":km/sa,"p":[[lat,lon],…]}  (gidiş sırasıyla çizgi; başladığı karoya yazılır); yolu çizilmemiş
                koridorda "g":1 ve "p" yalnız başlangıç ile bitiştir
    build/radar/v1/LICENSE.txt         ODbL bildirimi

Sınır kamerada yazmıyorsa en yakın yoldan, denetlenen yön denetim ilişkisinden (from → device/to), yoksa tek yönlü yolun
yönünden alınır; iki yönlü yolda yolun iki yönü de yazılır (öbür yol yine elenir). DECISIONS #84.

Üstüne `radar_sources.py`'deki resmî açık veriler eklenir (DECISIONS #87); her birinin atfı `index.json` `sources` alanındadır.

Karo = güneybatı köşesi tam derece olan 1°'lik kare (RotaCore `RadarTile`). Yalnız standart kitaplık kullanılır.
Overpass'e saygılı davranır: tek iş parçacığı, ülke başına tek sorgu, sorgular arasında bekleme, hata olursa artan
bekleme ve sıradaki sunucu. Uygulama Overpass'e hiç bağlanmaz; bu betik elle, seyrek (ör. haftada bir) çalıştırılır.

Kullanım:
    python3 tools/radar_build.py --countries TR NL AT
    python3 tools/radar_build.py --countries TR --out build/radar/v1 --pause 10

Çıktı `build/` altındadır (git'e girmez). Yayımlamak ayrı ve elle yapılan bir adımdır; bu betik hiçbir yere yüklemez.
"""

import argparse
import datetime
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import radar_sources  # noqa: E402

FORMAT_VERSION = 1
ENDPOINTS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass.openstreetmap.fr/api/interpreter",
]
USER_AGENT = "DashRoute-radar-build/1.0"
# Bir ülkeyi kapatmak için `--countries` listesinden çıkarmak yeter: uygulama özelliği yalnız dizindeki ülkelerde sunar
# (DECISIONS #88; önceki sabit yasak listesi kullanıcı kararıyla kaldırıldı).
# Bundan az kamerası olan ülke kapsanır ama "seyrek" yazılır: uyarı çalışır, onboarding ve paywall'da öne çıkarılmaz.
SPARSE = 25
LICENSE = """Speed camera data

Contains information from OpenStreetMap, © OpenStreetMap contributors, ODbL 1.0.
https://www.openstreetmap.org/copyright
https://opendatacommons.org/licenses/odbl/1-0/

{official}
This dataset is a derived database of OpenStreetMap nodes tagged highway=speed_camera
and enforcement relations, combined with the official sources listed above, with limits and headings taken from adjacent roads, and is made available under the same Open Database License.
Generated: {generated}
Countries: {countries}
"""

# Sayı yerine bölge yazan sınırlar (yalnız ülke genelinde tek değeri olanlar).
ZONES = {"ru:urban": "60", "ru:rural": "90", "ru:motorway": "110", "tr:urban": "50", "it:urban": "50", "it:motorway": "130",
         "at:urban": "50", "at:motorway": "130", "ro:urban": "50", "gb:nsl_dual": "70 mph", "gb:motorway": "70 mph", "gb:nsl_single": "60 mph"}
WINDS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
WORDS = {"NORTH": "N", "EAST": "E", "SOUTH": "S", "WEST": "W"}


def parse_maxspeed(raw):
    """`maxspeed` → km/sa. "50", "50 km/h", "30 mph"; "none", "signals", "TR:urban", "50;70" → None."""
    if raw is None:
        return None
    text = raw.strip().lower()
    text = ZONES.get(text, text)
    factor = 1.0
    for suffix, unit in (("mph", 1.609344), ("km/h", 1.0), ("kmh", 1.0), ("kph", 1.0)):
        if text.endswith(suffix):
            text = text[: -len(suffix)].strip()
            factor = unit
            break
    if not re.fullmatch(r"[0-9]+(\.[0-9]+)?", text):
        return None
    kmh = float(text) * factor
    return round(kmh, 2) if 5 <= kmh <= 200 else None


def parse_direction(raw):
    """`direction` → derece (0 = kuzey). "180", "NE", "south"; "forward", "90-180" → None."""
    if raw is None:
        return None
    text = raw.strip().upper()
    if re.fullmatch(r"-?[0-9]+(\.[0-9]+)?", text):
        value = float(text)
        if -360 <= value <= 720:
            return round(value % 360, 1)
        return None
    text = WORDS.get(text, text)
    return WINDS.index(text) * 22.5 if text in WINDS else None


def tile_id(lat, lon):
    return f"{max(-90, min(89, math.floor(lat)))}_{(math.floor(lon) + 180) % 360 - 180}"


ROADS = "motorway|trunk|primary|secondary|tertiary|unclassified|residential|living_street"


# OSM'de ülke düzeyinde (admin_level 2) olmayan ama kendi ISO kodu bulunan bölgeler.
DEPENDENT = {"HK", "MO", "PR", "GU", "VI", "AS", "MP", "RE", "GP", "MQ", "GF", "YT", "NC", "PF", "AW", "CW", "SX", "BQ", "AX", "SJ"}


def query(country):
    level = "" if country in DEPENDENT else '["admin_level"="2"]'
    return (
        "[out:json][timeout:300];"
        f'area["ISO3166-1"="{country}"]{level}["boundary"="administrative"]->.a;'
        'node["highway"="speed_camera"](area.a)->.c;'
        'rel["type"="enforcement"]["enforcement"~"^(maxspeed|average_speed|traffic_signals)$"](area.a);out geom;'
        ".c out body;"
        f'way(around.c:25)["highway"~"^({ROADS})(_link)?$"];out tags geom;'
    )


# --- Geometri (kısa mesafe, düz yaklaşım; nokta = (lat, lon)) ---

def offset(origin, point):
    """origin'e göre (doğu, kuzey), m."""
    return (math.radians(point[1] - origin[1]) * math.cos(math.radians(origin[0])) * 6371000, math.radians(point[0] - origin[0]) * 6371000)


def meters(a, b):
    return math.hypot(*offset(a, b))


def heading(a, b):
    x, y = offset(a, b)
    return math.degrees(math.atan2(x, y)) % 360


def turn(a, b):
    return abs((a - b + 180) % 360 - 180)


def nearest_segment(point, line):
    """(uzaklık, parça sırası): noktanın çizgideki en yakın parçası."""
    best = (math.inf, 0)
    for index in range(len(line) - 1):
        ax, ay = offset(point, line[index])
        bx, by = offset(point, line[index + 1])
        dx, dy = bx - ax, by - ay
        length = dx * dx + dy * dy
        t = 0 if length == 0 else max(0, min(1, -(ax * dx + ay * dy) / length))
        distance = math.hypot(ax + t * dx, ay + t * dy)
        if distance < best[0]:
            best = (distance, index)
    return best


def simplify(line, tolerance=12):
    """Douglas-Peucker."""
    if len(line) < 3:
        return line
    ax, ay = 0.0, 0.0
    bx, by = offset(line[0], line[-1])
    worst, at = 0.0, 0
    for index in range(1, len(line) - 1):
        px, py = offset(line[0], line[index])
        length = bx * bx + by * by
        t = 0 if length == 0 else max(0, min(1, (px * bx + py * by) / length))
        distance = math.hypot(px - ax - t * bx, py - ay - t * by)
        if distance > worst:
            worst, at = distance, index
    if worst <= tolerance:
        return [line[0], line[-1]]
    return simplify(line[: at + 1], tolerance)[:-1] + simplify(line[at:], tolerance)


def points(geometry):
    return [(g["lat"], g["lon"]) for g in geometry or [] if g]


def fetch(country, attempts, pause, text=None):
    """Ülkenin düğümleri (ya da `text` sorgusunun yanıtı); bütün denemeler başarısızsa None."""
    body = urllib.parse.urlencode({"data": text or query(country)}).encode()
    for attempt in range(attempts):
        endpoint = ENDPOINTS[attempt % len(ENDPOINTS)]
        request = urllib.request.Request(endpoint, data=body, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=330) as response:
                payload = json.load(response)
            if "remark" in payload:
                raise RuntimeError(payload["remark"][:120])
            if "elements" not in payload:
                raise RuntimeError("yanıtta 'elements' yok")
            return payload["elements"]
        except (urllib.error.URLError, TimeoutError, ValueError, RuntimeError, OSError) as error:
            wait = pause * (2 ** attempt)
            host = urllib.parse.urlparse(endpoint).netloc
            print(f"  {country}: {host} başarısız ({error}); {wait:.0f} sn bekleniyor", file=sys.stderr)
            time.sleep(wait)
    return None


class Road:
    def __init__(self, element):
        tags = element.get("tags") or {}
        self.line = points(element.get("geometry"))
        oneway = tags.get("oneway")
        self.oneway = oneway in ("yes", "1", "true", "-1") or tags.get("junction") == "roundabout" or (
            oneway is None and tags.get("highway") == "motorway")
        if oneway == "-1":
            self.line.reverse()
        self.speed = parse_maxspeed(tags.get("maxspeed") or tags.get("maxspeed:forward"))
        self.link = tags.get("highway", "").endswith("_link")


def number(value):
    return int(value) if float(value).is_integer() else round(value, 1)


def headings_for(point, tags, roads, sources):
    """Denetlenen gidiş yönleri ve yolun sınırı. `sources`: ilişkideki `from` noktaları."""
    near = sorted(((*nearest_segment(point, road.line), road) for road in roads if len(road.line) > 1), key=lambda item: item[0])
    if not near:
        known = [heading(source, point) for source in sources if 5 < meters(source, point) < 1500]
        return known, None
    # Kamera refüjdeyse iki yanındaki yol da sayılır; bağlantı yolu ancak en yakınıysa.
    chosen = [item for item in near if item[0] <= near[0][0] + 8 and (item is near[0] or not item[2].link)]
    options = []
    for _, index, road in chosen:
        ahead = heading(road.line[index], road.line[index + 1])
        options += [ahead] if road.oneway else [ahead, (ahead + 180) % 360]
    known = [heading(source, point) for source in sources if 5 < meters(source, point) < 1500]
    if known:
        matched = [option for option in options if any(turn(option, item) <= 60 for item in known)]
        options = matched or known
    faces = parse_direction(tags.get("direction"))
    if faces is not None and not known:
        # Kameranın baktığı yön ekseni verir (önden/arkadan çekim ayırt edilemez): eksene dik yol elenir.
        options = [option for option in options if min(turn(option, faces), 180 - turn(option, faces)) <= 50] or options
    merged = []
    for option in options:
        if all(turn(option, item) > 25 for item in merged):
            merged.append(option)
    speeds = [road.speed for _, _, road in chosen if road.speed]
    return merged, speeds[0] if speeds else None


# Bir ülkede bir üretimde yolu sorulan en çok yeni resmî kamera.
MAX_ROADS = 2400
# Resmî kamera bu kadar yakındaki OSM kamerasıyla aynı sayılır, m.
SAME_CAMERA = 60


def official_rows(source, rows):
    """Kaynağın satırları küme satırına çevrilir; aynı noktadaki (15 m) ayrı yön kayıtları tek kamerada toplanır."""
    grid, result = {}, []
    for item in rows:
        point = (item["a"], item["o"])
        cell = (math.floor(point[0] * 500), math.floor(point[1] * 500))
        twin = next((row for dx in (-1, 0, 1) for dy in (-1, 0, 1) for row in grid.get((cell[0] + dx, cell[1] + dy), [])
                     if meters(point, (row["a"], row["o"])) < 15), None)
        if twin:
            # Kayıtlardan biri yön yazmıyorsa kamera her yönü denetliyor sayılır.
            twin["to"] = sorted(set(twin["to"]) | set(item["to"])) if twin["to"] and item["to"] else []
            twin["red"] = twin["red"] and item["red"]
            twin["s"] = twin["s"] or item["s"]
            continue
        row = dict(item, i=radar_sources.stable_id(source, item["key"]), to=list(item["to"]))
        grid.setdefault(cell, []).append(row)
        result.append(row)
    return result


def combine(cameras, rows):
    """Resmî satırları kümeye katar: yakındaki OSM kamerasını tamamlar, karşılığı olmayanı döndürür."""
    grid = {}
    for camera in cameras.values():
        grid.setdefault((math.floor(camera["a"] * 500), math.floor(camera["o"] * 500)), []).append(camera)
    fresh = []
    for row in rows:
        point = (row["a"], row["o"])
        cell = (math.floor(point[0] * 500), math.floor(point[1] * 500))
        near = [(meters(point, (camera["a"], camera["o"])), camera) for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                for camera in grid.get((cell[0] + dx, cell[1] + dy), [])]
        near = [item for item in near if item[0] <= SAME_CAMERA]
        if not near:
            fresh.append(row)
            continue
        camera = min(near, key=lambda item: item[0])[1]
        if row["s"] and not row["red"]:
            camera["s"] = number(row["s"])
        if not row["red"]:
            camera.pop("k", None)
        if camera.get("h"):
            seen = [value for _, other in near for value in other.get("h", [])]
            camera["h"] = sorted(camera["h"] + [round(value) % 360 for value in row["to"] if all(turn(value, item) > 60 for item in seen)])
    return fresh


def roads_query(rows):
    around = "".join(f'way(around:35,{row["a"]:.5f},{row["o"]:.5f})["highway"~"^({ROADS})(_link)?$"];' for row in rows)
    return f"[out:json][timeout:180];({around});out tags geom;"


def complete(rows, cache, attempts, pause, deadline=None):
    """Resmî kameranın yönünü ve sınırını yanındaki yoldan tamamlar. Yol yanıtları saklanır; alınamazsa eldekiyle sürer."""
    path = os.path.join(cache, "roads.json")
    known = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            known = json.load(handle)
    missing = [row for row in rows if str(row["i"]) not in known]
    # Çok büyük kaynakta (Kore) yollar birkaç üretimde tamamlanır; o zamana dek kamera yönsüz yazılır (her yönde uyarır).
    missing = sorted(missing, key=lambda row: (row["s"] is not None, row["i"]))[:MAX_ROADS]
    for start in range(0, len(missing), 80):
        if deadline and time.time() > deadline:
            break
        batch = missing[start:start + 80]
        if start:
            time.sleep(pause)
        elements = fetch("resmî kaynak yolları", attempts, pause, roads_query(batch))
        if elements is None:
            continue
        roads = [Road(element) for element in elements if element.get("type") == "way"]
        for row in batch:
            point = (row["a"], row["o"])
            here = [road for road in roads if len(road.line) > 1 and nearest_segment(point, road.line)[0] <= 40]
            directions, speed = headings_for(point, {}, here, [])
            known[str(row["i"])] = {"h": [round(value, 1) for value in directions], "s": speed}
        with open(path + ".tmp", "w", encoding="utf-8") as handle:
            json.dump(known, handle, separators=(",", ":"))
        os.replace(path + ".tmp", path)
    result = {}
    for row in rows:
        road = known.get(str(row["i"]), {"h": [], "s": None})
        # Yazılı yön yolla bire bir örtüşmez ("kuzeye" giden yol 30° olabilir): yakın yol yönü seçilir. Yön yazmayan
        # kavşak (kırmızı ışık) kamerasında en yakın yol yanıltır; yön boş bırakılır, uygulama gidişe göre karar verir.
        directions = [value for value in road["h"] if any(turn(value, item) <= 60 for item in row["to"])] if row["to"] else (
            [] if row["red"] else road["h"])
        directions = directions or row["to"]
        camera = {"i": row["i"], "a": round(row["a"], 5), "o": round(row["o"], 5)}
        speed = row["s"] or road["s"]
        if speed:
            camera["s"] = number(speed)
        if row["red"]:
            camera["k"] = "r"
        if directions:
            camera["h"] = sorted({round(value) % 360 for value in directions})
        result[row["i"]] = camera
    return result


def gates(relation):
    """Yolu çizilmemiş koridor: (başlangıç, bitiş) noktaları; bilinmiyorsa None."""
    spots = {}
    for member in relation.get("members", []):
        if member.get("type") == "node" and "lat" in member:
            spots.setdefault(member.get("role"), []).append((member["lat"], member["lon"]))
    begin, finish = spots.get("from"), spots.get("to")
    devices = spots.get("device", [])
    if begin and not finish and devices:
        finish = [max(devices, key=lambda device: meters(device, begin[0]))]
    if finish and not begin and devices:
        begin = [max(devices, key=lambda device: meters(device, finish[0]))]
    if not begin or not finish or not 300 <= meters(begin[0], finish[0]) <= 40000:
        return None
    return [begin[0], finish[0]]


def chain(relation):
    """Koridorun yol parçaları tek çizgi olarak ve gidiş sırası biliniyorsa o sırayla; kurulamıyorsa None."""
    members = relation.get("members", [])
    parts = [points(m.get("geometry")) for m in members if m.get("type") == "way" and m.get("role") in ("section", "street", "")]
    parts = [part for part in parts if len(part) > 1]

    def spot(role):
        return [(m["lat"], m["lon"]) for m in members if m.get("type") == "node" and m.get("role") == role and "lat" in m]

    start, end, devices = spot("from"), spot("to"), spot("device")
    begin = start[0] if start else None
    finish = end[0] if end else None
    if begin is None and finish is not None and devices:
        begin = max(devices, key=lambda device: meters(device, finish))
    if begin is not None and finish is None and devices:
        far = max(devices, key=lambda device: meters(device, begin))
        finish = far if meters(far, begin) > 200 else None
    if not parts or begin is None:
        return None
    # Başlangıca en yakın uçtan zincirle; aralarında 60 m'den çok boşluk kalan parça zinciri bitirir.
    first = min(parts, key=lambda part: nearest_segment(begin, part)[0])
    if nearest_segment(begin, first)[0] > 150:
        return None
    best = None
    for reverse in (False, True):
        rest = [part for part in parts if part is not first]
        line = list(reversed(first)) if reverse else list(first)
        while rest:
            following = min(rest, key=lambda part: min(meters(line[-1], part[0]), meters(line[-1], part[-1])))
            if min(meters(line[-1], following[0]), meters(line[-1], following[-1])) > 60:
                break
            rest = [part for part in rest if part is not following]
            line += following if meters(line[-1], following[0]) <= meters(line[-1], following[-1]) else list(reversed(following))
        line = line[nearest_segment(begin, line)[1]:]
        if finish is not None:
            distance, index = nearest_segment(finish, line)
            if distance > 150:
                continue
            line = line[: index + 2]
        length = sum(meters(a, b) for a, b in zip(line, line[1:]))
        if best is None or length > best[0]:
            best = (length, line)
    if best is None or not 300 <= best[0] <= 60000:
        return None
    return best[1]


def parse_country(elements):
    """Ham yanıt → {"cameras": {id: satır}, "sections": [satır]}."""
    nodes, roads, relations = [], [], []
    for element in elements:
        kind, tags = element.get("type"), element.get("tags") or {}
        if kind == "node" and tags.get("highway") == "speed_camera":
            nodes.append(element)
        elif kind == "way" and tags.get("highway"):
            roads.append(Road(element))
        elif kind == "relation":
            relations.append(element)
    grid = {}
    for road in roads:
        cells = set()
        for a, b in zip(road.line, road.line[1:]):
            steps = max(1, int(meters(a, b) / 100))
            for step in range(steps + 1):
                t = step / steps
                cells.add((math.floor((a[0] + (b[0] - a[0]) * t) * 500), math.floor((a[1] + (b[1] - a[1]) * t) * 500)))
        for cell in cells:
            grid.setdefault(cell, []).append(road)

    about = {}
    sections = []
    for relation in relations:
        tags = relation.get("tags") or {}
        members = relation.get("members", [])
        kind = tags.get("enforcement")
        speed = parse_maxspeed(tags.get("maxspeed"))
        sources = [(m["lat"], m["lon"]) for m in members if m.get("role") == "from" and "lat" in m]
        for member in members:
            if member.get("type") == "node" and member.get("role") in ("device", ""):
                note = about.setdefault(member["ref"], {"kinds": set(), "sources": [], "speed": None})
                note["kinds"].add(kind)
                note["sources"] += sources if kind != "average_speed" else []
                note["speed"] = note["speed"] or speed
        if kind == "average_speed":
            line = chain(relation)
            ends = None if line else gates(relation)
            if line or ends:
                row = {"i": int(relation["id"]), "p": [[round(a, 5), round(o, 5)] for a, o in (simplify(line) if line else ends)]}
                if ends:
                    row["g"] = 1
                if speed:
                    row["s"] = number(speed)
                sections.append(row)

    cameras = {}
    for node in nodes:
        tags = node["tags"]
        point = (node["lat"], node["lon"])
        if not (-90 <= point[0] <= 90 and -180 <= point[1] <= 180):
            continue
        note = about.get(node["id"], {"kinds": set(), "sources": [], "speed": None})
        cell = (math.floor(point[0] * 500), math.floor(point[1] * 500))
        nearby = {id(road): road for dx in (-1, 0, 1) for dy in (-1, 0, 1) for road in grid.get((cell[0] + dx, cell[1] + dy), [])}
        roads_here = [road for road in nearby.values() if nearest_segment(point, road.line)[0] <= 30] if nearby else []
        directions, road_speed = headings_for(point, tags, roads_here, note["sources"])
        speed = parse_maxspeed(tags.get("maxspeed")) or note["speed"] or road_speed
        kinds = note["kinds"] | set((tags.get("enforcement") or "").split(";"))
        row = {"i": int(node["id"]), "a": round(point[0], 5), "o": round(point[1], 5)}
        if speed:
            row["s"] = number(speed)
        if "traffic_signals" in kinds and "maxspeed" not in kinds:
            row["k"] = "r"
        if directions:
            row["h"] = sorted(round(value) % 360 for value in directions)
        cameras[row["i"]] = row
    # Sınırı yazmayan koridor: başındaki ya da sonundaki kameranın sınırı.
    for section in sections:
        if "s" not in section:
            ends = (section["p"][0], section["p"][-1])
            speeds = [row["s"] for row in cameras.values() if "s" in row and any(
                abs(row["a"] - end[0]) < 0.002 and meters((row["a"], row["o"]), end) < 150 for end in ends)]
            if speeds:
                section["s"] = speeds[0]
    return {"cameras": cameras, "sections": sections,
            "relations": sum(1 for r in relations if r["tags"].get("enforcement") == "average_speed")}


def main():
    parser = argparse.ArgumentParser(description="Hız kamerası veri kümesini üretir (OpenStreetMap, ODbL).")
    parser.add_argument("--countries", nargs="+", required=True, metavar="ISO", help="ISO 3166-1 alpha-2 ülke kodları (ör. TR NL AT)")
    parser.add_argument("--out", default="build/radar/v1", help="çıktı klasörü (varsayılan build/radar/v1)")
    parser.add_argument("--pause", type=float, default=8, help="sorgular arası ve ilk hata sonrası bekleme, sn")
    parser.add_argument("--cache", default="build/radar/cache", help="ülke başına ham sonuç; yarıda kalan toplama kaldığı yerden sürer")
    parser.add_argument("--cache-days", type=float, default=6, help="bu kadar günden yeni önbellek yeniden sorgulanmaz")
    parser.add_argument("--stale-days", type=float, default=0, help="alınamayan ülke bu kadar güne dek eski kopyasıyla sürer (0: küme yazılmaz)")
    parser.add_argument("--budget", type=float, default=0, help="sorgulama süresi, dk; dolunca kalan ülkeler eski kopyayla sürer (0: sınırsız)")
    parser.add_argument("--no-official", action="store_true", help="resmî kaynakları katma (yalnız OpenStreetMap)")
    parser.add_argument("--attempts", type=int, default=5, help="ülke başına en çok deneme")
    args = parser.parse_args()

    countries = sorted({code.upper() for code in args.countries})
    if any(not re.fullmatch(r"[A-Z]{2}", code) for code in countries):
        parser.error("ülke kodları iki harfli olmalı")

    all_cameras = {}
    all_sections = {}
    counts = {}
    failed = []
    os.makedirs(args.cache, exist_ok=True)
    queried = False
    started = time.time()
    stale = {}
    thin = {}
    official, used, report = {}, [], {}
    if not args.no_official:
        for source in radar_sources.SOURCES:
            ident, name, license_name, url, places, _, _ = source
            if not set(places) & set(countries):
                continue
            rows, state = radar_sources.load(source, os.path.join(args.cache, "sources"), args.cache_days)
            rows = official_rows(ident, [item for item in rows if item["cc"] in countries])
            report[ident] = {"rows": len(rows), "state": state}
            if rows:
                used.append((places, {"name": name, "license": license_name, "url": url, "countries": places}))
                for item in rows:
                    official.setdefault(item["cc"], []).append(item)
    # En eski kopya önce: süre dolarsa hep aynı ülkeler sona kalmasın.
    def touched(code):
        path = os.path.join(args.cache, f"{code}.json")
        return os.path.getmtime(path) if os.path.exists(path) else 0

    for country in sorted(countries, key=lambda code: (touched(code), code)):
        path = os.path.join(args.cache, f"{country}.json")
        age = (time.time() - os.path.getmtime(path)) / 86400 if os.path.exists(path) else None
        usable = age is not None and age < args.stale_days
        late = args.budget and time.time() - started > args.budget * 60
        # Hiç kamerası olmayan ülke (birkaç baytlık kopya) beş kat seyrek sorulur.
        fresh_days = args.cache_days * (5 if age is not None and os.path.getsize(path) < 60 else 1)
        if age is not None and (age < fresh_days or (late and usable)):
            with open(path, encoding="utf-8") as handle:
                parsed = json.load(handle)
        else:
            if queried:
                time.sleep(args.pause)
            queried = True
            elements = fetch(country, args.attempts, args.pause)
            if elements is not None:
                parsed = parse_country(elements)
                previous = 0
                if usable:
                    with open(path, encoding="utf-8") as handle:
                        previous = len(json.load(handle)["cameras"])
                # Yarım yanıt ya da toplu silme: bir önceki kopyanın yarısından azsa eskisi tutulur.
                if previous >= SPARSE and len(parsed["cameras"]) < previous / 2:
                    print(f"  {country}: {previous} → {len(parsed['cameras'])} kamera, eski kopya tutuldu", file=sys.stderr)
                    elements = None
            if elements is not None:
                with open(path + ".tmp", "w", encoding="utf-8") as handle:
                    json.dump(parsed, handle, separators=(",", ":"))
                os.replace(path + ".tmp", path)
            elif usable:
                stale[country] = round(age, 1)
                with open(path, encoding="utf-8") as handle:
                    parsed = json.load(handle)
            else:
                failed.append(country)
                continue
        cameras = {int(key): row for key, row in parsed["cameras"].items()}
        print(f"{country}: {len(cameras)} kamera, {len(parsed['sections'])}/{parsed['relations']} koridor", file=sys.stderr, flush=True)
        if country in official:
            fresh = combine(cameras, official[country])
            cameras.update(complete(fresh, args.cache, args.attempts, args.pause, started + args.budget * 60 if args.budget else None))
            print(f"  {country}: resmî kaynaktan {len(fresh)} yeni, {len(official[country]) - len(fresh)} eşleşen → {len(cameras)}", file=sys.stderr, flush=True)
        if len(cameras) < SPARSE:
            thin[country] = len(cameras)
            if not cameras:
                continue
        counts[country] = len(cameras)
        all_cameras.update(cameras)
        all_sections.update({row["i"]: row for row in parsed["sections"]})
    covered = sorted(counts)

    if failed:
        print(f"Başarısız ülkeler: {', '.join(failed)}. Küme yazılmadı (eksik küme yayımlanmasın).", file=sys.stderr)
        return 1

    tiles = {}
    for camera in all_cameras.values():
        tiles.setdefault(tile_id(camera["a"], camera["o"]), []).append(camera)

    corridors = {}
    for section in all_sections.values():
        identifier = tile_id(*section["p"][0])
        corridors.setdefault(identifier, []).append(section)
        tiles.setdefault(identifier, [])

    os.makedirs(args.out, exist_ok=True)
    for name in os.listdir(args.out):
        if name.endswith(".json") or name == "LICENSE.txt":
            os.remove(os.path.join(args.out, name))
    generated = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for identifier, rows in tiles.items():
        rows.sort(key=lambda row: row["i"])
        with open(os.path.join(args.out, f"{identifier}.json"), "w", encoding="utf-8") as handle:
            content = {"v": FORMAT_VERSION, "id": identifier, "cameras": rows}
            if identifier in corridors:
                content["sections"] = sorted(corridors[identifier], key=lambda row: row["i"])
            json.dump(content, handle, separators=(",", ":"))
    index = {
        "v": FORMAT_VERSION,
        "generated": generated,
        "attribution": "© OpenStreetMap contributors, ODbL 1.0",
        "countries": covered,
        "sparse": sorted(code for code in thin if code in counts),
        "sources": [{"name": "© OpenStreetMap contributors", "license": "ODbL 1.0", "url": "https://www.openstreetmap.org/copyright"}]
                   + [credit for places, credit in used if set(places) & set(covered)],
        "tiles": {identifier: len(tiles[identifier]) for identifier in sorted(tiles)},
    }
    with open(os.path.join(args.out, "index.json"), "w", encoding="utf-8") as handle:
        json.dump(index, handle, separators=(",", ":"))
    with open(os.path.join(args.out, "LICENSE.txt"), "w", encoding="utf-8") as handle:
        handle.write(LICENSE.format(generated=generated, official="".join(f"{c['name']}, {c['license']}\n{c['url']}\n" for p, c in used if set(p) & set(covered)), countries=", ".join(covered)))

    total = sum(len(rows) for rows in tiles.values())
    with_limit = sum(1 for camera in all_cameras.values() if "s" in camera)
    with_direction = sum(1 for camera in all_cameras.values() if "h" in camera)
    one_way = sum(1 for camera in all_cameras.values() if len(camera.get("h", [])) == 1)
    red_light = sum(1 for camera in all_cameras.values() if camera.get("k") == "r")
    size = sum(os.path.getsize(os.path.join(args.out, name)) for name in os.listdir(args.out))
    print(json.dumps({
        "out": args.out, "generated": generated, "countries": counts, "too_few": thin, "official": report, "stale": stale, "cameras": total, "tiles": len(tiles),
        "with_maxspeed": with_limit, "with_heading": with_direction, "single_heading": one_way, "red_light": red_light, "sections": len(all_sections), "bytes": size,
        "largest_tile": max(((len(rows), identifier) for identifier, rows in tiles.items()), default=(0, "-")),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
