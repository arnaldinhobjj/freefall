import Testing
@testable import FreefallApp

@Test func aMutedMicrophoneOpensOnlyWhileTheTalkKeysAreHeld() {
    #expect(AppState.micOpen(live: true, muted: false, listening: false))
    #expect(!AppState.micOpen(live: true, muted: true, listening: false))
    #expect(AppState.micOpen(live: true, muted: true, listening: true))  // push to talk
    #expect(!AppState.micOpen(live: false, muted: false, listening: false))
    #expect(AppState.micOpen(live: false, muted: false, listening: true))
}

@Test(arguments: [true, false])
func commandDGoesFromVoiceToTypingAndBack(focused: Bool) {
    // The bar opens with the cursor in its field, so Live unmuted is voice either way.
    let typing = SessionBarModel.switchInput(live: true, muted: false, focused: focused)
    #expect(typing.muted)
    #expect(typing.focused)
    let voice = SessionBarModel.switchInput(live: true, muted: typing.muted, focused: typing.focused)
    #expect(!voice.muted)
    #expect(!voice.focused)
}

@Test func commandDFocusesTheFieldWhenMutedWithTheButton() {
    let next = SessionBarModel.switchInput(live: true, muted: true, focused: false)
    #expect(next.muted)
    #expect(next.focused)
}

@Test func commandDOnlyMovesTheCursorWithLiveOff() {
    let typing = SessionBarModel.switchInput(live: false, muted: false, focused: false)
    #expect(!typing.muted)
    #expect(typing.focused)
    let left = SessionBarModel.switchInput(live: false, muted: false, focused: true)
    #expect(!left.muted)
    #expect(!left.focused)
}
