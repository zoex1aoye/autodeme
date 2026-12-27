#!/usr/bin/env bash
set -euo pipefail

# 将 PyInstaller onedir 产物 dist/autodeme 打包为 Debian/Ubuntu 安装包 (.deb)
# 产物：dist/autodeme_<version>_amd64.deb 和 dist/autodeme-linux-amd64.deb（固定名便于 Release 上传）

VERSION="${1:-0.1.0}"
VERSION="${VERSION#v}"
STAGE_DIR="build/deb_pkg"
DIST_SRC="dist/autodeme"

if [ ! -f "${DIST_SRC}/autodeme" ]; then
  echo "ERROR: Missing ${DIST_SRC}/autodeme" >&2
  exit 1
fi

rm -rf "${STAGE_DIR}"
mkdir -p "${STAGE_DIR}/DEBIAN"
mkdir -p "${STAGE_DIR}/opt/autodeme"
mkdir -p "${STAGE_DIR}/usr/local/bin"
mkdir -p "${STAGE_DIR}/usr/share/applications"

cp -a "${DIST_SRC}/." "${STAGE_DIR}/opt/autodeme/"
chmod 755 "${STAGE_DIR}/opt/autodeme/autodeme"
ln -sf "/opt/autodeme/autodeme" "${STAGE_DIR}/usr/local/bin/autodeme"
cp "packaging/autodeme.desktop" "${STAGE_DIR}/usr/share/applications/autodeme.desktop"
chmod 644 "${STAGE_DIR}/usr/share/applications/autodeme.desktop"

cat > "${STAGE_DIR}/DEBIAN/control" <<EOF
Package: autodeme
Version: ${VERSION}
Section: devel
Priority: optional
Architecture: amd64
Maintainer: autodeme maintainers
Description: Deterministic Controlled Development Workflow Orchestrator
 Local desktop workbench built on CodeBuddy Python SDK.
 User data in ~/.local/share/autodeme is preserved on upgrade and removal.
EOF

OUT_VERSIONED="dist/autodeme_${VERSION}_amd64.deb"
dpkg-deb --build --root-owner-group "${STAGE_DIR}" "${OUT_VERSIONED}"
ls -lh "${OUT_VERSIONED}"
