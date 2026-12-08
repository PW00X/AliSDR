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
