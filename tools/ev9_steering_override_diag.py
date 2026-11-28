#!/usr/bin/env python3
"""
Diagnose HKG CAN-FD angle-steering manual override (Kia EV9 / EV6, ccNC / LFA_ALT).

What it does
------------
Reads an *rlog* (qlog has no CAN) and correlates:

  carState / carControl / controlsState / selfdriveStateSP / onroadEvents
  with the raw chassis CAN:

    0xEA  MDPS       MDPS_StrTqSnsrVal, MDPS_OutTqVal, MDPS_EstStrAnglVal,
                     MDPS_ADASAciActvSta_Lv2, MDPS_ADAS_AciFltSig_Lv2, MDPS_LkaFailSta
    0xCB  LFA_ALT    ADAS_ActvACILvl2Sta, ADAS_StrAnglReqVal, ADAS_ACIAnglTqRedcGainVal
    0x12A LFA        LKAS_ANGLE_ACTIVE,    ADAS_StrAnglReqVal, ADAS_ACIAnglTqRedcGainVal
    0x110 LKAS_ALT   LKAS_ANGLE_ACTIVE,    ADAS_StrAnglReqVal, ADAS_ACIAnglTqRedcGainVal
    0x50  LKAS       LKAS_ANGLE_ACTIVE,    ADAS_StrAnglReqVal, ADAS_ACIAnglTqRedcGainVal

It then reports every driver-override episode and every temporary steering fault,
with the torque, commanded angle, actual angle and ACI gain around it.  That is
enough to tell the two failure modes apart:

  1. TOO STIFF / NO GIVE-WAY
     gain stays high (>0.4) while |MDPS_StrTqSnsrVal| is large, and
     |ADAS_StrAnglReqVal - MDPS_EstStrAnglVal| grows.  EPS output torque
     (MDPS_OutTqVal) is fighting the driver.

  2. EPS ABORTS ANGLE CONTROL
     MDPS_ADAS_AciFltSig_Lv2 goes to 4 ("Temporarily Unavailable") and/or
     MDPS_ADASAciActvSta_Lv2 leaves 2 *before* carState.steerFaultTemporary
     rises.  The chime is then opendbc's steerTempUnavailableSilent event;
     the EPS, not openpilot, dropped the steering.

It also prints the factory (stock LFA) gain distribution for frames where the
EPS is angle-controlling but openpilot is not (carControl.latActive == False),
so you can compare the EV6/EV9 factory curve against the openpilot curve.

Usage
-----
  export PYTHONPATH=$PWD/opendbc_repo:$PWD/openpilot:$PWD

  # a segment from your comma (downloads from the route servers)
  python tools/ev9_steering_override_diag.py <dongle_id>/<segment>

  # or a local rlog
  python tools/ev9_steering_override_diag.py /path/to/rlog.zst --car KIA_EV9

  # optional artifacts
  python tools/ev9_steering_override_diag.py <route> --csv diag.csv --plot diag.png

  # if only qlogs were uploaded, override/fault timing still works (no CAN columns)
  python tools/ev9_steering_override_diag.py <route> --qlog

Caveats
-------
* The ACI gain units are the raw signal 0..1 (250 raw counts * 0.004).  Higher
  gain = more MDPS angle-control authority = harder to override.  The factory
  camera on several of these cars runs the gain at or near 0.
* MDPS_StrTqSnsrVal includes the MDPS's own holding torque read back through
  the torsion bar.  In a sustained curve it is not zero even hands-off, so
  compare "hands-off in a curve" against "driver pressing" in the same log.
"""

from __future__ import annotations

import argparse
import csv
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Optional

import numpy as np

from opendbc.can.parser import CANParser
from opendbc.car.hyundai.values import DBC, HyundaiFlags
from opendbc.sunnypilot.car.hyundai.values import HyundaiFlagsSP, HyundaiSafetyFlagsSP

# steering-request messages we want to decode, in order of preference
REQ_MSGS = ("LFA_ALT", "LFA", "LKAS_ALT", "LKAS")
CAN_MSGS = [
  ("MDPS", 100),
  ("LFA_ALT", 100),
  ("LFA", 100),
  ("LKAS_ALT", 100),
  ("LKAS", 100),
  ("WHEEL_SPEEDS", 100),
]

# messages whose payload carries the angle request
ANGLE_REQ_MSG = {
  "LFA_ALT": 0xCB,
  "LFA": 0x12A,
  "LKAS_ALT": 0x110,
  "LKAS": 0x50,
}


@dataclass
class Sample:
  t: float
  v_ego: float
  angle: float
  torque: float
  out_torque: float
  pressed: bool
  lat_active: bool
  fault: bool
  eps_state_lv2: int
  eps_fault_lv2: int
  lka_fail: int
  req_angle: Optional[float]
  req_gain: Optional[float]
  req_active: bool
  req_src: str
  desired_angle: Optional[float]
  applied_angle: Optional[float]
  mads_state: str
  events: list[str] = field(default_factory=list)


@dataclass
class Episode:
  samples: list[Sample]

  @property
  def start(self) -> float:
    return self.samples[0].t

  @property
  def end(self) -> float:
    return self.samples[-1].t

  @property
  def duration(self) -> float:
    return self.end - self.start

  def peak_torque(self) -> float:
    return max(abs(s.torque) for s in self.samples)

  def peak_out_torque(self) -> float:
    return max(abs(s.out_torque) for s in self.samples)

  def peak_angle_error(self) -> float:
    errs = [abs(s.req_angle - s.angle) for s in self.samples if s.req_angle is not None and -180.0 <= s.req_angle <= 180.0]
    return max(errs) if errs else float("nan")

  def mean_angle_error(self) -> float:
    errs = [abs(s.req_angle - s.angle) for s in self.samples if s.req_angle is not None and -180.0 <= s.req_angle <= 180.0]
    return float(np.mean(errs)) if errs else float("nan")

  def gain_at(self, index: int) -> Optional[float]:
    gains = [s.req_gain for s in self.samples if s.req_gain is not None]
    if not gains:
      return None
    index = min(max(index, 0), len(gains) - 1)
    return gains[index]

  def clips(self) -> list[float]:
    return [abs(s.desired_angle - s.applied_angle) for s in self.samples
            if s.desired_angle is not None and s.applied_angle is not None]


def load_parsers(car: str) -> dict[int, CANParser]:
  dbc = DBC[car]["pt"]
  return {bus: CANParser(dbc, CAN_MSGS, bus) for bus in (0, 1, 2)}


def last_value(parsers: dict[int, CANParser], msg: str, sig: str, t: float,
               max_age: float = 0.25) -> tuple[Optional[float], int]:
  best_ts = -1
  best_val = None
  best_bus = -1
  for bus, cp in parsers.items():
    if msg not in cp.vl or sig not in cp.vl[msg]:
      continue
    ts = cp.ts_nanos.get(msg, {}).get(sig, 0) / 1e9
    if ts >= t - max_age and ts > best_ts:
      best_ts = ts
      best_val = cp.vl[msg][sig]
      best_bus = bus
  return best_val, best_bus


def steer_request(parsers: dict[int, CANParser], t: float, only_source: Optional[str] = None):
  """Pick the angle-request message that is currently active (or most recent)."""
  fallback = None
  msgs = (only_source,) if only_source else REQ_MSGS
  for msg in msgs:
    angle, bus = last_value(parsers, msg, "ADAS_StrAnglReqVal", t)
    if angle is None:
      continue
    gain, _ = last_value(parsers, msg, "ADAS_ACIAnglTqRedcGainVal", t)
    active_raw, _ = last_value(parsers, msg, "ADAS_ActvACILvl2Sta", t)
    active_l1, _ = last_value(parsers, msg, "ADAS_ActvACISta", t)
    if active_raw is None and active_l1 is None:
      lkas_active, _ = last_value(parsers, msg, "LKAS_ANGLE_ACTIVE", t)
      # hyundai_canfd.h treats LKAS_ANGLE_ACTIVE != 1 as a request, but 0 is
      # "init" in the DBC; for analysis only count 2 (active).
      active = lkas_active is not None and int(lkas_active) == 2
    else:
      active = (active_raw is not None and int(active_raw) == 2) or \
               (active_l1 is not None and int(active_l1) == 2)
    entry = (angle, gain, active, msg, bus)
    if active and -180.0 <= angle <= 180.0:
      return entry
    if fallback is None and -180.0 <= angle <= 180.0:
      fallback = entry
  return fallback if fallback is not None else (None, None, False, "", -1)


def collect(args) -> tuple[list[Sample], dict]:
  # delay these imports: they pull in the whole openpilot runtime
  from openpilot.tools.lib.logreader import LogReader, ReadMode

  parsers = load_parsers(args.car)
  mode = ReadMode.QLOG if args.qlog else ReadMode.RLOG
  lr = LogReader(args.route, default_mode=mode)

  car_info: dict[str, object] = {}
  samples: list[Sample] = []
  latest: dict[str, object] = {
    "v_ego": 0.0, "angle": 0.0, "torque": 0.0, "out_torque": 0.0,
    "pressed": False, "lat_active": False, "fault": False,
    "desired_angle": None, "applied_angle": None, "mads_state": "", "events": [],
  }
  events_window: list[tuple[float, str]] = []

  for msg in lr:
    which = msg.which()
    t = msg.logMonoTime / 1e9

    if which == "can":
      entry = [(msg.logMonoTime, [(c.address, bytes(c.dat), c.src) for c in msg.can])]
      for cp in parsers.values():
        cp.update(entry)

    elif which == "carState":
      cs = msg.carState
      latest["v_ego"] = float(cs.vEgo)
      latest["angle"] = float(cs.steeringAngleDeg)
      latest["torque"] = float(cs.steeringTorque)
      latest["out_torque"] = float(cs.steeringTorqueEps)
      latest["pressed"] = bool(cs.steeringPressed)
      latest["fault"] = bool(cs.steerFaultTemporary)

    elif which == "carControl":
      latest["lat_active"] = bool(msg.carControl.latActive)

    elif which == "carOutput":
      try:
        latest["applied_angle"] = float(msg.carOutput.actuatorsOutput.steeringAngleDeg)
      except (AttributeError, TypeError):
        pass

    elif which == "controlsState":
      try:
        latest["desired_angle"] = float(msg.controlsState.lateralControlState.angleState.steeringAngleDesiredDeg)
      except (AttributeError, TypeError):
        pass

    elif which == "selfdriveStateSP":
      try:
        latest["mads_state"] = str(msg.selfdriveStateSP.mads.state)
      except (AttributeError, TypeError):
        pass

    elif which == "onroadEvents":
      for ev in msg.onroadEvents:
        name = str(ev.name)
        events_window.append((t, name))

    elif which == "carParams":
      cp = msg.carParams
      car_info.update({
        "fingerprint": cp.carFingerprint,
        "flags": int(cp.flags),
        "steer_control_type": str(cp.steerControlType),
        "steer_ratio": float(cp.steerRatio),
        "wheelbase": float(cp.wheelbase),
        "tire_stiffness": float(cp.tireStiffnessFactor),
        "op_long": bool(cp.openpilotLongitudinalControl),
        "safety_param": int(cp.safetyConfigs[-1].safetyParam) if cp.safetyConfigs else -1,
      })

    elif which == "carParamsSP":
      cp_sp = msg.carParamsSP
      car_info.update({
        "sp_flags": int(cp_sp.flags),
        "sp_safety_param": int(cp_sp.safetyParam),
      })

    elif which == "vehicleParameters":
      vp = msg.vehicleParameters
      if vp.valid:
        sr = float(vp.steerRatio)
        car_info["vp_sr_last"] = sr
        car_info["vp_sr_min"] = min(float(car_info.get("vp_sr_min", sr)), sr)
        car_info["vp_sr_max"] = max(float(car_info.get("vp_sr_max", sr)), sr)
        car_info["vp_sf_last"] = float(vp.stiffnessFactor)

    # one sample per carState tick (100 Hz), after CAN has been updated
    if which == "carState":
      # trim old events
      events_window = [(et, n) for et, n in events_window if et > t - 5.0]

      eps_state, _ = last_value(parsers, "MDPS", "MDPS_ADASAciActvSta_Lv2", t)
      eps_fault, _ = last_value(parsers, "MDPS", "MDPS_ADAS_AciFltSig_Lv2", t)
      lka_fail, _ = last_value(parsers, "MDPS", "MDPS_LkaFailSta", t)
      req_angle, req_gain, req_active, req_src, _ = steer_request(parsers, t, args.source)

      samples.append(Sample(
        t=t,
        v_ego=float(latest["v_ego"]),
        angle=float(latest["angle"]),
        torque=float(latest["torque"]),
        out_torque=float(latest["out_torque"]),
        pressed=bool(latest["pressed"]),
        lat_active=bool(latest["lat_active"]),
        fault=bool(latest["fault"]),
        eps_state_lv2=int(eps_state) if eps_state is not None else -1,
        eps_fault_lv2=int(eps_fault) if eps_fault is not None else -1,
        lka_fail=int(lka_fail) if lka_fail is not None else -1,
        req_angle=float(req_angle) if req_angle is not None else None,
        req_gain=float(req_gain) if req_gain is not None else None,
        req_active=bool(req_active),
        req_src=req_src,
        desired_angle=latest["desired_angle"],
        applied_angle=latest["applied_angle"],
        mads_state=str(latest["mads_state"]),
        events=[n for et, n in events_window if t - 1.5 <= et <= t + 0.05],
      ))

  return samples, car_info


def episodes(samples: list[Sample], predicate, max_gap: float = 0.20) -> list[Episode]:
  out: list[Episode] = []
  current: list[Sample] = []
  for s in samples:
    if predicate(s):
      if current and s.t - current[-1].t > max_gap:
        out.append(Episode(current))
        current = []
      current.append(s)
    elif current:
      out.append(Episode(current))
      current = []
  if current:
    out.append(Episode(current))
  return out


def fmt(val: Optional[float], spec: str = ".2f") -> str:
  return "n/a" if val is None else format(val, spec)


def summarize(samples: list[Sample], car_info: dict) -> None:
  if car_info:
    flags = int(car_info.get("flags", 0))
    sp_flags = int(car_info.get("sp_flags", 0))
    sp_safety = int(car_info.get("sp_safety_param", -1))
    model_id = (sp_safety >> 11) & 0xF if sp_safety >= 0 else None
    print(f"car: {car_info.get('fingerprint')}  steerControlType={car_info.get('steer_control_type')}  "
          f"flags=0x{flags:08x}  sp_flags=0x{sp_flags:08x}")
    print(f"  steerRatio={car_info.get('steer_ratio')} wheelbase={car_info.get('wheelbase')} "
          f"tireStiffnessFactor={car_info.get('tire_stiffness')} openpilotLong={car_info.get('op_long')}")
    print(f"  safetyParam={car_info.get('safety_param')} sp_safetyParam={sp_safety} "
          f"angle_model_id={model_id} (4 = KIA_EV9)")
    if "vp_sr_last" in car_info:
      print(f"  learned vehicleParameters: steerRatio {car_info.get('vp_sr_min'):.3f}-{car_info.get('vp_sr_max'):.3f} "
            f"(last {car_info.get('vp_sr_last'):.3f}), stiffnessFactor {car_info.get('vp_sf_last'):.3f}")
      sr_static = float(car_info.get("steer_ratio") or 0.0)
      if sr_static > 0 and abs(float(car_info["vp_sr_last"]) - sr_static) / sr_static > 0.03:
        print("  WARNING: learned steerRatio differs from CarParams.steerRatio by >3%. "
              "controlsd's VM follows the learned value, but the carcontroller and panda angle model "
              "use the static CarParams value -> the angle limiter can clip/rate-limit the plan.")

    if flags & HyundaiFlags.CANFD_LKA_STEER_MSG:
      path = "LKAS/LKAS_ALT -> ADAS ECU -> LFA -> MDPS (LKA steering)"
    elif sp_flags & HyundaiFlagsSP.CANFD_LFA_ALT_STEER:
      path = "LFA_ALT -> MDPS (direct)"
    elif sp_flags & HyundaiFlagsSP.CANFD_ANGLE_STEERING:
      path = "angle steering (LFA/LKAS path)"
    else:
      path = "torque steering (no angle control flag)"
    print(f"  steering path: {path}")
    if sp_safety >= 0 and not (sp_safety & HyundaiSafetyFlagsSP.CANFD_ANGLE_STEERING):
      print("  note: CarParamsSP does not carry CANFD_ANGLE_STEERING; this log may predate the SP flag split")
    if model_id == 0 and (sp_flags & HyundaiFlagsSP.CANFD_ANGLE_STEERING):
      print("  WARNING: angle_model_id is 0 (baseline Sportage), not the car's own model. "
            "Panda will use the baseline angle limits.")

  if not samples:
    print("No carState samples. Is this an rlog? (qlog has no CAN messages)")
    return

  buses = sorted({s.req_src for s in samples if s.req_src})
  print(f"\nsamples: {len(samples)}  duration: {samples[-1].t - samples[0].t:.1f}s")
  print(f"steering request messages seen: {', '.join(buses) if buses else 'none'}")
  sources = sorted({s.req_src for s in samples if s.req_src and (s.req_active or s.lat_active)})
  print(f"active steering request source(s): {', '.join(sources) if sources else 'none'}")
  for src in sorted({s.req_src for s in samples if s.req_src}):
    n_active = sum(1 for s in samples if s.req_src == src and s.req_active)
    n_op = sum(1 for s in samples if s.req_src == src and s.lat_active)
    print(f"  {src:9s}: active={n_active:6d} frames, latActive={n_op:6d} frames")

  from collections import Counter
  ev_counts = Counter(e for s in samples for e in s.events)
  if ev_counts:
    print("event frames (each sample carries the last 1.5 s): " +
          ", ".join(f"{k}={v}" for k, v in ev_counts.most_common(8)))

  clip = [abs(s.desired_angle - s.applied_angle) for s in samples
          if s.lat_active and s.desired_angle is not None and s.applied_angle is not None]
  if clip:
    over = sum(1 for c in clip if c > 2.5)
    print(f"desired-vs-sent angle (all latActive): mean={np.mean(clip):.2f}deg  p99={np.percentile(clip, 99):.1f}deg  "
          f"max={max(clip):.1f}deg  frames>2.5deg={over}/{len(clip)}")
  clip_hands_off = [abs(s.desired_angle - s.applied_angle) for s in samples
                    if s.lat_active and not s.pressed and s.desired_angle is not None and s.applied_angle is not None]
  if clip_hands_off:
    over = sum(1 for c in clip_hands_off if c > 2.5)
    print(f"desired-vs-sent angle (hands-off):    mean={np.mean(clip_hands_off):.2f}deg  "
          f"p99={np.percentile(clip_hands_off, 99):.1f}deg  max={max(clip_hands_off):.1f}deg  "
          f"frames>2.5deg={over}/{len(clip_hands_off)}")

  # --- override episodes ---------------------------------------------------
  ovr = episodes(samples, lambda s: s.pressed and s.lat_active)
  print(f"\n=== driver override episodes (steeringPressed && latActive): {len(ovr)} ===")
  for i, ep in enumerate(ovr[:40]):
    g0, g1 = ep.gain_at(0), ep.gain_at(len(ep.samples) - 1)
    clips = ep.clips()
    clip_txt = f"clip max={max(clips):5.1f}" if clips else "clip n/a"
    print(f"  #{i:02d} t={ep.start:9.3f} dur={ep.duration:5.2f}s v={ep.samples[0].v_ego:5.1f} m/s "
          f"peakTq={ep.peak_torque():6.0f} outTq={ep.peak_out_torque():5.1f}Nm "
          f"gain {fmt(g0)}->{fmt(g1)} "
          f"angErr mean={ep.mean_angle_error():5.1f} max={ep.peak_angle_error():5.1f}deg "
          f"{clip_txt} fault={'YES' if any(s.fault for s in ep.samples) else 'no'}")
  if len(ovr) > 40:
    print(f"  ... {len(ovr) - 40} more")

  # --- steering fault episodes --------------------------------------------
  faults = episodes(samples, lambda s: s.fault)
  print(f"\n=== carState.steerFaultTemporary episodes: {len(faults)} ===")
  for i, ep in enumerate(faults[:40]):
    s0 = ep.samples[0]
    pre = [s for s in samples if ep.start - 1.0 <= s.t < ep.start]
    pre_gain = next((s.req_gain for s in reversed(pre) if s.req_gain is not None), None)
    pre_tq = max((abs(s.torque) for s in pre), default=float("nan"))
    pre_err = max((abs(s.req_angle - s.angle) for s in pre if s.req_angle is not None and -180.0 <= s.req_angle <= 180.0), default=float("nan"))
    print(f"  #{i:02d} t={ep.start:9.3f} dur={ep.duration:5.2f}s v={s0.v_ego:5.1f} m/s "
          f"epsState={s0.eps_state_lv2} epsFault={s0.eps_fault_lv2} lkaFail={s0.lka_fail} "
          f"pre1s: gain={fmt(pre_gain)} peakTq={fmt(pre_tq, '.0f')} maxAngErr={fmt(pre_err, '.1f')}deg")
    near = [(et, n) for et, n in [(s.t, e) for s in ep.samples for e in s.events] if et <= ep.end + 0.1]
    if near:
      print(f"       events: {', '.join(sorted({n for _, n in near}))}")

  # --- factory vs openpilot gain ------------------------------------------
  def gain_stats(pred, label):
    vals = [(abs(s.torque), s.req_gain) for s in samples
            if pred(s) and s.req_gain is not None and 0.0 <= s.req_gain <= 1.0
            and s.req_angle is not None and -180.0 <= s.req_angle <= 180.0]
    if not vals:
      return
    tq = np.array([v[0] for v in vals])
    gain = np.array([v[1] for v in vals])
    print(f"\n{label} ({len(vals)} frames)")
    for lo, hi in ((0, 100), (100, 200), (200, 300), (300, 500), (500, 10000)):
      m = (tq >= lo) & (tq < hi)
      if m.any():
        print(f"  |tq| {lo:5d}-{hi:5d}: gain mean={gain[m].mean():.3f} "
              f"p10={np.percentile(gain[m], 10):.3f} p90={np.percentile(gain[m], 90):.3f} n={m.sum()}")

  gain_stats(lambda s: s.lat_active, "opendbc angle control (latActive)")
  gain_stats(lambda s: s.req_active and not s.lat_active,
             "factory angle control (req active, opendbc not latActive) -- stock reference")

  # --- verdict -------------------------------------------------------------
  print("\n=== how to read this ===")
  stiff = [ep for ep in ovr if ep.gain_at(0) is not None and (ep.gain_at(0) or 0) >= 0.4 and ep.peak_torque() >= 180]
  fault_after_grip = [ep for ep in faults if any(
    s.pressed or abs(s.torque) >= 180 for s in samples if ep.start - 0.5 <= s.t < ep.start)]
  if clip_hands_off and sum(1 for c in clip_hands_off if c > 2.5) > max(10, len(clip_hands_off) * 0.01):
    sr_static = float(car_info.get("steer_ratio") or 0.0)
    sr_learned = car_info.get("vp_sr_last")
    sr_mismatch = bool(sr_static > 0 and sr_learned is not None and
                       abs(float(sr_learned) - sr_static) / sr_static > 0.03)
    if sr_mismatch:
      print("* desired-vs-sent angle is being clipped by >2.5 deg for >1% of hands-off latActive frames. "
            "Check the learned-vs-static steerRatio mismatch above: controlsd uses the learned ratio, "
            "the carcontroller/panda use CarParams.steerRatio.")
    else:
      print("* desired-vs-sent angle is being clipped by >2.5 deg for >1% of hands-off latActive frames, but "
            "the learned/static steerRatio now agree. This is the lateral jerk/rate limiter or the planner "
            "(low-speed tight turns), not the vehicle-model mismatch. controlsd clip_curvature uses 5.0 m/s^3 "
            "while the angle carcontroller/panda use 3.6 m/s^3; if steerSaturated fires hands-off, align them.")
  if stiff:
    print(f"* {len(stiff)} override episode(s) start with gain >= 0.4: the MDPS is being told to hold "
          f"hard while the driver pulls.  Lower the gain ceiling and/or speed up the down-ramp.")
  if fault_after_grip:
    print(f"* {len(fault_after_grip)} steering-fault episode(s) begin within 0.5 s of driver torque: the EPS "
          f"aborted angle control (check epsFault==4 / epsState!=2).  Anchor the commanded angle to the "
          f"measured angle while overriding, and give the gain away faster.")
  if not stiff and not fault_after_grip:
    print("* No obvious gain/fault signature in this segment. Capture another one on the same curve and "
          "compare against the factory gain table above.")


def write_csv(path: str, samples: list[Sample]) -> None:
  fields = ["t", "v_ego", "angle", "torque", "out_torque", "pressed", "lat_active", "fault",
            "eps_state_lv2", "eps_fault_lv2", "lka_fail", "req_angle", "req_gain", "req_active",
            "req_src", "desired_angle", "applied_angle", "mads_state"]
  with open(path, "w", newline="", encoding="utf-8") as f:
    w = csv.DictWriter(f, fieldnames=fields)
    w.writeheader()
    for s in samples:
      w.writerow({k: getattr(s, k) for k in fields})


def plot(path: str, samples: list[Sample]) -> None:
  try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
  except ImportError:
    print("matplotlib not installed; skipping plot", file=sys.stderr)
    return

  t = np.array([s.t - samples[0].t for s in samples])
  fig, axes = plt.subplots(5, 1, figsize=(14, 13), sharex=True)
  ax = axes[0]
  ax.plot(t, [s.v_ego for s in samples], label="vEgo m/s")
  ax.set_ylabel("speed")
  ax.grid(True)

  ax = axes[1]
  ax.plot(t, [s.desired_angle if s.desired_angle is not None else np.nan for s in samples], label="opendbc desired")
  ax.plot(t, [s.applied_angle if s.applied_angle is not None else np.nan for s in samples], label="sent to CAN")
  ax.plot(t, [s.req_angle if s.req_angle is not None else np.nan for s in samples], label="CAN angle req")
  ax.plot(t, [s.angle for s in samples], label="measured")
  ax.set_ylabel("angle (deg)")
  ax.legend(loc="upper right")
  ax.grid(True)

  ax = axes[2]
  ax.plot(t, [s.torque for s in samples], label="driver column torque")
  ax.plot(t, [s.out_torque for s in samples], label="MDPS out torque")
  ax.set_ylabel("torque")
  ax.legend(loc="upper right")
  ax.grid(True)

  ax = axes[3]
  ax.plot(t, [s.req_gain if s.req_gain is not None else np.nan for s in samples], label="ACI gain")
  ax.set_ylabel("gain 0..1")
  ax.set_ylim(-0.05, 1.05)
  ax.grid(True)

  ax = axes[4]
  ax.step(t, [1 if s.pressed else 0 for s in samples], label="steeringPressed", where="post")
  ax.step(t, [1 if s.lat_active else 0 for s in samples], label="latActive", where="post")
  ax.step(t, [1 if s.fault else 0 for s in samples], label="steerFaultTemporary", where="post")
  ax.step(t, [1 if s.eps_state_lv2 == 2 else 0 for s in samples], label="EPS Lv2 active", where="post")
  ax.step(t, [1 if s.eps_fault_lv2 not in (0, -1) else 0 for s in samples], label="EPS Lv2 fault", where="post")
  ax.set_ylabel("flags")
  ax.set_xlabel("time (s)")
  ax.legend(loc="upper right", ncol=2, fontsize=8)
  ax.grid(True)

  fig.tight_layout()
  fig.savefig(path, dpi=120)
  print(f"wrote {path}")


def main():
  ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  ap.add_argument("route", help="dongle_id/segment, a local rlog, or a comma connect route")
  ap.add_argument("--car", default="KIA_EV9", help="platform for the DBC (default: KIA_EV9)")
  ap.add_argument("--qlog", action="store_true",
                  help="read qlogs (no CAN: override/fault timing still works, gain/EPS columns will be blank)")
  ap.add_argument("--source", choices=REQ_MSGS, help="force one steering-request message (default: auto)")
  ap.add_argument("--csv", help="write per-sample CSV")
  ap.add_argument("--plot", help="write a PNG plot")
  args = ap.parse_args()

  print(f"car={args.car} route={args.route}")
  samples, car_info = collect(args)
  summarize(samples, car_info)
  if args.csv:
    write_csv(args.csv, samples)
    print(f"wrote {args.csv}")
  if args.plot:
    plot(args.plot, samples)


if __name__ == "__main__":
  main()
