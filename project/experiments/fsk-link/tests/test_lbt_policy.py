import os
from pathlib import Path
import subprocess
import tempfile
import unittest


class LbtPolicyTest(unittest.TestCase):
    def test_firmware_decision_and_commit_gate(self):
        source = r"""
#include "lbt_policy.h"
#include <cassert>

int main() {
  using namespace lbt;
  static_assert(kNormalBusyLimitUs == 2000, "ordinary BUSY is not a TCXO wait");
  static_assert(kTcxoStartupTicks == 0x500, "20 ms at 64 ticks/ms");
  static_assert(kXoscStartupLimitUs == 25000, "bounded TCXO startup margin");
  auto xosc = [](int64_t lowAt, int64_t deadline, int64_t step = 25) {
    constexpr int64_t released = 100;
    int64_t time = released + 5; // after the 5 us post-NSS guard
    return waitXoscBusy(released, released + deadline, [&] { return time; },
                        [&] { return time < released + lowAt; }, [&] { time += step; });
  };
  const auto cold = xosc(20000, kBudgetUs);
  assert(cold.ready && cold.busy_seen && cold.observed_us == 20005);
  const auto quick = xosc(0, kBudgetUs);
  assert(quick.ready && !quick.busy_seen && quick.observed_us == 5);
  const auto stuck = xosc(kBudgetUs, kBudgetUs);
  assert(!stuck.ready && stuck.busy_seen && stuck.observed_us == 25005);
  const auto deadline = xosc(20000, 5000);
  assert(!deadline.ready && deadline.busy_seen && deadline.observed_us == 5005);
  assert(!xosc(20000, 20000, 5).ready); // LOW on deadline is already late
  assert(!xosc(24995, kBudgetUs, 25000).ready); // observed late after preemption

  assert(allowedRun(true, false, false, 50000, 192, 9));
  assert(allowedRun(true, false, false, 50000, 192, 110));
  assert(!allowedRun(false, false, false, 50000, 192, 9));
  assert(!allowedRun(true, true, false, 50000, 192, 9));
  assert(!allowedRun(true, false, true, 50000, 192, 9));
  assert(!allowedRun(true, false, false, 100000, 192, 9));
  assert(!allowedRun(true, false, false, 50000, 96, 9));
  assert(!allowedRun(true, false, false, 50000, 192, 111));

  Assessment clear;
  Window good{clear};
  assert(good.sample(100, 124, 0x52, 200));
  assert(!permitsTx(clear, 100, 10000, false, true));
  for (int i = 1; i < 50; ++i) assert(good.sample(100 + i * 100, 124 + i * 100, 0x54, 185));
  assert(good.sample(5100, 5124, 0x50, 181));
  assert(!permitsTx(clear, 5124, 10000, false, true));
  assert(good.sample(5124, 5148, 0x54, 190));
  assert(clear.samples == 52 && clear.listen_us == 5000 && clear.peak_dbm_x2 == -181);
  assert(isClearWindow(clear));
  assert(permitsTx(clear, 5324, 10000, false, true));
  assert(!permitsTx(clear, 5325, 10000, false, true));
  assert(!permitsTx(clear, 5123, 10000, false, true));
  assert(!permitsTx(clear, 5124, 5124, false, true));
  assert(!permitsTx(clear, 5124, 10000, true, true));
  assert(!permitsTx(clear, 5124, 10000, false, false));

  for (auto raw : {180, 179}) {
    Assessment busy;
    Window detection{busy};
    assert(detection.sample(100, 124, 0x54, raw));
    assert(busy.decision == Decision::busy && busy.samples == 1 && busy.listen_us == 0);
    assert(busy.peak_dbm_x2 == -raw);
    assert(!isClearWindow(busy));
    assert(!permitsTx(busy, 100, 10000, false, true));
  }
  for (auto status : {0, 0xff, 0x34, 0x56, 0x58, 0x5a, 0x5c, 0x5e}) {
    Assessment error;
    Window invalid{error};
    assert(!invalid.sample(100, 124, status, 181));
    assert(!invalid.sample(200, 224, 0x54, 181)); // cannot rescue a faulted assessment
    assert(error.samples == 0 && !permitsTx(error, 200, 10000, false, true));
  }
  assert(!Window::validReading(0x54, 0) && !Window::validReading(0x54, 255));
  for (auto next : {100, 327, 351}) {
    Assessment stale;
    Window missing{stale};
    assert(missing.sample(100, 124, 0x54, 200));
    assert(!missing.sample(next, next + 24, 0x54, 200));
    assert(stale.decision == Decision::error && stale.samples == 1);
    assert(!permitsTx(stale, next, 10000, false, true));
  }
  assert(mayRecheck(1, 0, kBudgetUs) && mayRecheck(3, 0, kBudgetUs));
  assert(!mayRecheck(4, 0, kBudgetUs));
  assert(!mayRecheck(1, kBudgetUs - kBackoffUs - kListenUs, kBudgetUs));
}
"""
        include_dir = Path(__file__).resolve().parents[1] / "src"
        with tempfile.TemporaryDirectory() as work:
            program = Path(work) / "policy.cpp"
            program.write_text("#include <initializer_list>\n" + source)
            executable = Path(work) / "policy"
            subprocess.run(
                [os.environ.get("CXX", "c++"), "-std=c++11", "-Wall", "-Wextra",
                 "-Werror", "-I", str(include_dir), str(program), "-o", str(executable)],
                check=True,
            )
            subprocess.run([str(executable)], check=True)


if __name__ == "__main__":
    unittest.main()
