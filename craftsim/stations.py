"""Weigh stations with independent disks + offline write/replay.

Interval rule: a bag qualifies iff the authoritative reading is an integer in
the order's inclusive [low_g, high_g] interval, and every bag in the order is
qualified before a box may be dispatched.

Offline semantics
-----------------
A station may *write* a reading while offline (it has its own disk).  That
reading is `recorded=False`: physically real, but not surfaced to the workbench,
so it cannot qualify a bag for shipment until the station is back online and
`replay_offline_readings()` has run.  Replay is idempotent.
"""

from __future__ import annotations

from typing import Dict, List, Optional

from .clock import Clock, IdAllocator
from .model import Bag, WeighReading, to_jsonable
from .store import DiskStore

VERDICT = "pass"
VERDICT_OUT = "out_of_range"
VERDICT_UNKNOWN = "unknown_bag"


class WeighStation:
    """One bench-side scale.  Owns its own disk; can be offline."""

    def __init__(self, station_id: str, root: str, clock: Clock, ids: IdAllocator,
                 low_g: int, high_g: int, live: bool = True):
        self.station_id = station_id
        self.disk = DiskStore(root)
        self.clock = clock
        self.ids = ids
        self.low_g = int(low_g)
        self.high_g = int(high_g)
        self.live = live
        self._known: Dict[str, Bag] = {}
        self._readings: List[WeighReading] = []
        self._boot()

    # ------------------------------------------------- boot / offline
    def _boot(self) -> None:
        if not self.disk.exists("meta"):
            self.disk.write("meta", {
                "station_id": self.station_id,
                "low_g": self.low_g, "high_g": self.high_g,
                "boot_count": 1,
            })
        else:
            meta = self.disk.read("meta")
            meta["boot_count"] = int(meta.get("boot_count", 0)) + 1
            self.disk.write("meta", meta)
        self._surfaced = set()
        self._readings = []
        for name in self.disk.list_names():
            if not name.startswith("reading_"):
                continue
            raw = self.disk.read(name)
            if raw.get("kind") == "reading":
                r = WeighReading(**raw["payload"])
                self._readings.append(r)
                if r.recorded:
                    self._surfaced.add(r.reading_id)

    def go_offline(self) -> None:
        self.live = False

    def go_online(self) -> None:
        """Reconnect.  Does NOT auto-surface offline writes: replay is explicit."""
        self.live = True

    def is_online(self) -> bool:
        return self.live

    def pending_surfacing(self) -> List[WeighReading]:
        return [r for r in self._readings if r.reading_id not in self._surfaced]

    # ------------------------------------------------- catalogue
    def remember_bag(self, bag: Bag) -> None:
        self._known[bag.bag_id] = bag
        self.disk.write(f"bag_{bag.bag_id}", {"kind": "bag", "payload": to_jsonable(bag)})

    def known_bag(self, bag_id: str) -> Optional[Bag]:
        if bag_id in self._known:
            return self._known[bag_id]
        raw = self.disk.read(f"bag_{bag_id}")
        if raw:
            b = Bag(**raw["payload"])
            self._known[bag_id] = b
            return b
        return None

    # ------------------------------------------------- weighing
    def weigh(self, bag_id: str, grams: int, seq: Optional[int] = None,
              at: str = "") -> WeighReading:
        """Record a physical weighing.  Allowed online or offline.

        Online -> surfaced immediately.  Offline -> disk only (recorded=False).
        """
        if isinstance(grams, bool) or not isinstance(grams, int):
            raise ValueError(f"weight must be an integer gram value, got {grams!r}")
        bag = self.known_bag(bag_id)
        rid = self.ids.next("rd")
        seq = int(seq if seq is not None else len(self._readings) + 1)
        if bag is None:
            reading = WeighReading(
                reading_id=rid, bag_id=bag_id, station_id=self.station_id,
                grams=None, qualified=False, verdict=VERDICT_UNKNOWN,
                epoch=seq, declared_g=None,
                recorded=self.live, at=at,
                note="bag unknown to station; reading refused",
            )
            # Unknown-bag readings are never authoritative; persist for audit.
            self._readings.append(reading)
            self._persist(reading)
            return reading
        grams_i = int(grams)
        ok = self.low_g <= grams_i <= self.high_g
        reading = WeighReading(
            reading_id=rid, bag_id=bag_id, station_id=self.station_id,
            grams=grams_i, qualified=ok,
            verdict=VERDICT if ok else VERDICT_OUT,
            epoch=seq, declared_g=bag.declared_g,
            recorded=self.live, at=at,
        )
        self._readings.append(reading)
        self._persist(reading)
        if self.live:
            self._surfaced.add(rid)
        return reading

    def _persist(self, reading: WeighReading) -> None:
        self.disk.write(f"reading_{reading.reading_id}", {
            "kind": "reading", "payload": to_jsonable(reading),
        })

    # ------------------------------------------------- offline replay
    def replay_offline_readings(self) -> List[WeighReading]:
        """Surface disk-only readings to the workbench.  Idempotent."""
        if not self.live:
            raise RuntimeError(f"station {self.station_id} offline; bring it online first")
        out: List[WeighReading] = []
        for r in self._readings:
            if r.reading_id in self._surfaced:
                continue
            r.recorded = True
            self._surfaced.add(r.reading_id)
            self._persist(r)
            out.append(r)
        out.sort(key=lambda x: x.epoch or 0)
        return out

    def _rebase_epochs(self) -> None:
        """After a restart, make in-memory seq numbering continue from the
        highest epoch persisted on this station's disk."""
        high = max((r.epoch or 0) for r in self._readings) if self._readings else 0
        self._seq_base = int(high)

    def next_seq(self) -> int:
        return getattr(self, "_seq_base", len(self._readings)) + 1

    # ------------------------------------------------- queries
    def readings(self, bag_id: Optional[str] = None) -> List[WeighReading]:
        out = [r for r in self._readings if r.bag_id == bag_id] if bag_id else list(self._readings)
        return sorted(out, key=lambda r: (r.epoch or 0, r.reading_id))

    def surfaced_readings(self, bag_id: Optional[str] = None) -> List[WeighReading]:
        return [r for r in self.readings(bag_id) if r.recorded]

    def pending_readings(self) -> List[WeighReading]:
        return [r for r in self.readings() if not r.recorded]


class WeighTwin:
    """Two independent benches (A, B) with a local workbench cache.  No shared disk."""

    def __init__(self, station_a: WeighStation, station_b: WeighStation):
        self.stations = {"A": station_a, "B": station_b}
        self._cache: Dict[str, List[WeighReading]] = {}

    def station(self, sid: str) -> WeighStation:
        return self.stations[sid]

    def remember_bag_all(self, bag: Bag) -> None:
        for st in self.stations.values():
            st.remember_bag(bag)

    def weigh(self, bag_id: str, station_id: str, grams: int, seq: int,
              at: str = "") -> WeighReading:
        r = self.station(station_id).weigh(bag_id, grams, seq=seq, at=at)
        self._cache.setdefault(bag_id, []).append(r)
        return r

    def replay(self, station_id: str) -> List[WeighReading]:
        surfaced = self.station(station_id).replay_offline_readings()
        for r in surfaced:
            self._cache.setdefault(r.bag_id, []).append(r)
        return surfaced

    def surfaced_for(self, bag_id: str, since: Optional[str] = None) -> List[WeighReading]:
        """All surfaced readings for a bag, newest first (across both benches).

        `since` is an ISO timestamp: when given, readings at or before that
        instant are *not* usable evidence (a replacement must be weighed after
        the correction that demanded it, never reusing a prior good reading).
        """
        agg: List[WeighReading] = []
        for st in self.stations.values():
            agg.extend(st.surfaced_readings(bag_id))
        agg = [r for r in agg if r.verdict != VERDICT_UNKNOWN]
        if since is not None:
            agg = [r for r in agg if (r.at or "") > since]
        return sorted(agg, key=lambda r: (r.at or "", r.epoch or 0, r.reading_id), reverse=True)
