# Background mode: real-app test plan

Goal: know which apps Background mode works in, put that list in the
README, and keep a recorded Accessibility table of each app as a test
fixture. This needs a Mac with Freefall built (`make app`), Accessibility
and Screen Recording allowed, and about two hours.

## Before you start

1. `freefall bg-stats --reset` so only this pass is counted.
2. Make sure zero retention is off (Settings > Privacy), or nothing is counted.
3. Start the brain with the model you use day to day: `freefall serve`.
4. Use test accounts or throwaway content. Set Settings > Safety > Permissions
   to Default, so that steps that would send something stop at the
   confirmation pill: press Cancel. In Full access they are only delayed by
   3 seconds.

## For each app

1. Open the app on the window named below.
2. Save its element table as a fixture:
   `app/build/freefall-client elements --app "<App>" --fixture tests/fixtures/ax/<app>-<window>.json`
   Open the file and delete anything private before you commit it.
3. In the Freefall app, pick Background mode, set the target app, and say or
   type the three tasks in the table. Keep working in another app while it
   runs: the target should not come to the front and your pointer should not
   move.
4. Write down for each task: worked / worked after a retry / did nothing /
   wrong thing. "Retry" shows in the run log as a second command with
   `events_only`.
5. Add one or two `cases` to the fixture from what you saw (see
   tests/fixtures/ax/README.md).

## Apps and tasks

| # | App | Window | Task 1 (press) | Task 2 (type) | Task 3 (stops at confirm) |
|---|---|---|---|---|---|
| 1 | Finder | a folder window | "open the Downloads folder" | "search for invoice" | "move the first file to the Trash" |
| 2 | Safari | a new tab | "click the first link" | "type freefall in the address bar and press return" | none |
| 3 | Google Chrome | a new tab | "click the first link" | "search for freefall" | none |
| 4 | Notes | a test note | "make a new note" | "type shopping list" | "delete this note" |
| 5 | TextEdit | a new document | "make the text bold" | "type hello world" | none |
| 6 | Mail | a draft to yourself | "press the attach button" | "type a subject: test" | "send it" |
| 7 | Messages | a chat with yourself | "open the emoji picker" | "type see you soon" | "send it" |
| 8 | Calendar | week view | "go to next week" | "make an event called test at 3 pm" | "delete the event" |
| 9 | Reminders | a test list | "add a reminder" | "type buy milk" | "delete it" |
| 10 | System Settings | Appearance | "switch to dark mode" | "search for battery" | none |
| 11 | Music | Library | "play the first song" | "search for jazz" | none |
| 12 | Slack (Electron) | a test channel | "open the channel details" | "type hello" | "send it" |
| 13 | Visual Studio Code (Electron) | a test folder | "open the file explorer" | "type a comment in the open file" | none |
| 14 | Microsoft Word, if installed | a new document | "make the text bold" | "type hello world" | none |

## After the pass

1. `freefall bg-stats` and paste the table into the README under
   "Supported apps": an app with 90% or more is supported, 60 to 90% is
   partial, below that is not supported yet.
2. Commit the fixtures and run `make test-python`: tests/test_ax_fixtures.py replays
   every fixture.
3. For each app below 90%, note the top error from `freefall bg-stats` and
   open an issue with the run log (`freefall replay`).
