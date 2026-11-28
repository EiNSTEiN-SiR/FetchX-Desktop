# FetchX

A fast, lightweight download manager for Windows, by **Emtrix**.

FetchX speeds up downloads by splitting files across multiple connections, resumes them
after interruptions or restarts, grabs videos from the web, and plugs into Chrome and Edge
so your browser downloads go straight to it.

## Features

- **Faster downloads**: multiple connections per file, with automatic resume
- **Reliable**: pause, resume and recover after crashes, restarts or expired links
- **Video grabber**: save videos and streams, with a quality picker
- **Browser integration**: Chrome and Edge extension with a one-click video button
- **Organized**: queues, scheduler, automatic sorting into folders, batch and list import
- **In control**: global and per-download speed limits, clipboard link detection
- **Clean interface**: compact, native-feeling window with dark and light themes, tray icon
  and an optional floating speed meter

## Requirements

- Windows 10 or 11
- Python 3.12 or newer (only when running from source)
- FFmpeg for merging video and audio (`winget install Gyan.FFmpeg`); already included in release builds
- Chrome or Edge for the browser extension (optional)

## Install and run

**Installer (recommended):** download `FetchX-Setup.exe`, run it and follow the steps. It adds a
Start menu entry, an optional desktop shortcut and an option to start FetchX with Windows.
Windows SmartScreen may warn about an unknown publisher: choose **More info → Run anyway**.

**Portable:** download `FetchX-windows-x64.zip`, extract it, and run `FetchX.exe`.

**From source:**

```
pip install -r requirements.txt
python main.py
```

## Browser extension

Chrome and Edge (Manifest V3). Firefox is not supported yet.

1. Start FetchX.
2. Open `chrome://extensions` (or `edge://extensions`) and turn on **Developer mode**.
3. Click **Load unpacked** and select the `browser_extension` folder (inside the install folder,
   or in the source tree). Keep that folder in place.
4. In FetchX open **Options → Browser → Allow pairing**.
5. Within a minute, open the extension's options page and press **Pair**. It should say
   "Connected".

After pairing, browser downloads open in FetchX automatically, and a **Download with FetchX**
button appears when you hover over a video. FetchX must be running for this to work; if it is
closed, the browser downloads the file itself.

## Troubleshooting

- **Downloads still go to the browser:** make sure FetchX is running, the extension is paired and
  "Take over browser downloads" is ticked in the extension popup.
- **Small files stay in the browser:** check the minimum size and file types in
  **FetchX Options → Browser**.
- **"Token rejected":** press **Allow pairing** in FetchX and pair again.
- **Video downloads fail to merge:** install FFmpeg (`winget install Gyan.FFmpeg`).

## License

MIT. See [LICENSE](LICENSE).
