# Kids Guard Windows probe (proof of concept)

This tests whether a plain Windows PC can pair an iPhone once and then read WhatsApp from a Wi-Fi backup,
**with no static IP**. It shows counts only and never message text.

1. Install **Apple Devices** from the Microsoft Store and open it once.
2. Download `KidsGuardProbe.exe` from the latest "Windows probe exe" run in GitHub Actions (Artifacts).
3. Run it. Windows may say "Windows protected your PC": click **More info**, then **Run anyway** (the exe is unsigned).
4. Plug in the iPhone and unlock it. Choose **1** (Check), then **2** (Pair), and tap **Trust** on the phone.
5. Unplug the phone, keep it on the same Wi-Fi, and choose **3** (Scan over Wi-Fi). If that fails, plug it back in and choose **4**.
6. Choose **5**. Send back `probe-report.txt`, which is saved next to the exe.

The pairing and state are kept in `%LOCALAPPDATA%\KidsGuardProbe`. Delete that folder to undo everything on the PC.
On the phone, Settings > General > Transfer or Reset > Reset > Reset Location & Privacy removes the trust.
