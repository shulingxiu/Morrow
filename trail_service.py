"""Place search and private, file-backed itineraries."""

import json
import logging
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
NOTES_PATH = os.path.join(DATA_DIR, "trail_notes.json")
JOURNALS_PATH = os.path.join(DATA_DIR, "trail_journals.json")
logger = logging.getLogger(__name__)


class TrailError(ValueError):
    pass


class JournalConflict(TrailError):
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


def _search_places(path, params, keywords, limit=None):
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
                if limit is not None and len(places) >= limit:
                    return places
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


def _resolve_place_name(name, city):
    candidates = search({"keywords": name, "city": city})["places"]
    normalized = "".join(name.split()).casefold()
    exact = [p for p in candidates if "".join(p["name"].split()).casefold() == normalized]
    matches = exact or [
        p for p in candidates if normalized in "".join(p["name"].split()).casefold()
    ]
    if len(matches) != 1:
        raise TrailError(f"地名「{name}」未找到唯一地点，请提供更具体的地点")
    return matches[0]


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
            or not all(isinstance(item, dict) and isinstance(item.get("archived", False), bool)
                       for item in data["trails"])):
        raise TrailError("线路数据格式无效")
    return data


def get_trail(trail_id=None):
    data = _load()
    target = trail_id or data.get("current_id")
    trail = next((item for item in data["trails"] if item.get("id") == target), None)
    if not trail_id and trail and trail.get("archived", False):
        raise TrailError("当前线路状态无效")
    return trail


def _write_json(path, data):
    temp = None
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=DATA_DIR,
                                         prefix=".trail-json-", suffix=".tmp", delete=False) as file:
            temp = file.name
            json.dump(data, file, ensure_ascii=False, indent=2)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, path)
        temp = None
    except OSError:
        raise TrailError("共游数据保存失败，请检查数据目录") from None
    finally:
        if temp and os.path.exists(temp):
            try:
                os.unlink(temp)
            except OSError:
                raise TrailError("共游临时文件清理失败") from None


def _save(trail):
    conn = None
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        conn = sqlite3.connect(DB_PATH, timeout=30)
        conn.execute("BEGIN IMMEDIATE")
        data = _load()
        data["trails"].append(trail)
        data["current_id"] = trail["id"]
        _write_json(TRAILS_PATH, data)
        conn.commit()
    except (OSError, sqlite3.Error):
        raise TrailError("线路保存失败，请检查数据目录") from None
    finally:
        if conn:
            conn.close()


def _load_notes():
    if not os.path.exists(NOTES_PATH):
        return {"version": 1, "notes": []}
    try:
        with open(NOTES_PATH, encoding="utf-8") as file:
            data = json.load(file)
    except (OSError, ValueError):
        raise TrailError("纸条数据读取失败，请检查数据文件") from None
    if (not isinstance(data, dict) or data.get("version") != 1
            or not isinstance(data.get("notes"), list)
            or not all(isinstance(item, dict) for item in data["notes"])):
        raise TrailError("纸条数据格式无效")
    return data


def list_trails():
    conn = None
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        conn = sqlite3.connect(DB_PATH, timeout=30)
        conn.execute("BEGIN IMMEDIATE")
        data = _load()
        notes = _load_notes()["notes"]
        counts = {}
        for note in notes:
            trip = note.get("trip")
            if isinstance(trip, str):
                counts[trip] = counts.get(trip, 0) + 1
        result = []
        for trail in data["trails"]:
            trail_id = trail.get("id")
            result.append({"id": trail_id, "title": trail.get("title", ""),
                           "created_at": trail.get("created_at", ""),
                           "stop_count": len(trail.get("stops", [])),
                           "note_count": counts.get(trail_id, 0),
                           "archived": trail.get("archived", False),
                           "current": bool(trail_id) and trail_id == data.get("current_id")})
        result.sort(key=lambda item: str(item["created_at"] or ""), reverse=True)
        result.sort(key=lambda item: (not item["current"], item["archived"]))
        return result
    except (OSError, sqlite3.Error):
        raise TrailError("线路列表读取失败，请检查数据目录") from None
    finally:
        if conn:
            conn.close()


def set_trail_state(trail_id, *, current=False, archived=None):
    conn = None
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        conn = sqlite3.connect(DB_PATH, timeout=30)
        conn.execute("BEGIN IMMEDIATE")
        data = _load()
        trail = next((item for item in data["trails"] if item.get("id") == trail_id), None)
        if not trail:
            raise TrailError("线路不存在")
        if current:
            trail["archived"] = False
            data["current_id"] = trail_id
        else:
            if not isinstance(archived, bool):
                raise TrailError("归档状态无效")
            trail["archived"] = archived
            if archived and data.get("current_id") == trail_id:
                data["current_id"] = None
        _write_json(TRAILS_PATH, data)
        conn.commit()
        return {"id": trail_id, "archived": trail.get("archived", False),
                "current": data.get("current_id") == trail_id}
    except (OSError, sqlite3.Error):
        raise TrailError("线路状态保存失败，请检查数据目录") from None
    finally:
        if conn:
            conn.close()


def _empty_journal(trail_id):
    return {"trip": trail_id, "sections": {
        author: {"by": author, "text": "", "updated_at": None, "revision": 0}
        for author in ("lynn", "her")
    }}


def _load_journals():
    if not os.path.exists(JOURNALS_PATH):
        return {"version": 1, "journals": []}
    try:
        with open(JOURNALS_PATH, encoding="utf-8") as file:
            data = json.load(file)
    except (OSError, ValueError):
        raise TrailError("游记数据读取失败，请检查数据文件") from None
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("journals"), list):
        raise TrailError("游记数据格式无效")
    seen = set()
    for journal in data["journals"]:
        if not isinstance(journal, dict) or not isinstance(journal.get("trip"), str):
            raise TrailError("游记数据格式无效")
        trip = journal["trip"]
        sections = journal.get("sections")
        if trip in seen or not isinstance(sections, dict):
            raise TrailError("游记数据格式无效")
        seen.add(trip)
        for author in ("lynn", "her"):
            section = sections.get(author)
            if (not isinstance(section, dict) or section.get("by") != author
                    or not isinstance(section.get("text"), str)
                    or (section.get("updated_at") is not None and not isinstance(section["updated_at"], str))
                    or isinstance(section.get("revision"), bool)
                    or not isinstance(section.get("revision"), int) or section["revision"] < 0):
                raise TrailError("游记数据格式无效")
    return data


def get_journal(trail_id):
    if not get_trail(trail_id):
        raise TrailError("线路不存在")
    data = _load_journals()
    return next((item for item in data["journals"] if item["trip"] == trail_id),
                _empty_journal(trail_id))


def _write_journal(trail_id, text, author, revision=None):
    if author not in ("her", "lynn"):
        raise TrailError("游记作者无效")
    if not isinstance(text, str) or (author == "lynn" and not text.strip()):
        raise TrailError("游记内容无效")
    if author == "her" and (isinstance(revision, bool) or not isinstance(revision, int) or revision < 0):
        raise TrailError("游记版本无效")
    conn = None
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        conn = sqlite3.connect(DB_PATH, timeout=30)
        conn.execute("BEGIN IMMEDIATE")
        trail = get_trail(trail_id)
        if not trail:
            raise TrailError("线路不存在，请先选择一条线路")
        data = _load_journals()
        journal = next((item for item in data["journals"] if item["trip"] == trail["id"]), None)
        if journal is None:
            journal = _empty_journal(trail["id"])
            data["journals"].append(journal)
        section = journal["sections"][author]
        if author == "her" and revision != section["revision"]:
            raise JournalConflict("游记已在别处修改，请重新加载后保存")
        if author == "lynn":
            section["text"] = "\n\n".join(part for part in (section["text"], text.strip()) if part)
        else:
            section["text"] = text
        section["revision"] += 1
        section["updated_at"] = datetime.now(timezone.utc).isoformat()
        _write_json(JOURNALS_PATH, data)
        conn.commit()
        return journal
    except (OSError, sqlite3.Error):
        raise TrailError("游记保存失败，请检查数据目录") from None
    finally:
        if conn:
            conn.close()


def save_user_journal(trail_id, text, revision):
    return _write_journal(trail_id, text, "her", revision)


def append_assistant_journal(trail_id, text):
    journal = _write_journal(trail_id, text, "lynn")
    return {"action": "journal", "trail_id": journal["trip"],
            "updated_at": journal["sections"]["lynn"]["updated_at"]}


def list_notes(trail_id):
    if not get_trail(trail_id):
        raise TrailError("线路不存在")
    return [note for note in _load_notes()["notes"] if note.get("trip") == trail_id]


def _coordinates(raw):
    if not isinstance(raw, dict):
        raise TrailError("位置无效")
    if isinstance(raw.get("lat"), bool) or isinstance(raw.get("lon"), bool):
        raise TrailError("位置无效")
    lat, lon = _number(raw.get("lat"), "纬度"), _number(raw.get("lon"), "经度")
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise TrailError("位置超出范围")
    return lat, lon


def _distance(lat1, lon1, lat2, lon2):
    a1, a2 = math.radians(lat1), math.radians(lat2)
    dlat, dlon = a2 - a1, math.radians(lon2 - lon1)
    a = math.sin(dlat / 2)**2 + math.cos(a1) * math.cos(a2) * math.sin(dlon / 2)**2
    return 12742000 * math.asin(math.sqrt(min(1.0, max(0.0, a))))


def _nearest_stop(trail, lat, lon):
    distances = [
        (_distance(lat, lon, stop["lat"], stop["lon"]), index)
        for index, stop in enumerate(trail["stops"])
    ]
    return min(distances) if distances else (float("inf"), None)


def create_note(trail_id, text, author, position=None, stop_index=None,
                require_current=False, allow_unlocated=False):
    if author not in ("her", "lynn"):
        raise TrailError("纸条作者无效")
    if not isinstance(text, str) or not text.strip() or len(text.strip()) > 1000:
        raise TrailError("纸条内容需要 1 至 1000 字")
    conn = None
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        conn = sqlite3.connect(DB_PATH, timeout=30)
        conn.execute("BEGIN IMMEDIATE")
        trail = get_trail(trail_id)
        if not trail:
            raise TrailError("线路不存在")
        if require_current and (get_trail() or {}).get("id") != trail_id:
            raise TrailError("当前线路已经改变，请重新确认")
        if position is not None:
            lat, lon = _coordinates(position)
            distance, nearest = _nearest_stop(trail, lat, lon)
            attached = nearest if distance <= 150 else None
        elif stop_index is not None:
            if isinstance(stop_index, bool) or not isinstance(stop_index, int) or not 0 <= stop_index < len(trail["stops"]):
                raise TrailError("请先选择一个站点")
            attached = stop_index
            stop = trail["stops"][attached]
            lat, lon = stop["lat"], stop["lon"]
        elif allow_unlocated:
            lat, lon, attached = None, None, None
        else:
            raise TrailError("请先选择一个站点")
        note = {"id": uuid.uuid4().hex, "by": author, "trip": trail_id,
                "lat": lat, "lon": lon, "stop_index": attached,
                "text": text.strip(), "at": datetime.now(timezone.utc).isoformat()}
        data = _load_notes()
        data["notes"].append(note)
        _write_json(NOTES_PATH, data)
        conn.commit()
        return note
    except (OSError, sqlite3.Error):
        raise TrailError("纸条保存失败，请检查数据目录") from None
    finally:
        if conn:
            conn.close()


def position_context(raw):
    if raw is None:
        return None
    lat, lon = _coordinates(raw)
    trail = get_trail()
    if not trail or raw.get("trail_id") != trail["id"]:
        return None
    distance, index = _nearest_stop(trail, lat, lon)
    nearby = [
        note for note in _load_notes()["notes"]
        if note.get("trip") == trail["id"]
        and not (note.get("lat") is None and note.get("lon") is None)
        and _distance(lat, lon, *_coordinates(note)) <= 200
    ]
    if distance > 400 and not nearby:
        return {"trail_id": trail["id"], "position": {"lat": lat, "lon": lon}, "hint": ""}
    parts = []
    if distance <= 400:
        stop = trail["stops"][index]
        title = re.sub(r"\s+", " ", trail["title"]).strip()
        name = re.sub(r"\s+", " ", stop["name"]).strip()
        parts.append(f"对方在共游线「{title}」第 {index + 1} 站「{name}」附近（约 {round(distance)} 米）")
    else:
        parts.append("对方附近有以前留下的纸条")
    if nearby:
        her = sum(note.get("by") == "her" for note in nearby)
        lynn = sum(note.get("by") == "lynn" for note in nearby)
        parts.append(f"200 米内有 {len(nearby)} 张以前的纸条（对方 {her} 张，你 {lynn} 张）")
    hint = "【共游】" + "；".join(parts) + "。想在这里留一句就用 trail action=note，留不留你自己看。"
    return {"trail_id": trail["id"], "position": {"lat": lat, "lon": lon}, "hint": hint}


def assistant_note(args, context):
    trail = get_trail()
    if not trail:
        raise TrailError("当前没有共游线路，请先询问用户要创建哪条线路")
    if not isinstance(context, dict) or context.get("trail_id") != trail["id"]:
        raise TrailError("只有本轮对话满足留纸条条件时才能留纸条")
    position = context.get("position")
    stop_index = None
    name = args.get("place_name")
    location_warning = ""
    if position is not None:
        name = ""
    elif name is None or name == "":
        name = ""
    elif not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
        name = ""
        location_warning = "地点信息无效，已将纸条保存在路上，暂无精确位置"
    else:
        name = name.strip()
    if not context.get("location_hint"):
        evidence = args.get("evidence")
        user_text = context.get("user_text") or ""
        if not isinstance(evidence, str) or not evidence.strip() or evidence not in user_text:
            raise TrailError("请先确认用户本轮主动说了自己在某地的活动")
        if name:
            if name not in evidence:
                name = ""
                location_warning = "地点与用户原话不符，已将纸条保存在路上，暂无精确位置"
        elif position is None and args.get("stop_index") is not None:
            supplied_index = args.get("stop_index")
            if (isinstance(supplied_index, bool) or not isinstance(supplied_index, int)
                    or not 0 <= supplied_index < len(trail["stops"])
                    or trail["stops"][supplied_index]["name"] not in evidence):
                location_warning = "无法确认所选站点，已将纸条保存在路上，暂无精确位置"
            else:
                stop_index = supplied_index
                location_warning = ""

    if position is None and name:
        normalized = "".join(name.split()).casefold()
        matches = [
            (index, "".join(stop["name"].split()).casefold())
            for index, stop in enumerate(trail["stops"])
        ]
        exact = [index for index, stop_name in matches if stop_name == normalized]
        partial = [index for index, stop_name in matches
                   if stop_name and (normalized in stop_name or stop_name in normalized)]
        if exact or partial:
            stop_index = (exact or partial)[0]
        else:
            city = trail.get("city") or _text(args.get("city"), 80)
            if not trail.get("city") and city not in (context.get("user_text") or ""):
                city = ""
            try:
                params = {"offset": 20, "page": 1, "extensions": "base"}
                if city:
                    params.update({"city": city, "citylimit": "true"})
                places = _search_places("/v3/place/text", params, name, limit=1)
            except TrailError as exc:
                logger.warning("共游纸条地点搜索失败：%s", exc)
                location_warning = "地点搜索失败，已将纸条保存在路上，暂无精确位置"
                places = []
            if places:
                place = places[0]
                position = {"lat": place["lat"], "lon": place["lon"]}
            elif not location_warning:
                location_warning = "没有找到地点，已将纸条保存在路上，暂无精确位置"
    if position is None and stop_index is None and not location_warning:
        location_warning = "没有确定地点，已将纸条保存在路上，暂无精确位置"
    note = create_note(trail["id"], args.get("text"), "lynn",
                       position=position, stop_index=stop_index, require_current=True,
                       allow_unlocated=True)
    attached = note["stop_index"]
    location = f"第 {attached + 1} 站「{trail['stops'][attached]['name']}」" if attached is not None else "路上"
    result = {"action": "note", "note_id": note["id"], "stop_index": attached,
              "location": location, "has_coordinates": note["lat"] is not None}
    if location_warning:
        result["location_warning"] = location_warning
    return result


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
            place = _resolve_place_name(name, city)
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
             "archived": False,
             "route": {"distance_m": sum(leg["distance_m"] for leg in legs),
                       "duration_s": sum(leg["duration_s"] for leg in legs), "legs": legs},
             "created_at": datetime.now(timezone.utc).isoformat()}
    _save(trail)
    return {"action": "plan", "trail_id": trail["id"], "title": title,
            "stops": resolved, "guide": guide,
            "distance_m": trail["route"]["distance_m"], "duration_s": trail["route"]["duration_s"]}


def execute(args, note_context=None):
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
    if action == "note":
        return assistant_note(args, note_context)
    if action == "journal":
        trail_id = args.get("trail_id")
        if trail_id is not None and (not isinstance(trail_id, str)
                                     or not re.fullmatch(r"[a-f0-9]{32}", trail_id)):
            raise TrailError("线路无效，请先确认线路")
        return append_assistant_journal(trail_id, args.get("text"))
    raise TrailError("不支持这个共游动作")
