# The one pinned Piper default voice, shared by build_installer.ps1 (which
# bundles it into the installer) and install.ps1 (which downloads it for a
# dev checkout, where no bundled copy exists). Variables only, no side
# effects. Licence notes: see build_installer.ps1 and THIRD_PARTY_NOTICES.txt.
$PiperVoiceName = "en_US-ljspeech-medium"
$PiperVoiceOnnxSha256 = "6f52a751e2349abe7a76735eb09dc1875298c77ea2342ffd2fef79ff81b87f22"
$PiperVoiceJsonSha256 = "141d612cc0a95ed7efc1ca936b845c2364967f2e9217c5dbfcf69fc4d6c65860"
$PiperVoiceBaseUrl = "https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/ljspeech/medium"
