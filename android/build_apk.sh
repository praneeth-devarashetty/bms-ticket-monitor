#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ANDROID_JAR="${ANDROID_JAR:-/tmp/android_tools/android.jar}"
R8_JAR="${R8_JAR:-/tmp/android_tools/r8.jar}"
BUILD_DIR="$SCRIPT_DIR/build"
OUT_APK="$SCRIPT_DIR/bms-monitor-companion-signed.apk"
KEYSTORE="$BUILD_DIR/release.keystore"

rm -rf "$BUILD_DIR"
mkdir -p "$BUILD_DIR/gen" "$BUILD_DIR/obj" "$BUILD_DIR/dex"

# 1. Generate R.java and package resources into unsigned APK
aapt package -f -m \
  -J "$BUILD_DIR/gen" \
  -M "$SCRIPT_DIR/AndroidManifest.xml" \
  -S "$SCRIPT_DIR/res" \
  -I "$ANDROID_JAR" \
  -F "$BUILD_DIR/app-unsigned.apk"

# 2. Compile Java sources targeting Java 8 bytecode for Android
javac --release 8 \
  -classpath "$ANDROID_JAR" \
  -d "$BUILD_DIR/obj" \
  "$BUILD_DIR/gen/com/bmsmonitor/companion/R.java" \
  "$SCRIPT_DIR/src/com/bmsmonitor/companion/OpenBookMyShowActivity.java"

# 3. Convert .class files to classes.dex via Google D8
java -cp "$R8_JAR" com.android.tools.r8.D8 \
  --min-api 26 \
  --lib "$ANDROID_JAR" \
  --output "$BUILD_DIR/dex" \
  "$BUILD_DIR/obj/com/bmsmonitor/companion/"*.class

# 4. Add classes.dex to the APK
(cd "$BUILD_DIR/dex" && aapt add "$BUILD_DIR/app-unsigned.apk" classes.dex >/dev/null)

# 5. Zipalign
zipalign -f -p 4 "$BUILD_DIR/app-unsigned.apk" "$BUILD_DIR/app-aligned.apk"

# 6. Generate RSA 2048 signing keystore (if not present) and sign with v1+v2+v3
keytool -genkeypair -noprompt \
  -keystore "$KEYSTORE" \
  -alias bmsmonitor \
  -keyalg RSA -keysize 2048 -validity 10000 \
  -storepass bmsmonitor123 -keypass bmsmonitor123 \
  -dname "CN=BMS Alert Opener, OU=Companion, O=Local, C=IN"

apksigner sign \
  --ks "$KEYSTORE" \
  --ks-key-alias bmsmonitor \
  --ks-pass pass:bmsmonitor123 \
  --key-pass pass:bmsmonitor123 \
  --v1-signing-enabled true \
  --v2-signing-enabled true \
  --v3-signing-enabled true \
  --out "$OUT_APK" \
  "$BUILD_DIR/app-aligned.apk"

# 7. Verify APK signature
apksigner verify --verbose --print-certs "$OUT_APK"
ls -lh "$OUT_APK"
