# Frozen GIF after an identical re-upload

| | |
|---|---|
| **Date** | 2026-12-05 |
| **Subject** | A GIF that stops at one frame every time it's sent, after it was sent twice on a reconnection |
| **Integration** | `ipixel_color_se` `v0.2.0`, installed from HACS |

On 2026-12-05 a GIF that had played normally for 13 hours started stopping at one frame. It kept stopping whatever was sent, until one byte of it changed. This note records what happened, what was tried on the panel, and what it suggests. The [03-transfer-identity plan](../03-transfer-identity/plan.md) takes it up, with the checks V19–V22.

Frames are counted from 0: "frame 8" is the ninth.

## Summary

- **What happened.** GIF A had played since midnight. At 13:17 a reconnection sent it twice, identical: first the restore, then the client that had sent it at midnight. Both transfers were acknowledged. Since then A stops at frame 8.
- **It isn't the content.** A', which differs from A in one byte (the last frame's delay), plays correctly, and its frame data is identical to A's.
- **It isn't the panel's state.** Another GIF, B, plays correctly. A sent after B still stops, and so does A after a power cut.
- **What's left is the file's identity**: the size and CRC32 in the header of every window. The panel keeps something for that identity, and it survives another file and a power cut: probably a stored copy, damaged. V17 had already seen the panel recognize a file it has: every window of it gets status `3`.
- **The probable trigger, not proven**, is the identical re-upload of the file being shown. The restore makes one on every new connection in image mode.

## 1. The files

| File | What it is | Sent to the panel | CRC32 |
|---|---|---|---|
| A | The GIF of 2026-12-05: 56 frames, 250 ms each except frame 23 (1.5 s), a loop of 15.25 s | 17,136 bytes, in 2 windows of 12,288 and 4,848 bytes | `b8a8cc68` |
| A' | A with the last frame's delay changed from 25 to 26 cs (250 to 260 ms), made for the test | 17,136 bytes, 1 byte different from A | `a961e79b` |
| B | The GIF of the day before: same structure, almost the same content | 16,776 bytes, in 2 windows | `941d865e` |

"Sent to the panel" means after `protocol.image`: resized, re-encoded by pypixelcolor, with the global color table padded (V10). The sizes and CRCs were rebuilt in the HA container with the integration's own `protocol.image`.

The client is the maintainer's GIF generator, an external tool that calls `media_player.play_media` with a URL.

## 2. Timeline

The times are HA's local time (CET), from the history of the `Image player`, `Connected` and `Power` entities. The debug log was off, so the ACK statuses of the windows weren't recorded. No transfer logged a warning.

| Time | Event |
|---|---|
| 12-04 17:36:45–17:36:52 | The client sends B. B plays until midnight, with no reconnection. |
| 12-04 23:59:52–12-05 00:00:00 | The client sends A, in 7.3 s. A plays normally until 13:17. |
| 13:17:46.9 | Connection lost: the maintainer moved the ESPHome proxy to another power supply. **The panel kept its power.** |
| 13:17:48.6 | Connected again. The restore sends `set_time`, orientation and brightness, then A (about 7 s), then reads the firmware. |
| 13:17:56–13:18:03.8 | The client sees the player in `buffering` and calls `play_media` with the same URL: A again, identical, in about 7 s. The player stays in `buffering` from 13:17:48.8 to 13:18:03.8. |
| From then on | A stops at frame 8 and stays there. |

## 3. Tests on the panel

The maintainer ran them through the integration and watched the panel.

| Time | Test | Result |
|---|---|---|
| 14:45:10 | A sent again | Starts again from frame 0, stops at frame 8 |
| 14:46:33 | `Power` off and on, with no transfer | Stays stopped |
| 14:48:17 | B sent | Plays correctly |
| 14:51:43 | A sent after B | Stops at frame 8 again |
| 15:13:20 | Power cut. At 15:13:31 the panel reconnects, and the restore sends A once | Stops at frame 8 |
| 15:17:49 | A' sent | **Plays correctly** |

Every transfer took 7.2–7.4 s, the time it takes to write two windows. The integration always writes every window, so the time doesn't tell whether the panel took the data.

## 4. Static analysis of A

A was rebuilt byte by byte in the HA container:

- It's a valid GIF. The global color table has 256 colors and the local tables 8 or 16, never more than the global one (V10). Every index is within its table, the trailer is there, and the palettes and LZW data are normal.
- Every frame's data is identical to A' bit for bit. The only difference is the delay in the last frame's graphic control extension.
- Frame 8 takes bytes 2,701–2,962 of the file, and frame 9's control extension starts at 2,962. That's far from the boundary between the two windows (12,288) and from any 4 KB boundary (4,096, 8,192). A lost second window, or a lost 4 KB block at the start of the file, would have stopped A somewhere else. The panel's storage layout is unknown, though, so this doesn't rule out a damaged copy.

## 5. What the panel associates with a file

Each window of a transfer starts with `[len LE16][03 00 gif | 02 00 png][option][size LE32][CRC32 LE32][02 gif | 00 png][slot]`, built by pypixelcolor's `_build_send_plan` (01-base plan §8). The integration sends slot 0. The size and CRC32 of the whole file are the only identity the panel can see before it has the data.

What we already knew:

- V13: the panel checks the CRC once the whole file is in.
- V17: when the panel gets a file it already has, **every window gets status `3`**, not only the last one. So it recognizes the file at its first window.

What the incident adds:

- With the same identity, the panel showed the same defect whatever came next: A three more times, after another file, and after a power cut. With another identity (A'), the same frames played.
- So the panel keeps something for an identity, across another file and a power cut.

Two hypotheses (IDs local to this note):

- **H1**: the panel stores the file in non-volatile memory, under its size and CRC32. When a file with the same identity arrives, it plays the stored copy instead of the new data. A's copy got damaged.
- **H2**: what the panel keeps for the identity isn't the file but something derived from it, such as an index of its frames, and that got damaged.

Both lead to the same fix: never send the same identity twice.

## 6. The probable trigger

**This isn't proven.** A started stopping right after two identical re-uploads, while it was being shown, within 15 s of a new connection.

- The restore sends the image again on every new connection (01-base plan §4.3). HA can't know whether the panel lost power, and after a new connection the panel shows its built-in GIFs anyway (V14).
- The month byte of the info frame can't tell either. It goes to 0 when the panel loses power (V3), but any image transfer also sets it to 0 (V15).
- So identical re-uploads are routine. The restore has made one on every reconnection in image mode since `v0.1.0`. On 2026-12-04 at 08:44, after an HA restart, the GIF shown then was sent again identical, and one of its transfers got no ACK within 20 s. Nobody checked what that did to the GIF. If the re-upload is the trigger, it doesn't act every time, or it needs the second re-upload right after the first, as here.
- Other candidates:
  - the new connection itself, which brings up the chain-link icon and the built-in GIFs (V14) while the restore runs;
  - the windows that follow one acknowledged with `3`, which the panel receives after it considers the file complete (V17).
- The client sent A again because it saw the player in `buffering` after the reconnection. That's fixed in the client, outside this repository.

## 7. Open questions

| Question | Check |
|---|---|
| Does an identical re-upload of the file being shown damage what the panel keeps for it? How often? | V19 |
| Does the panel reuse what it keeps for a size and CRC32, also after another file and after a power cut? | V20 |
| Which change to a file gives it a new identity without any visible effect? | V21 |
| Does a new identity recover a damaged file, in a clean test? | V22 |

Telling H1 from H2 isn't needed for the fix.
