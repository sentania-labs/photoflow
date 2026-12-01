# Third-Party Software Notices

PhotoFlow itself is licensed under the MIT License (see `LICENSE`). This
application bundles third-party open source software. The following libraries
and frameworks are included in this distribution, each under its own licence.
The Windows installer and `PhotoFlow.exe` carry the full text of the LGPL v3
and GPL v3 under `licenses/`.

## Natural Earth populated places

The bundled town list is derived from Natural Earth's 1:10m populated places
dataset, https://www.naturalearthdata.com/downloads/10m-cultural-vectors/10m-populated-places/.
Natural Earth dedicates its data to the public domain, compatible with MIT
distribution: https://www.naturalearthdata.com/about/terms-of-use/.

## IANA time zone database (the bundled zone table)

The three zone tables under `src/photoflow/data/` (`zones.csv`,
`zones_numbered.csv`, `zones_geometry.csv`) are derived from the IANA time zone
database as the Python standard library's `zoneinfo` reports it for this build.
The IANA database is published under the two-clause BSD-style licence in the
`LICENSE` file of its source distribution, which is compatible with MIT
distribution and requires only that the copyright notice and licence terms
accompany copies of the data. The tables carry the numbers, not the file: each
row names the offset in minutes and the abbreviation at one January and one July
noon, and the geometry row names the box, so the three files together are 4.0
kilobytes (uncompressed; 4008 bytes), against the 366 kilobytes of the town list
next to them. The Windows installer compresses its contents, so what they add to
`PhotoFlow.exe` is under a kilobyte.

## PySide6 (Qt for Python)
Licensed under the GNU Lesser General Public License (LGPL) version 3.
You may obtain the source code for PySide6 and Qt from the Qt Company (https://www.qt.io/). As required by the LGPL, you are permitted to reverse engineer the application for your own use and debugging, and to relink the application with modified versions of the Qt library.

## shiboken6
Part of the Qt for Python distribution that ships with PySide6. Licensed under the GNU Lesser General Public License (LGPL) version 3 (or the GPL version 2 or 3, at the recipient's choice); the same terms and source offer as PySide6 above apply.

## Pillow
Licensed under the MIT-CMU License (historically the PIL Software License, "HPND"). Pillow's Windows wheels bundle libjpeg-turbo, zlib, FreeType, LittleCMS, libpng-family and other imaging libraries, each under its own permissive licence; Pillow's own `LICENSE` file (shipped inside the wheel) lists them.

## pi-heif, libheif and libde265 (HEIC decoding)
pi-heif is the decode-only build of pillow-heif, licensed under the BSD 3-Clause License. Copyright (c) 2021-2023, Pillow-Heif contributors. Its Windows wheel bundles:
- libheif (https://github.com/strukturag/libheif), licensed under the GNU Lesser General Public License (LGPL) version 3.
- libde265 (https://github.com/strukturag/libde265), the HEVC decoder, licensed under the GNU Lesser General Public License (LGPL) version 3.
- The MinGW-w64 runtime libraries libgcc, libstdc++ and libwinpthread, licensed under the GPL version 3 with the GCC Runtime Library Exception (libgcc, libstdc++) and an MIT-style licence (libwinpthread).

The wheel carries no HEVC or other encoder (in particular, no x265): PhotoFlow only reads HEIC files and never writes one. The LGPL texts are in `licenses/`; as with PySide6, you may relink or replace the LGPL libraries with modified versions, and the source for each is available at the project addresses above.

## pyicloud_ipd, foundation, icloudpd (Vendored third-party)
Licensed under the MIT License.
Copyright (c) 2016 Nathan Broadbent
The vendored tree's own licence text is `third_party/LICENSE.md`. It also carries two front-end libraries, which belong to the vendored icloudpd web server:
- Bootstrap 5.3.3 (`third_party/icloudpd/server/static/bootstrap/`), licensed under the MIT License. Copyright 2011-2024 The Bootstrap Authors.
- htmx 2.0.0 (`third_party/icloudpd/server/static/htmx/`), licensed under the Zero-Clause BSD License (0BSD), with its `response-targets` extension.

## requests
Licensed under the Apache License, Version 2.0.

## urllib3
Licensed under the MIT License.

## certifi
Licensed under the Mozilla Public License (MPL) Version 2.0.

## typing_extensions
Licensed under the Python Software Foundation (PSF) License.

## srp
Licensed under the MIT License.

## keyring and keyrings.alt
Licensed under the MIT License.

## tzdata
Licensed under the Apache License, Version 2.0.

## onnxruntime (optional, the `faces` extra)
Licensed under the MIT License. Copyright (c) Microsoft Corporation.

## numpy
Licensed under the BSD 3-Clause License. The numpy wheel also bundles components under the 0BSD, MIT, Zlib and CC0-1.0 licences (see the licence files inside the wheel).

## Face models (downloaded by the owner, not bundled)
`photoflow faces download-models` fetches two files from OpenCV's model zoo
(https://github.com/opencv/opencv_zoo) into the user's application data folder;
neither is in this distribution. YuNet (`face_detection_yunet_2023mar.onnx`)
is licensed under the MIT License, copyright (c) 2020 Shiqi Yu. SFace
(`face_recognition_sface_2021dec.onnx`) is licensed under the Apache License,
Version 2.0.

## pytz and tzlocal
Licensed under the MIT License.

## Python
The Python runtime is distributed under the Python Software Foundation (PSF) License.

## PyInstaller
The PyInstaller bootloader is distributed under the GPL with a special exception that permits distributing the resulting executable without applying the GPL to the entire application.
