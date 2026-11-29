# WinISO Downloader & USB Creator

A single-file Python GUI that browses [winiso.pl](https://winiso.pl), downloads and verifies disc images, and creates bootable Windows USB drives.

> Unofficial tool. Not affiliated with WinISO.pl or Microsoft.

## Features

- Browse Windows Desktop, Windows Server and Microsoft Office images
- Download to any folder, with progress, speed, time left, cancel and resume
- Verify downloads against the MD5, SHA1 or SHA256 listed on the site
- Unpack images that the server sends as RAR, 7z or ZIP archives
- Create bootable USB drives for Windows Vista and newer
- Hand off Windows 2000, XP and 2003 images to WinSetupFromUSB

## Requirements

| Task | You need |
|---|---|
| Run the script | Python 3.9 or newer with Tcl/Tk (no extra packages) |
| Create a USB drive | Windows 10 or 11 and administrator rights |
| Unpack archives | [7-Zip](https://www.7-zip.org) (recommended) |
| XP-era USB drives | [WinSetupFromUSB](https://www.winsetupfromusb.com/downloads/) |

## Quick start

```bat
py winiso_gui.py
```

On Windows the app asks for administrator rights at launch. If you decline, you can still browse and download.

## Usage

### Download an image

1. Pick a product on the left.
2. Pick an image from the list.
3. Choose a folder under **Save to**.
4. Click **Download** and wait for verification to finish.

To start USB creation automatically, tick **Create USB after a verified download**. You still choose the drive and confirm.

### Create a USB drive (Vista and newer)

> **Warning:** this erases the whole drive. Back up your files and unplug other external drives first.

1. Choose the `.iso` under **ISO file**.
2. Choose the **USB drive**. Click **Refresh** if it is missing.
3. Click **ERASE & CREATE USB**.
4. Type `ERASE` to confirm.
5. When it finishes, eject the drive safely.

The drive is formatted as MBR/FAT32, using at most 32 GB. Install images over 4 GB are split automatically, which needs free space in the Windows `TEMP` folder (about four times the image size).

### Create a USB drive (2000, XP, 2003)

1. Choose the `.iso` under **ISO file**.
2. Click **XP / 2003 USB...** and select `WinSetupFromUSB_x64.exe` (or the 32-bit version).
3. In WinSetupFromUSB, select your USB drive and check it carefully.
4. Tick **Auto format it with FBinst** and choose **NTFS**. This erases the drive.
5. Tick **Windows 2000/XP/2003 Setup** and select the mounted ISO drive.
6. Click **GO**. When it finishes, eject the mounted ISO in File Explorer.

The target PC needs Legacy/CSM boot. XP may also need the disk controller set to IDE/Compatible, or extra SATA drivers.

## Build a Windows executable

Run these in a normal (not administrator) Command Prompt, in the folder containing the script:

```bat
py -m pip install pyinstaller
py -m PyInstaller --clean --onefile --noconsole --uac-admin --name WinISO-USB --icon icon.ico winiso_gui.py
```

The result is `dist\WinISO-USB.exe`. Remove `--icon icon.ico` if you have no icon. With `--uac-admin`, the executable only starts if you approve the administrator prompt.

## Troubleshooting

| Problem | What to do |
|---|---|
| Product list is empty or fails to load | Check your connection, then click **Reload list**. The site layout may have changed. |
| Automatic download fails | Click the HTTP download in your browser, copy the file's link from the downloads list, paste it into **Direct link**, then click **Download**. |
| `winiso_last_page.html` appears | The app could not find the file. Keep it for debugging, along with the log text. |
| Checksum mismatch | Do not use the file. Delete the `.bad` file and any matching `.rar`, `.7z` or `.zip`, then download again. |
| Archive cannot be unpacked | Install 7-Zip and click **Download** again. |
| "Not a Vista-or-newer Windows setup ISO" | Use **XP / 2003 USB...** for XP-era images. Office, DOS and Windows 9x images are not supported. |
| SmartScreen or antivirus warns about the `.exe` | Unsigned PyInstaller programs can be flagged. Run the script directly, or sign the executable. |

## Limitations

- USB creation and the WinSetupFromUSB handoff have not yet been verified on real hardware. Test with a spare drive.
- Downloads depend on the current layout of winiso.pl.
- Many images are in Polish. Check the file name and the download page for the language.
- Some images on the site are modified or from non-original sources. Check the labels on the website, as the app may not show them.
- A matching checksum shows the file arrived intact, not that it is genuine. Compare with a Microsoft-published hash where possible.

## Licensing

Windows and Office require valid licenses. This tool does not provide product keys or activation.
