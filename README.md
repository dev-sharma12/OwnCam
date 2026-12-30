# OwnCam

Use your Android phone as a camera in OBS, with live effects that react to your music.

OwnCam is two small programs: an Android app that streams the phone's camera, and a Python control panel for Windows that receives it, adds effects, and sends the result to the OBS Virtual Camera. The video goes straight from your phone to your PC over your own Wi-Fi, the phone's hotspot, or a USB cable. There is no account and no cloud server.

![OwnCam control panel](docs/control-panel.png)

*Test picture: the author, trying VR.*

## Why I made this

I wanted to record guitar and song covers with good sound and a good picture at the same time.

My guitar goes through a Steinberg audio interface into FL Studio. FL Studio uses an ASIO driver, which keeps the delay low enough to play through. The catch is that ASIO normally skips the Windows mixer, so OBS records silence from FL Studio. I also wanted to use my phone as the camera.

OwnCam solves the picture: the phone becomes the OBS camera. A plugin on the FL Studio master and a virtual cable solve the sound. The same cable also feeds OwnCam, so the video effects can react to what I play.

The full setup is in [Record covers with FL Studio](#record-covers-with-fl-studio).

## Features

- **1080p H.264 stream** using the phone's hardware encoder, with GPU decoding on the PC and a CPU fallback
- **Wi-Fi, hotspot or USB**, with automatic phone discovery on the local network
- **Built to stay live:** if the network falls behind, old frames are dropped so delay does not build up
- **Camera controls from the PC:** front/back lens, flash, exposure (-4 to +4 EV, within what your phone supports) and exposure lock
- **Second camera:** front and back at once on phones that allow it, or a second phone running OwnCam
- **35 effects** you can stack: glitch, neon edges, halftone, time warp, light painting and more
- **Audio reactive:** effects can follow the level, bass, beat, spectrum or the note being played

![A few of the effects](docs/effects.png)

## What you need

- Windows 10 or 11
- An Android phone with Android 7.0 or newer
- [Python 3](https://www.python.org/downloads/) (developed on 3.12)
- [OBS Studio](https://obsproject.com/), which provides the OBS Virtual Camera
- [Android platform-tools](https://developer.android.com/tools/releases/platform-tools) (`adb`)
- To build the app: a JDK (17 recommended) and the Android SDK with `build-tools` and platform `android-34`

## Setup

**1. Get the code and the Python packages**

```powershell
git clone https://github.com/dev-sharma12/OwnCam.git
cd OwnCam
pip install -r requirements.txt
```

**2. Add adb**

Unzip platform-tools so that `platform-tools\adb.exe` is inside the OwnCam folder, or have `adb` on your PATH. OwnCam looks for it at startup, even when you stream over Wi-Fi.

**3. Build and install the phone app**

Turn on **USB debugging** in the phone's Developer options, plug the phone in, and run:

```powershell
.\install-owncam-app.bat
```

This builds `OwnCam.apk` without Gradle or Android Studio and installs it. If the SDK is not found, set `ANDROID_HOME` to your SDK folder. Open the app once and allow camera access.

## Use it

1. Open **OwnCam** on the phone. It shows the phone's IP address.
2. On the PC, run `owncam.bat` and type that IP, or press Enter to find the phone automatically.
3. In OBS, add **Video Capture Device** and choose **OBS Virtual Camera**.

Do not press OBS's own *Start Virtual Camera* button, because OwnCam is the one feeding it. If the virtual camera is busy, press **Output** in OwnCam and capture that window in OBS instead.

In PowerShell, start these with `.\`, for example `.\owncam usb`.

| Command | What it does |
|---|---|
| `owncam` | Asks for the IP. Press Enter to search |
| `owncam 192.168.1.50` | Connects to that phone |
| `owncam usb` | Uses the USB cable |
| `owncam 192.168.1.50 --dual` | Also opens the second lens |
| `owncam 192.168.1.50 --cam2 192.168.1.51` | Uses a second phone as camera 2 |

Run `python owncam.py --help` for resolution, bitrate, frame rate and decoder options.

**Keys:** `l` flash, `[` and `]` exposure, `x` exposure lock, `q` or `Esc` quit.

**In the effects list:** click a name to turn it on, `♪` to make it follow the audio, `~` to let its strength drift.

## Record covers with FL Studio

This is how I record my own covers. OwnCam also works without any of it.

```
Guitar -> audio interface -> FL Studio (ASIO) -> your headphones
                                |
                                +-> Voxengo Recorder on the master (MME)
                                      -> VB-CABLE -> OBS      (recorded sound)
                                                  -> OwnCam   (reactive effects)

Phone camera -> OwnCam -> OBS Virtual Camera -> OBS           (recorded picture)
```

**You also need**

- An audio interface with an ASIO driver. Mine is a Steinberg UR12
- [VB-CABLE](https://vb-audio.com/Cable/), a virtual audio cable
- [Voxengo Recorder](https://www.voxengo.com/product/recorder/), a plugin that can send a copy of the sound to a normal Windows (MME) device

**1. FL Studio**

1. In the audio settings, choose your interface's ASIO driver. Play and listen as usual.
2. Put **Voxengo Recorder** in the last effect slot of the **Master** track, so it gets the finished mix.
3. Set its output to **MME** and choose the VB-CABLE playback device. It is usually called `CABLE Input`, but Windows may show it as `Speakers (VB-Audio Virtual Cable)`.

You still hear FL Studio through ASIO. The cable only carries a copy.

**2. OBS**

1. Add **Audio Input Capture** and choose `CABLE Output`. This is the FL Studio sound.
2. Mute **Desktop Audio**, and **Mic/Aux** if you do not need it, so no other sound gets into the recording.
3. Add **Video Capture Device** and choose **OBS Virtual Camera**. This is the phone.

**3. OwnCam**

Under **Audio reactivity**, choose `CABLE Output`. OwnCam selects it by itself when VB-CABLE is installed. OBS and OwnCam can listen to the cable at the same time.

**4. Line up sound and picture**

The sound and the video take different paths, so one can arrive slightly late. Record a short clip of yourself hitting a muted string, compare the hit with the picture, and correct the difference with **Sync Offset** in OBS under **Advanced Audio Properties**. Check it again if you change the buffer size or switch between Wi-Fi and USB.

**If something is wrong**

| Problem | Try this |
|---|---|
| No sound in OBS | Check that Recorder is on the master, set to MME, and sending to the cable. The OBS source must be `CABLE Output` |
| Clicks or pops | Raise the buffer size in Voxengo Recorder, then line up the sound again |
| Wrong pitch, or sound that drifts | Use the same sample rate in FL Studio, OBS and both VB-CABLE devices |
| Doubled or echoing sound | Mute Desktop Audio and Mic/Aux in OBS |

## Security: read this first

The stream has **no password and no encryption**. While the app is open, anyone on the same network can watch the camera and use its controls.

- Use it only on a network you trust, or on your phone's own hotspot.
- Never forward ports 8079, 8080 or 8081 to the internet.
- Press **Stop streaming & exit** in the app when you finish.

## Troubleshooting

| Problem | Try this |
|---|---|
| Phone not found | Put both devices on the same network, then type the IP by hand. Guest Wi-Fi often blocks devices from seeing each other |
| "Camera unavailable" | Keep the phone unlocked and close other camera apps |
| Virtual camera is busy | Stop the virtual camera in OBS, then restart OwnCam |
| Second camera turns itself off | Many phones cannot run both lenses at once. Use a second phone |
| Low frame rate | Turn off some effects. Ink Outline, Edge Glow and Halftone Dots are the heaviest |

## How it works

```
Phone: Camera2 -> hardware H.264 encoder -> TCP
PC:    TCP -> PyAV decode -> OpenCV effects -> OBS Virtual Camera
```

| Port | Use |
|---|---|
| 8080 TCP | Main camera, plus control commands from the PC |
| 8081 TCP | Second camera |
| 8079 UDP | Finding the phone on the network |

| File | What it is |
|---|---|
| `owncam.py` | Receiver, effects and control panel |
| `android/` | Source of the phone app |
| `build_apk.ps1` | Builds the APK without Gradle |

## License

[MIT](LICENSE)
