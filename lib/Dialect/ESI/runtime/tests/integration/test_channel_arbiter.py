#  Part of the LLVM Project, under the Apache License v2.0 with LLVM Exceptions.
#  See https://llvm.org/LICENSE.txt for license information.
#  SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
"""Cosim integration tests for `esiaccel.components.ChannelArbiter`.

Runs under Verilator via the `@cosim_test` harness. Two DUTs (built by
`hw/channel_arbiter.py`) are exercised:

  * `arbiter_test`: a host-driven single-flit multiplexer. The host writes
    distinct tagged values to each input and checks that every value comes out
    of the single output exactly once (no loss / duplication) and that every
    input is served.

  * `list_test`: two in-hardware list-window producers contend for the
    arbiter; a hardware checker verifies message contiguity and streams a
    per-message report back to the host.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import esiaccel
from esiaccel.accelerator import AcceleratorConnection
from esiaccel.cosim.pytest import cosim_test

HW_DIR = Path(__file__).resolve().parent / "hw"

NUM_INPUTS = 4


@cosim_test(HW_DIR / "channel_arbiter.py")
class TestChannelArbiterCosim:

  def test_mux_correctness(self, conn: AcceleratorConnection) -> None:
    """Every value written to any input appears once on the output."""
    acc = conn.build_accelerator()
    dut = acc.children[esiaccel.AppID("arbiter_test")]
    ins = [dut.ports[esiaccel.AppID(f"in_{i}")] for i in range(NUM_INPUTS)]
    out = dut.ports[esiaccel.AppID("out")]
    for p in ins:
      p.connect()
    out.connect()

    # The value encodes its source input in bits [17:16] and a round counter in
    # the low bits, so the received multiset uniquely identifies every message.
    rounds = 6
    writes = [((i << 16) | r, ins[i])
              for r in range(rounds)
              for i in range(NUM_INPUTS)]

    # Keep the number of in-flight (written-but-not-yet-read) messages strictly
    # below the output FIFO depth. This keeps a couple of inputs backlogged at
    # once (so the round-robin arbiter has to choose between them) while
    # avoiding the write-a-burst-before-reading deadlock.
    max_in_flight = 2
    sent: list[int] = []
    recv: list[int] = []
    wi = 0
    while len(recv) < len(writes):
      while wi < len(writes) and (len(sent) - len(recv)) < max_in_flight:
        value, port = writes[wi]
        port.write(value)
        sent.append(value)
        wi += 1
      recv.append(out.read().result())

    assert sorted(recv) == sorted(sent), \
        "arbiter dropped, duplicated or corrupted a value"

    # Every input (encoded in bits [17:16]) is served exactly `rounds` times.
    by_src = Counter(v >> 16 for v in recv)
    for i in range(NUM_INPUTS):
      assert by_src[i] == rounds, \
          f"input {i} served {by_src[i]} times, expected {rounds}"

  def test_list_contiguity(self, conn: AcceleratorConnection) -> None:
    """Contending multi-flit list messages are never interleaved."""
    acc = conn.build_accelerator()
    dut = acc.children[esiaccel.AppID("list_test")]
    report = dut.ports[esiaccel.AppID("report")]
    report.connect()

    seen_src: set[int] = set()
    num_reports = 40
    for _ in range(num_reports):
      value = report.read().result()
      err = (value >> 24) & 0x1
      src = (value >> 16) & 0xff
      assert err == 0, \
          f"hardware detected interleaved list flits (report {value:#010x})"
      seen_src.add(src)

    # Both contending producers (src 1 and src 2) must get through.
    assert seen_src == {1, 2}, \
        f"expected both sources to be served, saw {sorted(seen_src)}"
