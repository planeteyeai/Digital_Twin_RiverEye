"""Mula–Mutha Streams — chainage-wise (10 m) discharge for the 19 streams joining the Mula–Mutha in Pune.

Source: Digital _twin_kml/Mula_mutha_streams/*.kml  (MERIT Hydro v1.0.1 drainage lines, one Placemark per stream,
"Upstream 01" ... "Upstream 19"; MultiGeometry, first LineString = main line, the rest = branches; every line runs
UPSTREAM -> DOWNSTREAM). Stream names and numbers are used exactly as written in the KML.

This module is separate from the Mithi River Streams module (streams.py). It reuses that module's geometry and
chart code by subclassing and changes nothing in it.

GEOMETRY (from the KML)
  * lengths are haversine; each line has its own 10 m chainage from its upstream end (0+000)
  * a branch joins the line that its downstream end touches (the main line wins a tie)
  * MERIT Hydro lines come from a ~90 m terrain model: they are not surveyed nalla alignments

DISCHARGE (modelled — there is no gauge on these streams)
      A              catchment of the stream = upa_at_confluence_km2 from the KML
      rain(t)        hourly Open-Meteo rain (ERA5 archive + forecast): the Mula–Mutha twin's own downloaded series,
                     inverse-distance weighted from its sample points to the stream
      C(t)           runoff coefficient from antecedent wetness:  C_min + (C_max - C_min)(1 - exp(-API/API0))
      storm(x, t)    rain x C x A x (L_up(x) / L_total) / 3.6, through two linear reservoirs
      dry(x, t)      L_up(x) in km x dry-weather inflow per km, with the diurnal pattern      [ASSUMED magnitude]
      Q(x, t)      = storm(x, t) + dry(x, t)
  L_up(x) = channel length draining to x. C_min, C_max, API0, reservoir k and the dry-weather inflow are the
  Mula–Mutha river twin's parameters.

LIMITS
  * the split of A along the chainage (in proportion to channel length) is an assumption; only the total at the
    confluence is anchored to the KML
  * streams flagged cut_by_aoi_edge continue above the mapped area, so their upper chainages are under-estimated
  * dam releases and travel time are not modelled. This matters most for large catchments (Upstream 01)
  * hours without downloaded rain are returned as null and drawn as gaps

OPTIONAL OVERRIDES  (streams_params.json in the Mula_mutha_streams folder), e.g.
      {"catchment_km2": {"Upstream 01": 120}, "dwf_m3s_per_km": 0.05, "runoff_c_max": 0.8}
"""
import glob
import json
import math
import os
import re
import time

from . import live_data
from .engine import _utc_offset_h
from .streams import StreamsModel, Stream, parse_streams, _hav, _nearest_on, _r, ROOT

STREAMS_DIR = os.path.join(ROOT, "Digital _twin_kml", "Mula_mutha_streams")
RIVER_KEY = "mula_mutha_live"
LARGE_CATCHMENT_KM2 = 100.0     # above this, the no-routing / no-dam model gets an explicit warning
TIE_M = 1.0


def _num(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


class MulaStream(Stream):
    def __init__(self, idx, raw):
        super().__init__(idx, raw)
        m = re.search(r"(\d+)\s*$", self.name)
        self.no = int(m.group(1)) if m else idx + 1
        self.label = self.name                      # original KML name, no relabelling
        self.is_mithi = False
        self.catchment_km2 = _num(self.ext.get("upa_at_confluence_km2"))
        self.cut_by_edge = str(self.ext.get("cut_by_aoi_edge", "")).lower() == "true"
        self._connect()

    def _connect(self):
        """branch topology -> drained length at every 10 m station (replaces the parent's result).

        Where two branches end at one point on the main line, the parent's rule can join them to each other
        (distances differ only by float noise), so the main line wins any tie within TIE_M."""
        secs = self.sections
        for sec in secs[1:]:
            cand = []
            for o in secs:
                if o is not sec:
                    d, s = _nearest_on(o.line, o.cum, sec.line[-1])
                    cand.append((d, o.j, s))
            dmin = min(c[0] for c in cand)
            d, j, s = min((c for c in cand if c[0] <= dmin + TIE_M), key=lambda c: c[1])
            sec.joins = (j, s, d)

        drained = {}

        def drain(j, seen=()):
            if j in seen:
                raise ValueError(f"{self.name}: branches join each other in a loop, check the KML")
            if j not in drained:
                drained[j] = secs[j].length_m + sum(drain(o.j, seen + (j,)) for o in secs[1:] if o.joins[0] == j)
            return drained[j]

        for sec in secs:
            feeders = [(o.joins[1], drain(o.j)) for o in secs[1:] if o.joins[0] == sec.j]
            sec.l_up_m = [c + sum(L for at, L in feeders if at <= c + 1e-6) for c in sec.ch_m]
        unreached = [o.name for o in secs[1:] if o.j not in drained]
        if unreached:
            raise ValueError(f"{self.name}: {', '.join(unreached)} do not reach the main line, check the KML")
        self.l_up_m = secs[0].l_up_m

    def warnings(self, catchment):
        w = []
        if catchment and catchment >= LARGE_CATCHMENT_KM2:
            w.append(f"{self.name} has a {catchment:.0f} km² catchment. Dam releases and travel time are not modelled, "
                     "so its discharge is a rainfall-only estimate and can differ greatly from the real flow.")
        if self.cut_by_edge:
            w.append("The KML marks this stream as cut by the edge of the mapped area: it continues upstream, so "
                     "discharge at the upper chainages is under-estimated.")
        return w

    def info(self, geometry=False):
        d = super().info(geometry)
        d.update(catchment_km2=self.catchment_km2, cut_by_aoi_edge=self.cut_by_edge,
                 confluence_chainage_km=_num(self.ext.get("chainage_km")),
                 source="stream_model")
        return d


class MulaStreamsModel(StreamsModel):
    """All streams of the Mula–Mutha KML, driven by the Mula–Mutha river twin's rain + model parameters."""

    def __init__(self, mula_engine):           # deliberately not calling super(): different folder and river
        import threading
        self.eng = mula_engine
        files = sorted(glob.glob(os.path.join(STREAMS_DIR, "*.kml")))
        self.path = files[0] if files else None
        self.streams = []
        self.error = None
        self._lock = threading.Lock()
        self._unit = {}
        self._ld_id = None
        self._measured = {}
        self._sp, self._sp_mt, self._sp_checked = {}, None, 0.0
        if not self.path:
            self.error = f"no KML found in {STREAMS_DIR}"
            return
        try:
            raws = parse_streams(self.path)
            raws.sort(key=lambda r: [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", r["name"])])
            self.streams = [MulaStream(i, r) for i, r in enumerate(raws)]
        except Exception as e:
            self.error = f"could not read {os.path.basename(self.path)}: {e}"

    def status(self):
        st = super().status()
        if self.eng is None:
            st["note"] = "the Mula–Mutha river twin is not loaded, so there is no rain input"
        return st

    def _stream_params(self):
        t = time.monotonic()
        if t - self._sp_checked < 2.0:          # called for every station: look at the file at most every 2 s
            return self._sp
        self._sp_checked = t
        f = os.path.join(STREAMS_DIR, "streams_params.json")
        try:
            mt = os.path.getmtime(f)
        except OSError:
            mt = None
        if mt != self._sp_mt:
            sp = {}
            if mt is not None:
                try:
                    with open(f, encoding="utf-8") as fh:
                        sp = json.load(fh)
                except Exception:
                    sp = {}
            self._sp, self._sp_mt = (sp if isinstance(sp, dict) else {}), mt
            with self._lock:
                self._unit = {}
        return self._sp

    def _catchment(self, s):
        v = _num((self._stream_params().get("catchment_km2") or {}).get(s.name))
        if v and v > 0:
            return v, "streams_params.json"
        if s.catchment_km2 and s.catchment_km2 > 0:
            return s.catchment_km2, "KML upa_at_confluence_km2 (MERIT Hydro)"
        return None, "missing in the KML"

    def _unit_series(self, s):
        """storm + dry-weather discharge per km of upstream channel (m3/s per km), hourly since EPOCH."""
        over = self._stream_params()
        ld = self.eng.ld
        key = (s.idx, id(ld))
        with self._lock:
            if id(ld) != self._ld_id:
                self._unit, self._ld_id = {}, id(ld)
            if key in self._unit:
                return self._unit[key]
        p = live_data.merged_params(self.eng.river.params)
        for kk in ("runoff_c_min", "runoff_c_max", "api0_mm", "reservoir_k_h", "dwf_m3s_per_km"):
            if _num(over.get(kk)) is not None:
                p[kk] = float(over[kk])
        catchment, area_src = self._catchment(s)
        total_km = s.total_length_m / 1000.0
        area_per_km = catchment / total_km
        r = self.eng.river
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
            a = a * max(0.90, 1.0 - live_data.API_DECAY_H - 0.0125 * et0[h]) + rain[h]
            cr = c_min + (c_max - c_min) * (1 - math.exp(-a / api0))
            storm.append(rain[h] * cr * area_per_km * 0.27778)
        storm = live_data._reservoir(live_data._reservoir(storm, p["reservoir_k_h"]), p["reservoir_k_h"])
        off = _utc_offset_h(s.centroid[0], s.centroid[1])
        dwf = [p["dwf_m3s_per_km"] * live_data.DWF_SHAPE[int((h + off) % 24)] for h in range(n_h)]
        u = {"storm": storm, "dwf": dwf, "rain": rain,
             "params": {"catchment_km2": round(catchment, 3), "area_source": area_src,
                        "area_km2_per_km": round(area_per_km, 4),
                        **{k: round(p[k], 4) for k in ("runoff_c_min", "runoff_c_max", "api0_mm",
                                                      "reservoir_k_h", "dwf_m3s_per_km")}}}
        with self._lock:
            self._unit[key] = u
        return u

    def q(self, s, sec, k, h):
        if self._catchment(s)[0] is None:       # no catchment -> unavailable, never a guessed value
            return None
        return super().q(s, sec, k, h)

    def q_avg(self, s, secs, h, max_cells=None):
        if self._catchment(s)[0] is None:
            return None
        return super().q_avg(s, secs, h, max_cells)

    def all_streams_avg(self, h):
        """all-stream average from the per-stream means (same value as looping over every station, much faster)."""
        tot = n = 0
        for s in self.streams:
            k = sum(len(x.ch_m) for x in s.sections)
            v = self.q_avg(s, s.sections, h)
            if v is not None:
                tot += v * k
                n += k
        return (tot / n if n else None), n

    def list_payload(self):
        d = super().list_payload()
        d["method"] = __doc__
        return d

    def live(self, idx, section="all", dt=None):
        d = super().live(idx, section, dt)
        s = self._get(idx)
        catchment, src = self._catchment(s)
        now = self.now_idx(dt)
        split = {"q_outfall_storm_now": None, "q_outfall_dry_now": None}
        if catchment and self._valid_hour(now):
            u = self._unit_series(s)
            km = s.sections[0].l_up_m[-1] / 1000.0
            split = {"q_outfall_storm_now": _r(km * u["storm"][now]), "q_outfall_dry_now": _r(km * u["dwf"][now])}
        d.update(split, catchment_km2=catchment, catchment_source=src, warnings=[])
        return d
