import Testing
@testable import FreefallCore

@Suite struct StepPaceTests {
    @Test func waitsUntilTheScreenIsQuiet() {
        #expect(StepPace.wait(now: 10, acted: nil, changed: 9.9) == 0)  // no step yet
        #expect(abs(StepPace.wait(now: 10, acted: 10, changed: nil) - 0.5) < 0.001)
        #expect(abs(StepPace.wait(now: 10.6, acted: 10, changed: 10.5) - 0.4) < 0.001)
        #expect(StepPace.wait(now: 11, acted: 10, changed: 10.4) == 0)
    }

    @Test func aScreenThatNeverSettlesHoldsAStepTwoSecondsAtMost() {
        #expect(abs(StepPace.wait(now: 11.9, acted: 10, changed: 11.9) - 0.1) < 0.001)
        #expect(StepPace.wait(now: 12, acted: 10, changed: 12) == 0)
    }
}
