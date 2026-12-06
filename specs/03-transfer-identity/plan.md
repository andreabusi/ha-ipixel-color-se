# iPixel Color SE: technical plan (03-transfer-identity)

| | |
|---|---|
| **Status** | Done |
| **Date** | 2026-12-06 |
| **Input** | The [2026-12-05](../analysis/2026-12-05-frozen-gif-after-reupload.md) and [2026-12-06](../analysis/2026-12-06-windows-after-a-known-file.md) analyses, the [01-base plan](../01-base/plan.md) §4.3 and §8, the [02-fixes plan](../02-fixes/plan.md), checks V10, V11, V13, V14, V17 and V19–V22 |

On 2026-12-05 a GIF froze on one frame after it was sent twice, identical, on a reconnection. The panel checks of M9 found why. When the panel already has a file, it answers `3` to the first window and plays the file from the start. The windows the integration keeps writing after that `3` stop the GIF on a frame. This unit ends a transfer at the first `3`. It adds no entity, no option and no action, so it has no spec: §1 lists what changes for the user. Section numbers like "plan §4.3" refer to the 01-base plan, and "comparison" to the [2026-11-11 comparison](../analysis/2026-11-11-ble-led-pixel-comparison.md).

The plan was approved on 2026-12-05 with another fix, a unique identity for every transfer (D20). It was revised on 2026-12-06, after M9: D24 replaces D20 (§10).

---

## Summary

- **The problem** (V19): sending again a multi-window GIF that the panel has freezes it, every time.
  - It happens with the restore, on every reconnection in image mode, and with a repeated `play_media`.
  - The panel keeps nothing damaged (V20).
- **The fix** (D24): `IPixelConnection` ends a transfer at the first window acknowledged with `3`. A file the panel has then costs one window, and keeps playing.
- **The nonce of D20 is dropped.** It needed V21, made every re-send a full transfer, and changed the file. It stays the fallback (§3.2).
- **The restore keeps sending the image** on every new connection (D21), and a repeated `play_media` isn't skipped (D22). With D24 both cost one window for a file the panel has.
- **Two milestones**:
  - M9 ran the panel checks V19–V22, and is done.
  - M10 builds the fix, checks it on the panel (V23) and releases `v0.2.1`.

---

## 1. What changes for the user

| Change | 01-base requirement it extends |
|---|---|
| A GIF sent again no longer freezes on a frame: after a reconnection, by the same `play_media` twice, by `media_play` or `Mode` set to `image`, or when the screen comes back on | F8.3, F9.4 |
| A GIF the panel already has comes back faster: one window, about 5 s, instead of the whole file (25 s for a 58 KB GIF) | F8.3, F9.4 |
| Nothing else is visible: the same file, frames, timings and loop | — |

---

## 2. The incident and the checks

The [2026-12-05 analysis](../analysis/2026-12-05-frozen-gif-after-reupload.md) has the incident:

- GIF A played for 13 hours. On a reconnection without a power cut, the restore sent it again, and the client sent it once more right after.
- From then on A stopped at frame 8: when it was sent again, after another GIF, and after a power cut.
- A', which differs in the last frame's delay only, played correctly.

That analysis supposed a damaged copy on the panel (its H1 and H2). The checks of M9, on 2026-12-06, found otherwise. The [2026-12-06 analysis](../analysis/2026-12-06-windows-after-a-known-file.md) has the details:

- **Every re-send of a two-window GIF the panel had froze it**: 7 times out of 7, through `play_media` and through the restore after a reconnection.
- **The panel answers `3` to the first window of a file it has, and plays it from frame 0.** When the integration's second window ends, about 2 s later, the GIF stops on the frame it has reached:
  - frame 7–8 with 250 ms frames;
  - frame 0–1 with 1 s frames.
- **Nothing is damaged.** A and another frozen GIF played their whole loop once the panel had forgotten them and took them as new. A one-window GIF sent again kept playing.
- **The panel remembers files irregularly.** Sometimes it forgets a file after a single other file, sometimes it still has it after more. It keeps them across a power cut.

The checks ran through the integration and the ESPHome proxy, because the local USB adapter didn't hear the panel.

---

## 3. Design

### 3.1 The transfer ends at the panel's `3` (D24)

**Today**: `IPixelConnection._async_attempt` writes every window of a plan, and waits for each ACK, accepting `1` or `3`. After the last window it waits for a `3`, if it hasn't had one. A file the panel has gets `3` at every window (V17), and the windows after the first freeze the GIF (V19).

**Change**:

- In a transfer (a plan with `final_ack`), a window that isn't the last and gets `3` ends the transfer, and the other windows aren't written. The transfer succeeded: the panel has the file and plays it.
- Nothing changes for a one-window transfer or a simple command: their only window is also the last.
- A transfer the panel rejects is still sent once more from its first window (V13). If that attempt gets `3` at a window that isn't the last, it ends there too.
- The controller doesn't change. `_async_send_image` succeeds either way, and the image counts as on the panel.
- The debug log keeps the line of each window. After a `3` that ends the transfer early, it adds `<address> already has this image: skipping N of its M windows`. The last line becomes `Sent image to <address>: B bytes in k of n windows, T s`.
- The panel decides from the size and CRC32 in the window's header (V20). A new file whose size and CRC32 match a file the panel has would be taken for it. With CRC32 and the size that's practically impossible. And it's the panel's own rule: today it would answer `3` and play its copy just the same.

### 3.2 The nonce, dropped (D20)

The plan approved on 2026-12-05 gave every transfer a unique identity: a random 8-byte nonce, drawn by the controller and written into the file by `protocol.image`, so that the panel would never recognize a file. The candidate forms were a GIF comment extension before the trailer and a PNG `tEXt` chunk, to be chosen by V21. After M9 it's dropped:

- It assumed a damaged copy (H1 of the 2026-12-05 analysis). V19 and V20 found none: the GIF freezes because of the windows after a `3`, not because of what the panel keeps.
- It made every re-send a full transfer: 7 s instead of 5 for a 17 KB GIF, and 25 s instead of 5 for a 58 KB one. Each one would also be a full write to the panel's storage.
- It needed V21, which needs probes through the local adapter.
- It changed the file, with a risk that the panel's decoder wouldn't ignore the change.

It stays the fallback if V23 shows that the panel doesn't accept a transfer that ends early.

### 3.3 The restore keeps sending the image (D21)

The alternative is to skip the image in the restore when the panel didn't lose power. That isn't possible today:

- The panel doesn't say whether it lost power, nor what it shows (comparison §3.3).
- The month byte of the info frame can't tell either:
  - it goes to 0 when the panel loses power (V3);
  - any image transfer also sets it to 0 (V15), so in image mode it's always 0;
  - only the clock command sets it, and that shows the clock.
- A new connection replaces the image with the chain-link icon and the built-in GIFs, whether the panel lost power or not (V14). So the image must reach the panel again anyway.
- Showing a stored file without sending it would need the saved slots (comparison §3.5, N13). They aren't checked, and on some panels content sent with save slot 0 halts the slots' play list.

With D24, a re-send of a file the panel has costs its first window and leaves the GIF playing. A panel that no longer has the file gets it whole.

### 3.4 A repeated `play_media` (D22)

The alternative is to skip a `play_media` whose image the panel already got on this connection. It isn't adopted:

- The same URL may serve new content, so only the converted bytes could be compared, not the URL.
- Sending an image again is how a user puts right a panel that shows the wrong thing.
- With D24 a re-send is harmless. It costs one window for a file the panel has.

### 3.5 Wear of the panel's storage

D24 writes less than today: the windows after a `3` aren't sent any more. A file the panel has is recognized at its first window, and isn't written again. New files are written as they are today, and as every image the vendor app sends.

---

## 4. Panel checks

V19–V22 ran in M9, on 2026-12-06, through the integration and the ESPHome proxy, reading the window statuses from the debug log. The local USB adapter didn't hear the panel, so the probes planned at first couldn't connect. The outcomes are in [panel-checks.md](../panel-checks.md).

| Check | Question, in short | Outcome |
|---|---|---|
| V19 | Does an identical re-upload of the file being shown damage it? | It freezes it, every time, with nothing damaged |
| V20 | Does the panel reuse what it keeps for a size and CRC32? | It recognizes the file and plays it. What it remembers is irregular, and kept across a power cut |
| V21 | Which nonce does the panel ignore? | Not run: the nonce is dropped |
| V22 | Does a new identity recover a damaged file? | A new identity plays, but nothing needed recovering |

V23 runs in M10, also through the integration:

| Check | Question, in short | Needed by |
|---|---|---|
| V23 | Does a GIF whose transfer ends at the first `3` keep playing, after a `play_media` and after the restore? Does the next transfer go whole? | D24 |

How a session goes, from M9:

1. The maintainer pauses their GIF client and closes the phone app.
2. `Mode` goes to `clock` before `Disconnect`, so that a later reconnection sends no image.
3. The build is deployed with `scripts/deploy.sh`.
4. Test GIFs go in HA's `www` folder and are sent by `/local/` URL, one step at a time, while the maintainer watches the panel.

---

## 5. Tests

| File | What changes |
|---|---|
| `tests/common.py` | `FakePanel` remembers the identity (size and CRC32) of the last file it took, also across a power cut. It answers `3` to every window of a transfer with that identity, and plays its copy from the start. `frozen` says whether windows came after a `3` to a window that wasn't the last (V19); a clock or a power cycle clears it. |
| `test_connection.py` | A transfer that gets `3` at its first window writes only that window, logs it, and leaves the connection ready for the next command. The last line of a transfer gives the windows sent out of the plan's. |
| `test_controller.py` | The same multi-window GIF sent twice by `play_media`: the second time only its first window goes, the GIF isn't frozen and the player is playing. Another GIF after it goes whole. The restore after a reconnection sends only the first window of the GIF the panel has, and the GIF isn't frozen. |

---

## 6. Work plan

Every milestone ends with green tests, a deploy to the maintainer's HA and a real test, except M9, which changes no code.

| # | Milestone | Content | Panel checks | Done when |
|---|---|---|---|---|
| **M9** | Panel checks | V19–V22, one step at a time with the maintainer watching the panel | **V19**, **V20**, **V21**, **V22** | The outcomes are in panel-checks.md, the fix is decided, and H1 and the trigger of the 2026-12-05 analysis are confirmed or dropped |
| **M10** | Stop at the `3`, and release | §3.1, the tests, V23 through the integration, README, `CLAUDE.md`, version `0.2.1`, tag, installation from HACS on the maintainer's HA | **V23** | A GIF sent again by `play_media` and one sent again by the restore play their whole loop, the next transfer goes whole, and `v0.2.1` runs from HACS |

### Milestone outcomes

The outcomes of the panel checks are in [panel-checks.md](../panel-checks.md).

| Milestone | Date | Outcome |
|---|---|---|
| **M9** | 2026-12-06 | V19, V22 and part of V20 ran through the integration and the ESPHome proxy, and V21 didn't run. A re-send of a multi-window GIF the panel has freezes it every time, and nothing is damaged. H1 and H2 are dropped. The trigger is confirmed, and narrowed to the windows written after a `3`. D24 replaces D20, and V23 checks it in M10. |
| **M10** | 2026-12-06 | `IPixelConnection` ends a transfer at the first window acknowledged with `3` (D24), and the fake panel remembers the last file it took and reports a frozen GIF. **V23**, through the integration and the ESPHome proxy: a GIF sent again by `play_media`, one sent again by the restore, and a three-window GIF ended at their first window and played their whole loop, and the next command and transfer worked. **Release**: the README gives the time of a GIF the display already has, and `v0.2.1` runs from HACS. |

---

## 7. Documentation

- **`CLAUDE.md`**, "What we know about the panel": V19 and V20 under "Transfers and ACKs", at the end of M9, and the outcome of V23 at the end of M10. The "Current state" line at the end of each milestone.
- **`README.md`**: what `0.2.1` fixes.
- **`panel-checks.md`**: the outcomes of V19–V22 (M9) and V23 (M10).

---

## 8. Release

- **Version `0.2.1`** (D23): it fixes a defect, and adds no behavior and nothing to configure.
- Tag `v0.2.1`, published as a GitHub release, installed from HACS on the maintainer's HA, replacing the copy that `deploy.sh` leaves during development.

---

## 9. Risks

| Risk | Effect | Mitigation |
|---|---|---|
| The panel doesn't accept a transfer that ends after its `3`, and waits for the other windows | The GIF doesn't play, or the next command or transfer fails | V23 before the release. The nonce (§3.2) as fallback |
| The panel answers `3` to a window that isn't the last, for a file it doesn't have | An incomplete file | Never seen: a new file gets `1` at every window but the last (V13, V17, V19). And `3` is the panel saying the transfer is done |
| A new file has the size and CRC32 of a file the panel has | The panel plays its own copy | The panel already does that today. CRC32 and the size make it practically impossible |

---

## 10. Decisions

D20–D23 were taken on 2026-12-05, when the plan was approved. D24 was taken on 2026-12-06, at the end of M9, and replaces D20.

| ID | Decision |
|---|---|
| D20 | **Dropped** on 2026-12-06, replaced by D24. Every image transfer would have carried a unique identity: a random 8-byte nonce, drawn by the controller for each transfer and placed in the file by `protocol.image` (§3.2) |
| D21 | The restore keeps sending the image on every new connection: the panel can't tell whether it lost power, and a new connection replaces the image anyway (§3.3) |
| D22 | A repeated `play_media` is sent again, not skipped (§3.4) |
| D23 | The release is `v0.2.1` (§8) |
| D24 | A transfer ends at the first window the panel acknowledges with `3`: the panel already has the file, and windows written after that `3` would freeze it (§3.1) |

Out of scope:
- the client's re-send after a reconnection, fixed in the client;
- the saved slots (comparison N13);
- text, which comes in its own unit.
