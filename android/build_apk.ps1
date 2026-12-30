# 重新构建 Android APK（不依赖 Gradle，只用 JDK + Android SDK build-tools）
# 用法示例：
#   .\build_apk.ps1 -Jdk "C:\path\to\jdk-17" -Sdk "C:\path\to\android-sdk"
param(
    [string]$Jdk = $env:JAVA_HOME,
    [string]$Sdk = $env:ANDROID_HOME,
    [string]$AndroidJarVersion = "android-34",
    [string]$BuildToolsVersion = "34.0.0"
)
$ErrorActionPreference = "Stop"
$proj = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not $Jdk) { throw "请传入 -Jdk 或设置 JAVA_HOME" }
if (-not $Sdk) { $Sdk = Join-Path (Split-Path -Parent $Jdk) "android-sdk" }
$env:JAVA_HOME = $Jdk
$env:PATH = "$Jdk\bin;$env:PATH"
$bt = Join-Path $Sdk "build-tools\$BuildToolsVersion"
$androidJar = Join-Path $Sdk "platforms\$AndroidJarVersion\android.jar"
$build = Join-Path $env:TEMP "wbl_apk_build"
if (Test-Path $build) { Remove-Item $build -Recurse -Force }
New-Item -ItemType Directory -Force -Path $build, "$build\gen", "$build\classes", "$build\dex" | Out-Null

& "$bt\aapt2.exe" compile --dir "$proj\res" -o "$build\compiled.zip"
& "$bt\aapt2.exe" link -o "$build\base.apk" -I $androidJar --manifest "$proj\AndroidManifest.xml" --java "$build\gen" --min-sdk-version 26 --target-sdk-version 34 --version-code 1 --version-name 1.0 "$build\compiled.zip"
$srcFiles = @(Get-ChildItem "$proj\src", "$build\gen" -Recurse -Filter *.java | ForEach-Object { $_.FullName })
& "$Jdk\bin\javac.exe" -encoding UTF-8 -source 8 -target 8 -Xlint:none -bootclasspath $androidJar -classpath $androidJar -d "$build\classes" @srcFiles 2>&1 | Out-Null
& "$Jdk\bin\jar.exe" cf "$build\classes.jar" -C "$build\classes" .
& "$bt\d8.bat" --release --lib $androidJar --min-api 26 --output "$build\dex" "$build\classes.jar" 2>&1 | Out-Null

$inject = @'
import zipfile, sys, os
base, dex, out = sys.argv[1], sys.argv[2], sys.argv[3]
with zipfile.ZipFile(base) as zin, zipfile.ZipFile(out, "w") as zout:
    for item in zin.infolist():
        zi = zipfile.ZipInfo(item.filename, date_time=item.date_time)
        zi.compress_type = item.compress_type
        zi.external_attr = item.external_attr
        zout.writestr(zi, zin.read(item.filename))
    zi = zipfile.ZipInfo("classes.dex", date_time=(2026, 1, 1, 0, 0, 0))
    zi.compress_type = zipfile.ZIP_DEFLATED
    with open(dex, "rb") as f:
        zout.writestr(zi, f.read())
'@
$inject | Out-File -Encoding ascii "$build\inject.py"
py "$build\inject.py" "$build\base.apk" "$build\dex\classes.dex" "$build\unsigned.apk"
& "$bt\zipalign.exe" -f 4 "$build\unsigned.apk" "$build\aligned.apk"

$ks = "$proj\wbl-monitor.keystore"
if (-not (Test-Path $ks)) {
    & "$Jdk\bin\keytool.exe" -genkeypair -keystore $ks -alias wblmon -keyalg RSA -keysize 2048 -validity 10950 -storepass wblmon123 -keypass wblmon123 -dname "CN=WBL Monitor, OU=Personal, O=Local, L=Shanghai, C=CN" | Out-Null
}
& "$bt\apksigner.bat" sign --ks $ks --ks-key-alias wblmon --ks-pass pass:wblmon123 --key-pass pass:wblmon123 --out "$proj\wbl-monitor.apk" "$build\aligned.apk"
& "$bt\apksigner.bat" verify "$proj\wbl-monitor.apk"
Write-Output "OK -> $proj\wbl-monitor.apk"