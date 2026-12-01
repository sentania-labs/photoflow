"""Root conftest: puts `tests/` on `sys.path` so test modules can share helpers.

`synthetic_media.py` (the crafted JPEG, HEIC and MOV builders) is imported
by both `tests/metadata/` and `tests/dates/`, and pytest only adds a
conftest's own directory to the path, so this file exists to be that
conftest. It defines no fixtures.
"""
