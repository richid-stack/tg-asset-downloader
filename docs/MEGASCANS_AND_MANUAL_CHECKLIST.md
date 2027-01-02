# Megascans, Fab & Manual-Only Asset Checklist

Everything that **can** be downloaded automatically without accounts or bot-check bypasses is handled by:
- `.github/workflows/sync-free-animations.yml` → release `free-animations-2027-01`
- `.github/workflows/sync-free-models.yml` → release `free-models-2027-01`

This guide covers the **minimal one-time steps** for the remaining high-value libraries that require your own account/OAuth.

---

## 1. Quixel Megascans (~22,600+ FREE Assets on Fab)

Since November 2026, the full Quixel Megascans library is permanently free on Fab under the **Fab Standard License** (commercial use allowed, no engine lock-in). You do **not** have to download 22,600 assets one by one by hand.

### Your part — Step A: Claim everything into your Fab account (one time)
1. Sign in to [fab.com](https://www.fab.com) with your Epic Games account.
2. **Add one free item to your library manually first** (this accepts Fab's license terms on your account).
3. Open [`EXIVIZ/megascans-to-fab-library`](https://github.com/EXIVIZ/megascans-to-fab-library), copy `fab-add-megascans.js`, press `F12` → **Console** on the Fab tab, type `allow pasting` if prompted, and paste it.
4. Leave the tab open (it runs at ~80 items/min, ~5 hours total, pause/resume supported via `localStorage`).
5. When done, double-check `megascansStats.failed`. If any were missed, run the second pass with `megascansSort = 'firstPublishedAt'`.

> **Result:** Every free Quixel Megascans asset is now permanently owned inside **your** Epic/Fab library. (Do the same manually for **UE5 Game Animation Sample**, **Paragon** characters, **Voxel Cars**, and **MC Village Life** while you're signed in.)

### Your part — Step B: Bulk-download via CLI (no clicking!)
Use [`StarksLabs/epic-fab`](https://github.com/StarksLabs/epic-fab) (MIT-licensed Linux-native Bun CLI using real Epic OAuth):
1. Install Bun and `epic-fab` on your machine/server.
2. Run `epic-fab auth` **once** — open the printed Epic login URL, sign in, and paste the authorization code back. Tokens save to `~/.config/epic-fab/auth.json` (mode `600`, auto-refreshes).
3. Inspect your library:
   ```bash
   epic-fab list | jq -r '.[] | "\(.id)\t\(.title)"' | head -50
   ```
4. Bulk-download into a folder / UE project:
   ```bash
   epic-fab download <asset-id> --into ./megascans_downloads
   # or sync everything to a UE project Content/Fab tree:
   epic-fab sync --project /path/to/MyUEProject
   ```

> **Important caveats:**
> - **Format:** `epic-fab` pulls Fab's **UE manifest** (`Content/Fab/...` `.uasset` files), which is ideal for Unreal Engine 5. For Godot/Blender **GLB/FBX** exports of specific hero Megascans, use the Fab plugin for Blender or Fab's web download for the handful of packs you actually need in Godot.
> - **Storage:** The full 22,600-asset Megascans library is **hundreds of GB**. Only pull the categories/packs you need (or keep it on local/cloud disk — don't try to dump all 22,600 into one GitHub Release).
> - **Do not commit** `auth.json` to any repo.

---

## 2. Optional Free API Key: Sketchfab Newer Models

`sync-free-models.yml` already downloads **6,015** cleaned, quality-ranked CC0/CC-BY Sketchfab models from Hugging Face (`codepawl/objaverse-clean-glb`) with **no token needed**.

If you also want live searches of *newer* Sketchfab CC0/CC-BY models (cars, abandoned buildings, weapons, photogrammetry):
1. Create a free account at [sketchfab.com](https://sketchfab.com).
2. Copy your personal API token from **Settings → Password & API → API Token**.
3. In this repo: **Settings → Secrets and variables → Actions → New repository secret**:
   - Name: `SKETCHFAB_API_TOKEN`
   - Value: your token
4. Re-run **Sync Free 3D Models & Mocap** with `include_sketchfab_api: true`.

---

## 3. High-ROI Manual Downloads (Best Quality Per Minute)

These enforce accounts, email forms, or anti-bot challenges, so grab only the highest-value free packs:

| Priority | Resource | Why it's worth 2 minutes |
| --- | --- | --- |
| 1 | **[UE5 Game Animation Sample (Fab)](https://www.fab.com/)** | 500+ AAA mocap locomotion & traversal clips (+400 more in UE 5.7) |
| 2 | **[Rokoko Free 263-Clip Ultimate Mocap Pack](https://www.rokoko.com/resources/download-263-rokoko-motion-capture-assets)** | 30 fps FBX with **finger animation** on Mixamo skeleton (just email form) |
| 3 | **[MoCap Central Free Sample Pack](https://www.mocapcentral.com/resources/sample-pack)** | 126 AAA studio mocap clips, 30 fps + animated fingers |
| 4 | **[MoCap Online Free Sampler](https://mocaponline.com/pages/free-animations)** | Real optical mocap, commercial Standard License (FBX/UE/Unity/Blender) |
| 5 | **[Renderpeople Free 3D People](https://renderpeople.com/free-3d-people/)** | Real scanned photorealistic humans (4K–8K textures, commercial-OK) |
| 6 | **[KitBash3D Free Kits](https://kitbash3d.com/collections/free-3d-assets)** | *Mission to Minerva*, *Secrets of the Luminara*, *Neo City* (Cargo app on Win/Mac) |
| 7 | **[Reallusion Free Character Bases](https://www.reallusion.com/character-creator/free-3d-character-base.html)** | 5 rigged human bases with 150+ facial morphs (FBX/OBJ) |
| 8 | **[CGTrader Free](https://www.cgtrader.com/free-3d-models)** / **[TurboSquid Free](https://www.turbosquid.com/Search/3D-Models/free)** / **[ArtStation Free](https://www.artstation.com/marketplace/game-dev/assets?page=1&section=free)** | Individual hero cars, warehouses, and military props (check licenses per model) |
| 9 | **[Unity Asset Store: Abandoned Factory Lite](https://assetstore.unity.com/packages/3d/props/industrial/abandoned-factory-lite-62597)** | 74 modular industrial prefabs (via Unity Hub) |
| 10 | **[Indie Forge Vehicles](https://indieforgestudio.com/3d-assets/vehicles/)** | CC0 animated city cars (behind Cloudflare in headless Actions) |
| 11 | **[Mixamo](https://www.mixamo.com/)** & **[ActorCore Free](https://actorcore.reallusion.com/)** | Specific missing combat/tactical/idle clips (Adobe / Reallusion sign-in) |
