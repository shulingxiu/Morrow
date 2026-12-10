"""Place search and private, file-backed itineraries."""

import json
import math
import os
import re
import sqlite3
import tempfile
import uuid
from datetime import datetime, timezone

import requests

DB_PATH = os.environ.get("DB_PATH", os.path.join("data", "nook.db"))
DATA_DIR = os.path.dirname(DB_PATH) or "."
TRAILS_PATH = os.path.join(DATA_DIR, "trails.json")


class TrailError(ValueError):
    pass


def _outside_china(lon, lat):
    return not (72.004 <= lon <= 137.8347 and 0.8293 <= lat <= 55.8271)


def _offset(lon, lat):
    x, y = lon - 105.0, lat - 35.0
    dy = (-100 + 2*x + 3*y + .2*y*y + .1*x*y + .2*math.sqrt(abs(x))
          + (20*math.sin(6*x*math.pi) + 20*math.sin(2*x*math.pi))*2/3
          + (20*math.sin(y*math.pi) + 40*math.sin(y*math.pi/3))*2/3
          + (160*math.sin(y*math.pi/12) + 320*math.sin(y*math.pi/30))*2/3)
    dx = (300 + x + 2*y + .1*x*x + .1*x*y + .1*math.sqrt(abs(x))
          + (20*math.sin(6*x*math.pi) + 20*math.sin(2*x*math.pi))*2/3
          + (20*math.sin(x*math.pi) + 40*math.sin(x*math.pi/3))*2/3
          + (150*math.sin(x*math.pi/12) + 300*math.sin(x*math.pi/30))*2/3)
    rad = lat / 180 * math.pi
    magic = 1 - .006693421622965943 * math.sin(rad)**2
    root = math.sqrt(magic)
    return (dx * 180 / (6378245 / root * math.cos(rad) * math.pi),
            dy * 180 / (6378245 * (1 - .006693421622965943) / (magic * root) * math.pi))


def wgs_to_gcj(lon, lat):
    if _outside_china(lon, lat):
        return lon, lat
    dx, dy = _offset(lon, lat)
    return lon + dx, lat + dy


def gcj_to_wgs(lon, lat):
    if _outside_china(lon, lat):
        return lon, lat
    x, y = lon, lat
    for _ in range(5):
        gx, gy = wgs_to_gcj(x, y)
        x -= gx - lon
        y -= gy - lat
    return x, y


def _amap(path, params):
    key = os.environ.get("AMAP_WEB_KEY", "").strip()
    if not key:
        raise TrailError("尚未配置高德 Web 服务 Key")
    try:
        response = requests.get("https://restapi.amap.com" + path,
                                params={**params, "key": key}, timeout=15)
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError):
        raise TrailError("高德服务请求失败，请检查网络和配置") from None
    if not isinstance(data, dict) or not (
        str(data.get("status", "")) == "1"
        or (path.startswith("/v4/") and str(data.get("errcode")) == "0")
    ):
        raise TrailError("高德服务返回错误，请检查 Key、权限和请求参数")
    return data


def _text(value, limit):
    return str(value or "").strip()[:limit]


def _number(value, label):
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise TrailError(label + "无效") from None
    if not math.isfinite(result):
        raise TrailError(label + "无效")
    return result


def _point(location):
    try:
        lon, lat = [float(part) for part in location.split(",")]
    except (AttributeError, TypeError, ValueError):
        raise TrailError("高德返回的坐标无效") from None
    if not math.isfinite(lon) or not math.isfinite(lat) or not (-180 <= lon <= 180 and -90 <= lat <= 90):
        raise TrailError("高德返回的坐标无效")
    return list(gcj_to_wgs(lon, lat))


def _place(poi):
    if (not isinstance(poi, dict) or not isinstance(poi.get("id"), str)
            or not isinstance(poi.get("name"), str) or not poi["name"].strip()):
        raise TrailError("高德返回的地点无效")
    lon, lat = _point(poi.get("location"))
    address = poi.get("address")
    return {"id": poi["id"], "name": _text(poi.get("name"), 150),
            "address": _text(address if isinstance(address, str) else "", 300),
            "lon": lon, "lat": lat}


def _search_places(path, params, keywords):
    terms = list(dict.fromkeys(keywords.split())) if keywords else [""]
    places = []
    seen = set()
    for term in terms:
        pois = _amap(path, {**params, "keywords": term}).get("pois")
        if not isinstance(pois, list):
            raise TrailError("高德返回的地点列表无效")
        for poi in pois:
            if not isinstance(poi, dict) or not poi.get("location") or not poi.get("id"):
                continue
            place = _place(poi)
            if place["id"] not in seen:
                places.append(place)
                seen.add(place["id"])
    return places


def search(args):
    keywords = _text(args.get("keywords"), 100)
    city = _text(args.get("city"), 80)
    lat, lon = args.get("lat"), args.get("lon")
    if (lat is None) != (lon is None):
        raise TrailError("搜索坐标需要同时提供经度和纬度")
    if lat is not None:
        lat, lon = _number(lat, "纬度"), _number(lon, "经度")
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise TrailError("搜索坐标超出范围")
        radius = _number(args.get("radius_m", 3000), "搜索半径")
        if not 1 <= radius <= 50000:
            raise TrailError("搜索半径需要在 1 至 50000 米之间")
        x, y = wgs_to_gcj(lon, lat)
        params = {"location": f"{x:.6f},{y:.6f}", "radius": int(radius),
                  "types": "" if keywords else "110000|140100|050500",
                  "offset": 20, "page": 1, "extensions": "base"}
        path = "/v3/place/around"
    else:
        if not keywords or not city:
            raise TrailError("请提供地点关键词和城市，或明确提供搜索坐标")
        params = {"city": city, "citylimit": "true",
                  "offset": 20, "page": 1, "extensions": "base"}
        path = "/v3/place/text"
    places = _search_places(path, params, keywords)
    result = {"action": "nearby", "places": places}
    if path == "/v3/place/around" and not places:
        if city and keywords:
            result["places"] = _search_places(
                "/v3/place/text",
                {"city": city, "citylimit": "true", "offset": 20,
                 "page": 1, "extensions": "base"},
                keywords,
            )
            result["search_scope"] = "city"
        elif not city:
            result["message"] = "周边没有结果；请提供城市后再扩大搜索范围。"
        else:
            result["message"] = "周边没有结果；请提供具体地名后再按城市搜索。"
    return result


def _load():
    if not os.path.exists(TRAILS_PATH):
        return {"version": 1, "current_id": None, "trails": []}
    try:
        with open(TRAILS_PATH, encoding="utf-8") as file:
            data = json.load(file)
    except (OSError, ValueError):
        raise TrailError("线路数据读取失败，请检查数据文件") from None
    if (not isinstance(data, dict) or data.get("version") != 1
            or not isinstance(data.get("trails"), list)
            or not all(isinstance(item, dict) for item in data["trails"])):
        raise TrailError("线路数据格式无效")
    return data


def get_trail(trail_id=None):
    data = _load()
    target = trail_id or data.get("current_id")
    return next((item for item in data["trails"] if item.get("id") == target), None)


def _save(trail):
    conn = None
    temp = None
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        conn = sqlite3.connect(DB_PATH, timeout=30)
        conn.execute("BEGIN IMMEDIATE")
        data = _load()
        data["trails"].append(trail)
        data["current_id"] = trail["id"]
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=DATA_DIR,
                                         prefix=".trails-", suffix=".tmp", delete=False) as file:
            temp = file.name
            json.dump(data, file, ensure_ascii=False, indent=2)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, TRAILS_PATH)
        temp = None
        conn.commit()
    except (OSError, sqlite3.Error):
        raise TrailError("线路保存失败，请检查数据目录") from None
    finally:
        if conn:
            conn.close()
        if temp and os.path.exists(temp):
            try:
                os.unlink(temp)
            except OSError:
                raise TrailError("线路临时文件清理失败") from None


def _location(place):
    lon, lat = wgs_to_gcj(place["lon"], place["lat"])
    return f"{lon:.6f},{lat:.6f}"


def _polyline(text):
    if not isinstance(text, str) or not text:
        return []
    return [_point(point) for point in text.split(";") if point]


def _route_leg(start, end, mode, city):
    params = {"origin": _location(start), "destination": _location(end)}
    if mode == "walking":
        data = _amap("/v3/direction/walking", params)
        route = data.get("route") or {}
        paths = route.get("paths") or []
        path = paths[0] if paths else {}
        steps = path.get("steps") or []
        distance, duration = path.get("distance"), path.get("duration")
    elif mode == "bicycling":
        data = _amap("/v4/direction/bicycling", params)
        route = data.get("data") or {}
        paths = route.get("paths") or []
        path = paths[0] if paths else {}
        steps = path.get("steps") or []
        distance, duration = path.get("distance"), path.get("duration")
    else:
        params.update({"city": city, "extensions": "all"})
        data = _amap("/v3/direction/transit/integrated", params)
        route = data.get("route") or {}
        transits = route.get("transits") or []
        path = transits[0] if transits else {}
        steps = []
        segment_distances = []
        for segment in path.get("segments") or []:
            if segment.get("railway") or segment.get("taxi"):
                raise TrailError("这条公交线路包含暂不支持绘制的路段，请调整站点或出行方式")
            walking = segment.get("walking") or {}
            buslines = (segment.get("bus") or {}).get("buslines") or []
            if walking:
                steps.extend(walking.get("steps") or [])
                segment_distances.append(walking.get("distance"))
            if buslines:
                steps.append(buslines[0])
                segment_distances.append(buslines[0].get("distance"))
        try:
            distance = sum(float(value) for value in segment_distances)
        except (TypeError, ValueError):
            raise TrailError("高德返回的公交距离无效") from None
        duration = path.get("duration")
    points = []
    for step in steps:
        if isinstance(step, dict):
            points.extend(_polyline(step.get("polyline")))
    if len(points) < 2:
        raise TrailError("高德未返回可绘制的路线，请调整站点或出行方式")
    try:
        distance, duration = int(float(distance)), int(float(duration))
    except (TypeError, ValueError, OverflowError):
        raise TrailError("高德返回的路线距离或时间无效") from None
    return {"distance_m": distance, "duration_s": duration, "coordinates": points}


def plan(args):
    names = args.get("place_names")
    stops = args.get("stops")
    if names is not None and stops is not None:
        raise TrailError("请只提供地名列表或站点 ID 列表")
    if names is not None:
        stops = names
    if not isinstance(stops, list) or not 2 <= len(stops) <= 5:
        raise TrailError("请选择 2 至 5 个地名或搜索到的站点")
    mode = args.get("mode") or "walking"
    if mode not in ("walking", "bicycling", "transit"):
        raise TrailError("出行方式无效")
    city = _text(args.get("city"), 80)
    if mode == "transit" and not city:
        raise TrailError("公交路线需要提供城市")
    if names is not None and not city:
        raise TrailError("按地名建线需要提供城市")
    resolved = []
    for stop in stops:
        if names is not None:
            if not isinstance(stop, str) or not stop.strip() or len(stop.strip()) > 100:
                raise TrailError("地名必须是非空文字，最多 100 字")
            name = stop.strip()
            candidates = search({"keywords": name, "city": city})["places"]
            normalized = "".join(name.split()).casefold()
            exact = [p for p in candidates if "".join(p["name"].split()).casefold() == normalized]
            matches = exact or [
                p for p in candidates
                if normalized in "".join(p["name"].split()).casefold()
            ]
            if len(matches) != 1:
                raise TrailError(f"地名「{name}」未找到唯一地点，请提供更具体的地点")
            place = matches[0]
            place["note"] = ""
        else:
            if not isinstance(stop, dict) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(stop.get("id") or "")):
                raise TrailError("站点需要使用搜索结果中的地点 ID")
            pois = _amap("/v3/place/detail", {"id": stop["id"], "extensions": "base"}).get("pois")
            if not isinstance(pois, list) or not pois:
                raise TrailError("找不到所选地点，请重新搜索")
            place = _place(pois[0])
            if place["id"] != stop["id"]:
                raise TrailError("所选地点与查询结果不一致，请重新搜索")
            place["note"] = _text(stop.get("note"), 500)
        resolved.append(place)
    legs = [_route_leg(a, b, mode, city) for a, b in zip(resolved, resolved[1:])]
    guide = _text(args.get("guide"), 6000)
    title = _text(args.get("title"), 120)
    if not title:
        raise TrailError("线路需要标题")
    trail = {"id": uuid.uuid4().hex, "title": title, "intro": _text(args.get("intro"), 500),
             "mode": mode, "city": city, "stops": resolved, "guide": guide,
             "route": {"distance_m": sum(leg["distance_m"] for leg in legs),
                       "duration_s": sum(leg["duration_s"] for leg in legs), "legs": legs},
             "created_at": datetime.now(timezone.utc).isoformat()}
    _save(trail)
    return {"action": "plan", "trail_id": trail["id"], "title": title,
            "stops": resolved, "guide": guide,
            "distance_m": trail["route"]["distance_m"], "duration_s": trail["route"]["duration_s"]}


def execute(args):
    action = args.get("action")
    if action == "nearby":
        return search(args)
    if action == "plan":
        return plan(args)
    if action == "status":
        trail = get_trail()
        if not trail:
            return {"action": "status", "trail": None}
        return {"action": "status", "trail_id": trail["id"], "title": trail["title"],
                "stops": trail["stops"], "guide": trail["guide"]}
    raise TrailError("不支持这个共游动作")
