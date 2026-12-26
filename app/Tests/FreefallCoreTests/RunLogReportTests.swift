import FreefallCore
import Testing

@Suite struct RunLogReportTests {
    let hint = "Run log may be incomplete. Check free disk space and write permissions for the log folder."

    @Test(arguments: ["run log stopped: cannot write ", "run log may be incomplete: cannot close "], ["\n", "\r\n"])
    func theReportKeepsOnlyTheHint(prefix: String, newline: String) {
        let warning = prefix + "private folder/run.jsonl: private OS message"
        let log = ["brain listening", warning, "task 7 done: private summary"].joined(separator: newline)
        let result = DiagnosticReport.safeLines(log, secrets: [])
        #expect(result.lines == ["brain listening", hint, "task 7 done"])
        #expect(result.left == 0)
    }

    @Test(arguments: ["", "    ", "\t"])
    func aWarningCannotBeCopiedByTracebackHandling(indent: String) {
        let result = DiagnosticReport.safeLines("""
            Traceback (most recent call last):
            \(indent)run log stopped: cannot write private-folder/run.jsonl: private OS message
            task 8 done: private summary
            """, secrets: [])
        #expect(result.lines == ["Traceback (most recent call last):", hint, "task 8 done"])
    }

    @Test(arguments: ["", "  ", "\t "])
    func aWarningAfterACarriageReturnReplacesTheWholeLine(indent: String) {
        let log = "provider ready\r\(indent)run log may be incomplete: cannot close private.jsonl: private reason"
        #expect(DiagnosticReport.safeLines(log, secrets: []).lines == [hint])
    }

    @Test func similarLinesStayOut() {
        let result = DiagnosticReport.safeLines("""
            run log stopped: cannot write
            run log may be incomplete: cannot close
            run log stopped: cannot read private.jsonl
              run log stopped: cannot write private.jsonl
            task 1 done: run log stopped: cannot write private.jsonl
            """, secrets: [])
        #expect(result.lines == ["task 1 done"] && result.left == 4)
    }

    @Test func theHintCountsTowardsTheLimit() {
        let result = DiagnosticReport.safeLines("""
            brain listening
            run log stopped: cannot write private.jsonl: private reason
            task 9 done: private summary
            """, secrets: [], limit: 2)
        #expect(result.lines == [hint, "task 9 done"])
        #expect(result.left == 1)
    }

    @Test func sanitizedAgentTraceLinesAreKeptAndTamperedLinesAreDropped() {
        let validStep = "agent.trace ts=2026-12-25T06:35:12Z agent=skydive sid=a1b2c3d4 turn=1 step=2 idx=1 ev=step in=voice mode=drive tier=inspect inspect_src=model hires=ok src=2048x1280 sent=1024x640 tiles=640 roi=1 wire_b=196210 verbs=click ctrl=observe rcpt=dispatched ttft_ms=19 dur_ms=420 in_tok=1216 out_tok=8 jpeg_q=89 jpeg_sub=0"
        let validDowngraded = "agent.trace ts=2026-12-25T06:35:13Z agent=skydive sid=a1b2c3d4 turn=1 step=3 idx=2 ev=step in=voice mode=drive tier=inspect inspect_src=click_loop hires=ok src=2048x1280 sent=1280x768 tiles=960 downgraded=1 wire_b=240100 verbs=click ctrl=observe rcpt=dispatched ttft_ms=25 dur_ms=460 jpeg_q=64 jpeg_sub=2"
        let validCode = "agent.trace ts=2026-12-26T05:00:00Z agent=skydive sid=a1b2c3d4 turn=1 step=1 idx=0 ev=step in=voice mode=drive ctrl=failed rcpt=error err=ConnectionClosedError code=4400"
        let validSpeaker = "agent.trace ts=2026-12-26T05:00:01Z agent=skydive sid=a1b2c3d4 ev=speaker_rejected in=voice mode=drive voiced_ms=600 speaker_reason=mismatch speaker_similarity=0.250"
        let validEnd = "agent.trace ts=2026-12-25T06:35:14Z agent=skydive sid=a1b2c3d4 turn=1 ev=turn_end in=voice mode=drive steps=2 outcome=done cruise=1 inspect=1 model_inspect=1 auto_inspect=0 hires_ok=1 hires_miss=0 verbs=inspect,click dur_ms=1200"
        let tampered = [
            "agent.trace ts=2026-12-25T06:35:12Z agent=skydive ev=step note=\"Dana secret\"",
            "agent.trace ts=2026-12-25T06:35:12Z agent=skydive ev=step unknown=123",
            "agent.trace ts=2026-12-25T06:35:12Z agent=skydive ev=step model=https://evil.example/v1",
            "agent.trace ts=2026-12-25T06:35:12Z agent=skydive ev=step model=/var/private/secret",
            "agent.trace ts=2026-12-25T06:35:12Z agent=skydive ev=step model=sk-proj-1234567890",
            "agent.trace ts=2026-12-25T06:35:12Z agent=skydive ev=step verbs=click,pay_dana",
            "agent.trace ts=2026-12-25T06:35:12Z agent=skydive ev=step turn=abc",
            "agent.trace ts=2026-12-26T05:00:00Z agent=skydive ev=step code=abc",
            "agent.trace ts=2026-12-26T05:00:01Z agent=skydive ev=speaker_rejected speaker_reason=secret",
            "agent.trace ts=2026-12-26T05:00:01Z agent=skydive ev=speaker_rejected speaker_similarity=1.500",
            "agent.trace ts=2026-12-25T06:35:12Z agent=skydive",
        ]
        let log = ([validStep, validDowngraded, validCode, validSpeaker] + tampered + [validEnd]).joined(separator: "\n")
        let result = DiagnosticReport.safeLines(log, secrets: ["sk-proj-1234567890"])
        #expect(result.lines == [validStep, validDowngraded, validCode, validSpeaker, validEnd])
        #expect(result.left == tampered.count)
    }
}
