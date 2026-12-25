#!/usr/bin/env bash
# Lane B (Client Final Review & Native Execution · macOS System) full offline
# evaluation suite & Go/No-Go verification runner.
#
# Runs:
#   1. Static lint & boundary guards (no bare @State, no conflict markers, no VoiceProcessingIO)
#   2. Full Lane B test tree:
#      - Step 1: Unified monotonic clock & hardware CGEvent timestamp alignment
#      - Step 2: 5-gate FinalReviewGate, 200-round flight-window preemption, 0 flash draws, <1ms P95
#      - Step 3: High-risk clicks/Return/chords, defaultButton guard, 50ms AX timeout fail-closed, voice bypass defense
#      - Step 4: Finder background directory open bounded menu recheck (100 trials >= 99%)
#      - Step 5: 50-round 4-app adversarial stress, double-Esc <50ms release, Dry-Run, TCC/Privacy/A2DP boundaries
#   3. Existing Lane B foundation suites (MetalTileDiff, SecureFieldMask, ProcessIdentity, MicTapFormat,
#      MicRouteChange, Safety, P0Hardening, ProtocolSpec)
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

echo "=== [1/4] Static Lint & Conflict Checks ==="
make ci-swift-lint
make ci-conflicts

echo "=== [2/4] Static Audio A2DP Guard (No VoiceProcessingIO) ==="
if grep -rn "setVoiceProcessingEnabled" app/Sources/FreefallClient/Audio.swift; then
  echo "FAIL: setVoiceProcessingEnabled found in Audio.swift (violates A2DP no-HFP-downgrade rule)"
  exit 1
fi
echo "audio-a2dp-guard: ok (0 VoiceProcessingIO references)"

echo "=== [3/4] Running Complete Lane B Test Tree & Quantitative Evaluation ==="
LANE_B_FILTER="UnifiedClockTests|UnifiedClockTapTests|FinalReviewGateCoreTests|FinalReviewGateTests|HighRiskKeyboardAndTimeoutTests|LocalAXGuardTests|FinderDirectoryOpenTests|FolderOpenTests|LaneBEvaluationTests|MetalTileDiffTests|SecureFieldMaskTests|ProcessIdentityTests|MicTapFormatTests|MicRouteChangeTests|SafetyTests|P0HardeningTests|ProtocolSpecTests"

LOG_FILE=$(mktemp)
trap 'rm -f "$LOG_FILE"' EXIT

app/scripts/test.sh --no-parallel --filter "$LANE_B_FILTER" 2>&1 | tee "$LOG_FILE"

echo ""
echo "=== [4/4] Lane B Offline Synthetic Scorecard (Real-App Verification Required Separately) ==="
grep -E "FinalReviewGate latency|LANE_B_EVAL_SUMMARY|Test run with" "$LOG_FILE" || true
echo "Lane B Offline Synthetic Suite: PASS (does not replace real-app verification)"
