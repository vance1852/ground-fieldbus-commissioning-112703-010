"""现场调试与重新投用：归属、核对与交付分析。

读取回放资料（设备表、业务约定、观测记录），为检修与采集两端回答：

- 一条采样当时挂在哪块物理板、哪条线路、按什么配置解释；
- 哪次换板已经完成双向核对、可以交付；
- 并行提交的调试意向分别是无关施工、已发生的物理换接还是尚未确认的写入；
- 同一可达段内的地址重号窗口，以及作用对象不明的设备回应。

代次（install）随已观测的物理接换划分，不按记录抵达本机的时间；
旧板离线补来的脉冲仍归旧归属，不会使旧板重新成为现役设备。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from bench import load_scene

ROOT = Path(__file__).resolve().parent

CATEGORY_LABELS = {
    "physical-swap": "已经发生的物理换接",
    "unconfirmed-write": "尚未确认的写入",
    "unrelated": "无关的施工",
}


def load_json(path):
    with Path(path).open(encoding="utf-8") as source:
        return json.load(source)


def _at(row):
    return row.get("at", 0)


def _known_at(row):
    """记录为本机所知的时刻：离线合回的记录以 arrived 为准。"""
    return max(_at(row), row.get("arrived", _at(row)))


def channels_match(measurement, expect):
    """回读的测量配置是否落实了线路约定的全部通道解释。"""
    if not expect:
        return False
    return all(
        channel in measurement and measurement[channel] == spec.get("scale")
        for channel, spec in expect.items()
    )


def _subtract(span, cut):
    """从区间 span 中扣除 cut，返回剩余区间列表。"""
    start, end = span
    c_start, c_end = cut
    out = []
    if c_start > start:
        out.append((start, min(end, c_start)))
    if c_end < end:
        out.append((max(start, c_end), end))
    return out


class World:
    """由观测记录建立的现场世界观：代次、拓扑、重号与核对。"""

    def __init__(self, rows, devices, policy):
        self.rows = sorted(rows, key=lambda r: (_at(r), r.get("seq", 0)))
        self.devices = devices
        self.policy = policy
        self.now = max((_known_at(r) for r in self.rows), default=0)
        self.buses = sorted(n for n, d in devices.items() if d.get("kind") == "bus")
        self.by_kind = {}
        for row in self.rows:
            self.by_kind.setdefault(row["kind"], []).append(row)
        self.warnings = []
        self.port_segment = self._build_port_segment()
        self.installs = self._build_installs()
        self.intervals, self.current = self._build_intervals()
        self.bridges = self.by_kind.get("bridge", [])
        self.conflicts = self._build_conflicts()

    # ---------- 基础事实 ----------

    def _build_port_segment(self):
        mapping = {}
        for row in self.rows:
            if row.get("port") and row.get("device") in self.buses:
                prev = mapping.setdefault(row["port"], row["device"])
                if prev != row["device"]:
                    self.warnings.append(
                        f"端口 {row['port']} 同时出现在总线段 {prev} 与 {row['device']}")
        return mapping

    def _build_installs(self):
        installs = {}
        for row in self.rows:
            iid = row.get("install")
            if not iid:
                continue
            inst = installs.setdefault(iid, {
                "id": iid, "unit": row.get("unit"), "port": row.get("port"),
                "first_at": _at(row), "addresses": [], "events": [],
            })
            if row.get("unit") and inst["unit"] and row["unit"] != inst["unit"]:
                self.warnings.append(
                    f"代次 {iid} 的板号不一致：{inst['unit']} 与 {row['unit']}")
            if row.get("port") and inst["port"] and row["port"] != inst["port"]:
                self.warnings.append(
                    f"代次 {iid} 的端口不一致：{inst['port']} 与 {row['port']}")
            inst["events"].append(row["seq"])
            if row.get("address") is not None:
                inst["addresses"].append((_at(row), row["seq"], row["address"]))
        return installs

    def _build_intervals(self):
        """每个端口的物理归属区间，只随接换记录（patch）划分。"""
        intervals = {}
        current = {}
        for row in self.rows:
            iid, port = row.get("install"), row.get("port")
            if not iid or not port:
                continue
            intervals.setdefault(port, [])
            if row["kind"] == "patch":
                prev = current.get(port)
                if prev == iid:
                    self.warnings.append(f"接换记录 #{row['seq']} 的代次与端口现状相同")
                    continue
                if prev is None:
                    self.warnings.append(
                        f"接换记录 #{row['seq']} 之前端口 {port} 的代次未见观测")
                else:
                    old_unit = next((iv["unit"] for iv in reversed(intervals[port])
                                     if iv["install"] == prev), None)
                    if row.get("from") and old_unit and row["from"] != old_unit:
                        self.warnings.append(
                            f"接换记录 #{row['seq']} 的来源板 {row['from']} "
                            f"与端口 {port} 现役 {old_unit} 不符")
                    for iv in reversed(intervals[port]):
                        if iv["install"] == prev and iv["end"] is None:
                            iv["end"] = _at(row)
                            break
                intervals[port].append({"install": iid, "unit": row.get("unit"),
                                        "start": _at(row), "end": None})
                current[port] = iid
            elif current.get(port) is None:
                intervals[port].append({"install": iid, "unit": row.get("unit"),
                                        "start": None, "end": None})
                current[port] = iid
            elif iid != current[port] and not any(
                    iv["install"] == iid for iv in intervals[port]):
                # 迟到或来历不明的代次：只登记警告，绝不改变现役归属。
                self.warnings.append(
                    f"观测 #{row['seq']} 的代次 {iid} 在端口 {port} 没有已知归属区间")
        return intervals, current

    def install_at(self, port, at):
        for iv in self.intervals.get(port, []):
            start = float("-inf") if iv["start"] is None else iv["start"]
            end = float("inf") if iv["end"] is None else iv["end"]
            if start <= at < end:
                return iv["install"]
        return None

    def address_of(self, iid, at):
        inst = self.installs.get(iid)
        if not inst:
            return None
        seen = [addr for t, _seq, addr in inst["addresses"] if t <= at]
        return seen[-1] if seen else None

    # ---------- 可达拓扑与重号 ----------

    def groups_at(self, at):
        """t 时刻的可达组：桥接开启的总线段并成同一可达范围。"""
        parent = {bus: bus for bus in self.buses}

        def find(node):
            while parent[node] != node:
                parent[node] = parent[parent[node]]
                node = parent[node]
            return node

        active = {}
        for br in self.bridges:
            if _at(br) <= at:
                active[(br.get("left"), br.get("right"))] = br.get("open")
        for (left, right), is_open in active.items():
            if is_open and left in parent and right in parent:
                parent[find(left)] = find(right)
        groups = {}
        for bus in self.buses:
            groups.setdefault(find(bus), []).append(bus)
        return [sorted(g) for g in groups.values()]

    def present(self, at):
        """t 时刻物理在岗的代次及其当时地址。"""
        out = {}
        for port in self.intervals:
            iid = self.install_at(port, at)
            if iid:
                inst = self.installs[iid]
                out[iid] = {"install": iid, "unit": inst["unit"], "port": port,
                            "segment": self.port_segment.get(port),
                            "address": self.address_of(iid, at)}
        return out

    def _build_conflicts(self):
        """同一可达组内同一地址对应多块板的时间窗口。"""
        times = sorted({_at(r) for r in self.rows})
        windows = []
        for i, t0 in enumerate(times):
            t1 = times[i + 1] if i + 1 < len(times) else None
            present = self.present(t0)
            for group in self.groups_at(t0):
                by_addr = {}
                for member in present.values():
                    if member["segment"] in group and member["address"] is not None:
                        by_addr.setdefault(member["address"], []).append(member)
                for addr, members in sorted(by_addr.items()):
                    units = {m["unit"] for m in members}
                    if len(units) > 1:
                        self._merge_window(windows, t0, t1, group, addr, members)
        for window in windows:
            window.pop("key", None)
        return windows

    @staticmethod
    def _merge_window(windows, t0, t1, group, addr, members):
        members = sorted(({"unit": m["unit"], "install": m["install"], "port": m["port"]}
                          for m in members), key=lambda m: m["unit"])
        key = (tuple(group), addr, tuple((m["unit"], m["install"]) for m in members))
        if windows and windows[-1].get("key") == key and windows[-1]["end"] == t0:
            windows[-1]["end"] = t1
            return
        windows.append({"key": key, "start": t0, "end": t1, "segments": group,
                        "address": addr, "members": members,
                        "units": [m["unit"] for m in members]})

    def _conflicts_involving(self, unit, at=None):
        out = []
        for w in self.conflicts:
            end = w["end"] if w["end"] is not None else float("inf")
            if unit in w["units"] and (at is None or w["start"] <= at < end):
                out.append(w)
        return out

    def ack_scope(self, ack):
        """短地址 ack 的作用范围：可达组内当时同地址的所有板。"""
        at = _at(ack)
        segment = ack.get("device")
        group = next((g for g in self.groups_at(at) if segment in g),
                     [segment] if segment else [])
        candidates = [m for m in self.present(at).values()
                      if m["segment"] in group and m["address"] == ack.get("address")]
        candidates.sort(key=lambda m: m["unit"])
        return {"ack_seq": ack["seq"], "id": ack.get("id"), "at": at,
                "address": ack.get("address"), "group": group,
                "candidates": candidates, "ambiguous": len(candidates) > 1}

    # ---------- 核对：回读与线路观察相互印证 ----------

    def _evidence(self, iid, at):
        inst = self.installs[iid]
        line = self.policy.get("ports", {}).get(inst["port"])
        expect = (self.policy.get("lines", {}).get(line, {}).get("channels", {})
                  if line else {})
        readbacks = [r for r in self.by_kind.get("readback", [])
                     if r.get("install") == iid and _at(r) <= at]
        probes = [r for r in self.by_kind.get("probe", [])
                  if r.get("install") == iid and _at(r) <= at
                  and r.get("connection") == "wired"]
        return {
            "line": line, "expect": expect,
            "readbacks": readbacks,
            "matching": [r for r in readbacks
                         if channels_match(r.get("measurement", {}), expect)],
            "down": [r for r in probes if r.get("direction") == "down"],
            "up": [r for r in probes if r.get("direction") == "up"],
        }

    def verify_install(self, iid, at=None):
        """核对一块板此刻能否承担线路：板上回应、双向线路、通道解释、地址唯一。"""
        at = self.now if at is None else at
        inst = self.installs.get(iid)
        if not inst:
            return {"install": iid, "ok": False, "at": at,
                    "checks": {}, "missing": ["代次未知"], "open_at": None}
        max_age = self.policy.get("reach_max_age_s")
        ev = self._evidence(iid, at)
        checks = {}
        missing = []
        # 板上回应（厂家板号 + 配置回读）
        if ev["readbacks"]:
            checks["identity"] = {"ok": True, "evidence": [ev["readbacks"][0]["seq"]],
                                  "at": _at(ev["readbacks"][0])}
        else:
            checks["identity"] = {"ok": False}
            missing.append("缺少该板的配置回读")
        # 线路双向探测（单向不证明接妥）
        line_check = {"ok": False}
        if not ev["down"]:
            missing.append("缺少下行线路探测")
        if not ev["up"]:
            missing.append("缺少上行线路探测")
        if ev["down"] and ev["up"]:
            ready = max(_at(ev["down"][0]), _at(ev["up"][0]))
            fresh = True
            if max_age is not None:
                fresh = (at - _at(ev["down"][-1]) <= max_age
                         and at - _at(ev["up"][-1]) <= max_age)
            line_check = {"ok": fresh, "ready_at": ready,
                          "down": {"seq": ev["down"][-1]["seq"], "at": _at(ev["down"][-1])},
                          "up": {"seq": ev["up"][-1]["seq"], "at": _at(ev["up"][-1])}}
            if not fresh:
                missing.append("线路探测已过期")
        checks["line"] = line_check
        # 通道解释与线路约定一致
        if ev["matching"]:
            checks["channel"] = {"ok": True, "evidence": [ev["matching"][0]["seq"]],
                                 "at": _at(ev["matching"][0]), "expect": ev["expect"],
                                 "actual": ev["matching"][0].get("measurement", {})}
        else:
            checks["channel"] = {"ok": False, "expect": ev["expect"]}
            if ev["readbacks"]:
                missing.append("回读通道解释与线路约定不符")
            elif not ev["readbacks"] and "缺少该板的配置回读" not in missing:
                missing.append("缺少配置回读")
        # 地址在可达组内唯一
        addr = self.address_of(iid, at)
        involving = self._conflicts_involving(inst["unit"], at)
        checks["address"] = {"ok": addr is not None and not involving,
                             "address": addr,
                             "conflicts": [{"start": w["start"], "end": w["end"],
                                            "units": w["units"]} for w in involving]}
        if addr is None:
            missing.append("可用地址未知")
        elif involving:
            missing.append(f"地址 {addr} 在可达组内重号")
        ok = all(c.get("ok") for c in checks.values())
        open_at = None
        if ok:
            ready = max(checks["identity"]["at"], checks["channel"]["at"],
                        checks["line"]["ready_at"])
            past = [w["end"] for w in self._conflicts_involving(inst["unit"])
                    if w["end"] is not None and w["end"] <= at]
            open_at = max([ready, *past]) if past else ready
        return {"install": iid, "unit": inst["unit"], "port": inst["port"],
                "line": ev["line"], "at": at, "ok": ok, "checks": checks,
                "missing": missing, "open_at": open_at}

    def open_intervals(self, iid):
        """一块板在其归属区间内测点实际开放的时间段（扣除重号与证据过期）。"""
        inst = self.installs.get(iid)
        if not inst:
            return []
        iv = next((x for x in self.intervals.get(inst["port"], [])
                   if x["install"] == iid), None)
        if not iv:
            return []
        end = iv["end"] if iv["end"] is not None else self.now
        ev = self._evidence(iid, self.now)
        if not (ev["readbacks"] and ev["matching"] and ev["down"] and ev["up"]):
            return []
        ready = max(_at(ev["readbacks"][0]), _at(ev["matching"][0]),
                    max(_at(ev["down"][0]), _at(ev["up"][0])))
        start = max(ready, iv["start"]) if iv["start"] is not None else ready
        if start > end:
            return []
        spans = [(start, end)]
        for w in self._conflicts_involving(inst["unit"]):
            w_end = w["end"] if w["end"] is not None else self.now
            spans = [part for span in spans
                     for part in _subtract(span, (w["start"], w_end))]
        max_age = self.policy.get("reach_max_age_s")
        if max_age is not None:
            stale_from = min(_at(ev["down"][-1]), _at(ev["up"][-1])) + max_age
            spans = [(s, min(e, stale_from)) for s, e in spans if s <= min(e, stale_from)]
        return spans

    # ---------- 测点与归属 ----------

    def points(self, at=None):
        """各线路通道当前是否开放：开放需回读与线路观察相互印证。"""
        at = self.now if at is None else at
        out = []
        for line, spec in sorted(self.policy.get("lines", {}).items()):
            port = next((p for p, l in self.policy.get("ports", {}).items()
                         if l == line), None)
            iid = self.install_at(port, at) if port else None
            verify = self.verify_install(iid, at) if iid else None
            for channel, cspec in sorted(spec.get("channels", {}).items()):
                out.append({
                    "line": line, "channel": channel, "port": port,
                    "install": iid,
                    "unit": self.installs[iid]["unit"] if iid else None,
                    "scale": cspec.get("scale"),
                    "unit_of_measure": cspec.get("unit"),
                    "state": "open" if verify and verify["ok"] else "pending",
                    "since": verify["open_at"] if verify and verify["ok"] else None,
                    "reasons": [] if verify and verify["ok"]
                               else (verify["missing"] if verify else ["端口没有已知板"]),
                })
        return out

    def line_history(self, line):
        """一条线路的归属沿革与各代次的测点开放区间（改造前后对比）。"""
        port = next((p for p, l in self.policy.get("ports", {}).items()
                     if l == line), None)
        out = []
        for iv in self.intervals.get(port, []):
            iid = iv["install"]
            out.append({
                "install": iid, "unit": self.installs[iid]["unit"],
                "start": iv["start"], "end": iv["end"],
                "open": [{"start": s, "end": e} for s, e in self.open_intervals(iid)],
            })
        return out

    def ownership(self):
        """接入服务视图：每个端口的当前归属、待查状态与迟到补录。"""
        readings = self.readings()
        ports = {}
        for port in sorted(self.intervals):
            iid = self.install_at(port, self.now)
            inst = self.installs.get(iid, {})
            verify = self.verify_install(iid) if iid else None
            late = [r for r in readings
                    if r["port"] == port and r["ownership"] == "historical"
                    and r.get("arrived")]
            ports[port] = {
                "line": self.policy.get("ports", {}).get(port),
                "install": iid, "unit": inst.get("unit"),
                "address": self.address_of(iid, self.now) if iid else None,
                "since": next((iv["start"] for iv in self.intervals[port]
                               if iv["install"] == iid), None),
                "verified": bool(verify and verify["ok"]),
                "pending": verify["missing"] if verify else ["端口没有已知板"],
                "late_historical_readings": [
                    {"seq": r["seq"], "at": r["at"], "unit": r["unit"],
                     "install": r["install"]} for r in late],
            }
        return {"now": self.now, "ports": ports}

    # ---------- 采样解释 ----------

    def readings(self):
        """每条脉冲按记录时的物理接线与当时可证的配置解释。"""
        out = []
        for p in self.by_kind.get("pulse", []):
            iid = p.get("install")
            port = p.get("port")
            line = self.policy.get("ports", {}).get(port)
            cspec = (self.policy.get("lines", {}).get(line, {})
                     .get("channels", {}).get(p.get("channel")))
            readbacks = [r for r in self.by_kind.get("readback", [])
                         if r.get("install") == iid]
            prior = [r for r in readbacks
                     if _at(r) <= _at(p) and p.get("channel") in r.get("measurement", {})]
            later = [r for r in readbacks
                     if _at(r) > _at(p) and p.get("channel") in r.get("measurement", {})]
            notes = []
            if prior:
                scale = prior[-1]["measurement"][p["channel"]]
                source, confirmation = f"回读#{prior[-1]['seq']}", "confirmed"
            elif later:
                scale = later[0]["measurement"][p["channel"]]
                source = f"回读#{later[0]['seq']}（事后确认）"
                confirmation = "retroactive"
                notes.append("采样时配置尚未回读，解释经事后回读证实")
            elif cspec:
                scale = cspec.get("scale")
                source, confirmation = "线路约定（未回读证实）", "assumed"
                notes.append("缺少该板的配置回读，按线路约定解释")
            else:
                scale, source, confirmation = None, None, "unknown"
                notes.append("线路约定中没有该通道，无法解释")
            interval_ok = self.install_at(port, _at(p)) == iid
            if not interval_ok:
                notes.append("脉冲代次与当时端口归属不符")
            ownership = "current" if self.current.get(port) == iid else "historical"
            if ownership == "historical":
                notes.append("旧归属读数，不恢复现役")
            if p.get("arrived") and p["arrived"] > _at(p):
                notes.append(f"离线补录（t={_at(p)} 记录，t={p['arrived']} 抵达）")
            spans = self.open_intervals(iid) if iid in self.installs else []
            point_open = interval_ok and any(s <= _at(p) <= e for s, e in spans)
            raw = p.get("raw")
            out.append({
                "seq": p["seq"], "at": _at(p), "arrived": p.get("arrived"),
                "unit": p.get("unit"), "install": iid, "port": port, "line": line,
                "channel": p.get("channel"), "raw": raw,
                "scale": scale, "scale_source": source, "confirmation": confirmation,
                "value": raw * scale if scale is not None and raw is not None else None,
                "unit_of_measure": cspec.get("unit") if cspec else None,
                "ownership": ownership, "point_open": point_open, "notes": notes,
            })
        return sorted(out, key=lambda r: (r["at"], r["seq"]))

    # ---------- 调试意向分类与换板交付 ----------

    def classify_intents(self):
        """并行提交的意向：无关施工 / 已发生的物理换接 / 尚未确认的写入。"""
        out = []
        for it in self.by_kind.get("intent", []):
            seq, iid = it["seq"], it.get("id")
            port, base = it.get("port"), it.get("base")
            linked = [r for r in self.rows
                      if r["seq"] != seq and seq in r.get("refs", [])]
            patches = [r for r in linked if r["kind"] == "patch"]
            acks = {r["seq"]: r for r in self.by_kind.get("ack", [])
                    if r.get("id") == iid}
            for r in linked:
                if r["kind"] == "ack":
                    acks.setdefault(r["seq"], r)
            acks = sorted(acks.values(), key=lambda r: (_at(r), r["seq"]))
            line = self.policy.get("ports", {}).get(port)
            expect = (self.policy.get("lines", {}).get(line, {})
                      .get("channels", {}) if line else {})
            channel_issues = []
            for channel, scale in (it.get("measurement") or {}).items():
                spec = expect.get(channel)
                if spec is None:
                    channel_issues.append(f"线路 {line} 没有通道 {channel}")
                elif spec.get("scale") != scale:
                    channel_issues.append(
                        f"通道 {channel} 的解释 {scale} 与线路 {line} "
                        f"约定 {spec.get('scale')} 不符")
            rec = {
                "id": iid, "seq": seq, "device": it.get("device"),
                "at": _at(it), "arrived": it.get("arrived"),
                "port": port, "unit": it.get("unit"), "address": it.get("address"),
                "base": base, "line": line,
                "base_ok_at_intent": self.install_at(port, _at(it)) == base,
                "base_superseded": self.install_at(port, self.now) != base,
                "channel_issues": channel_issues,
            }
            if patches:
                patch = patches[0]
                verify = self.verify_install(patch["install"])
                rec.update({
                    "category": "physical-swap",
                    "patch_seq": patch["seq"], "install": patch["install"],
                    "deliverable": verify["ok"],
                    "deliverable_since": verify["open_at"],
                    "pending": verify["missing"],
                })
            elif acks:
                scopes = [self.ack_scope(a) for a in acks]
                candidates = {}
                for scope in scopes:
                    for m in scope["candidates"]:
                        candidates[m["install"]] = m
                present_now = self.present(self.now)
                measurement = it.get("measurement") or {}
                confirmed = any(
                    r.get("unit") == it.get("unit")
                    and all(r.get("measurement", {}).get(c) == s
                            for c, s in measurement.items())
                    for r in self.by_kind.get("readback", []))
                means = []
                for m in candidates.values():
                    if m["install"] in present_now:
                        means.append(f"按板号回读 {m['unit']}（端口 {m['port']}）的测量配置")
                    else:
                        means.append(f"{m['unit']} 已离场，若重新出现按板号回读")
                resend_reasons = []
                if any(s["ambiguous"] for s in scopes):
                    resend_reasons.append("ack 时地址在可达组内重号，作用对象不明")
                if rec["base_superseded"]:
                    resend_reasons.append(f"基线代次 {base} 已被取代")
                resend_reasons.extend(channel_issues)
                rec.update({
                    "category": "unconfirmed-write",
                    "scopes": scopes,
                    "ambiguous": any(s["ambiguous"] for s in scopes),
                    "write_confirmed": confirmed,
                    "target_present": any(m["unit"] == it.get("unit")
                                          for m in present_now.values()),
                    "partial_scope": list(candidates.values()),
                    "confirmation_means": means or ["按板号回读意向目标板的测量配置"],
                    "resend_safe": not resend_reasons,
                    "resend_reasons": resend_reasons,
                })
            else:
                rec.update({"category": "unrelated",
                            "note": "没有与之关联的物理接换或设备回应"})
            rec["label"] = CATEGORY_LABELS[rec["category"]]
            out.append(rec)
        return out

    def swaps(self):
        """每次接换是否已核对到可以交付。"""
        intents = {r["seq"]: r for r in self.by_kind.get("intent", [])}
        out = []
        for p in self.by_kind.get("patch", []):
            verify = self.verify_install(p["install"])
            out.append({
                "patch_seq": p["seq"], "at": _at(p), "port": p.get("port"),
                "from_unit": p.get("from"), "unit": p.get("unit"),
                "install": p["install"],
                "intents": [intents[s]["id"] for s in p.get("refs", []) if s in intents],
                "deliverable": verify["ok"],
                "deliverable_since": verify["open_at"],
                "pending": verify["missing"],
            })
        return out

    # ---------- 下发前核对 ----------

    def preflight(self, port):
        """给一块板重新配置前：它此刻在哪条拓扑，同一条总线还有谁会收到请求。"""
        iid = self.install_at(port, self.now)
        inst = self.installs.get(iid, {}) if iid else {}
        segment = self.port_segment.get(port)
        group = next((g for g in self.groups_at(self.now) if segment in g),
                     [segment] if segment else [])
        members = sorted((m for m in self.present(self.now).values()
                          if m["segment"] in group), key=lambda m: m["unit"])
        addr = self.address_of(iid, self.now) if iid else None
        collisions = [m for m in members
                      if m["install"] != iid and addr is not None
                      and m["address"] == addr]
        line = self.policy.get("ports", {}).get(port)
        expect = (self.policy.get("lines", {}).get(line, {})
                  .get("channels", {}) if line else {})
        verify = self.verify_install(iid) if iid else None
        notes = []
        if collisions:
            notes.append(f"地址 {addr} 在可达组内重号，下发可能触及 "
                         + "、".join(m["unit"] for m in collisions))
        if verify and not verify["checks"].get("channel", {}).get("ok"):
            notes.append("通道解释尚未经回读落实")
        if not notes:
            notes.append(f"可按板号 {inst.get('unit')} 下发；可达组内地址 {addr} 唯一")
        return {
            "port": port, "segment": segment, "reachable_group": group,
            "install": iid, "unit": inst.get("unit"), "address": addr,
            "co_reachable": members, "address_collisions": collisions,
            "line": line, "line_requirements": expect,
            "channel_readback_ok": bool(verify and verify["checks"]
                                        .get("channel", {}).get("ok")),
            "safe_to_write": bool(iid and addr is not None and not collisions),
            "notes": notes,
        }

    def topology(self):
        groups = []
        for group in self.groups_at(self.now):
            members = sorted((m for m in self.present(self.now).values()
                              if m["segment"] in group), key=lambda m: m["unit"])
            groups.append({"segments": group, "members": members})
        return {"now": self.now,
                "groups": groups,
                "preflight": {port: self.preflight(port)
                              for port in sorted(self.intervals)}}


# ---------- 报告 ----------

def report_data(world):
    return {
        "now": world.now,
        "warnings": world.warnings,
        "conflicts": world.conflicts,
        "acks": [world.ack_scope(a) for a in world.by_kind.get("ack", [])],
        "ownership": world.ownership(),
        "points": world.points(),
        "history": {line: world.line_history(line)
                    for line in world.policy.get("lines", {})},
        "swaps": world.swaps(),
        "intents": world.classify_intents(),
        "readings": world.readings(),
        "topology": world.topology(),
    }


def _span_text(start, end, now):
    left = "记录前" if start is None else f"t={start}"
    right = "今" if end is None or end >= now else f"t={end}"
    return f"[{left}, {right})"


def render_report(data):
    now = data["now"]
    lines = [f"现场调试与重新投用报告（资料时刻 t={now}）", ""]
    lines.append("【可达拓扑】")
    for group in data["topology"]["groups"]:
        members = "、".join(f"{m['unit']}({m['port']}/地址{m['address']})"
                            for m in group["members"]) or "无在岗板"
        lines.append(f"  可达组 {'+'.join(group['segments'])}：{members}")
    lines.append("")
    lines.append("【地址重号窗口】")
    if not data["conflicts"]:
        lines.append("  无")
    for w in data["conflicts"]:
        members = "、".join(f"{m['unit']}({m['port']}/{m['install']})" for m in w["members"])
        lines.append(f"  {_span_text(w['start'], w['end'], now)} 地址 {w['address']}："
                     f"{members}，可达组 {'+'.join(w['segments'])}")
    for ack in data["acks"]:
        if ack["ambiguous"]:
            who = "、".join(m["unit"] for m in ack["candidates"])
            lines.append(f"  ack #{ack['ack_seq']}（{ack['id']}，t={ack['at']}，"
                         f"地址 {ack['address']}）作用对象不明：可能为 {who}")
    lines.append("")
    lines.append("【端口归属与测点】")
    point_by_line = {}
    for p in data["points"]:
        point_by_line.setdefault(p["port"], []).append(p)
    for port, own in data["ownership"]["ports"].items():
        head = f"  {port} → {own['line']}："
        if own["install"] is None:
            lines.append(head + "无已知板")
            continue
        since = "记录前" if own["since"] is None else f"t={own['since']}"
        lines.append(head + f"现役 {own['unit']}（{own['install']}，"
                            f"地址 {own['address']}，自 {since}）")
        state = "核对通过" if own["verified"] else "待查：" + "；".join(own["pending"])
        lines.append(f"    {state}")
        for p in point_by_line.get(port, []):
            mark = "开放" if p["state"] == "open" else "待查"
            since = f"（自 t={p['since']}）" if p["since"] is not None else ""
            lines.append(f"    测点 {p['line']}/{p['channel']}：{mark}{since}")
        for late in own["late_historical_readings"]:
            lines.append(f"    迟到补录 #{late['seq']}（t={late['at']}，"
                         f"{late['unit']}/{late['install']}）仍归旧归属")
    lines.append("")
    lines.append("【改造前后测点沿革】")
    for line, history in data["history"].items():
        parts = []
        for h in history:
            spans = "、".join(_span_text(s["start"], s["end"], now) for s in h["open"])
            parts.append(f"{h['unit']}({h['install']}) 开放 {spans or '从未'}")
        lines.append(f"  {line}：" + " → ".join(parts))
    lines.append("")
    lines.append("【换板交付】")
    if not data["swaps"]:
        lines.append("  无接换记录")
    for s in data["swaps"]:
        intents = "、".join(s["intents"]) or "无关联意向"
        if s["deliverable"]:
            verdict = f"可交付（自 t={s['deliverable_since']}）"
        else:
            verdict = "待查：" + "；".join(s["pending"])
        lines.append(f"  #{s['patch_seq']} t={s['at']} {s['port']}："
                     f"{s['from_unit']} → {s['unit']}（{s['install']}），"
                     f"意向 {intents} → {verdict}")
    lines.append("")
    lines.append("【调试意向】")
    for it in data["intents"]:
        lines.append(f"  {it['id']}（{it['device']}，t={it['at']}）→ {it['label']}")
        for issue in it["channel_issues"]:
            lines.append(f"    通道问题：{issue}")
        if it["category"] == "physical-swap":
            if it["deliverable"]:
                lines.append(f"    接换 #{it['patch_seq']} 已落实并核对通过，可交付")
            else:
                lines.append(f"    接换 #{it['patch_seq']} 已落实，"
                             f"待查：{'；'.join(it['pending'])}")
        elif it["category"] == "unconfirmed-write":
            if it["ambiguous"]:
                who = "、".join(m["unit"] for m in it["partial_scope"])
                lines.append(f"    部分成功范围：{who}")
            if not it["target_present"]:
                lines.append(f"    意向目标板 {it['unit']} 已不在端口 {it['port']}")
            if it["base_superseded"]:
                lines.append(f"    基线代次 {it['base']} 已被取代")
            lines.append(f"    确认手段：{'；'.join(it['confirmation_means'])}")
            if not it["resend_safe"]:
                lines.append("    请勿整单重发：" + "；".join(it["resend_reasons"]))
        else:
            lines.append(f"    {it['note']}")
    lines.append("")
    lines.append("【采样解释】")
    for r in data["readings"]:
        value = "无法解释" if r["value"] is None else f"{r['value']:g} {r['unit_of_measure'] or ''}".strip()
        open_mark = "测点开放" if r["point_open"] else "采样时测点未开放"
        lines.append(f"  #{r['seq']} t={r['at']} {r['unit']}({r['install']}) "
                     f"{r['port']}/{r['line']} {r['channel']} raw={r['raw']} → "
                     f"{value}（{r['scale_source']}；{open_mark}）")
        for note in r["notes"]:
            lines.append(f"    {note}")
    lines.append("")
    lines.append("【警告】")
    for warning in data["warnings"] or ["无"]:
        lines.append(f"  {warning}")
    return "\n".join(lines)


def build_world(scene=None, devices=None, policy=None):
    return World(load_scene(scene),
                 load_json(devices or ROOT / "devices.json"),
                 load_json(policy or ROOT / "policy.json"))


def main():
    cli = argparse.ArgumentParser(description="现场调试与重新投用分析")
    cli.add_argument("--scene", type=Path, help="其他符合协议的观测记录")
    cli.add_argument("--devices", type=Path, help="设备表（默认随场景）")
    cli.add_argument("--policy", type=Path, help="业务约定（默认随场景）")
    cli.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    args = cli.parse_args()
    data = report_data(build_world(args.scene, args.devices, args.policy))
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(render_report(data))


if __name__ == "__main__":
    main()
