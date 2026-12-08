AliSDR transcription worker for x86-64 Linux (glibc)

Extract the archive into a writable directory and open a terminal there.
Start the worker with your receiver address, for example:

    ./start-worker http://192.168.1.10:2424

For a password-protected receiver add --ask-password. Leave the worker
running. Under Add-ons > Transcription & computers on the receiver, choose
Install for CPU transcription or Install with GPU support for a compatible
NVIDIA GPU and driver. Enable Transcribe here. The first setup downloads
the engine and model. Press Ctrl+C to stop the worker.

Python, cuDNN 9, cuBLAS and the CUDA 12 runtime and runtime compiler are
included. Each runtime package includes its own licence.

Run automatically with systemd
------------------------------
Keep the extracted folder in a permanent location and stop any interactive
worker. As the user who should run it, execute:

    ./install-service.sh http://192.168.1.10:2424

Add --ask-password for a protected receiver. The installer enables a user
service and lingering so it starts at boot without a login. If your system
requires administrator approval for lingering, have an administrator run
'loginctl enable-linger YOUR_USERNAME', then repeat the installer.
Rerun it to change the receiver, password or archive location.
Check status and follow logs with:

    systemctl --user status alisdr-worker
    journalctl --user -u alisdr-worker -f

To uninstall, run 'systemctl --user disable --now alisdr-worker', remove
alisdr-worker.service from your user systemd configuration directory and
run 'systemctl --user daemon-reload'. The private connection file is in
~/.local/share/alisdr-worker-service. Lingering also serves your other
user services; manage it with loginctl.
