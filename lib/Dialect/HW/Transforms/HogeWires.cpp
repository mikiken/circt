#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/HW/HWPasses.h"
#include "mlir/Pass/Pass.h"

namespace circt {
namespace hw {
#define GEN_PASS_DEF_HOGEWIRES
#include "circt/Dialect/HW/Passes.h.inc"
} // namespace hw
} // namespace circt

namespace {
// A test pass that simply replaces all wire names with foo_<n>
struct HogeWiresPass : circt::hw::impl::HogeWiresBase<HogeWiresPass> {
  void runOnOperation() override;
};
} // namespace

void HogeWiresPass::runOnOperation() {
  size_t nWires = 0; // Counts the number of wires modified
  getOperation().walk([&](circt::hw::WireOp wire) {
    wire.setName("hoge_" + std::to_string(nWires++));
  });
}

namespace circt {
namespace hw {
std::unique_ptr<mlir::Pass> createHogeWiresPass() {
  return std::make_unique<HogeWiresPass>();
}
} // namespace hw
} // namespace circt