/* warp_overlay.cpp —— 游戏内 Dear ImGui 外绘（声明式多分页）。
 *
 * 方案：一个面板大小的通用窗口，顶部用分页卡承载各插件注册的分页。
 *   - WarpHook 默认不创建任何面板，只轮询共享内存里的 WARP_OVERLAY 声明区；
 *   - 外部插件通过共享内存写入 panels/rows 并递增 request_seq，DLL 据此渲染；
 *   - 窗口只覆盖面板本身，不做全屏透明，面板之外游戏照常接收鼠标；
 *   - 按住标题栏可拖动整个窗口，位置按相对游戏客户区的偏移保存；
 *   - 独立 D3D11 设备渲染，不 hook 游戏 D3D12 管线；失败只禁用外绘。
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
#include <cstring>

#include "imgui.h"
#include "backends/imgui_impl_win32.h"
#include "backends/imgui_impl_dx11.h"

#include "warp_layout.h"
#include "warp_overlay.h"

extern IMGUI_IMPL_API LRESULT ImGui_ImplWin32_WndProcHandler(
    HWND hWnd, UINT msg, WPARAM wParam, LPARAM lParam);
extern "C" WARP_HEADER *g_hdr;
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
int g_win_w = 0;
int g_win_h = 0;

/* 通用窗口只覆盖面板本身，不再全屏铺开：不需要颜色键透明，也不会挡住游戏。
 * offset 是窗口相对游戏客户区左上角的位置。 */
const int kTitleH = 30;
POINT g_offset = {40, 40};
bool g_offset_ready = false;
bool g_dragging = false;
POINT g_drag_start = {0, 0};
POINT g_drag_origin = {0, 0};

void log_overlay(const char *text) { warp_log(text, 0); }

WARP_OVERLAY *overlay_area() {
    if (!g_hdr) return nullptr;
    return reinterpret_cast<WARP_OVERLAY *>(
        reinterpret_cast<char *>(g_hdr) + WARP_OVERLAY_OFFSET);
}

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
    std::wstring w = module_dir() +
        L"\\..\\..\\assets\\Font\\context\\ChineseFont.ttf";
    std::string path = narrow_ansi(w);
    ImFontConfig cfg;
    cfg.OversampleH = 2;
    cfg.OversampleV = 2;
    cfg.PixelSnapH = true;
    ImFont *f = io.Fonts->AddFontFromFileTTF(
        path.c_str(), 18.0f, &cfg, io.Fonts->GetGlyphRangesChineseFull());
    if (f) {
        io.FontDefault = f;
        log_overlay("外绘：已加载项目默认中文字体");
    } else {
        io.Fonts->AddFontDefault();
        log_overlay("外绘：中文字体加载失败，回退默认字体");
    }
}

struct FindCtx { DWORD pid; HWND best; long area; };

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
    switch (msg) {
    case WM_LBUTTONDOWN:
        /* 顶部标题栏区域用于拖动整个通用窗口，避免与面板内容抢点击。 */
        if (!g_dragging && (int)(short)HIWORD(lp) < kTitleH) {
            GetCursorPos(&g_drag_start);
            RECT wr;
            if (GetWindowRect(h, &wr)) {
                g_drag_origin.x = wr.left;
                g_drag_origin.y = wr.top;
                g_dragging = true;
                SetCapture(h);
                return 0;
            }
        }
        break;
    case WM_MOUSEMOVE:
        if (g_dragging) {
            POINT p;
            GetCursorPos(&p);
            int nx = g_drag_origin.x + (p.x - g_drag_start.x);
            int ny = g_drag_origin.y + (p.y - g_drag_start.y);
            SetWindowPos(h, HWND_TOPMOST, nx, ny, 0, 0,
                         SWP_NOSIZE | SWP_NOACTIVATE);
            if (g_game && IsWindow(g_game)) {
                POINT tl = {0, 0};
                ClientToScreen(g_game, &tl);
                g_offset.x = nx - tl.x;
                g_offset.y = ny - tl.y;
                g_offset_ready = true;
            }
            return 0;
        }
        break;
    case WM_LBUTTONUP:
        if (g_dragging) {
            g_dragging = false;
            ReleaseCapture();
            return 0;
        }
        break;
    case WM_CAPTURECHANGED:
        g_dragging = false;
        break;
    case WM_DESTROY:
        PostQuitMessage(0);
        return 0;
    default:
        break;
    }
    if (g_imgui_ready && ImGui_ImplWin32_WndProcHandler(h, msg, wp, lp))
        return 0;
    return DefWindowProcW(h, msg, wp, lp);
}

bool create_overlay_window() {
    WNDCLASSEXW wc = {sizeof(wc)};
    wc.lpfnWndProc = overlay_wndproc;
    wc.hInstance = GetModuleHandleW(nullptr);
    wc.hCursor = LoadCursorW(nullptr, MAKEINTRESOURCEW(32512));
    wc.lpszClassName = L"WarpOverlayWindow";
    RegisterClassExW(&wc);

    g_overlay = CreateWindowExW(
        WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
        L"WarpOverlayWindow", L"084 Overlay", WS_POPUP,
        0, 0, 440, 600, nullptr, nullptr, wc.hInstance, nullptr);
    if (!g_overlay) return false;
    return true;
}

bool create_rtv() {
    ID3D11Texture2D *bb = nullptr;
    if (FAILED(g_swap->GetBuffer(0, IID_PPV_ARGS(&bb))) || !bb) return false;
    HRESULT hr = g_dev->CreateRenderTargetView(bb, nullptr, &g_rtv);
    bb->Release();
    return SUCCEEDED(hr) && g_rtv;
}

bool create_device(int w, int h) {
    DXGI_SWAP_CHAIN_DESC sd = {};
    sd.BufferCount = 2;
    sd.BufferDesc.Width = w;
    sd.BufferDesc.Height = h;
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
    if (FAILED(hr) || !g_swap || !g_dev || !g_ctx) return false;
    g_win_w = w;
    g_win_h = h;
    return create_rtv();
}

void resize(int w, int h) {
    if (w <= 0 || h <= 0) return;
    if (g_rtv) { g_rtv->Release(); g_rtv = nullptr; }
    g_ctx->OMSetRenderTargets(0, nullptr, nullptr);
    if (FAILED(g_swap->ResizeBuffers(0, (UINT)w, (UINT)h,
                                     DXGI_FORMAT_UNKNOWN, 0))) {
        return;
    }
    g_win_w = w;
    g_win_h = h;
    create_rtv();
}

void emit_event(int panel, int row, int kind, int value) {
    WARP_OVERLAY *ov = overlay_area();
    if (!ov) return;
    ov->event_panel = panel;
    ov->event_row = row;
    ov->event_kind = kind;
    ov->event_value = value;
    ov->event_seq = ov->event_seq + 1;
}

void render_rows(WARP_OVERLAY *ov, WARP_OVERLAY_PANEL *p) {
    int first = p->row_first;
    int count = p->row_count;
    for (int j = 0; j < count; ++j) {
        int idx = first + j;
        if (idx < 0 || idx >= WARP_OVERLAY_MAX_ROWS) break;
        WARP_OVERLAY_ROW *r = &ov->rows[idx];
        char text[WARP_OVERLAY_TEXT_LEN];
        memcpy(text, r->text, WARP_OVERLAY_TEXT_LEN - 1);
        text[WARP_OVERLAY_TEXT_LEN - 1] = '\0';
        switch (r->kind) {
        case WARP_OVERLAY_ROW_TEXT:
        case WARP_OVERLAY_ROW_LABEL:
            ImGui::TextWrapped("%s", text);
            break;
        case WARP_OVERLAY_ROW_SEP:
            ImGui::Separator();
            break;
        case WARP_OVERLAY_ROW_CHECK: {
            bool v = r->ival != 0;
            if (ImGui::Checkbox(text, &v)) {
                r->ival = v ? 1 : 0;
                emit_event(p->id, r->id, 0, r->ival);
            }
            break;
        }
        case WARP_OVERLAY_ROW_BUTTON:
            if (ImGui::Button(text)) emit_event(p->id, r->id, 1, 0);
            break;
        default:
            ImGui::TextWrapped("%s", text);
            break;
        }
    }
}

/* 单个通用窗口 + 顶部分页卡：每个 panel 就是一个插件注册的分页。
 * 窗口大小等于面板大小，ImGui 主窗口直接铺满客户区。 */
void draw_panels() {
    WARP_OVERLAY *ov = overlay_area();
    if (!ov) return;
    int n = ov->panel_count;
    if (n < 0) n = 0;
    if (n > WARP_OVERLAY_MAX_PANELS) n = WARP_OVERLAY_MAX_PANELS;
    ImGuiIO &io = ImGui::GetIO();
    ImGui::SetNextWindowPos(ImVec2(0, 0), ImGuiCond_Always);
    ImGui::SetNextWindowSize(io.DisplaySize, ImGuiCond_Always);
    if (!ImGui::Begin("WarpHook(" WARP_HOOK_VERSION_TEXT ")", nullptr,
                      ImGuiWindowFlags_NoCollapse |
                      ImGuiWindowFlags_NoMove |
                      ImGuiWindowFlags_NoResize |
                      ImGuiWindowFlags_NoSavedSettings)) {
        ImGui::End();
        return;
    }
    /* 标题栏右侧提示：F7 显示/隐藏。 */
    {
        const char *hint = "F7 开关";
        ImVec2 wp = ImGui::GetWindowPos();
        ImVec2 ts = ImGui::CalcTextSize(hint);
        float title_h = ImGui::GetFrameHeight();
        ImGui::GetWindowDrawList()->AddText(
            ImVec2(wp.x + ImGui::GetWindowWidth() - ts.x - 12.0f,
                   wp.y + (title_h - ts.y) * 0.5f),
            ImGui::GetColorU32(ImGuiCol_TextDisabled), hint);
    }
    if (ImGui::BeginTabBar("##084tabs")) {
        for (int i = 0; i < n; ++i) {
            WARP_OVERLAY_PANEL *p = &ov->panels[i];
            if (!p->id || !p->visible) continue;
            char title[WARP_OVERLAY_TITLE_LEN];
            memcpy(title, p->title, WARP_OVERLAY_TITLE_LEN - 1);
            title[WARP_OVERLAY_TITLE_LEN - 1] = '\0';
            if (ImGui::BeginTabItem(title)) {
                render_rows(ov, p);
                ImGui::EndTabItem();
            }
        }
        ImGui::EndTabBar();
    }
    ImGui::End();
}

void render() {
    if (!g_imgui_ready || !g_rtv) return;
    ImGui_ImplDX11_NewFrame();
    ImGui_ImplWin32_NewFrame();
    ImGui::NewFrame();
    draw_panels();
    ImGui::Render();

    float clear[4] = {0.06f, 0.06f, 0.06f, 1.0f};
    g_ctx->OMSetRenderTargets(1, &g_rtv, nullptr);
    g_ctx->ClearRenderTargetView(g_rtv, clear);
    ImGui_ImplDX11_RenderDrawData(ImGui::GetDrawData());
    g_swap->Present(1, 0);
}

void sync_window() {
    if (!g_game || !IsWindow(g_game)) return;
    WARP_OVERLAY *ov = overlay_area();
    if (!ov) return;
    int n = ov->panel_count;
    if (n < 0) n = 0;
    if (n > WARP_OVERLAY_MAX_PANELS) n = WARP_OVERLAY_MAX_PANELS;
    int px = 40, py = 40, w = 440, h = 600;
    bool found = false;
    for (int i = 0; i < n; ++i) {
        WARP_OVERLAY_PANEL *p = &ov->panels[i];
        if (!p->id || !p->visible) continue;
        px = p->x;
        py = p->y;
        w = p->w;
        h = p->h;
        found = true;
        break;
    }
    if (!found) return;
    if (w < 280) w = 280;
    if (h < 200) h = 200;
    if (!g_offset_ready) {
        g_offset.x = px;
        g_offset.y = py;
        g_offset_ready = true;
    }
    POINT tl = {0, 0};
    ClientToScreen(g_game, &tl);
    int x = tl.x + g_offset.x;
    int y = tl.y + g_offset.y;
    if (w != g_win_w || h != g_win_h) {
        RECT wr;
        GetWindowRect(g_overlay, &wr);
        int nx = g_dragging ? wr.left : x;
        int ny = g_dragging ? wr.top : y;
        SetWindowPos(g_overlay, HWND_TOPMOST, nx, ny, w, h,
                     SWP_NOACTIVATE);
        resize(w, h);
    } else if (!g_dragging) {
        SetWindowPos(g_overlay, HWND_TOPMOST, x, y, 0, 0,
                     SWP_NOSIZE | SWP_NOACTIVATE);
    }
}

bool game_foreground() {
    HWND fg = GetForegroundWindow();
    DWORD pid = 0;
    if (fg) GetWindowThreadProcessId(fg, &pid);
    return pid == GetCurrentProcessId();
}

bool has_panels() {
    WARP_OVERLAY *ov = overlay_area();
    if (!ov) return false;
    int n = ov->panel_count;
    if (n > WARP_OVERLAY_MAX_PANELS) n = WARP_OVERLAY_MAX_PANELS;
    for (int i = 0; i < n; ++i) {
        if (ov->panels[i].id && ov->panels[i].visible) return true;
    }
    return false;
}

bool init_overlay() {
    if (!create_overlay_window()) return false;
    if (!create_device(800, 600)) return false;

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
    ShowWindow(g_overlay, SW_SHOWNA);
    g_state = ST_READY;
    log_overlay("外绘：声明式多面板已就绪");
    return true;
}

void disable_overlay() {
    g_state = ST_DISABLED;
    g_imgui_ready = false;
    log_overlay("外绘：初始化失败，已禁用外绘");
}

DWORD WINAPI overlay_thread(LPVOID) {
    for (int i = 0; i < 600 && !g_stop; ++i) {
        if (g_hdr && find_game_window()) break;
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

    bool shown = false;
    while (!g_stop) {
        bool f7 = (GetAsyncKeyState(VK_F7) & 0x8000) != 0;
        if (f7 && !g_f7_prev) g_visible = g_visible ? 0 : 1;
        g_f7_prev = f7;

        MSG msg;
        while (PeekMessageW(&msg, nullptr, 0, 0, PM_REMOVE)) {
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }

        bool want = g_visible && has_panels() && game_foreground();
        if (want) {
            sync_window();
            render();
            if (!shown) { ShowWindow(g_overlay, SW_SHOWNA); shown = true; }
        } else if (shown) {
            ShowWindow(g_overlay, SW_HIDE);
            shown = false;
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
