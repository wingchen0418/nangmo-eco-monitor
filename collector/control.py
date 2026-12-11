"""生态鱼池自动加氧/补水控制。

默认 dry_run：只计算动作，绝不向平台发送控制指令。
只有 CONTROL_MODE=enabled 且所有安全条件满足时才真实执行。
"""
import json
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

CST = timezone(timedelta(hours=8))
OXYGEN_SERIALS = ("Wis00254", "Wis00255")  # 生态鱼池增氧控制1/2
WATER_DEVICE_ID = 1176                    # 生态鱼池补水控制
WATER_SERIAL = "BC4A3E24004B1200"
SENSOR_SERIAL = "ZJ_SZ06_009"             # 深水区水质站
MAX_OXYGEN_SECONDS = 30 * 60
OXYGEN_COOLDOWN_SECONDS = 30 * 60
WATER_COOLDOWN_SECONDS = 60 * 60
MAX_WATER_MINUTES = 5


class WaterOpsController:
    def __init__(self, token, school_id=10089, mode=None, state_path=None, now=None):
        self.token = token
        self.school_id = school_id
        self.mode = (mode or os.environ.get("CONTROL_MODE", "dry_run")).strip().lower()
        self.now = int(now or time.time())
        self.state_path = Path(state_path) if state_path else None
        self.state = self._load_state()
        self.wl_min = self._float_env("WL_MIN_METERS")
        self.wl_max = self._float_env("WL_MAX_METERS")

    @staticmethod
    def _float_env(name):
        try:
            value = os.environ.get(name, "").strip()
            return float(value) if value else None
        except ValueError:
            return None

    def _load_state(self):
        if self.state_path and self.state_path.exists():
            try:
                return json.loads(self.state_path.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {}

    def _save_state(self):
        if self.state_path:
            self.state_path.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")

    def _post(self, route, payload):
        """真实控制入口；dry_run 模式下永远不会被调用。"""
        query = urllib.parse.urlencode({"s": route, "token": self.token, "schoolId": self.school_id})
        req = urllib.request.Request(
            f"https://iot.jutianran.cn/index.php?{query}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read())
        if result.get("code") != 1:
            raise RuntimeError(result.get("msg") or "平台控制失败")
        return result

    @staticmethod
    def _device(latest, serial):
        return next((d for d in latest.get("devices", []) if d.get("serialNo") == serial), None)

    @staticmethod
    def _fresh(data, now):
        try:
            # 允许平台与采集器之间存在最多5分钟时钟偏差；过旧数据仍禁止执行
            return bool(data) and -300 <= now - int(data.get("create_time", 0)) <= 900
        except (TypeError, ValueError):
            return False

    def _act(self, actions, kind, reason, execute):
        record = {"kind": kind, "reason": reason,
                  "time": datetime.fromtimestamp(self.now, CST).strftime("%Y-%m-%d %H:%M:%S")}
        if self.mode != "enabled":
            record.update(status="simulated", message="模拟执行，未发送设备指令")
            actions.append(record)
            return True
        try:
            execute()
            record.update(status="executed", message="平台已接受指令")
            actions.append(record)
            return True
        except Exception as exc:
            record.update(status="failed", message=str(exc))
            actions.append(record)
            return False

    def evaluate(self, latest):
        actions = []
        notes = []
        sensor = self._device(latest, SENSOR_SERIAL) or {}
        data = sensor.get("data") or {}
        fresh = self._fresh(data, self.now)
        try:
            do = float(data.get("do")) if data.get("do") not in (None, "") else None
            wl = float(data.get("wl")) if data.get("wl") not in (None, "") else None
        except (TypeError, ValueError):
            do = wl = None

        oxygen = [self._device(latest, s) or {"serialNo": s, "status": -1, "switch_status": "UNKNOWN"}
                  for s in OXYGEN_SERIALS]
        water = self._device(latest, WATER_SERIAL) or {}
        water_data = water.get("data") or {}

        # 自动加氧：只有数据新鲜、执行器在线时才开启；恢复后或超时自动关闭。
        if not fresh or do is None:
            if self.state.get("auto_oxygen_started_at") and self.now - self.state["auto_oxygen_started_at"] >= MAX_OXYGEN_SECONDS:
                self._close_oxygen(actions, "传感器数据不新鲜，达到最长加氧时长后保护性关闭")
            elif not fresh:
                notes.append("水质数据超过15分钟未更新，禁止自动执行")
        elif do < 3:
            last_on = self.state.get("last_oxygen_on", 0)
            if self.now - last_on < OXYGEN_COOLDOWN_SECONDS:
                notes.append("加氧处于冷却期，本次仅提示")
            else:
                ready = [d for d in oxygen if d.get("status") in (0, 1) and d.get("switch_status") != "OPEN"]
                if not ready:
                    notes.append("增氧插座离线或已开启，无需重复启动")
                else:
                    reason = f"深水区 DO={do:.2f} mg/L，低于3 mg/L安全线"
                    ok = self._act(actions, "oxygen_on", reason, lambda: self._open_oxygen(ready))
                    if ok and self.mode == "enabled":
                        self.state["last_oxygen_on"] = self.now
                        self.state["auto_oxygen_started_at"] = self.now
        elif do >= 4 and self.state.get("auto_oxygen_started_at"):
            self._close_oxygen(actions, f"DO 已恢复至 {do:.2f} mg/L，自动加氧停止")
        if not actions and self.state.get("auto_oxygen_started_at") and self.now - self.state["auto_oxygen_started_at"] >= MAX_OXYGEN_SECONDS:
            self._close_oxygen(actions, "自动加氧达到30分钟上限，保护性关闭")

        # 自动补水：必须配置安全水位上下限，且 TapLinker 真实在线。
        if self.wl_min is None or self.wl_max is None or self.wl_min >= self.wl_max:
            notes.append("补水未启用：尚未配置 WL_MIN_METERS / WL_MAX_METERS 安全水位")
        elif not fresh or wl is None:
            notes.append("补水暂停：水位数据不新鲜或不可用")
        elif wl > self.wl_max:
            notes.append("当前水位高于安全上限，禁止补水")
        elif wl >= self.wl_min:
            notes.append("水位处于安全区间，无需补水")
        elif "not connected" in str(water_data.get("taplinker_status", "")).lower():
            notes.append("补水暂停：TapLinker 当前 Not connected")
        elif self.now - self.state.get("last_water_on", 0) < WATER_COOLDOWN_SECONDS:
            notes.append("补水处于60分钟冷却期")
        else:
            duration = min(3, MAX_WATER_MINUTES)
            reason = f"深水区水位 {wl:.3f} m，低于安全下限 {self.wl_min:.3f} m；补水{duration}分钟"
            ok = self._act(actions, "water_on", reason,
                           lambda: self._post("/api/school.device/watering", {"deviceId": WATER_DEVICE_ID, "duration": duration}))
            if ok and self.mode == "enabled":
                self.state["last_water_on"] = self.now

        self._save_state()
        return {
            "updated_at": datetime.fromtimestamp(self.now, CST).strftime("%Y-%m-%d %H:%M:%S"),
            "mode": self.mode,
            "mode_label": "自动执行已启用" if self.mode == "enabled" else "模拟运行（不控制设备）",
            "sensor": {"serialNo": SENSOR_SERIAL, "fresh": fresh, "do": do, "wl": wl},
            "devices": [
                {"name": d.get("remarks") or d.get("serialNo"), "serialNo": d.get("serialNo"),
                 "online": d.get("status") in (0, 1), "switch": d.get("switch_status", "UNKNOWN")}
                for d in oxygen
            ] + [{"name": "生态鱼池补水控制", "serialNo": WATER_SERIAL,
                  "online": "not connected" not in str(water_data.get("taplinker_status", "")).lower() and bool(water_data),
                  "switch": "WATERING" if water_data.get("action") else "CLOSE"}],
            "actions": actions,
            "notes": notes,
        }

    def _open_oxygen(self, devices):
        for d in devices:
            self._post("/api/project.custom/socket_operate", {"serial_no": d["serialNo"], "switch": "1"})

    def _close_oxygen(self, actions, reason):
        def close():
            for serial in OXYGEN_SERIALS:
                self._post("/api/project.custom/socket_operate", {"serial_no": serial, "switch": "2"})
        ok = self._act(actions, "oxygen_off", reason, close)
        if ok and self.mode == "enabled":
            self.state.pop("auto_oxygen_started_at", None)
