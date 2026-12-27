#!/bin/bash
# 打一个没签名的 IPA，给签名软件用。先运行过 link_mac.py。成品在 ios/build/MemoLoop.ipa
set -eo pipefail
cd "$(dirname "$0")/.."
[ -f Resources/sync.json ] || echo "提醒：还没运行 tools/link_mac.py，这个包连不上你的 Mac"
xcodegen generate -q
xcodebuild -project MemoLoop.xcodeproj -scheme MemoLoop -configuration Release -destination 'generic/platform=iOS' \
  -derivedDataPath build/dd CODE_SIGNING_ALLOWED=NO build | grep -E "error:|BUILD"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
mkdir "$T/Payload"; cp -R build/dd/Build/Products/Release-iphoneos/MemoLoop.app "$T/Payload/"
(cd "$T" && zip -qry MemoLoop.ipa Payload); mv "$T/MemoLoop.ipa" build/MemoLoop.ipa
echo "好了：$PWD/build/MemoLoop.ipa（里面有连你 Mac 的钥匙，别发给别人）"
