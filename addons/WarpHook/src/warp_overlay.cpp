/* warp_overlay.cpp —— 游戏内 Dear ImGui 外绘（独立透明覆盖窗口）。
 *
 * 方案 A：不 hook 游戏渲染管线，避免 D3D12 队列竞争。
 *   - 在游戏进程内创建一个置顶、无边框、layered（黑色键控透明）窗口；
 *   - 用独立的 D3D11 设备/交换链渲染 Dear ImGui；
 *   - 窗口跟随游戏窗口左上角，固定大小，其余画面不遮挡；
 *   - F7 显示/隐藏；任何失败只禁用 overlay，不影响游戏与 WarpHook。
 */
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif

#include <windows.h>
#include <d3d11.h>
#include <dxgi.h>
#include <new>
#include <string>

#include "imgui.h"
#include "backends/imgui_impl_win32.h"
#include "backends/imgui_impl_dx11.h"

#include "warp_overlay.h"

extern IMGUI_IMPL_API LRESULT ImGui_ImplWin32_WndProcHandler(
    HWND hWnd, UINT msg, WPARAM wParam, LPARAM lParam);
extern "C" void warp_log(const char *msg, int value);

namespace {

enum OverlayState { ST_OFF = 0, ST_WAIT = 1, ST_READY = 2, ST_DISABLED = 3 };

volatile LONG g_state = ST_OFF;
volatile LONG g_started = 0;
volatile LONG g_visible = 1;
volatile LONG g_stop = 0;

HWND g_game = nullptr;
HWND g_overlay = nullptr;
ID3D11Device *g_dev = nullptr;
ID3D11DeviceContext *g_ctx = nullptr;
IDXGISwapChain *g_swap = nullptr;
ID3D11RenderTargetView *g_rtv = nullptr;
bool g_imgui_ready = false;
bool g_f7_prev = false;

const int kPanelW = 480;
const int kPanelH = 620;
POINT g_panel_offset = {24, 24};   /* 面板相对游戏窗口左上角的偏移，可拖拽 */

void log_overlay(const char *text) { warp_log(text, 0); }

std::wstring module_dir() {
    HMODULE h = GetModuleHandleW(L"warp_host.dll");
    if (!h) h = GetModuleHandleW(nullptr);
    wchar_t buf[MAX_PATH];
    DWORD n = GetModuleFileNameW(h, buf, MAX_PATH);
    std::wstring s(buf, n ? n : 0);
    size_t p = s.find_last_of(L"\\/");
    return p == std::wstring::npos ? s : s.substr(0, p);
}

std::string narrow_ansi(const std::wstring &w) {
    if (w.empty()) return std::string();
    int n = WideCharToMultiByte(CP_ACP, 0, w.c_str(), (int)w.size(),
                                nullptr, 0, nullptr, nullptr);
    std::string s((size_t)n, '\0');
    WideCharToMultiByte(CP_ACP, 0, w.c_str(), (int)w.size(), &s[0], n,
                        nullptr, nullptr);
    return s;
}

void load_default_font() {
    ImGuiIO &io = ImGui::GetIO();
    /* warp_host.dll 在 <root>/addons/WarpHook；字体在 <root>/assets/... */
    std::wstring w = module_dir() +
        L"\\..\\..\\assets\\Font\\context\\ChineseFont.ttf";
    std::string path = narrow_ansi(w);
    ImFontConfig cfg;
    cfg.OversampleH = 2;
    cfg.OversampleV = 2;
    cfg.PixelSnapH = true;
    ImFont *f = io.Fonts->AddFontFromFileTTF(
        path.c_str(), 18.0f, &cfg,
        io.Fonts->GetGlyphRangesChineseFull());
    if (f) {
        io.FontDefault = f;
        log_overlay("外绘：已加载项目默认中文字体");
    } else {
        io.Fonts->AddFontDefault();
        log_overlay("外绘：中文字体加载失败，回退默认字体");
    }
}

struct FindCtx {
    DWORD pid;
    HWND best;
    long area;
};

BOOL CALLBACK find_enum(HWND h, LPARAM lp) {
    FindCtx *c = reinterpret_cast<FindCtx *>(lp);
    DWORD p = 0;
    GetWindowThreadProcessId(h, &p);
    if (p != c->pid) return TRUE;
    if (!IsWindowVisible(h)) return TRUE;
    RECT r;
    if (!GetWindowRect(h, &r)) return TRUE;
    long w = r.right - r.left;
    long hh = r.bottom - r.top;
    if (w < 320 || hh < 240) return TRUE;
    long area = w * hh;
    if (area > c->area) {
        c->area = area;
        c->best = h;
    }
    return TRUE;
}

bool find_game_window() {
    FindCtx c{GetCurrentProcessId(), nullptr, 0};
    EnumWindows(find_enum, reinterpret_cast<LPARAM>(&c));
    g_game = c.best;
    return g_game != nullptr;
}

LRESULT CALLBACK overlay_wndproc(HWND h, UINT msg, WPARAM wp, LPARAM lp) {
    if (g_imgui_ready && ImGui_ImplWin32_WndProcHandler(h, msg, wp, lp))
        return 0;
    switch (msg) {
    case WM_DESTROY:
        PostQuitMessage(0);
        return 0;
    default:
        return DefWindowProcW(h, msg, wp, lp);
    }
}

bool create_overlay_window() {
    WNDCLASSEXW wc = {sizeof(wc)};
    wc.lpfnWndProc = overlay_wndproc;
    wc.hInstance = GetModuleHandleW(nullptr);
    wc.hCursor = LoadCursorW(nullptr, MAKEINTRESOURCEW(32512));  /* IDC_ARROW */
    wc.lpszClassName = L"WarpOverlayWindow";
    RegisterClassExW(&wc);

    RECT r = {0, 0, kPanelW, kPanelH};
    AdjustWindowRectEx(&r, WS_POPUP, FALSE,
                       WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_LAYERED);
    int w = r.right - r.left;
    int h = r.bottom - r.top;

    g_overlay = CreateWindowExW(
        WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_LAYERED,
        L"WarpOverlayWindow", L"084 Overlay", WS_POPUP,
        g_panel_offset.x, g_panel_offset.y, w, h,
        nullptr, nullptr, wc.hInstance, nullptr);
    if (!g_overlay) return false;

    /* 纯黑当透明键：ImGui 面板背景不是纯黑，会正常显示。 */
    SetLayeredWindowAttributes(g_overlay, RGB(0, 0, 0), 0, LWA_COLORKEY);
    return true;
}

bool create_device() {
    DXGI_SWAP_CHAIN_DESC sd = {};
    sd.BufferCount = 2;
    sd.BufferDesc.Width = kPanelW;
    sd.BufferDesc.Height = kPanelH;
    sd.BufferDesc.Format = DXGI_FORMAT_R8G8B8A8_UNORM;
    sd.BufferUsage = DXGI_USAGE_RENDER_TARGET_OUTPUT;
    sd.OutputWindow = g_overlay;
    sd.SampleDesc.Count = 1;
    sd.Windowed = TRUE;
    sd.SwapEffect = DXGI_SWAP_EFFECT_DISCARD;

    D3D_FEATURE_LEVEL fl;
    HRESULT hr = D3D11CreateDeviceAndSwapChain(
        nullptr, D3D_DRIVER_TYPE_HARDWARE, nullptr, 0, nullptr, 0,
        D3D11_SDK_VERSION, &sd, &g_swap, &g_dev, &fl, &g_ctx);
    if (FAILED(hr) || !g_swap || !g_dev || !g_ctx)
        return false;

    ID3D11Texture2D *bb = nullptr;
    if (FAILED(g_swap->GetBuffer(0, IID_PPV_ARGS(&bb))) || !bb)
        return false;
    hr = g_dev->CreateRenderTargetView(bb, nullptr, &g_rtv);
    bb->Release();
    return SUCCEEDED(hr) && g_rtv;
}

void draw_ui() {
    ImGui::SetNextWindowPos(ImVec2(0, 0), ImGuiCond_Always);
    ImGui::SetNextWindowSize(ImVec2((float)kPanelW, (float)kPanelH), ImGuiCond_Always);
    ImGui::Begin("084 工具箱 (v0.0.3)", nullptr,
                 ImGuiWindowFlags_NoCollapse | ImGuiWindowFlags_NoResize |
                 ImGuiWindowFlags_NoMove | ImGuiWindowFlags_NoSavedSettings);
    ImGui::Text("WarpHook 游戏内外绘");
    ImGui::Text("渲染后端：D3D11 独立窗口");
    ImGui::Text("F7 显示/隐藏面板");
    ImGui::Separator();
    ImGui::TextWrapped("拖拽标题栏可以移动面板。下一步接入 084Panel 共享状态。");
    ImGui::End();
}

void render() {
    if (!g_imgui_ready) return;
    float clear[4] = {0.0f, 0.0f, 0.0f, 1.0f};
    g_ctx->OMSetRenderTargets(1, &g_rtv, nullptr);
    g_ctx->ClearRenderTargetView(g_rtv, clear);

    ImGui_ImplDX11_NewFrame();
    ImGui_ImplWin32_NewFrame();
    ImGui::NewFrame();
    draw_ui();
    ImGui::Render();
    ImGui_ImplDX11_RenderDrawData(ImGui::GetDrawData());
    g_swap->Present(1, 0);
}

void follow_game_window() {
    if (!g_game || !IsWindow(g_game)) return;
    RECT r;
    if (!GetWindowRect(g_game, &r)) return;
    if (IsIconic(g_game)) {
        ShowWindow(g_overlay, SW_HIDE);
        return;
    }
    SetWindowPos(g_overlay, HWND_TOPMOST,
                 r.left + g_panel_offset.x, r.top + g_panel_offset.y,
                 0, 0, SWP_NOSIZE | SWP_NOACTIVATE);
}

/* 原生拖拽：按住面板顶部 28px 区域移动整个覆盖窗口，不依赖 ImGui 窗口拖动。 */
void handle_drag() {
    static bool dragging = false;
    static POINT last = {0, 0};
    bool down = (GetAsyncKeyState(VK_LBUTTON) & 0x8000) != 0;
    if (!down) {
        dragging = false;
        return;
    }
    if (!g_overlay || !IsWindow(g_overlay)) return;
    POINT pt;
    GetCursorPos(&pt);
    RECT wr;
    GetWindowRect(g_overlay, &wr);
    bool in_title = pt.x >= wr.left && pt.x < wr.right &&
                    pt.y >= wr.top && pt.y < wr.top + 28;
    if (!dragging) {
        if (in_title) {
            dragging = true;
            last = pt;
        }
        return;
    }
    g_panel_offset.x += pt.x - last.x;
    g_panel_offset.y += pt.y - last.y;
    last = pt;
    if (g_game && IsWindow(g_game)) {
        RECT r;
        if (GetWindowRect(g_game, &r)) {
            SetWindowPos(g_overlay, HWND_TOPMOST,
                         r.left + g_panel_offset.x, r.top + g_panel_offset.y,
                         0, 0, SWP_NOSIZE | SWP_NOACTIVATE);
        }
    }
}

/* 只有本进程（游戏/覆盖窗）是前台时才显示；切到其他程序自动隐藏。 */
void update_focus() {
    static int last = -1;
    HWND fg = GetForegroundWindow();
    DWORD pid = 0;
    if (fg) GetWindowThreadProcessId(fg, &pid);
    int ours = (pid == GetCurrentProcessId()) ? 1 : 0;
    if (ours == last) return;
    last = ours;
    if (!ours) {
        ShowWindow(g_overlay, SW_HIDE);
    } else if (g_visible) {
        ShowWindow(g_overlay, SW_SHOWNA);
    }
}

bool init_overlay() {
    if (!create_overlay_window()) return false;
    if (!create_device()) return false;

    IMGUI_CHECKVERSION();
    ImGui::CreateContext();
    ImGuiIO &io = ImGui::GetIO();
    io.ConfigFlags |= ImGuiConfigFlags_NavEnableKeyboard;
    io.IniFilename = nullptr;
    ImGui::StyleColorsDark();

    if (!ImGui_ImplWin32_Init(g_overlay)) return false;
    if (!ImGui_ImplDX11_Init(g_dev, g_ctx)) return false;
    load_default_font();

    g_imgui_ready = true;
    ShowWindow(g_overlay, SW_SHOW);
    g_state = ST_READY;
    log_overlay("外绘：独立 D3D11 覆盖窗口已就绪");
    return true;
}

void disable_overlay() {
    g_state = ST_DISABLED;
    g_imgui_ready = false;
    log_overlay("外绘：初始化失败，已禁用外绘");
}

DWORD WINAPI overlay_thread(LPVOID) {
    for (int i = 0; i < 600 && !g_stop; ++i) {
        if (find_game_window()) break;
        Sleep(100);
    }
    if (!g_game) {
        disable_overlay();
        return 0;
    }
    g_state = ST_WAIT;
    if (!init_overlay()) {
        disable_overlay();
        return 0;
    }

    while (!g_stop) {
        bool f7 = (GetAsyncKeyState(VK_F7) & 0x8000) != 0;
        if (f7 && !g_f7_prev) {
            LONG v = g_visible ? 0 : 1;
            g_visible = v;
            ShowWindow(g_overlay, v ? SW_SHOW : SW_HIDE);
        }
        g_f7_prev = f7;

        MSG msg;
        while (PeekMessageW(&msg, nullptr, 0, 0, PM_REMOVE)) {
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }

        if (g_visible) {
            update_focus();
            follow_game_window();
            handle_drag();
            render();
        }
        Sleep(16);
    }

    if (g_overlay) DestroyWindow(g_overlay);
    g_overlay = nullptr;
    return 0;
}

}  // namespace

extern "C" void warp_overlay_start(void) {
    if (InterlockedCompareExchange(&g_started, 1, 0) != 0)
        return;
    HANDLE t = CreateThread(nullptr, 0, overlay_thread, nullptr, 0, nullptr);
    if (t) CloseHandle(t);
}

extern "C" void warp_overlay_stop(void) {
    g_stop = 1;
}

extern "C" int warp_overlay_state(void) {
    return (int)g_state;
}
