# Hand-builds OwnCam.apk from android\ sources using the Android SDK + a JDK.
# No Gradle / Android Studio. Needs build-tools and platform android-34.
# SDK: ANDROID_HOME / ANDROID_SDK_ROOT, the default Android Studio folder,
#      or an android-sdk folder next to this script.
$ErrorActionPreference = "Stop"
$root   = Split-Path -Parent $MyInvocation.MyCommand.Definition
$src    = Join-Path $root "android"
$build  = Join-Path $root "android\build"
$apk    = Join-Path $root "OwnCam.apk"

# --- locate Android SDK ---
$sdk = @($env:ANDROID_HOME, $env:ANDROID_SDK_ROOT, (Join-Path $root "android-sdk"),
         (Join-Path $env:LOCALAPPDATA "Android\Sdk")) |
       Where-Object { $_ -and (Test-Path (Join-Path $_ "platforms\android-34\android.jar")) } |
       Select-Object -First 1
if (-not $sdk) { throw "Android SDK with platform android-34 not found. Set ANDROID_HOME." }
$plat = Join-Path $sdk "platforms\android-34\android.jar"
$bt = Get-ChildItem (Join-Path $sdk "build-tools") -Directory -ErrorAction SilentlyContinue |
      Where-Object { Test-Path (Join-Path $_.FullName "aapt2.exe") } |
      Sort-Object { [version]($_.Name -replace '[^0-9.].*$','') } -Descending |
      Select-Object -First 1 -ExpandProperty FullName
if (-not $bt) { throw "Android build-tools not found in $sdk" }

# --- locate JDK (portable copy under .\jdk, or Program Files, or JAVA_HOME) ---
if (-not $env:JAVA_HOME) {
    $portable = Get-ChildItem (Join-Path $root "jdk") -Directory -ErrorAction SilentlyContinue |
                Where-Object { Test-Path (Join-Path $_.FullName "bin\javac.exe") } |
                Sort-Object Name -Descending | Select-Object -First 1
    if ($portable) { $env:JAVA_HOME = $portable.FullName }
}
if (-not $env:JAVA_HOME) {
    $j = Get-ChildItem "C:\Program Files\Eclipse Adoptium" -Directory -ErrorAction SilentlyContinue |
         Sort-Object Name -Descending | Select-Object -First 1
    if ($j) { $env:JAVA_HOME = $j.FullName }
}
if (-not $env:JAVA_HOME) { throw "JDK not found. Install Temurin 17." }
$javac   = Join-Path $env:JAVA_HOME "bin\javac.exe"
$keytool = Join-Path $env:JAVA_HOME "bin\keytool.exe"
$env:PATH = "$($env:JAVA_HOME)\bin;$env:PATH"
Write-Host "JAVA_HOME = $env:JAVA_HOME"

$aapt2     = Join-Path $bt "aapt2.exe"
$d8        = Join-Path $bt "d8.bat"
$zipalign  = Join-Path $bt "zipalign.exe"
$apksigner = Join-Path $bt "apksigner.bat"
foreach ($t in @($aapt2,$d8,$zipalign,$apksigner,$plat,$javac)) {
    if (-not (Test-Path $t)) { throw "missing tool: $t" }
}

# --- clean ---
if (Test-Path $build) { Remove-Item $build -Recurse -Force }
New-Item -ItemType Directory -Force -Path "$build\classes","$build\dex" | Out-Null

# --- 1) link a base APK from the manifest (no resources) ---
Write-Host "[1/6] aapt2 link (manifest -> base.apk)"
& $aapt2 link -o "$build\base.apk" -I $plat `
    --manifest "$src\AndroidManifest.xml" `
    --min-sdk-version 24 --target-sdk-version 34
if ($LASTEXITCODE) { throw "aapt2 link failed" }

# --- 2) compile Java against android.jar ---
Write-Host "[2/6] javac"
$javaFiles = Get-ChildItem "$src\src" -Recurse -Filter *.java | ForEach-Object { $_.FullName }
& $javac -source 8 -target 8 -classpath $plat -d "$build\classes" $javaFiles
if ($LASTEXITCODE) { throw "javac failed" }

# --- 3) dex ---
Write-Host "[3/6] d8 (classes -> classes.dex)"
$classFiles = Get-ChildItem "$build\classes" -Recurse -Filter *.class | ForEach-Object { $_.FullName }
& $d8 --min-api 24 --lib $plat --output "$build\dex" $classFiles
if ($LASTEXITCODE) { throw "d8 failed" }

# --- 4) add classes.dex into the apk ---
Write-Host "[4/6] add classes.dex"
Copy-Item "$build\base.apk" "$build\unsigned.apk" -Force
Add-Type -AssemblyName System.IO.Compression.FileSystem
$zip = [System.IO.Compression.ZipFile]::Open("$build\unsigned.apk","Update")
try {
    $existing = $zip.GetEntry("classes.dex"); if ($existing) { $existing.Delete() }
    [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile(
        $zip, "$build\dex\classes.dex", "classes.dex") | Out-Null
} finally { $zip.Dispose() }

# --- 5) zipalign ---
Write-Host "[5/6] zipalign"
& $zipalign -f 4 "$build\unsigned.apk" "$build\aligned.apk"
if ($LASTEXITCODE) { throw "zipalign failed" }

# --- 6) sign (debug key, generated once) ---
Write-Host "[6/6] apksigner"
$ks = Join-Path $root "debug.keystore"
if (-not (Test-Path $ks)) {
    & $keytool -genkeypair -keystore $ks -storepass android -keypass android `
        -alias androiddebugkey -keyalg RSA -keysize 2048 -validity 10000 `
        -dname "CN=Android Debug,O=Android,C=US"
}
& $apksigner sign --ks $ks --ks-pass pass:android --key-pass pass:android `
    --out $apk "$build\aligned.apk"
if ($LASTEXITCODE) { throw "apksigner failed" }

Write-Host ""
Write-Host "BUILT: $apk  ($([math]::Round((Get-Item $apk).Length/1KB,0)) KB)"
