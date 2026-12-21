# Credits & Attribution

- **Cloudiny (`totk-ps5-recomp`)** — PS5 port (`PPSA99199`), Mesa RADV / `VK_KHR_display` backend, AMD FSR 3.1.5 Frame Generation integration, DualSense / SixAxis / PlayStation prompt overlays, and headless `PS5RecompHub` builder.
- **Upstream `totk-linux-native-recomp`** — AArch64 static lifter, NVN-to-Vulkan runtime, and shader pipeline foundation.
- **`@ItxFilas`** — Single-word `_umtx_op` wake-one RW lock (`ps5/port_lock_ps5.h`, originally contributed in `dkb-ps5-recomp` PR #25, `GPL-3.0-or-later`), hardened for PS5 startup lock-freeze safety.
- **Open-Source PS5 Ecosystem** — PS5 Payload SDK, Mesa RADV (`libvulkan_radeon.ps5.a`), GPUOpen Vulkan Memory Allocator (VMA), FFmpeg / dav1d, Opus, zstd, and `MacNativeGames` shader list.
