# 构建 warp_host.dll（C + Dear ImGui C++ 后端）
# 用法: powershell -File addons/WarpHook/tools/build_host.ps1 [-Out <path>] [-O2]
param(
    [string]$Out = "",
    [switch]$O2
)
$ErrorActionPreference = 'Stop'

$Addon = Split-Path $PSScriptRoot -Parent
$Project = Split-Path (Split-Path $Addon -Parent) -Parent
$Src = Join-Path $Addon 'src'
$Third = Join-Path $Addon 'third_party\imgui'
$Build = Join-Path $env:TEMP 'warp_build'
New-Item -ItemType Directory -Force -Path $Build | Out-Null

$MhHeader = (Get-ChildItem (Join-Path $Project 'test') -Recurse -Filter MinHook.h -ErrorAction SilentlyContinue | Select-Object -First 1)
if (-not $MhHeader) { throw 'MinHook.h not found under test/' }
$MhRoot = $MhHeader.Directory.Parent.FullName
$MhSrc = Join-Path $MhRoot 'src'

$cc = 'D:\env\mingw64\bin\x86_64-w64-mingw32-gcc.exe'
$cxx = 'D:\env\mingw64\bin\x86_64-w64-mingw32-g++.exe'
$opt = if ($O2) { '-O2' } else { '-O1' }

# 头文件变化必须让所有编译单元失效，否则会静默装入旧目标文件。
$HeadersNewest = (Get-ChildItem $Src -Filter '*.h' | Sort-Object LastWriteTime -Descending | Select-Object -First 1).LastWriteTime

$incs = @(
    "-I$Src",
    "-I$Third",
    "-I$(Join-Path $Third 'backends')",
    "-I$(Join-Path $MhRoot 'include')",
    "-I$(Join-Path $MhSrc 'hde')"
)

function Compile-C([string]$file) {
    $obj = Join-Path $Build ((Split-Path $file -Leaf) + '.o')
    if ((Test-Path $obj) -and ((Get-Item $obj).LastWriteTime -gt (Get-Item $file).LastWriteTime) -and
        ((Get-Item $obj).LastWriteTime -gt $HeadersNewest)) {
        return $obj
    }
    & $cc -c $opt -Wall $incs $file -o $obj
    if ($LASTEXITCODE -ne 0) { throw "gcc failed: $file" }
    return $obj
}

function Compile-Cpp([string]$file) {
    $obj = Join-Path $Build ((Split-Path $file -Leaf) + '.o')
    if ((Test-Path $obj) -and ((Get-Item $obj).LastWriteTime -gt (Get-Item $file).LastWriteTime) -and
        ((Get-Item $obj).LastWriteTime -gt $HeadersNewest)) {
        return $obj
    }
    & $cxx -c $opt -Wall -std=c++17 $incs $file -o $obj
    if ($LASTEXITCODE -ne 0) { throw "g++ failed: $file" }
    return $obj
}

$objs = @()
Get-ChildItem $Src -Filter 'warp_*.c' | ForEach-Object { $objs += Compile-C $_.FullName }
$objs += Compile-Cpp (Join-Path $Src 'warp_overlay.cpp')

foreach ($f in 'hook.c', 'buffer.c', 'trampoline.c') {
    $objs += Compile-C (Join-Path $MhSrc $f)
}
$objs += Compile-C (Join-Path $MhSrc 'hde\hde64.c')

foreach ($f in 'imgui.cpp', 'imgui_draw.cpp', 'imgui_tables.cpp', 'imgui_widgets.cpp') {
    $objs += Compile-Cpp (Join-Path $Third $f)
}
foreach ($f in 'imgui_impl_win32.cpp', 'imgui_impl_dx11.cpp', 'imgui_impl_dx12.cpp') {
    $objs += Compile-Cpp (Join-Path $Third "backends\$f")
}

if (-not $Out) {
    $Out = Join-Path $env:TEMP 'warp_host_with_overlay.dll'
}
& $cxx -shared -o $Out @objs `
    -ld3d11 -ld3d12 -ldxgi -ld3dcompiler -ldwmapi -lgdi32 -luser32 -limm32 `
    -lwindowscodecs -lole32 `
    -static-libgcc -static-libstdc++ -s
if ($LASTEXITCODE -ne 0) { throw 'link failed' }
Write-Output "OK -> $Out ($((Get-Item $Out).Length) bytes)"
