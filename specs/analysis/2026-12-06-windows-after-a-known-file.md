# A GIF frozen by the windows after a known file

| | |
|---|---|
| **Date** | 2026-12-06 |
| **Subject** | Why a GIF sent again stops on a frame: the panel checks of 2026-12-06 |
| **Integration** | `ipixel_color_se` `v0.2.0`, installed from HACS |

This note follows the [2026-12-05 analysis](2026-12-05-frozen-gif-after-reupload.md) and corrects its conclusion. The checks V19, V20 and V22 of the [03-transfer-identity plan](../03-transfer-identity/plan.md) were run on 2026-12-06. They show that **no stored copy is damaged**. A GIF stops because of the windows the integration keeps sending after the panel has said it already has the file.

Frames are counted from 0. Times are HA's local time (CET).

## Summary

- **Every re-send of a multi-window GIF the panel already had froze it**: 7 times out of 7, six through `play_media` and one through the restore after a reconnection.
- **What happens.** The panel recognizes the file at its first window, answers `3` and plays the file again from frame 0. The integration still writes the other windows. When they end, about 2 s later, the GIF stops on the frame it's showing.
- **The frame depends on time, not on the file.** It's the second window's write time divided by the frame delay: frame 7–8 with 250 ms frames, frame 0–1 with 1 s frames, for files with the same frame data.
- **Nothing is damaged.** A file "recovers" as soon as the panel takes it as new, either because it has a new identity or because the panel has forgotten the old one. The 2026-12-05 observations all fit this, H1 and H2 are dropped, and this note calls the new reading **H3**.
- **A GIF in one window** sent again kept playing: after the `3`, nothing more arrives.

## 1. How the checks were run

The plan called for scripts through the local USB adapter, with the integration disconnected. The adapter worked, but it didn't hear the panel: only the ESPHome proxy did. So the checks went **through the integration and the proxy**, the path of the incident:

- The maintainer's GIF client was paused through its own switch, and the phone app was closed.
- `Mode` was set to `clock`, then `Disconnect` was pressed, so that nothing would connect on its own. The first `play_media` connected again, and its restore sent the clock.
- The GIFs were put in HA's `www` folder and sent with `media_player.play_media` and a `/local/` URL. The integration's debug log gave each window's status and timings.
- The maintainer watched the panel after each step, one step at a time.

## 2. The files

Sizes and CRC32s are those of the file the panel gets, after `protocol.image`. Every file except E takes 2 windows: 12,288 bytes, then the rest. Every file except E and S has 56 frames of 250 ms, one of which lasts 1.5 s (frame 23 or 55), and the last frame of X1 and X2 is 10 or 20 ms longer.

| File | What it is | Size | CRC32 |
|---|---|---|---|
| A | The GIF of the 2026-12-05 incident | 17,136 | `b8a8cc68` |
| B | The GIF of 2026-12-04, from the same analysis | 16,776 | `941d865e` |
| G | A GIF of 2026-12-05 that froze the same way at 15:52 that day, when a reconnection sent it three times | 17,112 | `591b6d77` |
| G' | G with its last frame 10 ms longer | 17,112 | `3f935153` |
| C | The client's GIF of 2026-12-06 | 16,658 | `00bad8b2` |
| X1, X2 | B with its last frame 10 ms and 20 ms longer | 16,776 | `87b1f80a`, `892a2dc6` |
| S | B with every frame at 1 s | 16,776 | `187e1d6e` |
| E | A GIF of 16 frames of 150 ms, in **one window** | 5,172 | `5aac724d` |

## 3. What happened

C had been on screen since the client sent it at 10:51, and it played its whole loop. Statuses are those of the first and second window.

| Time | Sent | Statuses | What the panel did |
|---|---|---|---|
| 20:56:48 | A, after a new connection | `1` `3` | Played its whole loop: **A no longer stopped** |
| 20:57:51 | G | `1` `3` | Played its whole loop |
| 21:02:01 | C | `1` `3` | Not watched |
| 21:02:16 | G | `1` `3` | Not watched |
| 21:02:55 | G again | `3` `3` | **Stopped** |
| 21:04:29 | G again | `3` `3` | Started again from frame 0, stopped on the same frame |
| 21:05:00 | G' | `1` `3` | Played its whole loop |
| 21:05:30 | G | `3` `3` | Started again, stopped on the same frame |
| 21:07:41 | X1 | `1` `3` | — |
| 21:07:49 | X1 again | `3` `3` | **Stopped**, where A stopped on 2026-12-05 |
| 21:09:54 | S | `1` `3` | — |
| 21:10:02 | S again | `3` `3` | **Stopped** in its first frames |
| 21:12:15 | S again | `3` `3` | Stopped on frame 0 or 1, matched against a sheet of S's frames |
| 21:16:46 | X2 | `1` `3` | — |
| 21:17:07 | `Disconnect` at 21:17:03, `Auto reconnect` on at 21:17:07: the restore sends `set_time`, orientation, brightness and X2 | `3` `3` | **Stopped** on frame 7 |
| 21:18:18 | E | `3` | Played |
| 21:18:27 | E again | `3` | **Kept playing** |

Every first window took 5.2–5.3 s to write. A `3` at the first window came 0.000 s after its writes returned, like any ACK (V17).

## 4. Where the GIF stops

| File | Second window | Frame delay | Frames shown in that time | Stopped on |
|---|---|---|---|---|
| A (2026-12-05) | 4,848 bytes, in 2.05 s on 2026-12-06 | 250 ms | 8.2 | Frame 8 |
| X1 | 4,488 bytes in 1.95 s | 250 ms | 7.8 | Where A stopped |
| X2, through the restore | 4,488 bytes in 1.94 s | 250 ms | 7.8 | Frame 7 |
| S | 4,488 bytes in 1.94–1.95 s | 1 s | 1.9 | Frame 0 or 1 |

X1, X2 and S have the same frame data, and only their delays differ. If part of a stored file were damaged, they would stop on the same frame. They stop after the same **time** instead: the time the second window takes, counted from the `3` at the first window.

## 5. What it means

**H3**: when the first window of a transfer has the size and CRC32 of a file the panel has, the panel answers `3` and plays that file from the start. Windows that arrive after that `3` don't change the file, but when they end, playback stops on the frame it has reached. The next transfer the panel takes as new plays normally.

H3 explains every observation of 2026-12-05 without a damaged copy:

| 2026-12-05 | Reading |
|---|---|
| A froze after the restore and the client sent it again | Both re-sends were of a file the panel had, and both got their second window |
| A sent again stopped on frame 8 each time | Each re-send restarted it, and its second window always takes about 2 s |
| `Power` off and on left it stopped | Nothing restarted playback |
| A after B still stopped | The panel still had A after B (see below) |
| After a power cut, the restore sent A once, and it stopped | The panel kept A across the power cut |
| A' played | A new identity: no `3` at the first window |
| G froze at 15:52 and got `3` at both windows at 15:57 | The same, on another file |

And on 2026-12-06, A and G played again because the panel had forgotten them: they got `1` at their first window.

**What the panel remembers** is irregular:

- It remembered G after G', a file of the same size that differs in one byte.
- On 2026-12-05 it remembered A after B, and G after a one-window GIF.
- It forgot G after C, and C after A and G.
- A day and four other files later, it had forgotten A and G.
- It keeps what it remembers across a power cut.

The integration doesn't need the rule. The panel's answer at the first window says whether it has the file.

**One-window files** can't show the difference, because their only window always gets `3`. E, sent twice, kept playing. Under H3 that's expected: if the panel had it, nothing came after the `3`.

**Why it wasn't seen before.** The restore has sent the image again on every reconnection since `v0.1.0`. Most GIFs of the earlier checks fit in one window. V17 sent a 58 KB GIF twice in a row and saw `3` at every window, but its outcome doesn't say whether the GIF kept playing. The client's GIFs grew past 12 KB, and the incident of 2026-12-05 was the first frozen GIF anyone noticed.

## 6. Consequences and open questions

- Until a fix, every reconnection with a multi-window GIF on screen freezes it, and so does any `play_media` of the GIF on screen. The next new GIF plays.
- Two ways out, which the plan decides between:
  - stop writing at the first window acknowledged with `3`;
  - make every transfer a new file, with a nonce (D20 of the plan).
- Open questions:
  - Does stopping after a `3` at the first window leave the GIF playing, and does the next transfer work normally?
  - What does the panel do with a transfer that it recognizes and that stops early?
  - Does the stop come when the extra windows end, or when they start? The data fits their end: A at 2.05 s stopped on frame 8, not on frame 0.
- V21, the form of a nonce, wasn't run.
