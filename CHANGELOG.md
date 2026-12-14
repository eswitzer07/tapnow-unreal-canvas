# Changelog

## [0.1.1] - 2026-12-14

- Send `upload_image.local_file` as the object the live TapNow schema asks for (`file_name` and `file_size`, and a mime field when the schema lists one). A path string is sent only when the schema type is string. The card logs the upload response shape without token values.

## [0.1.0] - 2026-12-14

- First release. Image-to-image with Seedream 5.0 Pro and Seedream 5.0 Lite through TapNow's hosted MCP server, using the signed-in TapNow account's Tapies.
