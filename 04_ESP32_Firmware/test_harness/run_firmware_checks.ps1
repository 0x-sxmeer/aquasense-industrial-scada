$ErrorActionPreference = "Stop"

$harnessDir = $PSScriptRoot
$firmwareDir = Split-Path -Parent $harnessDir
$coreHeader = Join-Path $firmwareDir "aquasense_firmware_core.h"
$inoFile = Join-Path $firmwareDir "esp32_aquasense_firmware.ino"
$inoWrapper = Join-Path $harnessDir "test_ino_compile.cpp"
$testSrc = Join-Path $harnessDir "test_firmware.cpp"
$buildDir = Join-Path $harnessDir "_build"
$exePath = Join-Path $buildDir "test_firmware.exe"
$vcvars = "C:\Program Files\Microsoft Visual Studio\2022\Community\VC\Auxiliary\Build\vcvars64.bat"

if (-not (Test-Path $vcvars)) {
  Write-Error "Visual Studio 2022 vcvars64.bat not found at: $vcvars"
  exit 1
}

Write-Host "=== [1/3] Static & Safety Checks on Firmware Sources ==="
foreach ($file in @($coreHeader, $inoFile)) {
  $bytes = [System.IO.File]::ReadAllBytes($file)
  $nonAscii = @($bytes | Where-Object { $_ -gt 127 })
  if ($nonAscii.Count -gt 0) {
    Write-Error "Non-ASCII bytes detected in $file"
    exit 1
  }
  $text = [System.IO.File]::ReadAllText($file)
  foreach ($banned in @('\bsprintf\s*\(', '\bstrcpy\s*\(', '\bstrncpy\s*\(', '\bgmtime\s*\(')) {
    if ($text -match $banned) {
      Write-Error "Forbidden unsafe CRT call ($banned) found in $file"
      exit 1
    }
  }
}

$inoText = [System.IO.File]::ReadAllText($inoFile)
$pinMatches = [regex]::Matches($inoText, '(PIN_[A-Z0-9_]+)\s*=\s*(-?\d+)')
$usedPins = @{}
foreach ($m in $pinMatches) {
  $pinName = $m.Groups[1].Value
  $pinNum = [int]$m.Groups[2].Value
  if ($pinNum -lt 0 -or $pinNum -gt 48 -or $pinNum -eq 19 -or $pinNum -eq 20 -or ($pinNum -ge 26 -and $pinNum -le 37)) {
    Write-Error "Unsafe ESP32-S3 reserved/invalid GPIO pin $pinNum ($pinName) assigned in $inoFile"
    exit 1
  }
  if ($usedPins.ContainsKey($pinNum)) {
    Write-Error "Duplicate GPIO pin collision on GPIO $pinNum ($pinName vs $($usedPins[$pinNum])) in $inoFile"
    exit 1
  }
  $usedPins[$pinNum] = $pinName
}

foreach ($spiPin in @('PIN_SD_SCK', 'PIN_SD_MISO', 'PIN_SD_MOSI', 'PIN_SD_CS')) {
  if ($inoText -notmatch "$spiPin\s*=\s*(\d+)") {
    Write-Error "Missing dedicated SPI pin definition $spiPin in $inoFile"
    exit 1
  }
  $spiNum = [int]$Matches[1]
  if ($spiNum -ge 10 -and $spiNum -le 13) {
    Write-Error "SPI pin $spiPin=$spiNum collides with ESP32-S3 actuator GPIO 10-13 range in $inoFile"
    exit 1
  }
}

foreach ($required in @('void setup\(\)', 'void loop\(\)', 'IRAM_ATTR', 'esp_task_wdt', 'SERIAL_8N1', '"/data"', '"/control"', '"/ocems"', '"/sparkplug"', '"/health"', 'analogReadMilliVolts', 'SPI\.begin\s*\(\s*PIN_SD_SCK\s*,\s*PIN_SD_MISO\s*,\s*PIN_SD_MOSI\s*,\s*PIN_SD_CS\s*\)', 'ESP_ARDUINO_VERSION_MAJOR\s*>=\s*3', 'ledcAttach\s*\(', 'esp_task_wdt_config_t')) {
  if ($inoText -notmatch $required) {
    Write-Error "Required firmware symbol/endpoint missing ($required) in $inoFile"
    exit 1
  }
}
if ($inoText -match '\.str\s*\(' -or $inoText -match 'String\s*\(\s*(json|resp|body)\s*\)') {
  Write-Error "Non-standard Arduino String/std::string extension detected in $inoFile"
  exit 1
}
$mockHeader = Join-Path $harnessDir "arduino_mock.h"
$mockText = [System.IO.File]::ReadAllText($mockHeader)
if ($mockText -match 'String\s*\(\s*const\s+std::string' -or $mockText -match 'const\s+std::string&\s+str\s*\(') {
  Write-Error "Non-standard Arduino String extension still present in $mockHeader"
  exit 1
}
Write-Host "Static checks passed: pure ASCII, zero unsafe CRT calls, safe ESP32-S3 GPIOs, standard Arduino String API, all endpoints present."

$exePathV3 = Join-Path $buildDir "test_firmware_v3.exe"
$buildDirV2 = Join-Path $buildDir "v2"
$buildDirV3 = Join-Path $buildDir "v3"
New-Item -ItemType Directory -Force -Path $buildDirV2, $buildDirV3 | Out-Null
try {
  Write-Host "=== [2/3] Compiling Firmware Core + .ino + Test Harness (MSVC /W4 /WX /std:c++17: arduino-esp32 v2.x & v3.x) ==="
  $cmdLineV2 = "`"$vcvars`" >nul && cl.exe /nologo /W4 /WX /EHsc /std:c++17 /utf-8 /I`"$firmwareDir`" /I`"$harnessDir`" `"$inoWrapper`" `"$testSrc`" /Fo`"$buildDirV2\\`" /Fe:`"$exePath`""
  cmd /c $cmdLineV2
  if ($LASTEXITCODE -ne 0) {
    Write-Error "MSVC v2.x compilation failed with exit code $LASTEXITCODE"
    exit $LASTEXITCODE
  }

  $cmdLineV3 = "`"$vcvars`" >nul && cl.exe /nologo /W4 /WX /EHsc /std:c++17 /utf-8 /DESP_ARDUINO_VERSION_MAJOR=3 /I`"$firmwareDir`" /I`"$harnessDir`" `"$inoWrapper`" `"$testSrc`" /Fo`"$buildDirV3\\`" /Fe:`"$exePathV3`""
  cmd /c $cmdLineV3
  if ($LASTEXITCODE -ne 0) {
    Write-Error "MSVC v3.x compilation failed with exit code $LASTEXITCODE"
    exit $LASTEXITCODE
  }

  Write-Host "=== [3/3] Executing C++17 Firmware Verification Suite (v2.x & v3.x) ==="
  & $exePath
  if ($LASTEXITCODE -ne 0) {
    Write-Error "Firmware v2.x test suite failed with exit code $LASTEXITCODE"
    exit $LASTEXITCODE
  }
  & $exePathV3
  if ($LASTEXITCODE -ne 0) {
    Write-Error "Firmware v3.x test suite failed with exit code $LASTEXITCODE"
    exit $LASTEXITCODE
  }
}
finally {
  if (Test-Path $buildDir) {
    Remove-Item -Recurse -Force $buildDir
  }
}

Write-Host "ALL FIRMWARE CHECKS PASSED."
exit 0
