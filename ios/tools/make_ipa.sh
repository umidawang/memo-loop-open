#!/bin/bash
# 打一个没签名的 IPA，给签名软件用。成品在 ios/build/MemoLoop.ipa，里面没有任何人的密钥
set -eo pipefail
cd "$(dirname "$0")/.."
xcodegen generate -q
xcodebuild -project MemoLoop.xcodeproj -scheme MemoLoop -configuration Release -destination 'generic/platform=iOS' \
  -derivedDataPath build/dd CODE_SIGNING_ALLOWED=NO build | grep -E "error:|BUILD"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
mkdir "$T/Payload"; cp -R build/dd/Build/Products/Release-iphoneos/MemoLoop.app "$T/Payload/"
strip -Sx "$T/Payload/MemoLoop.app/MemoLoop" 2>/dev/null     # 去掉调试信息，里面有你电脑上的路径
(cd "$T" && zip -qryX MemoLoop.ipa Payload); mv "$T/MemoLoop.ipa" build/MemoLoop.ipa
echo "好了：$PWD/build/MemoLoop.ipa"
