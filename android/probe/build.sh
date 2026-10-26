#!/usr/bin/env bash
# Builds the VisionAgent probe APK without Gradle: javac -> d8 -> aapt2 -> zipalign -> apksigner.
# Output: src/visionagent/drivers/android/assets/visionagent-probe.apk (checked in, so
# users don't need an Android SDK to run audits).
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
sdk="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-$HOME/Android/Sdk}}"
platform="$sdk/platforms/${PROBE_PLATFORM:-android-36}"
bt="$sdk/build-tools/${PROBE_BUILD_TOOLS:-36.1.0}"
keystore="${PROBE_KEYSTORE:-$HOME/.android/debug.keystore}"
out="$repo/src/visionagent/drivers/android/assets/visionagent-probe.apk"

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/classes" "$work/dex"

javac --release 11 -nowarn -classpath "$platform/android.jar" -d "$work/classes" \
    $(find "$here/src" -name '*.java')
"$bt/d8" --release --min-api 26 --lib "$platform/android.jar" --output "$work/dex" \
    $(find "$work/classes" -name '*.class')
"$bt/aapt2" link -o "$work/unsigned.apk" -I "$platform/android.jar" \
    --manifest "$here/AndroidManifest.xml" --min-sdk-version 26 --target-sdk-version 36
(cd "$work/dex" && zip -q -j "$work/unsigned.apk" classes.dex)
"$bt/zipalign" -f -p 4 "$work/unsigned.apk" "$work/aligned.apk"
"$bt/apksigner" sign --ks "$keystore" --ks-pass pass:android --key-pass pass:android \
    --out "$out" "$work/aligned.apk"
rm -f "$out.idsig"
echo "built $out ($(stat -c %s "$out") bytes)"
