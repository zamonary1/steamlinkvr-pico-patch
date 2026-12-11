"""Steam Link VR patcher for Pico 4 (geometry + stream resolution).

Modules
-------
formats   minimal ELF64 / DEX readers
arm64     AArch64 encoders/decoders used by the rules
scene     libvrlink_scene.so patches (swapchain size, third layer, AtlasMode)
runtime   libpxrruntime.so patch (RESUME on old firmware)
dexfile   classes*.dex patch (home->return delay)
apk       APK repack / align / sign / install / pull libs
settings  steamvr.vrsettings writer
cli       command line
"""
