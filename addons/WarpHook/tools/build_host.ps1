# 构建版本化宿主 DLL（C + Dear ImGui C++ 后端）
# 用法: powershell -File addons/WarpHook/tools/build_host.ps1 [-Out <path>] [-O2]
# 默认输出: addons/WarpHook/WarpHost_<addon_info.version>.dll
# MinHook 优先用插件自带的 third_party/minhook；旧环境才回退项目 test/。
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

$MhHeader = Get-ChildItem (Join-Path $Addon 'third_party\minhook') -Recurse -Filter MinHook.h -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $MhHeader) {
    $MhHeader = Get-ChildItem (Join-Path $Project 'test') -Recurse -Filter MinHook.h -ErrorAction SilentlyContinue | Select-Object -First 1
}
if (-not $MhHeader) {
    throw 'MinHook.h not found under addons/WarpHook/third_party/minhook or test/'
}
$MhRoot = $MhHeader.Directory.Parent.FullName
$MhSrc = Join-Path $MhRoot 'src'

$cc = 'D:\env\mingw64\bin\x86_64-w64-mingw32-gcc.exe'
$cxx = 'D:\env\mingw64\bin\x86_64-w64-mingw32-g++.exe'
# 发布 DLL 必须带 -DNDEBUG：ImGui 的 IM_ASSERT 只应在开发构建里生效，
# 否则任何帧状态/字体初始化异常都会弹“Assertion failed”对话框并卡住游戏。
$opt = if ($O2) { @('-O2', '-DNDEBUG') } else { @('-O1', '-DNDEBUG') }

# 发布版不把构建机的绝对路径写进 __FILE__（ImGui 断言会原样弹出来）。
# GCC 同时接受 Windows 和正斜杠形式，两个都映射，源文件从哪个前缀进来都能命中。
$ProjectWin = $Project
$ProjectUnix = $Project.Replace('\', '/')
$maps = @(
    "-ffile-prefix-map=$ProjectWin=/",
    "-ffile-prefix-map=$ProjectUnix=/",
    "-fmacro-prefix-map=$ProjectWin=/",
    "-fmacro-prefix-map=$ProjectUnix=/"
)

# Always compile every unit: stale object timestamps previously linked old code.
$incs = @(
    "-I$Src",
    "-I$(Join-Path $Addon 'include')",
    "-I$Third",
    "-I$(Join-Path $Third 'backends')",
    "-I$(Join-Path $MhRoot 'include')",
    "-I$(Join-Path $MhSrc 'hde')"
) + $maps

function Compile-C([string]$file) {
    $obj = Join-Path $Build ((Split-Path $file -Leaf) + '.o')
    & $cc -c $opt -Wall $incs $file -o $obj
    if ($LASTEXITCODE -ne 0) { throw "gcc failed: $file" }
    return $obj
}

function Compile-Cpp([string]$file) {
    $obj = Join-Path $Build ((Split-Path $file -Leaf) + '.o')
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
    $Info = Get-Content (Join-Path $Addon 'addon_info.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    $Version = [string]$Info.version
    if (-not $Version) { throw 'addon_info.json has no version; cannot name the DLL' }
    $Out = Join-Path $Addon ("WarpHost_{0}.dll" -f $Version)
}
& $cxx -shared -o $Out @objs `
    -ld3d11 -ld3d12 -ldxgi -ld3dcompiler -ldwmapi -lgdi32 -luser32 -limm32 `
    -lwindowscodecs -lole32 `
    -static-libgcc -static-libstdc++ -s
if ($LASTEXITCODE -ne 0) { throw 'link failed' }
Write-Output "OK -> $Out ($((Get-Item $Out).Length) bytes)"
