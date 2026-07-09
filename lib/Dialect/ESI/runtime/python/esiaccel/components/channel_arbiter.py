# ===- channel_arbiter.py - pipelined list-aware channel mux -------------===//
#
#  Part of the LLVM Project, under the Apache License v2.0 with LLVM Exceptions.
#  See https://llvm.org/LICENSE.txt for license information.
#  SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# ===----------------------------------------------------------------------===//
#
#  A high-performance, pipelined, list-aware N:1 ESI channel multiplexer. See
#  `docs/ChannelArbiter.md` for the design rationale.
#
# ===----------------------------------------------------------------------===//

from typing import List, Optional, Tuple

from pycde import AppID, Clock, Input, Module, Output, Reset, generator
from pycde.constructs import Counter, Mux, Wire
from pycde.esi import Telemetry
from pycde.module import modparams
from pycde.seq import FIFO as SeqFIFO
from pycde.signals import BitsSignal, ChannelSignal, ClockSignal, Signal
from pycde.support import clog2
from pycde.types import (Bits, Channel, ChannelSignaling, StructType, UInt,
                         Window)

# Extra output-FIFO depth over the pipeline length, covering the credit
# round-trip. See `ChannelArbiter`.
SLACK = 2


@modparams
def ChannelArbiterMod(channel_type: Channel, num_inputs: int, stages: int,
                      output_fifo_depth: int, buffer_inputs: bool,
                      telemetry: bool, telemetry_prefix: str):
  """Build a pipelined, list-aware N:1 channel multiplexer module. See the
  `ChannelArbiter` convenience function for the user-facing entry point and
  `docs/ChannelArbiter.md` for the design."""

  assert num_inputs >= 2, "ChannelArbiterMod requires at least two inputs"
  inner = channel_type.inner_type

  # Determine the bit width of the datapath and whether the payload is a list
  # window (which carries a per-flit 'last' field).
  is_window = isinstance(inner, Window)
  if is_window:
    lowered = inner.lowered_type
    field_names = [n for n, _ in lowered.fields] if isinstance(
        lowered, StructType) else None
    if field_names is None or "last" not in field_names:
      raise TypeError(
          "ChannelArbiter can only auto-detect list framing for window types "
          "whose lowered frame is a struct with a 'last' field; got lowered "
          f"type {lowered}. (Serial/union-framed windows are not supported.)")
    width = lowered.bitwidth
  else:
    width = inner.bitwidth
  if width is None:
    raise TypeError(
        f"ChannelArbiter requires a fixed-width payload; got {inner}")

  # The pipeline/FIFO beat: the raw payload bits plus the 'last' flag.
  beat_type = StructType([("data", Bits(width)), ("last", Bits(1))])

  # Index and credit widths.
  gw = clog2(num_inputs)
  cw = max(1, output_fifo_depth.bit_length())

  class ChannelArbiterImpl(Module):
    clk = Clock()
    rst = Reset()

    for _i in range(num_inputs):
      locals()[f"input_{_i}"] = Input(channel_type)
    output = Output(channel_type)

    @generator
    def build(ports) -> None:
      clk = ports.clk
      rst = ports.rst

      def flit_last(typed_sig: Signal) -> BitsSignal:
        """High when 'typed_sig' is the last flit of its message."""
        if is_window:
          return typed_sig.unwrap()["last"]
        return Bits(1)(1)

      def to_bits(typed_sig: Signal) -> BitsSignal:
        """Bitcast the payload to raw bits for the datapath."""
        if is_window:
          typed_sig = typed_sig.unwrap()
        return typed_sig.bitcast(Bits(width))

      def from_bits(bits: BitsSignal) -> Signal:
        """Reconstruct the payload from raw bits for the output channel."""
        if is_window:
          return inner.wrap(bits.bitcast(inner.lowered_type))
        return bits.bitcast(inner)

      # ---- Registered arbiter state (declared as wires, assigned below). ----
      grant_wire = Wire(Bits(gw), "arb_grant")
      busy_wire = Wire(Bits(1), "arb_busy")
      rr_wire = Wire(Bits(gw), "arb_rr_ptr")
      credit_wire = Wire(UInt(cw), "arb_credit")

      credit_gt0 = credit_wire > UInt(cw)(0)

      # ---- Inputs: optional skid buffer, then unwrap with a local ready. ----
      grant_is = [grant_wire == Bits(gw)(i) for i in range(num_inputs)]
      valids: List[BitsSignal] = []
      last_bits: List[BitsSignal] = []
      data_bits: List[BitsSignal] = []
      for i in range(num_inputs):
        chan = getattr(ports, f"input_{i}")
        if buffer_inputs:
          chan = chan.buffer(clk, rst, stages=1)
        # ready[i]: consume only the granted input, and only when a credit is
        # available. Independent of valid, so no combinational ready loop.
        ready_i = busy_wire & grant_is[i] & credit_gt0
        data_i, valid_i = chan.unwrap(ready_i)
        valids.append(valid_i)
        last_bits.append(flit_last(data_i))
        data_bits.append(to_bits(data_i))

      # ---- Select the granted input. ----
      sel_valid = Mux(grant_wire, *valids)
      sel_last = Mux(grant_wire, *last_bits)
      if width == 0:
        sel_bits = Bits(0)(0)
      else:
        sel_bits = Mux(grant_wire, *data_bits)

      # A beat is launched into the pipeline when the granted input is valid and
      # a credit is available.
      launch = busy_wire & sel_valid & credit_gt0
      msg_end = launch & sel_last

      # ---- Output pipeline (no backpressure) + FIFO. ----
      beat = beat_type({"data": sel_bits, "last": sel_last})
      pipe_beat = beat
      pipe_valid = launch
      for s in range(stages):
        pipe_beat = pipe_beat.reg(clk, rst, name=f"pipe_beat_{s}")
        pipe_valid = pipe_valid.reg(clk, rst, name=f"pipe_valid_{s}")

      fifo = SeqFIFO(beat_type, output_fifo_depth, clk, rst)
      fifo.push(pipe_beat, pipe_valid)

      pop_wire = Wire(Bits(1), "arb_pop")
      fifo_out = fifo.pop(pop_wire)
      out_valid = ~fifo.empty
      out_chan, out_ready = channel_type.wrap(from_bits(fifo_out["data"]),
                                              out_valid)
      ports.output = out_chan
      pop = out_valid & out_ready
      pop_wire.assign(pop)

      # ---- Credit accounting: credit = depth - in-flight. ----
      next_credit = ((credit_wire + pop.as_uint(cw)).as_uint(cw) -
                     launch.as_uint(cw)).as_uint(cw)
      credit_wire.assign(
          next_credit.reg(clk, rst, rst_value=output_fifo_depth, name="credit"))

      # ---- Round-robin arbitration. ----
      def priority_lsb(
          bits_list: List[BitsSignal]) -> Tuple[BitsSignal, BitsSignal]:
        """Lowest-index set bit: (index, any_set)."""
        idx = Bits(gw)(0)
        any_set = Bits(1)(0)
        for i in reversed(range(num_inputs)):
          idx = Mux(bits_list[i], idx, Bits(gw)(i))
          any_set = any_set | bits_list[i]
        return idx, any_set

      def round_robin(valid_list: List[BitsSignal],
                      start: BitsSignal) -> Tuple[BitsSignal, BitsSignal]:
        """First valid input at-or-after 'start' (cyclically); else lowest."""
        start_u = start.as_uint(gw)
        hi = [
            valid_list[i] & (UInt(gw)(i) >= start_u) for i in range(num_inputs)
        ]
        hi_idx, hi_any = priority_lsb(hi)
        lo_idx, lo_any = priority_lsb(valid_list)
        return Mux(hi_any, lo_idx, hi_idx), (hi_any | lo_any)

      grant_u = grant_wire.as_uint(gw)
      is_last_idx = grant_wire == Bits(gw)(num_inputs - 1)
      grant_p1 = Mux(is_last_idx, (grant_u + UInt(gw)(1)).as_uint(gw).as_bits(),
                     Bits(gw)(0))

      winner_idle, any_idle = round_robin(valids, rr_wire)
      # At a message end the just-consumed input still asserts `valid` this
      # cycle (the flit is consumed on the clock edge), so mask it out of the
      # re-arbitration. Otherwise the round-robin wrap-around would
      # speculatively re-grant that stale valid and the FSM would get stuck
      # `busy` on an input that goes empty next cycle. A genuinely backlogged
      # input is re-selected on the following idle cycle instead.
      valids_next = [valids[i] & ~grant_is[i] for i in range(num_inputs)]
      winner_next, any_next = round_robin(valids_next, grant_p1)

      pick = ~busy_wire & any_idle
      reend = busy_wire & msg_end
      grant_if_not_reend = Mux(pick, grant_wire, winner_idle)
      next_grant = Mux(reend, grant_if_not_reend, winner_next)
      busy_if_not_reend = Mux(pick, busy_wire, Bits(1)(1))
      next_busy = Mux(reend, busy_if_not_reend, any_next)
      next_rr = Mux(reend, rr_wire, grant_p1)

      grant_wire.assign(next_grant.reg(clk, rst, rst_value=0, name="grant"))
      busy_wire.assign(next_busy.reg(clk, rst, rst_value=0, name="busy"))
      rr_wire.assign(next_rr.reg(clk, rst, rst_value=0, name="rr_ptr"))

      # ---- Telemetry. ----
      if telemetry:
        p = telemetry_prefix
        Telemetry.report_signal(clk, rst, AppID(p + "selectedChannel"),
                                grant_wire)
        Telemetry.report_signal(clk, rst, AppID(p + "busy"), busy_wire)

        for i in range(num_inputs):
          served = Counter(32)(clk=clk,
                               rst=rst,
                               clear=Bits(1)(0),
                               increment=launch & grant_is[i])
          Telemetry.report_signal(clk, rst, AppID(p + f"grantCount_{i}"),
                                  served.out)

        total_flits = Counter(32)(clk=clk,
                                  rst=rst,
                                  clear=Bits(1)(0),
                                  increment=launch)
        Telemetry.report_signal(clk, rst, AppID(p + "totalFlits"),
                                total_flits.out)
        total_msgs = Counter(32)(clk=clk,
                                 rst=rst,
                                 clear=Bits(1)(0),
                                 increment=msg_end)
        Telemetry.report_signal(clk, rst, AppID(p + "totalMessages"),
                                total_msgs.out)
        arb_switches = Counter(32)(clk=clk,
                                   rst=rst,
                                   clear=Bits(1)(0),
                                   increment=pick | (reend & any_next))
        Telemetry.report_signal(clk, rst, AppID(p + "arbSwitches"),
                                arb_switches.out)

        # Max per-message flit count.
        cur_len = Counter(32)(clk=clk, rst=rst, clear=msg_end, increment=launch)
        msg_len = (cur_len.out + UInt(32)(1)).as_uint(32)
        max_wire = Wire(UInt(32), "max_list_len")
        is_new_max = msg_end & (msg_len > max_wire)
        max_wire.assign(
            Mux(is_new_max, max_wire, msg_len).reg(clk,
                                                   rst,
                                                   rst_value=0,
                                                   name="max_list_len"))
        Telemetry.report_signal(clk, rst, AppID(p + "maxListLen"), max_wire)

        # Max output in-flight occupancy (depth - credit).
        occ = (UInt(cw)(output_fifo_depth) - credit_wire).as_uint(cw)
        hw_wire = Wire(UInt(cw), "inflight_hw")
        is_new_hw = occ > hw_wire
        hw_wire.assign(
            Mux(is_new_hw, hw_wire, occ).reg(clk,
                                             rst,
                                             rst_value=0,
                                             name="inflight_hw"))
        Telemetry.report_signal(clk, rst, AppID(p + "inflightHighWater"),
                                hw_wire)

  return ChannelArbiterImpl


def ChannelArbiter(input_channels: List[ChannelSignal],
                   clk: ClockSignal,
                   rst: Signal,
                   *,
                   stages: int = 1,
                   output_fifo_depth: Optional[int] = None,
                   buffer_inputs: bool = True,
                   telemetry: bool = True,
                   telemetry_prefix: str = "") -> ChannelSignal:
  """Build a pipelined, list-aware N:1 channel multiplexer.

  Unlike the combinational `pycde.esi.ChannelMux`, this is a flat registered
  round-robin arbiter with a feed-forward output stage (pipeline + FIFO +
  credit counter), so it closes timing at high fan-in. It also keeps multi-flit
  list messages contiguous: once an input is granted, it holds the output until
  a flit whose 'last' field is set has been transferred. List framing is
  auto-detected from the channel type (window payloads with a 'last' field);
  all other payloads are treated as single-flit messages.

  Arguments:
    input_channels: the channels to multiplex. All must share the same
      (ValidReady) type.
    clk, rst: clock and reset.
    stages: number of output pipeline register stages (>= 1).
    output_fifo_depth: depth of the output FIFO; must be > stages. Defaults to
      stages + SLACK.
    buffer_inputs: insert a per-input skid buffer to localize backpressure.
    telemetry: emit telemetry (selected channel, list-length stats, etc.).
    telemetry_prefix: AppID name prefix, for uniqueness across instances.

  See `docs/ChannelArbiter.md`."""

  assert len(input_channels) > 0
  num_inputs = len(input_channels)
  if num_inputs == 1:
    return input_channels[0]

  channel_type = input_channels[0].type
  for c in input_channels:
    if c.type != channel_type:
      raise TypeError("All ChannelArbiter inputs must have the same type; got "
                      f"{channel_type} and {c.type}")
  if channel_type.signaling != ChannelSignaling.ValidReady:
    raise TypeError("ChannelArbiter requires ValidReady channels; got "
                    f"{channel_type}")

  if stages < 1:
    raise ValueError(f"stages must be >= 1, got {stages}")
  if output_fifo_depth is None:
    output_fifo_depth = stages + SLACK
  if output_fifo_depth <= stages:
    raise ValueError(
        f"output_fifo_depth ({output_fifo_depth}) must be > stages ({stages})")

  mod = ChannelArbiterMod(channel_type, num_inputs, stages, output_fifo_depth,
                          buffer_inputs, telemetry, telemetry_prefix)
  inst = mod(clk=clk,
             rst=rst,
             **{f"input_{i}": input_channels[i] for i in range(num_inputs)})
  return inst.output
