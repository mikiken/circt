# Component Design: `ChannelArbiter`

## 1. Summary
`ChannelArbiter` (in `esiaccel/components/channel_arbiter.py`) is a pipelined,
list-aware N:1 ESI channel multiplexer, and the first entry in the
high-performance ESI component library under `esiaccel/components/`. It is an
opt-in alternative to the recursive **combinational** `ChannelMux2` tree in
`pycde.esi.ChannelMux`, built as a **flat, registered, round-robin arbiter**
whose datapath is fully feed-forward: downstream `ready` never reaches the
arbiter combinationally — an output FIFO plus a credit counter decouple the two.
It (a) keeps multi-flit list messages contiguous, (b) closes timing at high N,
(c) is pipelined by a parameter, and (d) emits telemetry. `pycde.esi.ChannelMux`
is left untouched.

## 2. Motivation
- **FMax.** `ChannelMux` is a `ceil(log2 N)`-deep tree of combinational
  `ChannelMux2` arbiters. Both the forward valid/data path *and* the backward
  `ready` path cross every level combinationally — one die-spanning net whose
  `ready` feedback is the critical path (see `upstream-channelmux-timing.md`:
  500 -> 562 MHz once that chain is broken).
- **List integrity.** The combinational priority tree may re-select an input on
  any cycle, so flits of two different list messages can interleave. There is no
  mechanism to hold a grant until the flit tagged `last`.

## 3. Requirements
1. Message boundaries preserved — once granted, an input holds the output until a
   flit with `last` transfers.
2. Feed-forward — no combinational path from `out_ready` into input selection.
3. Pipelined by a parameter, with an output FIFO absorbing the pipeline latency.
4. Optional input buffering.
5. Telemetry for observability.
6. Uniform handling of single-flit messages (every flit is `last`) and list
   windows.

## 4. Interface
```python
# Module-level constant: extra output-FIFO depth over the pipeline length,
# covering the credit round-trip.
SLACK = 2

def ChannelArbiter(
    input_channels: List[ChannelSignal],
    clk: ClockSignal,
    rst: Signal,
    *,
    stages: int = 1,                          # output pipeline register stages
    output_fifo_depth: Optional[int] = None,  # default: stages + SLACK
    buffer_inputs: bool = True,               # optional per-input skid buffer
    telemetry: bool = True,
    telemetry_prefix: str = "",               # AppID name prefix for uniqueness
) -> ChannelSignal
```
Sequential (needs `clk`/`rst`), unlike `ChannelMux`. All inputs share type and
signaling (ValidReady); output type equals input type. `output_fifo_depth` must
be `> stages`; it is validated and defaults to `stages + SLACK`. A single input
is returned unchanged.

## 5. Last-flit detection (auto from type)
Helper `_flit_last`:
- Inner type is a `Window` whose lowered frame struct exposes a `last` field ->
  read `data.unwrap()["last"]` (the `last` convention on `Window`, `types.py`).
- Plain (non-window) data -> constant `1` — each transfer is a complete message.
- `Window` with no discoverable `last` field -> **raise** (fail loud), never
  silently interleave list flits.

## 6. Architecture
```mermaid
flowchart LR
  I0[ch 0] --> B0[skid buf<br/>optional]
  I1[ch 1] --> B1[skid buf<br/>optional]
  In[ch N-1] --> Bn[skid buf<br/>optional]
  B0 --> M[N:1 data mux]
  B1 --> M
  Bn --> M
  B0 -. valid/last .-> A[Round-robin arbiter<br/>grant / busy / rr_ptr / credits<br/>registered]
  B1 -. valid/last .-> A
  Bn -. valid/last .-> A
  A -- grant index --> M
  M --> P[pipeline<br/>stages regs<br/>no backpressure]
  P --> F[seq.FIFO<br/>depth = stages + SLACK]
  F --> O[out]
  F -. pop / not-empty .-> A
  A -. taps .-> T[Telemetry]
```
**Feed-forward output stage.** The mux output goes through `stages` plain
register stages (fixed latency, *no* backpressure) into a seq `FIFO` (`seq.py`,
`push`/`pop`/`full`/`empty`); the FIFO output is wrapped as a ValidReady channel
for `out`. Because the pipeline cannot stall, the FIFO must have room for every
in-flight beat, hence `depth = stages + SLACK`. A **credit counter** in the
arbiter tracks launched-but-not-yet-drained beats:
- `credit = depth`; decrement when the arbiter launches a beat, increment when
  the FIFO is popped downstream.
- The arbiter may launch only while `credit > 0`.

Downstream `ready`/pop reaches the arbiter only as a registered credit
increment — never combinationally. That is what makes the component feed-forward
regardless of `stages`.

## 7. Control — arbiter FSM
```mermaid
stateDiagram-v2
  [*] --> IDLE
  IDLE --> BUSY: winner_valid / latch grant (1-cycle arm)
  BUSY --> BUSY: launch flit, not last
  BUSY --> BUSY: last flit and next winner_valid / re-grant, rr_ptr=grant+1
  BUSY --> IDLE: last flit and no winner
```
- Unlocked (IDLE): round-robin over the registered input valids starting after
  `rr_ptr` -> winner. Latch `grant`, go BUSY.
- Locked (BUSY): hold `grant` (list contiguity) until a launched flit has `last`
  set. Re-arbitrate *during* that last flit (search from `grant+1`) to avoid
  inter-message bubbles.
- Backpressure to producers: `ready[i] = busy & (grant==i) & (credit>0)` — a
  single AND. With `buffer_inputs=True` a 1-deep skid buffer localizes it
  further.

## 8. Input buffering (optional)
`buffer_inputs=True` (default, recommended for FMax) inserts a 1-deep skid buffer
per input, localizing each producer's `ready`. Set it `False` when producers
already batch/prepare their messages (e.g. accumulate a whole list before
presenting it). Correctness and list-integrity are identical either way; only the
timing/area tradeoff differs.

## 9. Telemetry
Emitted via `Telemetry.report_signal(clk, rst, AppID, data)` when
`telemetry=True`. All AppIDs prefixed with `telemetry_prefix` for uniqueness:
- `selectedChannel` — registered `grant` index (current owner).
- `busy` — output currently owned.
- `grantCount_<i>` — served beats per input (traffic distribution / starvation).
- `maxListLen` — running max of per-message flit count.
- `totalFlits`, `totalMessages` — host computes average list length =
  `totalFlits / totalMessages` (avoids a hardware divider).
- `arbSwitches` — number of grant changes (contention indicator).
- `inflightHighWater` — max output in-flight occupancy (`depth - credit`) to
  right-size `output_fifo_depth`.

Counters use `constructs.Counter`; max/high-water use a compare-and-update
register. Zero hardware cost when `telemetry=False`.

## 10. Correctness
- List contiguity by construction (grant locked first-flit -> `last`).
- No starvation — `rr_ptr` advances past the input just served.
- No FIFO overflow — credit counter never lets in-flight exceed `depth`.
- Semantics vs `ChannelMux` — identical message set and per-input ordering on the
  output; only added latency differs.

## 11. Non-goals (v1)
- Not a drop-in replacement — `ChannelMux` retained.
- Single shared input type/signaling (ValidReady); no width/type conversion.
- Serial/union window framing not auto-detected (rejected, not silently broken).

## 12. Resolved decisions
- Output FIFO: seq `FIFO` internally; ValidReady output.
- `buffer_inputs` default: `True`.
- `SLACK` (extra output-FIFO depth over `stages`): module-level constant `= 2`.
