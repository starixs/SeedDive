#!/usr/bin/env bash
# Lane B (Client Final Review & Native Execution · macOS System) full offline
# evaluation suite & regression verification runner.
#
# Runs:
#   1. Static lint & boundary guards (no bare @State, no conflict markers,
#      whole-app/Sources VoiceProcessingIO A2DP guard)
#   2. Focused Lane B test tree & quantitative KPI scorecard
#   3. Full FreefallCoreTests + FreefallClientTests regression sweep
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

echo "=== [1/4] Static Lint, Conflict & Whole-Source Audio A2DP Checks ==="
make ci-swift-lint
make ci-conflicts

if grep -rnE "setVoiceProcessingEnabled|kAudioUnitSubType_VoiceProcessingIO" app/Sources/; then
  echo "FAIL: VoiceProcessingIO reference found in app/Sources/ (violates A2DP no-HFP-downgrade rule)"
  exit 1
fi
echo "audio-a2dp-guard: ok (0 VoiceProcessingIO references across app/Sources/)"

echo "=== [2/4] Running Focused Lane B Test Tree & Quantitative Evaluation ==="
LANE_B_FILTER="UnifiedClockTests|UnifiedClockTapTests|FinalReviewGateCoreTests|FinalReviewGateTests|HighRiskKeyboardAndTimeoutTests|LocalAXGuardTests|FinderDirectoryOpenTests|FolderOpenTests|LaneBEvaluationTests|BackgroundMouseTests|MetalTileDiffTests|SecureFieldMaskTests|ProcessIdentityTests|MicTapFormatTests|MicRouteChangeTests|SafetyTests|P0HardeningTests|ProtocolSpecTests"

LANE_B_FILTER+="|LaneBDispatchTests|LaneBNativeBoundaryTests|AXReadTests|BackgroundSelectAllTests|PlanningTakeoverTests|SingleWindowTests|DisplayMoveTests"
LOG_FILE=$(mktemp)
trap 'rm -f "$LOG_FILE"' EXIT

app/scripts/test.sh --no-parallel --filter "$LANE_B_FILTER" 2>&1 | tee "$LOG_FILE"

echo ""
echo "=== [3/4] Running Full FreefallCoreTests + FreefallClientTests Regression Sweep ==="
app/scripts/test.sh --no-parallel --filter "FreefallCoreTests|FreefallClientTests"

echo ""
echo "=== [4/4] Lane B Offline Synthetic Scorecard (Real-App Verification Required Separately) ==="
grep -E "FinalReviewGate latency|LANE_B_EVAL_SUMMARY|Test run with" "$LOG_FILE"
if ! grep -q 'LANE_B_EVAL_SUMMARY .*"status":"OFFLINE_PASS"' "$LOG_FILE"; then
  echo "FAIL: missing or unsuccessful Lane B scorecard"
  exit 1
fi
echo "Lane B Offline Synthetic Suite + Full Core/Client Regression: PASS (does not replace real-app verification)"
