# PAHK PDF Tool

Kofax Express post-processing for the Ping An Bank (HK) scanning project:
per-page Traditional/Simplified OCR (Tesseract), a converted hidden text layer (OpenCC) so both scripts are searchable, and an auto-generated cover page from the Kofax index file.

- `bundle/` – files shipped in the Windows bundle (app, config, launchers, sample, guide)
- `build/build_bundle.sh` – builds the offline Windows zip on Linux with pinned conda-forge packages
- `.github/workflows/windows-test.yml` – builds the zip and tests it on Windows Server 2022 and 2025
