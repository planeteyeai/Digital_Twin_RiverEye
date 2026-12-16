"""Mithi River Streams — chainage-wise (10 m) discharge for the joining streams / nallas of the Mithi.

Source: Digital _twin_kml/Mith_river_streams/*.kml  (one Placemark per stream; LineString or MultiGeometry; every line
digitised UPSTREAM -> DOWNSTREAM toward the Mithi). The first LineString of a Placemark is the stream's main line,
any further LineStrings are side branches.

GEOMETRY (real, from the KML)
  * every line of a stream is a SECTION: the main line and each branch, with its own length (geodesic / haversine)
    and its own 10 m chainage from its upstream end (0+000)
  * a branch joins where its DOWNSTREAM end touches the nearest other line (main line or another branch); from that
    chainage on, the branch's drained length is added to the line it joins
  * the stream AVERAGE = mean discharge over every 10 m station of all its sections (main line + all branches)

DISCHARGE (modelled — there is no gauge on these streams)
  Same rainfall-runoff equations and parameters as the Mithi river twin (live_data.compute_discharge):
      rain(t)          hourly Open-Meteo rain (ERA5 archive since 1 Jan 2021 + live forecast) — the Mithi twin's
                       own downloaded series, inverse-distance weighted from its sample points to the stream
      C(t)             runoff coefficient from antecedent wetness:  C_min + (C_max - C_min)(1 - exp(-API/API0))
      storm per km     rain x C x (catchment km2 per km of channel) / 3.6, through two linear reservoirs (k = 1 h)
      dry-weather flow (sewage / outfalls) per km with the diurnal pattern                       [ASSUMED magnitude]
      Q(x, t)          = drainage length upstream of x, L_up(x) in km  x  (storm + dry-weather flow per km)
  Travel time inside a <= 4 km stream is below the model's 1-hour step, so it is not routed; open-water evaporation
  of a narrow nalla is negligible and left out.
  "Main stream (Mithi River)" is a piece of the Mithi itself at Mahim, so its discharge is taken from the Mithi river
  twin at the nearest Mithi chainage (GloFAS inflow + routed per-km model).

CATCHMENT (the main assumption)
  By default each km of stream drains the same catchment per km as the Mithi twin (area_km2_per_km). If you know a
  stream's real catchment, put it in  streams_params.json  in the streams folder, e.g.
      {"catchment_km2": {"Upstream 07": 3.2, "Upstream 10": 1.8}, "area_km2_per_km": 2.5, "dwf_m3s_per_km": 0.05}
  catchment_km2 is spread over the stream's total length; the other keys override the Mithi defaults for all streams.

MEASURED
  There is no gauge on these streams, so no measured discharge is shown.

UNAVAILABLE
  Hours without downloaded rain (history year still downloading, live feed unreachable) are returned as null and drawn
  as gaps — never as 0 or as a made-up value.
"""
import csv
import glob
import json
import math
import os
import re
import threading
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta

from . import live_data
from .engine import EPOCH, iso_h, _ch_label, FORECAST_HOURS, MAX_HYDRO_POINTS, _utc_offset_h, LIVE_REFRESH_S

LIVE_REFRESH_MIN = LIVE_REFRESH_S / 60.0

HERE = os.path.dirname(__file__)
ROOT = os.path.dirname(HERE)
STREAMS_DIR_CANDIDATES = [os.path.join(ROOT, "Digital _twin_kml", "Mith_river_streams"),
                          os.path.join(ROOT, "Digital _twin_kml", "Mithi_river_streams")]
STEP_M = 10.0
# streams that are NOT joining streams and are left out of the module (the 0.365 km piece of the Mithi itself)
EXCLUDE_STREAMS = re.compile(r"main\s*stream|mithi\s*river", re.I)
# display names of the 10 joining streams (button / map / chart titles); the KML name ("Upstream 01" ...) stays the key for streams_params.json
STREAM_LABELS = {
    1: "CSMIA Runway / Kurla West Drain",
    2: "Kapadia Nagar / Kurla West Drain",
    3: "BKC East / Trade Centre Drain",
    4: "Kalina / Kolekalyan Nallah",
    5: "Chunabhatti / Everard Nagar Drain",
    6: "Vakola Nallah (Kherwadi / BKC)",
    7: "Dharavi Nallah (Sion\u2013Dharavi)",
    8: "Matunga Labour Camp / Dharavi Drain",
    9: "Bandra East / Kalanagar Nallah",
    10: "Mahim Nature Park / Dharavi West Nallah",
}
KNS = "{http://www.opengis.net/kml/2.2}"


def _hav(a, b):
    R = 6371008.8
    lo1, la1, lo2, la2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * R * math.asin(math.sqrt(h))


def _cum(line):
    c = [0.0]
    for i in range(len(line) - 1):
        c.append(c[-1] + _hav(line[i], line[i + 1]))
    return c


def _point_at(line, cum, s):
    if s <= 0:
        return line[0]
    if s >= cum[-1]:
        return line[-1]
    lo, hi = 0, len(cum) - 1
    while hi - lo > 1:
        m = (lo + hi) // 2
        if cum[m] <= s:
            lo = m
        else:
            hi = m
    f = (s - cum[lo]) / max(1e-9, cum[hi] - cum[lo])
    a, b = line[lo], line[hi]
    return (a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f)


def _nearest_on(line, cum, p):
    """(distance m, chainage m along line) of the point of `line` closest to p (segment projection)."""
    kx = 111320.0 * math.cos(math.radians(p[1]))
    ky = 110574.0
    best = (1e18, 0.0)
    for i in range(len(line) - 1):
        ax, ay = (line[i][0] - p[0]) * kx, (line[i][1] - p[1]) * ky
        bx, by = (line[i + 1][0] - p[0]) * kx, (line[i + 1][1] - p[1]) * ky
        dx, dy = bx - ax, by - ay
        L2 = dx * dx + dy * dy
        t = 0.0 if L2 <= 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / L2))
        x, y = ax + t * dx, ay + t * dy
        d = math.hypot(x, y)
        if d < best[0]:
            best = (d, cum[i] + t * (cum[i + 1] - cum[i]))
    return best


def streams_dir():
    for d in STREAMS_DIR_CANDIDATES:
        if os.path.isdir(d):
            return d
    return STREAMS_DIR_CANDIDATES[0]


def _kml_file():
    files = sorted(glob.glob(os.path.join(streams_dir(), "*.kml")))
    return files[0] if files else None


def parse_streams(path):
    root = ET.parse(path).getroot()
    out = []
    for k, pm in enumerate(root.iter(KNS + "Placemark")):
        parts = []
        for ls in pm.iter(KNS + "LineString"):
            ce = ls.find(KNS + "coordinates")
            if ce is None or not (ce.text or "").strip():
                continue
            pts = []
            for tok in ce.text.split():
                v = tok.split(",")
                try:
                    pts.append((float(v[0]), float(v[1])))
                except (ValueError, IndexError):
                    continue
            if len(pts) >= 2:
                parts.append(pts)
        if not parts:
            continue
        ne = pm.find(KNS + "name")
        name = (ne.text or "").strip() if ne is not None and ne.text else ""
        ext = {}
        for d in pm.iter(KNS + "Data"):
            v = d.find(KNS + "value")
            ext[d.get("name")] = (v.text or "").strip() if v is not None and v.text else ""
        name = name or ext.get("name") or ""
        if EXCLUDE_STREAMS.search(name):
            continue
        out.append({"kml_name": name, "parts": parts, "ext": ext})
    for i, s in enumerate(out):
        s["name"] = s["kml_name"] or f"Stream {i + 1}"
    return out


class Section:
    """One line of a stream: the main line (part 0) or a branch. Own 10 m chainage from its upstream end."""

    def __init__(self, stream, j, line):
        self.stream = stream
        self.j = j
        self.line = line
        self.cum = _cum(line)
        self.length_m = self.cum[-1]
        self.name = "Main line" if j == 0 else f"Branch {j}"
        n = int(math.floor(self.length_m / STEP_M + 1e-9))
        ch = [i * STEP_M for i in range(n + 1)]
        if self.length_m - ch[-1] > 0.5:
            ch.append(self.length_m)
        self.ch_m = ch
        self.pts = [_point_at(line, self.cum, c) for c in ch]
        self.labels = [_ch_label(c) for c in ch]
        self.joins = None          # (section j, chainage m on it, gap m) for branches
        self.l_up_m = []           # drainage length upstream of each station (own line + sections joined upstream)


class Stream:
    def __init__(self, idx, raw):
        self.idx = idx
        self.name = raw["name"]
        self.kml_name = raw["kml_name"]
        self.ext = raw["ext"]
        self.parts = raw["parts"]
        _m = re.search(r"(\d+)\s*$", self.name)
        self.no = int(_m.group(1)) if _m else idx + 1
        self.label = STREAM_LABELS.get(self.no, self.name)
        self.is_mithi = "mithi" in self.name.lower() and "main" in self.name.lower()
        self.sections = [Section(self, j, p) for j, p in enumerate(self.parts)]
        self.main = self.parts[0]
        self.length_m = self.sections[0].length_m
        self.total_length_m = sum(s.length_m for s in self.sections)
        # each branch joins where its DOWNSTREAM end touches the nearest other line (main line or another branch)
        for sec in self.sections[1:]:
            end = sec.line[-1]
            best = None
            for o in self.sections:
                if o is sec:
                    continue
                d, s = _nearest_on(o.line, o.cum, end)
                if best is None or d < best[0]:
                    best = (d, o.j, s)
            sec.joins = (best[1], best[2], best[0])
        # drained length of each section = own length + everything that joins it (recursively)
        drained = {}

        def drain(j, guard=()):
            if j in drained:
                return drained[j]
            tot = self.sections[j].length_m
            for o in self.sections[1:]:
                if o.joins and o.joins[0] == j and o.j not in guard:
                    tot += drain(o.j, guard + (j,))
            drained[j] = tot
            return tot
        for sec in self.sections:
            drain(sec.j)
        for sec in self.sections:
            feeders = [(o.joins[1], drained[o.j]) for o in self.sections[1:] if o.joins and o.joins[0] == sec.j]
            sec.l_up_m = [c + sum(L for s_, L in feeders if s_ <= c + 1e-6) for c in sec.ch_m]
        self.n_chainages = sum(len(s.ch_m) for s in self.sections)
        lons = [p[0] for pp in self.parts for p in pp]
        lats = [p[1] for pp in self.parts for p in pp]
        self.centroid = (sum(lons) / len(lons), sum(lats) / len(lats))
        self.outlet = self.main[-1]
        # kept for compatibility: main-line stations
        m = self.sections[0]
        self.ch_m, self.pts, self.labels, self.l_up_m = m.ch_m, m.pts, m.labels, m.l_up_m

    def section_info(self, sec):
        d = {"j": sec.j, "name": sec.name, "length_m": round(sec.length_m, 1), "n_chainages": len(sec.ch_m),
             "first": sec.labels[0], "last": sec.labels[-1]}
        if sec.joins:
            d["joins"] = {"section": self.sections[sec.joins[0]].name, "at_m": round(sec.joins[1], 1),
                          "at_label": _ch_label(sec.joins[1]), "gap_m": round(sec.joins[2], 1)}
        return d

    def info(self, geometry=False):
        d = {"idx": self.idx, "name": self.name, "no": "%02d" % self.no, "label": self.label, "name_from_kml": bool(self.kml_name),
             "length_m": round(self.length_m, 1), "total_length_m": round(self.total_length_m, 1),
             "n_sections": len(self.sections), "n_branches": len(self.sections) - 1,
             "n_chainages": self.n_chainages, "step_m": STEP_M,
             "sections": [self.section_info(s) for s in self.sections],
             "joins": self.ext.get("joins") or None,
             "kml_main_length_km": self.ext.get("main_branch_length_km"),
             "kml_total_length_km": self.ext.get("total_length_km"),
             "outlet": [round(self.outlet[0], 6), round(self.outlet[1], 6)],
             "source": "mithi_twin" if self.is_mithi else "stream_model"}
        if geometry:
            d["parts"] = [[[round(x, 6), round(y, 6)] for x, y in p] for p in self.parts]
        return d


class StreamsModel:
    """All streams of the KML, driven by the Mithi river twin's live rain + model parameters."""

    def __init__(self, mithi_engine):
        self.eng = mithi_engine
        self.path = _kml_file()
        self.streams = []
        self.error = None
        self._lock = threading.Lock()
        self._unit = {}          # (stream idx, ld id) -> per-km series
        self._ld_id = None
        self._measured = {}
        if not self.path:
            self.error = f"no KML found in {streams_dir()}"
            return
        try:
            self.streams = [Stream(i, r) for i, r in enumerate(parse_streams(self.path))]
        except Exception as e:
            self.error = f"could not read {os.path.basename(self.path)}: {e}"
        if self.eng is not None:
            r = self.eng.river
            for s in self.streams:
                if s.is_mithi:
                    for sec in s.sections:
                        sec.mithi_cells = [min(range(r.n_cells),
                                               key=lambda i: (r.lon[i] - p[0]) ** 2 + (r.lat[i] - p[1]) ** 2)
                                           for p in sec.pts]

    # ---------------------------------------------------------------- availability
    def status(self):
        e = self.eng
        if e is None:
            return {"rain": "unavailable", "note": "the Mithi river twin is not loaded, so there is no rain input"}
        live = e.live_raw is not None
        st = e.live_status or {}
        src = (st.get("sources") or {}) if live else {}
        return {"rain": "live" if live else "unavailable",
                "mode": st.get("mode"), "fetched_at": st.get("fetched_at"),
                "archive": src.get("archive"), "forecast": src.get("forecast"),
                "history_years_missing": src.get("history_years_missing") or [],
                "note": st.get("note")}

    def _valid_hour(self, h):
        """True if real rain exists for hour h (else the modelled discharge is 'unavailable')."""
        e = self.eng
        if e is None or e.live_raw is None:
            return False
        miss = set((e.live_status.get("sources") or {}).get("history_years_missing") or [])
        if miss and (EPOCH + timedelta(hours=h)).year in miss:
            return False
        ld = e.ld
        fc_end = ld.now_idx + live_data.FORECAST_DAYS * 24 - 1
        return 0 <= h <= fc_end

    # ---------------------------------------------------------------- model
    def _unit_series(self, s):
        """storm + dry-weather discharge per km of upstream channel (m3/s per km), hourly since EPOCH."""
        self._stream_params()        # reload streams_params.json if it changed (clears the cache)
        e = self.eng
        ld = e.ld
        key = (s.idx, id(ld))
        with self._lock:
            if id(ld) != self._ld_id:
                self._unit, self._ld_id = {}, id(ld)
            if key in self._unit:
                return self._unit[key]
        p = live_data.merged_params(e.river.params)
        sp_over, area_src = self._stream_params(), "Mithi twin default (area per km of channel)"
        for kk in ("area_km2_per_km", "runoff_c_min", "runoff_c_max", "api0_mm", "reservoir_k_h", "dwf_m3s_per_km"):
            if isinstance(sp_over.get(kk), (int, float)):
                p[kk] = float(sp_over[kk])
                if kk == "area_km2_per_km":
                    area_src = "streams_params.json (all streams)"
        cat = (sp_over.get("catchment_km2") or {}).get(s.name)
        if isinstance(cat, (int, float)) and cat > 0:
            p["area_km2_per_km"] = float(cat) / max(0.01, s.total_length_m / 1000.0)
            area_src = f"streams_params.json: catchment {cat} km2 for this stream"
        r = e.river
        # inverse-distance weights of the Mithi twin's weather sample points -> this stream
        sp = [(r.lon[i], r.lat[i]) for i in ld.sample_i]
        ds = [max(50.0, _hav(s.centroid, q)) for q in sp]
        w = [1.0 / d ** 2 for d in ds]
        sw = sum(w)
        w = [x / sw for x in w]
        n_h = ld.n_h
        rain = [sum(w[l] * ld.rain[l][h] for l in range(len(w))) for h in range(n_h)]
        et0 = [sum(w[l] * ld.et0[l][h] for l in range(len(w))) for h in range(n_h)]
        c_min, c_max, api0 = p["runoff_c_min"], p["runoff_c_max"], p["api0_mm"]
        a, storm = 0.0, []
        for h in range(n_h):
            decay = max(0.90, 1.0 - live_data.API_DECAY_H - 0.0125 * et0[h])
            a = a * decay + rain[h]
            cr = c_min + (c_max - c_min) * (1 - math.exp(-a / api0))
            storm.append(rain[h] * cr * p["area_km2_per_km"] * 0.27778)
        storm = live_data._reservoir(live_data._reservoir(storm, p["reservoir_k_h"]), p["reservoir_k_h"])
        off = _utc_offset_h(s.centroid[0], s.centroid[1])
        dwf = [p["dwf_m3s_per_km"] * live_data.DWF_SHAPE[int((h + off) % 24)] for h in range(n_h)]
        u = {"storm": storm, "dwf": dwf, "rain": rain,
             "weights": [{"lon": round(q[0], 5), "lat": round(q[1], 5), "dist_m": round(d), "w": round(x, 3)}
                         for q, d, x in zip(sp, ds, w)],
             "params": dict({k: round(p[k], 4) for k in ("area_km2_per_km", "runoff_c_min", "runoff_c_max", "api0_mm",
                                                         "reservoir_k_h", "dwf_m3s_per_km")},
                            catchment_km2=round(p["area_km2_per_km"] * s.total_length_m / 1000.0, 3),
                            area_source=area_src)}
        with self._lock:
            self._unit[key] = u
        return u

    def q(self, s, sec, k, h):
        """modelled discharge (m3/s) at station k of section `sec` of stream s, hour h; None = no rain data."""
        if not self._valid_hour(h):
            return None
        if s.is_mithi:
            return self.eng._q_cell_h(sec.mithi_cells[k], h)
        u = self._unit_series(s)
        return sec.l_up_m[k] / 1000.0 * (u["storm"][h] + u["dwf"][h])

    def _secs(self, s, which):
        if which in (None, "", "all"):
            return list(s.sections)
        j = int(which)
        if not (0 <= j < len(s.sections)):
            raise ValueError(f"section must be all or 0..{len(s.sections) - 1}")
        return [s.sections[j]]

    def q_avg(self, s, secs, h, max_cells=None):
        """AVERAGE discharge over every 10 m station of the given sections (main line + branches), hour h."""
        if not self._valid_hour(h):
            return None
        if s.is_mithi:
            cells = [c for sec in secs for c in sec.mithi_cells]
            if max_cells and len(cells) > max_cells:
                cells = cells[::int(math.ceil(len(cells) / max_cells))]
            return sum(self.eng._q_cell_h(c, h) for c in cells) / len(cells)
        u = self._unit_series(s)
        return self._mean_lup_km(secs) * (u["storm"][h] + u["dwf"][h])

    @staticmethod
    def _mean_lup_km(secs):
        v = [x for sec in secs for x in sec.l_up_m]
        return sum(v) / len(v) / 1000.0

    def rain(self, s, h):
        """rain at the stream (mm in hour h), None if not downloaded."""
        if not self._valid_hour(h):
            return None
        return self._unit_series(s)["rain"][h]

    def temp(self, h):
        if not self._valid_hour(h):
            return None
        t = self.eng.ld.temp
        return t[h] if 0 <= h < len(t) else None

    def now_idx(self, dt=None):
        return self.eng.idx_for(dt)

    def _stream_params(self):
        f = os.path.join(streams_dir(), "streams_params.json")
        try:
            mt = os.path.getmtime(f)
        except OSError:
            return {}
        if getattr(self, "_sp_mt", None) != mt:
            try:
                with open(f, encoding="utf-8") as fh:
                    self._sp = json.load(fh)
            except Exception:
                self._sp = {}
            self._sp_mt = mt
            with self._lock:
                self._unit = {}          # parameters changed -> recompute
        return self._sp or {}

    # ---------------------------------------------------------------- API payloads
    def list_payload(self):
        return {"kml": os.path.relpath(self.path, ROOT) if self.path else None, "error": self.error,
                "n_streams": len(self.streams), "status": self.status(),
                "streams": [s.info(geometry=True) for s in self.streams],
                "method": __doc__}

    def _get(self, idx):
        idx = int(idx)
        if not (0 <= idx < len(self.streams)):
            raise ValueError(f"stream must be 0..{len(self.streams) - 1}")
        return self.streams[idx]

    def _data_type(self, s):
        if self.eng is None or self.eng.live_raw is None:
            return "UNAVAILABLE"
        return "MODELLED (Mithi river twin)" if s.is_mithi else "MODELLED (rainfall-runoff from live rain)"

    def live(self, idx, section="all", dt=None):
        """Live numbers for the selected stream: average discharge (all sections incl. branches, or one section),
        discharge of every section, rain / temperature now, and when it was updated."""
        s = self._get(idx)
        secs = self._secs(s, section)
        now = self.now_idx(dt)

        def rsum(a, b):
            v = [self.rain(s, h) for h in range(a, b + 1)]
            return None if any(x is None for x in v) else round(sum(v), 2)
        per = []
        for sec in s.sections:
            per.append({"j": sec.j, "name": sec.name, "length_m": round(sec.length_m, 1),
                        "n_chainages": len(sec.ch_m),
                        "q_avg_now": _r(self.q_avg(s, [sec], now)),
                        "q_end_now": _r(self.q(s, sec, len(sec.ch_m) - 1, now))})
        fc = [self.q_avg(s, secs, now + j) for j in range(1, 25)]
        fcv = [v for v in fc if v is not None]
        st = self.status()
        u = None if s.is_mithi or self.eng is None or self.eng.live_raw is None else self._unit_series(s)
        mm = self.minmax(s, secs, now, now)
        qa_all, n_all = self.all_streams_avg(now)
        return {"q_all_streams_avg_now": _r(qa_all), "n_chainages_all_streams": n_all, "n_streams": len(self.streams),
                "stream": s.info(), "section": section if section not in (None, "") else "all",
                "minmax_now": mm,
                "n_chainages_used": sum(len(x.ch_m) for x in secs),
                "q_avg_now": _r(self.q_avg(s, secs, now)),
                "q_avg_peak24": _r(max(fcv)) if fcv else None,
                "q_outfall_now": _r(self.q(s, s.sections[0], len(s.sections[0].ch_m) - 1, now)),
                "sections": per,
                "rain_now_mm": _r(self.rain(s, now), 2), "rain_past24_mm": rsum(now - 23, now),
                "rain_next24_mm": rsum(now + 1, now + 24),
                "temp_now_c": _r(self.temp(now), 1),
                "model_hour": iso_h(now), "rain_fetched_at": st.get("fetched_at"),
                "refresh_every_min": round(LIVE_REFRESH_MIN),
                "data_type": self._data_type(s), "status": st,
                "params": u["params"] if u else None,
                "catchment_km2": u["params"]["catchment_km2"] if u else None,
                "catchment_source": u["params"]["area_source"] if u else None}

    def all_streams_avg(self, h):
        """AVERAGE discharge over every 10 m chainage of every stream (all sections), hour h; (avg, n_chainages)."""
        if not self._valid_hour(h):
            return None, sum(len(sec.ch_m) for s in self.streams for sec in s.sections)
        tot = n = 0
        for s in self.streams:
            for sec in s.sections:
                for k in range(len(sec.ch_m)):
                    tot += self.q(s, sec, k, h)
                    n += 1
        return (tot / n if n else None), n

    def minmax(self, s, secs, h0, h1):
        """minimum and maximum discharge over every 10 m station of `secs` and every hour h0..h1, with the
        chainage and the time where each occurs. status = 'ok' | 'partial' | 'unavailable' (no rain data)."""
        lo = hi = None
        n_ok = n_all = 0
        for h in range(max(0, h0), h1 + 1):
            for sec in secs:
                for k in range(len(sec.ch_m)):
                    n_all += 1
                    v = self.q(s, sec, k, h)
                    if v is None:
                        continue
                    n_ok += 1
                    if lo is None or v < lo[0]:
                        lo = (v, sec, k, h)
                    if hi is None or v > hi[0]:
                        hi = (v, sec, k, h)
        pack = lambda t: None if t is None else {"q": _r(t[0]), "section": t[1].name, "chainage": t[1].labels[t[2]],
                                                  "ch_m": round(t[1].ch_m[t[2]], 1), "time": iso_h(t[3])}
        return {"from": iso_h(max(0, h0)), "to": iso_h(h1), "min": pack(lo), "max": pack(hi),
                "status": "unavailable" if n_ok == 0 else ("partial" if n_ok < n_all else "ok"),
                "values_used": n_ok, "values_total": n_all}

    def series(self, idx, section="all", dt=None, hours=72, fc_hours=24, agg=None, tz_min=330, year=None):
        """AVERAGE discharge (selected sections) + rain at the stream: history and forecast.
        agg=daily -> one point per local day: mean discharge, total rain."""
        s = self._get(idx)
        secs = self._secs(s, section)
        now = self.now_idx(dt)
        daily = agg == "daily"
        tzd = timedelta(minutes=int(tz_min or 0))
        lday = lambda h: (EPOCH + timedelta(hours=h) + tzd).date()
        hi = now
        if year:
            # calendar year in local time: 1 Jan 00:00 -> 31 Dec 23:00 (or now)
            y = int(year)
            y0 = datetime(y, 1, 1, tzinfo=timezone.utc) - tzd
            y1 = datetime(y + 1, 1, 1, tzinfo=timezone.utc) - tzd
            lo = max(0, int((y0 - EPOCH).total_seconds() // 3600))
            hi = min(now, int((y1 - EPOCH).total_seconds() // 3600) - 1)
            if hi < lo:
                return {"stream": s.info(), "section": section or "all", "agg": "daily" if daily else "hourly",
                        "step_h": 24, "hours": 0, "times": [], "q": [], "rain": [],
                        "forecast": {"times": [], "q": [], "rain": []}, "unavailable_hours": 0,
                        "year": y, "model_hour": iso_h(now), "data_type": self._data_type(s)}
            hours = hi - lo + 1
        else:
            hours = max(6, min(int(hours), now + 1))
            lo = now - hours + 1
        if daily:
            for _ in range(24):
                if lo > 0 and lday(lo - 1) == lday(lo):
                    lo -= 1
                else:
                    break
        hours = hi - lo + 1
        mc = None if hours <= 24 * 31 else max(4, 600_000 // hours)
        qh = [self.q_avg(s, secs, h, max_cells=mc) for h in range(lo, hi + 1)]
        rh = [self.rain(s, h) for h in range(lo, hi + 1)]
        times, q, rain = [], [], []
        if daily:
            bins = []
            for j in range(hours):
                d = lday(lo + j)
                if not bins or bins[-1][0] != d:
                    bins.append([d, j, j + 1])
                else:
                    bins[-1][2] = j + 1
            for d, b0, b1 in bins:
                v = [x for x in qh[b0:b1] if x is not None]
                rv = [x for x in rh[b0:b1] if x is not None]
                times.append(d.isoformat())
                q.append(_r(sum(v) / len(v)) if v else None)
                rain.append(round(sum(rv), 2) if rv else None)
            step = 24
        else:
            step = max(1, int(math.ceil(hours / MAX_HYDRO_POINTS)))
            for b0 in range(0, hours, step):
                v = [x for x in qh[b0:b0 + step] if x is not None]
                rv = [x for x in rh[b0:b0 + step] if x is not None]
                times.append(iso_h(lo + b0))
                q.append(_r(max(v) if step > 1 else v[0]) if v else None)
                rain.append(round(sum(rv), 2) if rv else None)
        fh = max(0, min(FORECAST_HOURS, int(fc_hours))) if hi == now else 0
        fct = [iso_h(now + j) for j in range(1, fh + 1)]
        fcq = [_r(self.q_avg(s, secs, now + j)) for j in range(1, fh + 1)]
        fcr = [_r(self.rain(s, now + j), 2) for j in range(1, fh + 1)]
        if daily and fh:
            # forecast as days too: mean discharge, total rain of the forecast hours of each local day
            dt_, dq, dr = [], [], []
            for j in range(fh):
                d = lday(now + 1 + j).isoformat()
                if not dt_ or dt_[-1] != d:
                    dt_.append(d); dq.append([]); dr.append([])
                if fcq[j] is not None: dq[-1].append(fcq[j])
                if fcr[j] is not None: dr[-1].append(fcr[j])
            fct = dt_
            fcq = [_r(sum(v) / len(v)) if v else None for v in dq]
            fcr = [round(sum(v), 2) if v else None for v in dr]
        return {"stream": s.info(), "section": section if section not in (None, "") else "all",
                "year": int(year) if year else None,
                "agg": "daily" if daily else "hourly", "step_h": step, "hours": hours,
                "times": times, "q": q, "rain": rain,
                "forecast": {"times": fct, "q": fcq, "rain": fcr},
                "unavailable_hours": sum(1 for v in qh if v is None),
                "model_hour": iso_h(now), "data_type": self._data_type(s)}

    def _prow(self, s, sec, k, now):
        fc = [self.q(s, sec, k, now + j) for j in range(1, 25)]
        fcv = [v for v in fc if v is not None]
        return {"ch_m": round(sec.ch_m[k], 1), "label": sec.labels[k], "l_up_m": round(sec.l_up_m[k], 1),
                "q_now": _r(self.q(s, sec, k, now)), "q_24": _r(fc[-1]),
                "q_peak24": _r(max(fcv)) if fcv else None}

    def profile(self, idx, dt=None):
        """discharge now at every 10 m station of every section (main line and each branch, own chainage)."""
        s = self._get(idx)
        now = self.now_idx(dt)
        out = []
        for sec in s.sections:
            out.append({"j": sec.j, "name": sec.name, "length_m": round(sec.length_m, 1),
                        "rows": [self._prow(s, sec, k, now) for k in range(len(sec.ch_m))]})
        return {"stream": s.info(), "model_hour": iso_h(now), "sections": out, "data_type": self._data_type(s)}



def _r(v, nd=4):
    return None if v is None else round(v, nd)
