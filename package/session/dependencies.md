# Offline dependencies for Python extensions

For an extension with no dependencies, omit `requirements.lock` and `wheelhouse/`.
Otherwise, put both at the package root. Add the complete set of direct and
transitive dependencies for the target runtime and platform. For each package,
add a `name==version --hash=sha256:<wheel hash>` row to `requirements.lock`.
Use one or more SHA-256 hashes per row. Comment lines and backslash line
continuations are allowed. Do not use markers, includes, URLs, or editable
installs. Put the matching `.whl` files directly in `wheelhouse/`.

The runtime installs the listed wheels with its bundled `uv`. It does not
contact an index, resolve unlisted dependencies, build from source, or use a
shared cache. Wheels must be compatible with the runtime. Use wheels without
links, `.pth` files, or `.egg-link` files. The artifact supplies imports, not
command-line scripts. Each worker uses the dependency artifact in its own
snapshot. The artifact stays with the snapshot if it moves.
