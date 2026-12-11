#!/bin/bash
# Copyright (C) 2026 EclipseSource GmbH and others.
#
# This program and the accompanying materials are made available under the
# terms of the MIT License, which is available in the project root.
#
# SPDX-License-Identifier: MIT

# Install the shared-views server, its supervisor and the enclave-views CLI
# with their shared module and the contract they read, and vendor the JS
# libraries views may use. Views render in the host browser under a CSP that
# blocks every external resource, so anything a view needs beyond inline code
# has to be served from inside the container.
set -euo pipefail

dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# The executables look for their module and contract under /usr/local.
prefix=/usr/local
share_dir="$prefix/share/enclave-shared-views"
lib_dir="$share_dir/lib"

# Pinned packages: name, version, and the sha512 of the registry tarball (the
# hex form of npm's dist.integrity). npm pack verifies against the registry's
# own metadata; the pin also catches a registry or mirror that serves other
# bytes under the same version.
mermaid_version=12.4.1
mermaid_sha512=f2e08b0927a8c3e37a0ab373001e7895b3458a90b50ce3d765e39379295fbc968d528860d00f5e79b989371b38224fcec840ea985dad86fc82ce4c2498d9d3b6
diff2html_version=3.8.14
diff2html_sha512=cad037fae458ed5cf5b244beec069e904d4d3b28f248a7d7c79217ba6fea2e9bec3045c7179c5cbd3822d61fa2e2e40d9641798dcb8bdc37181d42eabc142d16

# Enclave puts its agent-private Node runtime on PATH for root-phase installs
# (needsRoot: true). Only npm's registry client is used; nothing is installed
# into node_modules and no package scripts run.
if ! command -v npm >/dev/null 2>&1; then
    echo "shared-views: npm is not on PATH; Enclave's agent Node runtime" \
        "(\$ENCLAVE_AGENT_NODE_DIR/bin) is missing from the image" >&2
    exit 1
fi

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

# A private cache keeps the tarballs out of root's ~/.npm in the image.
npm pack --silent --ignore-scripts --cache "$tmp/npm-cache" --pack-destination "$tmp" \
    "mermaid@$mermaid_version" "diff2html@$diff2html_version" >/dev/null

# unpack <name> <version> <sha512>: check the hash of the tarball npm pack
# wrote to $tmp and unpack it to $tmp/<name>/package.
unpack() {
    local name="$1" version="$2" sha="$3" tarball
    tarball="$tmp/$name-$version.tgz"
    if [ ! -f "$tarball" ]; then
        echo "shared-views: npm pack did not produce $tarball" >&2
        exit 1
    fi
    if ! echo "$sha  $tarball" | sha512sum -c --quiet -; then
        echo "shared-views: sha512 mismatch for $name@$version; refusing to install it" >&2
        exit 1
    fi
    mkdir -p "$tmp/$name"
    tar -xzf "$tarball" -C "$tmp/$name" --no-same-owner
}

unpack mermaid "$mermaid_version" "$mermaid_sha512"
unpack diff2html "$diff2html_version" "$diff2html_sha512"

# Only browser bundles that work from a plain <script src> (IIFE/UMD, defining
# the globals `mermaid` and `Diff2Html`); mermaid's ESM builds would need
# module imports of further chunks. The license files ship next to them since
# the bundles are redistributed. Names end in .txt because the host proxy only
# serves whitelisted extensions.
rm -rf "$lib_dir"
install -D -m 644 "$tmp/mermaid/package/dist/mermaid.min.js" "$lib_dir/mermaid.min.js"
install -D -m 644 "$tmp/mermaid/package/LICENSE" "$lib_dir/mermaid.LICENSE.txt"
install -D -m 644 "$tmp/diff2html/package/bundles/js/diff2html.min.js" "$lib_dir/diff2html.min.js"
install -D -m 644 "$tmp/diff2html/package/bundles/css/diff2html.min.css" "$lib_dir/diff2html.min.css"
install -D -m 644 "$tmp/diff2html/package/LICENSE.md" "$lib_dir/diff2html.LICENSE.txt"
printf 'mermaid %s\ndiff2html %s\n' "$mermaid_version" "$diff2html_version" > "$lib_dir/VERSIONS.txt"
chmod 644 "$lib_dir/VERSIONS.txt"

install -D -m 644 "$dir/contract.json" "$share_dir/contract.json"
install -D -m 644 "$dir/lib/shared_views_common.py" "$prefix/lib/enclave-shared-views/shared_views_common.py"
install -D -m 755 "$dir/bin/enclave-shared-views-server" "$prefix/bin/enclave-shared-views-server"
install -D -m 755 "$dir/bin/enclave-shared-views-supervisor" "$prefix/bin/enclave-shared-views-supervisor"
install -D -m 755 "$dir/bin/enclave-views" "$prefix/bin/enclave-views"

echo "shared-views: installed the server, enclave-views, mermaid $mermaid_version and diff2html $diff2html_version"
