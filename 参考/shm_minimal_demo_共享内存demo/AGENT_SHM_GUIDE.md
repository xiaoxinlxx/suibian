# LKVM v1 Shared Memory Integration Guide (Agent-Readable Spec)

Target consumer: `E:\lie_yolo_gemini\minigame_unified_web_release\shm_capture.py` (`LocalKVMShmClient`, `discover_shm_streams`, `probe_shm_status`, `ThreadedShmCapture`) and `server.py`.

Use this guide when implementing a frame producer (Python, C/C++, Rust, etc.) that streams video frames into the existing UnifiedMonitor minigame recognizer via zero-copy Windows shared memory.

---

## 1. Quick Start & Reference Files

- Minimal runnable producer + self-test: `E:\lie_yolo_gemini\shm_minimal_demo\shm_minimal_demo.py`
- Consumer implementation: `E:\lie_yolo_gemini\minigame_unified_web_release\shm_capture.py`
- Run self-test (verifies discovery, `probe_shm_status`, pixel-exact `read_bgr`, and clean `writer_pid=0` shutdown):
  ```bash
  python shm_minimal_demo.py --self-test
  ```
- Stream synthetic `1280x720` BGR frames @ 30 FPS for UnifiedMonitor Web UI pickup:
  ```bash
  python shm_minimal_demo.py --name LocalKVM_Frame_v1 --width 1280 --height 720 --fps 30
  ```

---

## 2. Binary Memory Layout (Little-Endian)

Total Section size **MUST** be at least `64 + 2 * slot_size` bytes:

```text
Offset 0                        .. 63                     : 64-byte LKVMHeader
Offset 64                       .. 64 + slot_size - 1     : Slot 0 pixel payload
Offset 64 + slot_size           .. 64 + 2*slot_size - 1   : Slot 1 pixel payload
```

### 64-Byte Header (`struct.Struct("<4sIIIIIIIQQI12x")`)

| Offset | Size | C Type | Python `struct` | Field | Contract |
|---:|---:|---|---|---|---|
| `0` | 4 | `char[4]` | `4s` | `magic` | Fixed ASCII `b"LKVM"` |
| `4` | 4 | `uint32_t` | `I` | `version` | Fixed `1` |
| `8` | 4 | `uint32_t` | `I` | `slot_size` | Fixed per-slot capacity in bytes (`6144 .. 67108864`). Do not change after creation; allocate for worst-case resolution (e.g. `1920*1080*4` rounded up to 4096) |
| `12` | 4 | `uint32_t` | `I` | `active_slot` | Index of the newest complete frame (`0` or `1`) |
| `16` | 4 | `uint32_t` | `I` | `width` | Frame width in pixels (`64 .. 4096`) |
| `20` | 4 | `uint32_t` | `I` | `height` | Frame height in pixels (`64 .. 2160`) |
| `24` | 4 | `uint32_t` | `I` | `fmt_code` | Pixel format ID (`0..10`, see Section 3) |
| `28` | 4 | `uint32_t` | `I` | `data_len` | Exact byte count of current frame payload (`<= slot_size` and `<= 35389440`) |
| `32` | 8 | `uint64_t` | `Q` | `seq` | Strictly monotonic frame sequence starting at `1` (`0` = no frame yet; restarting from `1` resets reader tracking automatically) |
| `40` | 8 | `uint64_t` | `Q` | `timestamp_ns` | Monotonic nanoseconds (`time.perf_counter_ns()` or Win32 QPC ns) |
| `48` | 4 | `uint32_t` | `I` | `writer_pid` | Live writer PID; **MUST be written to `0` on graceful exit** before closing the handle |
| `52` | 12 | `uint8_t[12]` | `12x` | `reserved` | Zero-filled |

---

## 3. Supported Uncompressed Pixel Formats (`fmt_code`)

Compressed codecs (MJPG, H.264, H.265, PNG, JPEG) are rejected. Payloads must be **tightly packed** (zero row-stride / `RowPitch` padding).

| `fmt_code` | Name | Layout | Exact `data_len` | Dimension Rules | Notes |
|---:|---|---|---|---|---|
| `0` | `YUY2` | 4:2:2 packed | `w * h * 2` | `w % 2 == 0` | Capture cards / USB UVC |
| `1` | `BGR` | 24bpp | `w * h * 3` | any `64..4096 x 64..2160` | **Best for OpenCV / Python** (zero color conversion on read) |
| `2` | `NV12` | 4:2:0 planar | `w * h * 3 // 2` | `w % 2 == 0` and `h % 2 == 0` | Hardware decoders / MediaFoundation |
| `3` | `BGRA` | 32bpp | `w * h * 4` | any | **Best for Win32 DXGI / WGC** (strip `RowPitch` padding!) |
| `4` | `RGB` | 24bpp | `w * h * 3` | any | Raw RGB24 |
| `5` | `RGBA` | 32bpp | `w * h * 4` | any | Raw RGBA32 |
| `6` | `UYVY` | 4:2:2 packed | `w * h * 2` | `w % 2 == 0` | Capture cards |
| `7` | `I420` | 4:2:0 planar | `w * h * 3 // 2` | `w % 2 == 0` and `h % 2 == 0` | Planar YUV |
| `8` | `NV21` | 4:2:0 planar | `w * h * 3 // 2` | `w % 2 == 0` and `h % 2 == 0` | Semi-planar YVU |
| `9` | `YV12` | 4:2:0 planar | `w * h * 3 // 2` | `w % 2 == 0` and `h % 2 == 0` | Planar YVU |
| `10` | `YVYU` | 4:2:2 packed | `w * h * 2` | `w % 2 == 0` | Capture cards |

---

## 4. Naming, Discovery, Security Limits & Synchronization Rules

### Naming & Auto-Discovery
- Regex: `^[A-Za-z0-9_.\-]{1,128}$` (recommended default: `LocalKVM_Frame_v1`).
- **DO NOT** prepend `Global\` (rejected by `normalize_shm_name`). Create inside the current Windows desktop session (`CreateFileMappingW(..., L"LocalKVM_Frame_v1")` or Python `SharedMemory(name="LocalKVM_Frame_v1", create=True, size=...)`).
- `discover_shm_streams()` enumerates `\Sessions\<SessionId>\BaseNamedObjects` `Section` objects via `NtQueryDirectoryObject`, peeks 64 bytes for `magic == b"LKVM"` and `version == 1`, verifies live `writer_pid` and advancing `seq`, and auto-selects active streams without needing a hardcoded name.
- **Privilege parity**: Writer and UnifiedMonitor must run under the same Windows integrity level (both normal user or both Administrator).

### Reader Hard Bounds (`shm_capture.py`)
- `64 <= width <= 4096`
- `64 <= height <= 2160`
- `6144 <= slot_size <= 67108864` (64 MiB)
- `data_len == expected_len(fmt_code, width, height)` AND `data_len <= slot_size` AND `data_len <= 35389440`

### Lock-Free Double-Buffering Ordering (MUST FOLLOW)
1. **Pick inactive slot**: `next_slot = 0 if seq == 0 else (1 - active_slot)`.
2. **Write payload first** into `offset = 64 + next_slot * slot_size`.
3. **Memory barrier** (in C/C++: `std::atomic_thread_fence(std::memory_order_release)`).
4. **Publish header**: write 64-byte header with `active_slot = next_slot`, incremented `seq`, `width`, `height`, `fmt_code`, `data_len`, `timestamp_ns`, `writer_pid`.
5. **Graceful exit**: before closing the mapping handle, write `writer_pid = 0` in the header.
6. *Reader guarantee*: Reader copies payload after reading `H1`, re-reads `H2`, and accepts only if `H2[:48] == H1[:48]` (Case A) OR writer advanced exactly 1 frame into the other slot with identical geometry/format (Case B).

---

## 5. Minimal Integration Examples

### Python Producer (`LkvmShmWriter` from `shm_minimal_demo.py`)

```python
from shm_minimal_demo import LkvmShmWriter
import numpy as np

with LkvmShmWriter(name="MyGame_SHM", max_width=1920, max_height=1080, max_bpp=3) as w:
    frame_bgr = np.zeros((720, 1280, 3), dtype=np.uint8)
    w.publish_bgr(frame_bgr)
```

### Connecting via UnifiedMonitor Web UI / HTTP API
- **Web UI**: Select capture source `共享内存` (`shm`). Leave name empty for auto-discovery or input your section name, then start monitoring.
- **HTTP API** (requires `Origin`/`Host` `127.0.0.1` + `X-Unified-Token` header from `<meta name="mxd-api-token">`):
  - Discover active streams: `GET /api/shm/list` or `POST /api/shm` with `{"action": "discover"}`
  - Probe a stream: `GET /api/shm?name=LocalKVM_Frame_v1` or `POST /api/shm` with `{"shm_name": "LocalKVM_Frame_v1"}`
  - Start recognition on SHM: `POST /api/start` with `{"kind": "shm", "shm_name": "LocalKVM_Frame_v1"}`

---

## 6. Troubleshooting Checklist for Agents

| Symptom / Error | Likely Cause | Fix |
|---|---|---|
| `无法访问共享内存...权限被拒绝` | Writer runs elevated (Admin) while reader is unelevated (or vice versa) | Run both under the same Windows privilege level |
| `请勿添加 Global\ 前缀` | Name starts with `Global\` | Use bare name like `LocalKVM_Frame_v1` (session-local) |
| `当前无活跃写入进程 (writer_pid=0 / 已退出)` | Writer left `writer_pid=0` or crashed/exited | Set `writer_pid = GetCurrentProcessId()` / `os.getpid()` while alive |
| `帧数据长度 X 与理论长度 Y 不匹配` | DXGI `RowPitch > width * 4` or `data_len` mismatch | Copy rows tightly without stride padding: `data_len == width * height * bpp` |
| `尚未写入有效画面帧 (seq=0)` | Header initialized but `publish` never called | Publish at least 1 frame (`seq >= 1`) |
| Reader raises `SHM_STALL` | Writer stopped updating `seq` for `> 2.0s` (or `pid` exited) | Push heartbeat frames or keep publishing at steady FPS; set `writer_pid=0` on stop |
