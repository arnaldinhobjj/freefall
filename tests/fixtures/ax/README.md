# Accessibility fixtures

Each `*.json` file here is one app's element table (the `ax.elements` payload
the Mac client sends) plus cases that `tests/test_ax_fixtures.py` replays
through the brain, with the test playing the client. No Mac, model or OS
input is needed, so they run in CI on every platform.

## Record a real one (on a Mac)

1. Open the app and the window you want to test.
2. `app/build/freefall-client elements --app "Mail" --fixture tests/fixtures/ax/mail-compose.json`
3. Open the file and remove anything private: it holds the text the app
   shows (subjects, names, file names). Keep `"synthetic": false`.
4. Add `cases`:
   - `{"say": "click the Send button", "expect": "press #7"}`: a spoken
     request that must turn into this element line without a model.
   - `{"act": "type #3 \"hello\"", "expect": "type #3 \"hello\""}`: a line
     that must reach the client unchanged.
   - `{"act": "press #7", "confirm": true}`: a line that must ask first.
   - `{"act": "press #9", "rejected": "disabled"}`: a line the brain must
     refuse, with this text in the reason.

Files with `"synthetic": true` were written by hand, not read from an app.
They only show the format; a real capture is worth more.
