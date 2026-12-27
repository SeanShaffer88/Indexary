# Next-stage references

Sean supplied an excellent shortlist after the first extraction/search milestone.
The initial release remains dependency-light. These are future candidates, not
claims of adopted or verified behavior.

- OpenDataLoader PDF v2.7.0: optional deterministic local extraction backend for
  reading order, headings, coordinates and table structure. Java 11+ required;
  hybrid OCR adds separately provisioned models and local service dependencies.
  Inspect exact wheel/JAR, SHA and notices before use. The core tag is Apache 2.0,
  bundled veraPDF components are MPL 2.0: retain all notices. Test real two-column,
  table, blank, mixed-scan and malformed files before wiring into product.
  https://opendataloader.org/docs/quick-start-python
  https://opendataloader.org/docs/reference/json-schema
  https://github.com/opendataloader-project/opendataloader-pdf/blob/v2.7.0/THIRD_PARTY/THIRD_PARTY_LICENSES.md
- JSON Crack (Apache 2.0): inspiration for a lazy document structure inspector;
  no upload of local documents. https://github.com/AykutSarac/jsoncrack.com
- SheetJS CE (Apache 2.0): reference for typed cells, date systems, merge spans,
  cached formula values, legacy workbook support. No formula execution.
  https://docs.sheetjs.com/docs/csf/cell/
- Editor.js: model for typed annotation blocks; keep annotations separate from
  extracted source. https://editorjs.io/base-concepts/
- FastAPI / JSON Server: optional API/mock concepts only. Redis, nlohmann/json,
  Fastjson, simdjson and Prettier are not needed by the current native Python /
  SQLite architecture. Use an optimized parser only if a measured bottleneck
  warrants it.
- Bound Type: candidate for future desktop typography, dark-mode optical grade
  and Godot MSDF-safe static fonts. Review exact licenses and compare readability,
  width, language coverage and rendering in each product before adoption.
  https://boundtype.dev/
  https://alexandergambon.com/work/bound-type
