# Im CaptureRecorder

A screen recorder for Windows, made for game sound work. It records high-quality video and saves the sound as separate WAV files that line up with the video.

> **Status:** early version. Feedback is welcome.

## Why use it for sound work

- System sound and microphone are saved as separate **32-bit float WAV** files, so levels above 0 dBFS are not clipped.
- Each WAV starts at the same point as the first video frame and has the same length. Put both at the start of your session and they are in sync.
- Video has a constant frame rate and a keyframe every second, so scrubbing in an editor is smooth.
- Clock drift between the sound card and the video is corrected in long recordings.

## Features

- Capture with the Windows Desktop Duplication API and encode on the GPU (NVIDIA NVENC or AMD AMF). Without a GPU encoder it uses the CPU.
- H.264, HEVC or AV1, saved as MP4, MOV or MKV. MOV and MKV use 24-bit PCM audio.
- Record a whole monitor or a region. The region border can snap to a game window and does not appear in the video.
- A global hotkey (`Ctrl+Alt+F9` by default) that also works inside games.
- If the program stops while recording, the video and sound recorded so far stay in the output folder.

## Install

**The easy way: the exe**

1. Download `ImCaptureRecorder.exe` from [Releases](https://github.com/ag9515/Im-CaptureRecorder/releases). Python is not needed.
2. Double-click it. The exe is not signed, so Windows may show **Windows protected your PC**. Click **More info**, then **Run anyway**.
3. FFmpeg does the recording. If it is not on your PC, the program offers to install it with winget.

**With Python**

1. Install [Python](https://www.python.org/downloads/) 3.9 or newer. Tick **Add python.exe to PATH** on the first screen.
2. Download this repository (**Code > Download ZIP**) and unzip it.
3. Double-click `setup.bat`. It installs the audio library, and FFmpeg if it is missing. At the end it lists the encoders it found. `h264_nvenc` means NVIDIA GPU encoding works.
4. Double-click `start.bat` to run the program.

Both need Windows 10 or 11 and FFmpeg 6.0 or newer. If FFmpeg cannot be installed automatically, download `ffmpeg-release-full` from [gyan.dev](https://www.gyan.dev/ffmpeg/builds/) and put `ffmpeg.exe` next to the exe or `recorder.py`.

## Output

Recordings are saved in `Videos\ImCaptureRecorder` unless you change the folder.

| File | Content |
|---|---|
| `REC_date_time.mp4` | Video with sound |
| `REC_date_time_system.wav` | System sound, 32-bit float |
| `REC_date_time_mic.wav` | Microphone, only when it is on |

## Tips

- Run games in **borderless window** mode. In exclusive full screen, some games record as a black picture.
- Keep the frame rate at or below your monitor's refresh rate. 60 fps works well for Pro Tools.
- Save to an SSD, not to a folder that syncs with OneDrive.
- Turn off Windows HDR while recording, or colours can look washed out.
- To record the sound unchanged, turn off **Audio enhancements** and **Spatial sound** in the Windows sound settings.
- If the sound is early or late, adjust **Sync offset**. Plus moves the sound later.

## Troubleshooting

- **The hotkey is not set:** another program, such as the NVIDIA app, uses the same keys. Choose another combination.
- **"Recording restarted in compatibility mode":** normal on laptops with two GPUs. The quality is the same, with a little more CPU use.
- **Settings and log:** the exe keeps them in `%APPDATA%\ImCaptureRecorder`. The Python version keeps them next to `recorder.py`.
- **Other problems:** click **Open log**, or run `start_debug.bat` to see messages in a console window.

## Files

| File | Role |
|---|---|
| `recorder.py` | The program |
| `setup.bat` | First-time setup |
| `start.bat` | Runs the program |
| `start_debug.bat` | Runs it with a console window |
| `test_record.bat`, `test_region.bat` | 5-second test recordings |
| `auto_install.bat`, `auto_install.ps1` | Installs everything, makes a test recording and a desktop shortcut |
| `build_exe.bat` | Builds `ImCaptureRecorder.exe` on your own PC |
| `.github` | Builds and tests the exe on GitHub for each release |

## About

Designed by Hyunjun Im, an aspiring game sound designer in Korea. The code was written with AI (Claude).

## License

MIT. See [LICENSE](LICENSE). The exe also contains Python, Tcl/Tk, PortAudio and PyAudioWPatch, which have their own licenses. FFmpeg is not included.
