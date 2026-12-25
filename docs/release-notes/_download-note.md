## Which file do I need?

| File | Do I need it? | What is it? |
|---|---|---|
| **`TraceWiper-x86_64.AppImage`** | **Yes — this is the app** | Download it, make it executable, and run it. This is the only file you need. |
| `SHA256SUMS` | No (optional) | Checksums if you want to verify your download. |
| `provenance.json` | No (optional) | A build record showing which source commit built this release. |
| `*.sigstore.json` | No (optional) | Keyless Sigstore signature bundles for the AppImage, `SHA256SUMS`, and `provenance.json`. |
| `ffmpeg-n9.1-60-g6e8d120833.tar.gz` | **No — not needed to use TraceWiper** | Source code for the FFmpeg build that is already inside the AppImage. It is attached only because TraceWiper includes GPLv3-licensed FFmpeg, and the GPL requires us to provide its source code. You can safely ignore it unless you want to inspect or rebuild FFmpeg. |

**TraceWiper is still all-in-one.** FFmpeg, Qt, Pillow, HEIC/AVIF support, `jpegtran`, and everything else the app needs are packaged **inside** the single AppImage. The FFmpeg source archive is not a second app or an extra dependency; it is only there for license compliance.
